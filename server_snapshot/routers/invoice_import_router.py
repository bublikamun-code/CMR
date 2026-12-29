"""Импорт счёта из 1С (PDF или Excel) → клиент + карточка сделки.

Сценарий: менеджер выгружает счёт из 1С, загружает файл в CRM, проверяет
разобранные данные и подтверждает — CRM заводит клиента (если такого ещё
нет) и карточку с суммой счёта.

Два шага:
  POST /invoice-import/preview — разбор файла, предпросмотр, в БД НИЧЕГО
                                 не пишется (клиента может быть найден);
  POST /invoice-import/confirm — подтверждение: клиент (по УНП/названию/
                                 телефону) и карточка создаются.

Третий шаг — счёт в УЖЕ СУЩЕСТВУЮЩУЮ сделку:
  POST /invoice-import/attach — файл прикрепляется к сделке, а всё, что из
                                 него распознано, попадает в базу: сумма и
                                 клиент (наш счёт клиенту) либо поставщик и
                                 пункт закупки с файлом (счёт поставщика).

Разбор файла — в services/invoice_parser.py (PDF через pypdf, Excel через
openpyxl). Суммы и даты там же; здесь только оркестрация.
"""

import contextlib
import logging
import os
import uuid

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from sqlalchemy.orm import Session

import models
import schemas
from auth import get_current_user
from database import get_db
from limiter_config import limiter
from services.card_money import derive_payment_status, set_card_money
from services.invoice_parser import (
    InvoiceParseError,
    normalize_name,
    normalize_unp,
    parse_invoice_file,
)
from tenant_policy import assign_tenant, tenant_query
from versioning import save_version

# Правила записи файлов — те же, что у загрузок в карточке (card_details_router):
# одна копия правил, иначе они рано или поздно разойдутся.
from routers.card_details_router import (
    UPLOAD_DIR,
    _require_inside_uploads,
    _require_written_inside_uploads,
)

router = APIRouter(
    prefix="/invoice-import",
    tags=["Импорт счёта"],
    dependencies=[Depends(get_current_user)],
)

logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 25 * 1024 * 1024
# Сохранение позиций счёта (товаров) в описание карточки — ПО НОМЕЛЧАНИЮ
# ВЫКЛЮЧЕНО (решение владельца): товары из счёта в CRM не нужны, а место
# позиций — накладные. Возможность оставлена и включается флагом окружения
# CRM_INVOICE_ITEMS=1, если владелец передумает.
ITEMS_IN_DESCRIPTION_ENABLED = os.environ.get("CRM_INVOICE_ITEMS", "0") == "1"
ALLOWED_EXTENSIONS = {".pdf", ".xlsx", ".xlsm"}
# Проверка содержимого по magic bytes: переименованный .exe под видом .pdf
# не должен проходить (тот же приём, что в card_details_router).
_MAGIC_SIGNATURES = {
    ".pdf": (b"%PDF",),
    ".xlsx": (b"PK\x03\x04",),
    ".xlsm": (b"PK\x03\x04",),
}


def _money(value) -> str:
    """Сумма в виде «12 697,60» — как в счёте 1С."""
    if value is None:
        return ""
    return f"{float(value):,.2f}".replace(",", " ").replace(".", ",")


def _read_upload(file: UploadFile) -> bytes:
    """Проверить файл и прочитать его содержимое."""
    original_name = os.path.basename(file.filename or "")
    ext = os.path.splitext(original_name)[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail="Формат не поддерживается: загрузите счёт из 1С в .pdf или .xlsx",
        )
    head = file.file.read(8)
    file.file.seek(0)
    if not head:
        raise HTTPException(status_code=400, detail="Файл пустой")
    if not head.startswith(_MAGIC_SIGNATURES[ext][0]):
        raise HTTPException(
            status_code=400,
            detail=f"Содержимое файла не соответствует типу {ext}",
        )
    data = file.file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Файл слишком большой (макс. 25 МБ)")
    return data


def _distinctive_token(normalized_name: str) -> str:
    """Самое длинное слово названия — по нему ищем клиента в БД."""
    words = [word for word in normalized_name.split() if len(word) >= 3]
    if not words:
        return normalized_name[:12]
    return max(words, key=len)


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _tenant_clients(db: Session, current_user) -> list:
    """Клиенты тенанта — одним запросом.

    Сравнивать клиентов приходится в Python, а не в SQL: SQLite LIKE
    складывает регистр ТОЛЬКО для ASCII, поэтому «Разумова» и «РАЗУМОВА»
    (кириллица) не находятся друг другом через ilike. Список клиентов
    тенанта — сотни строк, один SELECT дешевле, чем кривое совпадение.
    """
    return tenant_query(db, models.Client, current_user).all()


def _find_client(db: Session, current_user, unp, name, phone):
    """Найти клиента по счёту.

    Порядок: УНП (сначала как есть, потом по цифрам — «193 835 633» и
    «193835633» это один УНП) → название (без ОПФ и кавычек) → телефон.
    Возвращает (клиент, по чему нашли).
    """
    clients = _tenant_clients(db, current_user)
    if unp:
        for client in clients:
            if (client.unp or "") == unp:
                return client, "unp"
        digits = normalize_unp(unp)
        if digits:
            for client in clients:
                if normalize_unp(client.unp) == digits:
                    return client, "unp"
    if name:
        normalized = normalize_name(name)
        for client in clients:
            if normalize_name(client.name) == normalized:
                return client, "name"
    if phone:
        for client in clients:
            if (client.phone or "") == phone:
                return client, "phone"
    return None, ""


def _client_candidates(db: Session, current_user, name, limit: int = 3):
    """Похожие клиенты — когда точное совпадение не нашлось.

    Название в счёте и в CRM может отличаться одной буквой («Разумова группа»
    против «Разумова групп»). Клиента с ТАКИМ названием нельзя привязать
    молча — но его надо показать, чтобы сделка не уехала к новому клиенту.
    Критерий: обе стороны делят самое различимое слово («РАЗУМОВА»).
    """
    normalized = normalize_name(name)
    token = _distinctive_token(normalized)
    if not token:
        return []
    candidates = []
    for client in _tenant_clients(db, current_user):
        other = normalize_name(client.name)
        if not other or other == normalized:
            continue
        if token in other and _distinctive_token(other) in normalized:
            candidates.append(client)
    return candidates[:limit]


def _build_title(number, date_value) -> str:
    parts = []
    if number:
        parts.append(f"Счёт № {number}")
    if date_value:
        parts.append(f"от {date_value:%d.%m.%Y}")
    return " ".join(parts) if parts else "Счёт"


def _build_description(payload: schemas.InvoiceImportConfirm) -> str:
    """Описание карточки: реквизиты счёта и список позиций.

    Позиции счёта в CRM живут в накладных, а не в карточке, поэтому в
    карточке они остаются текстом — чтобы менеджер видел, что именно
    выставлено, не открывая файл.
    """
    lines = []
    if payload.number:
        lines.append(f"Счёт № {payload.number}" + (f" от {payload.invoice_date:%d.%m.%Y}" if payload.invoice_date else ""))
    if payload.supplier_name:
        lines.append(f"Поставщик: {payload.supplier_name}")
    if payload.client_name:
        lines.append(
            "Покупатель: " + payload.client_name
            + (f" (УНП {payload.client_unp})" if payload.client_unp else "")
        )
    total_line = f"Сумма счёта: {_money(payload.total)} BYN"
    if payload.vat_total is not None:
        total_line += f" (в т. ч. НДС {_money(payload.vat_total)})"
    lines.append(total_line)
    if payload.items and ITEMS_IN_DESCRIPTION_ENABLED:
        lines.append("")
        lines.append(f"Позиции ({len(payload.items)}):")
        for index, item in enumerate(payload.items, start=1):
            row = f"{index}. {item.name}"
            if item.qty is not None:
                row += f" — {item.qty:g}" + (f" {item.unit}" if item.unit else "")
            if item.amount is not None:
                row += f" — {_money(item.amount)} BYN"
            lines.append(row)
    return "\n".join(lines)


# --- Прикрепление счёта к существующей сделке ------------------------------
#
# Чей это счёт — определяем по тому, кто в нём покупатель:
#   • покупатель — наша компания → счёт ПОСТАВЩИКА (мы закупаем): продавец
#     из счёта становится поставщиком, его сумма — пунктом закупки, файл
#     прикрепляется к этому пункту;
#   • покупатель — клиент → наш счёт клиенту (счёт из 1С): сумма идёт в
#     сумму сделки, клиент — в сделку, файл — во вложения сделки.
#
# Кто мы — задаётся окружением: у другого арендатора свои реквизиты.
COMPANY_UNP = os.environ.get("CRM_COMPANY_UNP", "692141848").strip()
COMPANY_NAMES = [
    name.strip()
    for name in os.environ.get(
        "CRM_COMPANY_NAMES",
        "Свет в доме,ООО Свет в доме,Общество с ограниченной ответственностью Свет в доме",
    ).split(",")
    if name.strip()
]


def _company_keys() -> set:
    """Нормализованные имена нашей компании: без ОПФ и кавычек.

    «Свет в доме», «ООО Свет в доме» и «Общество с ограниченной
    ответственностью Свет в доме» — после нормализации одно и то же.
    """
    return {normalize_name(name) for name in COMPANY_NAMES if normalize_name(name)}


def _is_our_company(party) -> bool:
    """Наша ли это компания в блоке «Покупатель»."""
    if not party:
        return False
    if party.unp and COMPANY_UNP:
        if normalize_unp(party.unp) == normalize_unp(COMPANY_UNP):
            return True
    if party.name:
        if normalize_name(party.name) in _company_keys():
            return True
    return False


def _flag(value) -> bool:
    """Значение формы: «1», «true», «on» — истина."""
    return str(value or "").strip().lower() in ("1", "true", "on", "yes", "да")


def _tenant_suppliers(db: Session, current_user) -> list:
    """Поставщики тенанта — одним запросом (как клиенты)."""
    return tenant_query(db, models.Supplier, current_user).all()


def _find_supplier_by_token(suppliers, normalized_name):
    """Поставщик по самому различимому слову названия.

    «Частное предприятие "Электромаркетплюс"» и «Электромаркетплюс» — одна
    компания, но названия после снятия ОПФ совпали не всегда (например,
    «Электромаркетплюс Груп» и «Электромаркетплюс»). Молча привязывать счёт
    к неправильному поставщику нельзя, поэтому кандидат берётся только
    тогда, когда он ровно один.
    """
    token = _distinctive_token(normalized_name)
    if len(token) < 5:
        return None
    matches = []
    for supplier in suppliers:
        other = normalize_name(supplier.name)
        if not other or other == normalized_name:
            continue
        if token in other and _distinctive_token(other) in normalized_name:
            matches.append(supplier)
    if len(matches) == 1:
        return matches[0]
    return None


def _find_supplier(db: Session, current_user, unp, name):
    """Найти поставщика по счёту: сначала УНП (по цифрам), потом название.

    Название сверяется в три ступени: точное совпадение без ОПФ
    («Электромаркетплюс»), затем совпадение по самому различимому слову
    («Электромаркетплюс Груп»). Дальше — новый поставщик.
    """
    suppliers = _tenant_suppliers(db, current_user)
    if unp:
        for supplier in suppliers:
            if (supplier.unp or "") == unp:
                return supplier, "unp"
        digits = normalize_unp(unp)
        if digits:
            for supplier in suppliers:
                if normalize_unp(supplier.unp) == digits:
                    return supplier, "unp"
    if name:
        normalized = normalize_name(name)
        # Совпадений по ключу может быть несколько: «Электромаркетплюс» и
        # «Частное предприятие "Электромаркетплюс"» — одно и то же после
        # снятия ОПФ. Из них берём самое короткое название — базовое.
        same_key = [
            supplier for supplier in suppliers
            if normalize_name(supplier.name) == normalized
        ]
        if same_key:
            return min(same_key, key=lambda s: len(s.name or "")), "name"
        supplier = _find_supplier_by_token(suppliers, normalized)
        if supplier is not None:
            return supplier, "name-part"
    return None, ""


def _save_upload(data: bytes, original_name: str, prefix: str) -> str:
    """Записать файл в каталог загрузок и вернуть путь.

    Имя — с uuid: два одинаковых счёта не должны затёрть друг друга.
    Путь проверяется на выход за пределы каталога загрузок — те же правила,
    что и в card_details_router.
    """
    safe_name = f"{prefix}_{uuid.uuid4().hex[:8]}_{os.path.basename(original_name)}"
    file_path = os.path.join(UPLOAD_DIR, safe_name)
    _require_inside_uploads(file_path)
    with open(file_path, "wb") as buffer:
        buffer.write(data)
    _require_written_inside_uploads(file_path)
    return file_path


@router.post("/attach", response_model=schemas.InvoiceImportAttachResult)
@limiter.limit("20/minute")
def attach_invoice(
    request: Request,
    file: UploadFile = File(...),
    card_id: int = Form(...),
    mode: str = Form("auto"),
    update_amount: str = Form("0"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Прикрепить счёт к существующей сделке и привести всё в базу.

    Что делает, по режиму:
      sale     — наш счёт клиенту: клиент (из блока «Покупатель») и сумма
                 счёта идут в сделку, файл — во вложения сделки;
      purchase — счёт поставщика: продавец из счёта становится поставщиком
                 (найденным или новым), его сумма — пунктом закупки, файл
                 прикрепляется к этому пункту.

    Режим «auto» выбирает по тому, кто в счёте покупатель: если мы — счёт
    поставщика, иначе наш счёт клиенту. Режим можно задать руками.
    """
    data = _read_upload(file)
    original_name = os.path.basename(file.filename or "schet.pdf")
    try:
        parsed = parse_invoice_file(file.filename or "", data)
    except InvoiceParseError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    card = tenant_query(db, models.Card, current_user).filter(
        models.Card.id == card_id
    ).first()
    if not card:
        raise HTTPException(status_code=404, detail="Сделка не найдена")

    warnings = list(parsed.warnings)
    requested_mode = (mode or "auto").strip().lower()
    if requested_mode not in ("sale", "purchase"):
        requested_mode = "purchase" if _is_our_company(parsed.buyer) else "sale"

    client = None
    client_created = False
    supplier = None
    supplier_created = False
    checklist_item = None
    amount_before = float(card.total_amount or 0)
    amount_updated = False
    title_changed = False
    title_before = ""
    file_path = None
    old_item_file = None

    if requested_mode == "sale":
        # Клиент сделки. Уже привязанный клиент не переписывается —
        # счёт не должен молча менять чужие данные.
        if card.client_id:
            client = tenant_query(db, models.Client, current_user).filter(
                models.Client.id == card.client_id
            ).first()
            if client:
                warnings.append(f"У сделки уже есть клиент: {client.name} — не меняем")
        elif parsed.buyer.name:
            client, _matched_by = _find_client(
                db, current_user, parsed.buyer.unp, parsed.buyer.name, parsed.buyer.phone
            )
            if client is None:
                client = assign_tenant(
                    models.Client(
                        name=parsed.buyer.name,
                        phone=parsed.buyer.phone,
                        email=parsed.buyer.email,
                        unp=parsed.buyer.unp,
                        address=parsed.buyer.address,
                    ),
                    current_user,
                )
                db.add(client)
                db.flush()
                client_created = True
                warnings.append(f"Клиент создан из счёта: {client.name}")
            else:
                warnings.append(f"Найден клиент: {client.name}")
            card.client_id = client.id
        else:
            warnings.append("Покупатель не распознан — клиент сделки не тронут")

        # Сумма сделки. Пустую сумму заполняем всегда, существующую — только
        # по явному требованию (галочка в интерфейсе).
        if parsed.total is not None:
            if _flag(update_amount) or amount_before == 0:
                card.total_amount = float(parsed.total)
                card.payment_status = derive_payment_status(
                    card.total_amount, card.paid_amount, card.payment_due_date
                )
                amount_updated = True
            else:
                warnings.append(
                    "Сумма сделки не совпадает со счётом — не меняем "
                    "(поставьте галочку «обновить сумму»)"
                )

        # Название сделки — как при создании карточки из счёта: «Счёт № N от
        # дата». Так просил владелец: «название должно меняться на номер
        # счёта, как при создании карточки — чтобы всё типовое было».
        # Прежнее название не теряется — оно попадает в журнал сделки.
        title_before = card.title or ""
        if parsed.number or parsed.date:
            new_title = _build_title(parsed.number, parsed.date)
            if new_title and new_title != title_before:
                card.title = new_title
                title_changed = True
                warnings.append(f"Название сделки: «{title_before}» → «{new_title}»")

        file_path = _save_upload(data, original_name, f"invcard{card.id}")
        db.add(
            models.CardAttachment(
                file_name=original_name, file_path=file_path, card_id=card.id
            )
        )
    else:
        # Счёт поставщика: продавец из счёта — наш поставщик.
        if parsed.supplier.name:
            supplier, matched_by = _find_supplier(
                db, current_user, parsed.supplier.unp, parsed.supplier.name
            )
            if supplier is None:
                supplier = assign_tenant(
                    models.Supplier(
                        name=parsed.supplier.name,
                        phone=parsed.supplier.phone,
                        email=parsed.supplier.email,
                        unp=parsed.supplier.unp,
                        address=parsed.supplier.address,
                    ),
                    current_user,
                )
                db.add(supplier)
                db.flush()
                supplier_created = True
                warnings.append(f"Поставщик создан из счёта: {supplier.name}")
            else:
                warnings.append(f"Найден поставщик: {supplier.name}")
                # УНП поставщика из счёта: если в CRM его нет — дополняем,
                # чтобы следующий счёт того же поставщика находился по УНП.
                if parsed.supplier.unp and matched_by != "unp":
                    current_unp = (supplier.unp or "").strip()
                    if not current_unp:
                        supplier.unp = parsed.supplier.unp
                        warnings.append(
                            f"Поставщику добавлен УНП из счёта: {supplier.unp}"
                        )
                    elif normalize_unp(current_unp) != normalize_unp(parsed.supplier.unp):
                        warnings.append(
                            f"У поставщика в CRM другой УНП ({current_unp}), "
                            f"в счёте — {parsed.supplier.unp}"
                        )

            # Пункт закупки этого поставщика: создаём или обновляем сумму.
            checklist_item = (
                db.query(models.CardChecklist)
                .filter(
                    models.CardChecklist.card_id == card.id,
                    models.CardChecklist.supplier_id == supplier.id,
                )
                .order_by(models.CardChecklist.id)
                .first()
            )
            if checklist_item is None:
                checklist_item = models.CardChecklist(
                    card_id=card.id,
                    company_name=supplier.name,
                    supplier_id=supplier.id,
                    amount=float(parsed.total or 0),
                )
                db.add(checklist_item)
                db.flush()
                warnings.append("Добавлен пункт закупки")
            elif parsed.total is not None:
                checklist_item.amount = float(parsed.total)
                warnings.append("Сумма пункта закупки обновлена")

            file_path = _save_upload(
                data, original_name, f"invchk{checklist_item.id}"
            )
            # Прежний счёт этого пункта — запоминаем ДО перезаписи ссылки:
            # старый файл убираем только после успешного коммита (как в
            # card_details_router: иначе сбой БД оставил бы пункт без счёта).
            old_item_file = checklist_item.invoice_file_path
            checklist_item.invoice_file_name = original_name
            checklist_item.invoice_file_path = file_path
        else:
            warnings.append("Поставщик не распознан — закупка не тронута")
            # Файл не должен пропасть: кладём его во вложения сделки.
            file_path = _save_upload(data, original_name, f"invcard{card.id}")
            db.add(
                models.CardAttachment(
                    file_name=original_name, file_path=file_path, card_id=card.id
                )
            )

    log = models.ActivityLog(
        user_id=current_user.id,
        card_id=card.id,
        action="Импорт счёта в сделку",
        details=(
            f"Счёт {original_name}"
            + (f" № {parsed.number}" if parsed.number else "")
            + (f" на {_money(parsed.total)} BYN" if parsed.total is not None else "")
            + (f" — поставщик {supplier.name}" if supplier else "")
            + (f"; название «{title_before}» → «{card.title}»" if title_changed else "")
        ),
        tenant_id=current_user.tenant_id,
    )
    db.add(log)
    try:
        # Единственный коммит запроса: сделка, клиент, поставщик, пункт
        # закупки, вложение и журнал — одним куском.
        db.commit()
    except Exception:
        db.rollback()
        if file_path:
            with contextlib.suppress(OSError):
                os.remove(file_path)
        raise
    db.refresh(card)
    if client is not None:
        db.refresh(client)
    if supplier is not None:
        db.refresh(supplier)
    if checklist_item is not None:
        db.refresh(checklist_item)
    # Прежний счёт пункта закупки убираем ПОСЛЕ коммита: ссылка в БД уже
    # указывает на новый файл, и невозможность удалить старый — это
    # осиротевший мусор, а не потерянные данные.
    if old_item_file and old_item_file != file_path and os.path.exists(old_item_file):
        with contextlib.suppress(OSError):
            os.remove(old_item_file)

    # Денежные поля карточки — по тем же правилам, что и на доске: после
    # смены суммы «выписано» и «осталось выписать» считаются заново по
    # реестру. Реестр читаем ПОСЛЕ коммита (правка суммы могла его
    # изменить — как в PATCH /cards/{id}).
    _money_ledger = tenant_query(db, models.Transaction, current_user).filter(
        models.Transaction.card_id == card.id,
        models.Transaction.is_document == False,  # noqa: E712
    ).all()
    set_card_money(card, _money_ledger)

    if amount_updated or (client is not None and client_created):
        save_version(
            db,
            "cards",
            card.id,
            {
                "title": card.title,
                "status": card.status,
                "total_amount": float(card.total_amount or 0),
                "description": card.description,
                "priority": card.priority,
            },
            user_id=current_user.id,
            change_type="update",
            tenant_id=current_user.tenant_id,
        )

    if client_created:
        save_version(
            db,
            "clients",
            client.id,
            {
                "name": client.name,
                "phone": client.phone,
                "email": client.email,
                "unp": client.unp,
            },
            user_id=current_user.id,
            change_type="create",
            tenant_id=current_user.tenant_id,
        )
        db.refresh(client)
        with contextlib.suppress(Exception):
            from routers.webhooks_router import notify_webhooks_async
            notify_webhooks_async(current_user.tenant_id, "client.created",
                                  {"id": client.id, "name": client.name})
    if supplier_created:
        with contextlib.suppress(Exception):
            from routers.webhooks_router import notify_webhooks_async
            notify_webhooks_async(current_user.tenant_id, "supplier.created",
                                  {"id": supplier.id, "name": supplier.name})

    return schemas.InvoiceImportAttachResult(
        mode=requested_mode,
        card=card,
        client=client,
        client_created=client_created,
        supplier=supplier,
        supplier_created=supplier_created,
        checklist_item=checklist_item,
        amount_before=amount_before,
        amount_after=float(card.total_amount or 0),
        amount_updated=amount_updated,
        title_before=title_before,
        title_after=card.title or "",
        title_changed=title_changed,
        file_name=original_name,
        warnings=warnings,
    )


@router.post("/preview", response_model=schemas.InvoiceImportPreview)
@limiter.limit("20/minute")
def preview_invoice(
    request: Request,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Разобрать счёт и вернуть предпросмотр. Ничего не создаёт."""
    data = _read_upload(file)
    try:
        parsed = parse_invoice_file(file.filename or "", data)
    except InvoiceParseError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    match, matched_by = _find_client(
        db,
        current_user,
        parsed.buyer.unp,
        parsed.buyer.name,
        parsed.buyer.phone,
    )
    warnings = list(parsed.warnings)
    candidates = []
    if match:
        warnings.append(
            f"Найден существующий клиент: {match.name}"
            + (f" (УНП {match.unp})" if match.unp else "")
            + " — данные клиента не перезаписываются"
        )
        # Название в счёте может разойтись с названием в CRM (разбор дал
        # «сельсовет» вместо «Фермерское хозяйство "Важное"», а клиент
        # нашёлся по телефону) — об этом тоже нужно сказать.
        if parsed.buyer.name and normalize_name(parsed.buyer.name) != normalize_name(match.name):
            by_label = {"unp": "УНП", "name": "названию", "phone": "телефону"}.get(
                matched_by, matched_by
            )
            warnings.append(
                f"Название в счёте «{parsed.buyer.name}» отличается от названия в CRM "
                f"«{match.name}» — клиент найден по {by_label}"
            )
    else:
        candidates = _client_candidates(db, current_user, parsed.buyer.name)
        if candidates:
            warnings.append(
                "Похожие клиенты: "
                + ", ".join(
                    candidate.name + (f" (УНП {candidate.unp})" if candidate.unp else "")
                    for candidate in candidates
                )
                + " — проверьте, тот ли это клиент"
            )
        else:
            warnings.append("Клиент не найден — будет создан новый")

    default_title = _build_title(parsed.number, parsed.date)

    return schemas.InvoiceImportPreview(
        file_name=os.path.basename(file.filename or ""),
        source_format=parsed.source_format,
        number=parsed.number,
        invoice_date=parsed.date,
        supplier=schemas.InvoiceImportParty(**parsed.supplier.__dict__),
        buyer=schemas.InvoiceImportParty(**parsed.buyer.__dict__),
        total=parsed.total,
        vat_total=parsed.vat_total,
        currency=parsed.currency,
        items=[
            schemas.InvoiceImportItem(
                name=item["name"],
                qty=item.get("qty"),
                unit=item.get("unit"),
                price=item.get("price"),
                amount=item.get("total") if item.get("total") is not None else item.get("amount"),
            )
            for item in parsed.items
        ],
        warnings=warnings,
        client_match=schemas.InvoiceImportClientMatch(
            id=match.id,
            name=match.name,
            unp=match.unp,
            matched_by=matched_by,
        ) if match else None,
        client_candidates=[
            schemas.InvoiceImportClientMatch(
                id=candidate.id,
                name=candidate.name,
                unp=candidate.unp,
                matched_by="name",
            )
            for candidate in candidates
        ],
        default_title=default_title,
        items_enabled=ITEMS_IN_DESCRIPTION_ENABLED,
        buyer_name_suspicious=parsed.buyer_name_suspicious,
    )


@router.post("/confirm", response_model=schemas.InvoiceImportResult)
@limiter.limit("20/minute")
def confirm_invoice(
    request: Request,
    payload: schemas.InvoiceImportConfirm,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Создать клиента (если нужен) и карточку с суммой счёта."""
    client = None
    client_created = False
    if payload.client_id is not None:
        client = tenant_query(db, models.Client, current_user).filter(
            models.Client.id == payload.client_id
        ).first()
        if not client:
            raise HTTPException(status_code=404, detail="Клиент не найден")
    else:
        client, _matched_by = _find_client(
            db,
            current_user,
            payload.client_unp,
            payload.client_name,
            payload.client_phone,
        )
        if client is None:
            client = assign_tenant(
                models.Client(
                    name=payload.client_name,
                    phone=payload.client_phone,
                    email=payload.client_email,
                    unp=payload.client_unp,
                    address=payload.client_address,
                ),
                current_user,
            )
            db.add(client)
            # flush, а не commit: клиент и карточка должны попасть в базу
            # ОДНИМ коммитом (метатест атомарности — максимум один commit
            # на запрос). Здесь нужен только id клиента.
            db.flush()
            client_created = True
        # Существующего клиента не трогаем: импорт счёта не должен молча
        # перезаписывать адрес и телефон.

    description = payload.description or _build_description(payload)
    title = (payload.title or _build_title(payload.number, payload.invoice_date)).strip()
    new_card = assign_tenant(
        models.Card(
            title=title,
            description=description,
            status=payload.status,
            total_amount=float(payload.total),
            paid_amount=0.0,
            payment_due_date=payload.payment_due_date,
            client_id=client.id,
            owner_id=current_user.id,
            priority=int(payload.priority or 0),
            store_location=payload.store_location,
            due_date=payload.due_date,
        ),
        current_user,
    )
    new_card.payment_status = derive_payment_status(
        new_card.total_amount, new_card.paid_amount, new_card.payment_due_date
    )
    db.add(new_card)
    db.flush()
    db.refresh(new_card)
    if (new_card.status or "") == "Сборка":
        from services.writeoffs import ensure_registry_remainder
        ensure_registry_remainder(db, new_card)
    log = models.ActivityLog(
        user_id=current_user.id,
        card_id=new_card.id,
        action="Создание карточки",
        details=f"Импорт счёта: {title}",
        tenant_id=current_user.tenant_id,
    )
    db.add(log)
    # Единственный коммит запроса: клиент, карточка и журнал — одним куском.
    db.commit()
    db.refresh(new_card)
    db.refresh(client)
    if client_created:
        # Версионирование клиента — после коммита, как в clients_router.
        save_version(
            db,
            "clients",
            client.id,
            {
                "name": client.name,
                "phone": client.phone,
                "email": client.email,
                "unp": client.unp,
            },
            user_id=current_user.id,
            change_type="create",
            tenant_id=current_user.tenant_id,
        )
        db.refresh(client)
        with contextlib.suppress(Exception):
            from routers.webhooks_router import notify_webhooks_async
            notify_webhooks_async(current_user.tenant_id, "client.created",
                                  {"id": client.id, "name": client.name})
        with contextlib.suppress(Exception):
            from notify import admin_ids, notify
            recipients = []
            for admin_id in admin_ids(db):
                admin = db.query(models.User).get(admin_id)
                if admin and (
                    admin.tenant_id == current_user.tenant_id
                    or admin.role == "superadmin"
                ):
                    recipients.append(admin_id)
            if recipients:
                notify(db, recipients, actor_id=current_user.id,
                       type="client_created",
                       title=f"Новый клиент: {client.name}",
                       details=f"Добавил: {current_user.username}",
                       entity_type="client", entity_id=client.id)
    with contextlib.suppress(Exception):
        from routers.webhooks_router import notify_webhooks_async
    set_card_money(new_card, [])
    return schemas.InvoiceImportResult(
        card=new_card,
        client=client,
        client_created=client_created,
        description=description,
    )
