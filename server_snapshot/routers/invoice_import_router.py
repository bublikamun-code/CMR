"""Импорт счёта из 1С (PDF или Excel) → клиент + карточка сделки.

Сценарий: менеджер выгружает счёт из 1С, загружает файл в CRM, проверяет
разобранные данные и подтверждает — CRM заводит клиента (если такого ещё
нет) и карточку с суммой счёта.

Два шага:
  POST /invoice-import/preview — разбор файла, предпросмотр, в БД НИЧЕГО
                                 не пишется (клиента может быть найден);
  POST /invoice-import/confirm — подтверждение: клиент (по УНП/названию/
                                 телефону) и карточка создаются.

Разбор файла — в services/invoice_parser.py (PDF через pypdf, Excel через
openpyxl). Суммы и даты там же; здесь только оркестрация.
"""

import contextlib
import logging
import os

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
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
