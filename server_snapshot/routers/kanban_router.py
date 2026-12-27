import contextlib
import json
import logging
import os
from datetime import datetime, timezone
from typing import List, Optional, Union

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session, selectinload

logger = logging.getLogger(__name__)

import models
import runtime_config
import schemas
from auth import get_current_user, require_role
from database import get_db
from db_utils import PAGE_MAX_SIZE, cap_list, resolve_page, set_page_headers
from export_safety import csv_safe_cell
from services.card_money import compute_card_money, derive_payment_status
from tenant_policy import (
    assign_tenant,
    get_tenant_object,
    tenant_predicate,
    tenant_query,
    writable_tenant_id,
)
from versioning import save_version

router = APIRouter(
    prefix="/kanban",
    tags=["Канбан-доска"],
    dependencies=[Depends(get_current_user)]
)


class CardPage(BaseModel):
    """Страница сделок — пункт 16 плана (дефект B11: /kanban/cards отдавал
    474 КБ одним куском). Включается только явным limit/offset; без них роут
    по-прежнему возвращает плоский массив CardResponse, так что существующий
    клиент (v2-boot-template.js грузит всю доску разом) не ломается."""
    items: List[schemas.CardResponse]
    total: int
    limit: int
    offset: int


def _attach_money_fields(cards, db: Session, current_user):
    """A12: вычисляет remaining/writeoff_status/issued_total для списка карточек.

    Один batch-запрос вместо N+1: подтягиваем все записи реестра
    (is_document=False) для всех карточек за один SELECT, группируем
    по card_id, считаем через services.card_money.compute_card_money.
    """
    if not cards:
        return
    card_ids = [c.id for c in cards]
    tx_rows = (
        tenant_query(db, models.Transaction, current_user)
        .filter(
            models.Transaction.card_id.in_(card_ids),
            models.Transaction.is_document == False,  # noqa: E712
        )
        .all()
    )
    by_card: dict[int, list] = {}
    for tx in tx_rows:
        by_card.setdefault(tx.card_id, []).append(tx)
    for card in cards:
        money = compute_card_money(card, by_card.get(card.id, []))
        card.remaining = money["remaining"]
        card.remaining_kop = money["remaining_kop"]
        card.writeoff_status = money["writeoff_status"]
        card.issued_total = money["issued_total"]


@router.get("/cards", response_model=Union[CardPage, List[schemas.CardResponse]])
def get_cards(response: Response,
              limit: Optional[int] = Query(None, ge=1, le=PAGE_MAX_SIZE),
              offset: Optional[int] = Query(None, ge=0),
              db: Session = Depends(get_db),
              current_user: models.User = Depends(get_current_user)):
    query = tenant_query(db, models.Card, current_user).filter(
        models.Card.is_deleted == False
    )
    page = resolve_page(limit, offset)
    total = None
    if page is not None:
        # Общее число — одним COUNT по ТОМУ ЖЕ фильтру, что и выборка: считается
        # до применения limit/offset, иначе total был бы размером страницы.
        total = query.with_entities(func.count()).scalar() or 0
    listing = query.options(
        selectinload(models.Card.attachments),
        selectinload(models.Card.checklists).selectinload(models.CardChecklist.supplier),
        selectinload(models.Card.owner),
        selectinload(models.Card.client),
        selectinload(models.Card.tags),
    ).order_by(models.Card.position, models.Card.id.desc())
    if page is not None:
        # order_by обязан идти ДО limit/offset — SQLAlchemy иначе бросает
        # InvalidRequestError. Порядок (position, id DESC) — ровно прежний и
        # тотальный: id уникален, поэтому страницы не перекрываются и не
        # теряют сделки на стыках.
        listing = listing.limit(page.limit).offset(page.offset)
    cards = listing.all()
    # A12: серверные денежные поля одним batch-запросом (без N+1).
    # В режиме страницы считается только для строк страницы.
    _attach_money_fields(cards, db, current_user)
    if page is None:
        # Н11 (аудит 06.09): предохранитель от аномального роста таблицы —
        # канбану нужны все карточки сразу, так что это пробка, не пагинация.
        return cap_list(cards, response)
    set_page_headers(response, total)
    return {"items": cards, "total": total, "limit": page.limit, "offset": page.offset}


@router.get("/cards/{card_id}", response_model=schemas.CardResponse)
def get_card(card_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    card = tenant_query(db, models.Card, current_user).filter(
        models.Card.id == card_id,
        models.Card.is_deleted == False,
    ).options(
        selectinload(models.Card.attachments),
        selectinload(models.Card.checklists).selectinload(models.CardChecklist.supplier),
        selectinload(models.Card.owner),
        selectinload(models.Card.client),
        selectinload(models.Card.tags),
    ).first()
    if not card:
        raise HTTPException(status_code=404, detail="Карточка не найдена")
    # A12: одна карточка — тот же helper, batch из одного элемента.
    _attach_money_fields([card], db, current_user)
    return card


@router.get("/trash", response_model=list[schemas.CardResponse])
def get_trash(response: Response, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    cards = tenant_query(db, models.Card, current_user).filter(
        models.Card.is_deleted == True
    ).options(
        selectinload(models.Card.attachments),
        selectinload(models.Card.checklists).selectinload(models.CardChecklist.supplier),
        selectinload(models.Card.owner),
        selectinload(models.Card.client),
        selectinload(models.Card.tags),
    ).order_by(models.Card.position, models.Card.id.desc()).all()
    # Н11: предохранитель, как в /cards
    return cap_list(cards, response)


@router.post("/cards", response_model=schemas.CardResponse)
def create_card(card: schemas.CardCreate, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    data = card.model_dump(exclude={"tag_ids", "owner_id"})
    owner_id = card.owner_id if card.owner_id else current_user.id
    if owner_id != current_user.id:
        owner = get_tenant_object(
            db, models.User, owner_id, current_user, detail="Владелец не найден"
        )
        if owner.tenant_id != writable_tenant_id(current_user):
            raise HTTPException(status_code=404, detail="Владелец не найден")
    if data.get("client_id") is not None:
        client = get_tenant_object(
            db,
            models.Client,
            data["client_id"],
            current_user,
            detail="Клиент не найден",
        )
        if client.tenant_id != writable_tenant_id(current_user):
            raise HTTPException(status_code=404, detail="Клиент не найден")
    tags = []
    if card.tag_ids:
        tags = tenant_query(db, models.Tag, current_user).filter(
            models.Tag.id.in_(card.tag_ids)
        ).all()
        if len(tags) != len(set(card.tag_ids)):
            raise HTTPException(status_code=404, detail="Тег не найден")
    new_card = assign_tenant(models.Card(**data, owner_id=owner_id), current_user)
    # Статус оплаты вычисляемый (решение владельца 24.10): присланный при
    # создании payment_status («создам сразу оплаченной» без денег) — пустая
    # операция, выводим из пары (сумма, покрытие) и даты отсрочки.
    new_card.payment_status = derive_payment_status(
        new_card.total_amount, new_card.paid_amount, new_card.payment_due_date
    )
    if tags:
        new_card.tags = tags
    db.add(new_card)
    # Атомарность (Фаза 4): карточка и ActivityLog уходят в БД одним
    # commit'ом. flush вместо промежуточного commit: id карточки нужен для
    # журнала, но внешняя видимость до конца запроса ни к чему.
    db.flush()
    db.refresh(new_card)
    # FIX 2026-12-27 (аудит, «сделка сразу в «Сборке» без реестра оплат»):
    # запись-остаток в реестре оплат создавали только две ветки — кнопка
    # «В Сборку» и перетаскивание карточки в статус «Сборка» (PATCH
    # /cards/{id}/status). Сделка, СОЗДАННАЯ сразу в статусе «Сборка», минуя
    # корзину, в реестр не попадала: остатка сделки не было — списать её
    # было нечем, и деньги клиента «зависали» вне реестра.
    # ensure_registry_remainder идемпотентна (у сделки уже есть запись —
    # ничего не создаёт) и tenant берёт у самой сделки, поэтому вызов
    # безопасен и для второго тенанта.
    if (new_card.status or "") == "Сборка":
        from services.writeoffs import ensure_registry_remainder
        ensure_registry_remainder(db, new_card)
    log = models.ActivityLog(
        user_id=current_user.id,
        card_id=new_card.id,
        action="Создание карточки",
        details=f"Создана карточка: {new_card.title}",
        tenant_id=current_user.tenant_id,
    )
    db.add(log)
    db.commit()
    # Уведомление владельцу сделки, если её создал кто-то другой
    if owner_id and owner_id != current_user.id:
        from notify import notify
        notify(db, [owner_id], actor_id=current_user.id,
               type="card_created", title=f"Создана сделка: {new_card.title}",
               details=f"Автор: {current_user.username}",
               entity_type="card", entity_id=new_card.id)
    # Волна D: card.created заявлен в AVAILABLE_EVENTS вебхуков с самого
    # начала, но не стрелял ни разу — подписчик получал тишину вместо сделки.
    with contextlib.suppress(Exception):
        from routers.webhooks_router import notify_webhooks_async
        notify_webhooks_async(current_user.tenant_id, "card.created",
            {"id": new_card.id, "title": new_card.title})
    return new_card


@router.patch("/cards/reorder")
def reorder_cards(payload: schemas.CardReorder, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    cards = tenant_query(db, models.Card, current_user).filter(
        models.Card.id.in_(payload.card_ids),
        models.Card.status == payload.status,
        models.Card.is_deleted == False
    ).all()
    found = {c.id: c for c in cards}
    for index, card_id in enumerate(payload.card_ids):
        card = found.get(card_id)
        if card is not None:
            card.position = index
    db.commit()
    return {"updated": len(found)}


@router.patch("/cards/{card_id}/status", response_model=schemas.CardResponse)
def update_card_status(card_id: int, status_update: schemas.CardUpdateStatus, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    card = get_tenant_object(
        db, models.Card, card_id, current_user, detail="Карточка не найдена"
    )
    if not card:
        raise HTTPException(status_code=404, detail="Карточка не найдена")
    # Смена статуса — ключевое событие сделки, фиксируем в ленте (план 1.2):
    # раньше переходы «Новый запрос → В работе → …» нигде не сохранялись.
    if (card.status or "") != (status_update.status or ""):
        db.add(models.ActivityLog(
            user_id=current_user.id,
            card_id=card.id,
            action="Статус",
            details=f"{card.status or '—'} → {status_update.status}",
            tenant_id=current_user.tenant_id,
        ))
    card.status = status_update.status
    # Сделка в «Сборке» обязана быть в реестре оплат. Запись раньше
    # создавала только кнопка «В Сборку» в карточке; перетаскивание и
    # кнопки переноса оставляли сделку без записи — она пропадала из
    # «Реестра оплат» (кейс «ТрансЛИДИЯсервис», фидбек 09.09).
    if status_update.status == "Сборка":
        from routers.payments_router import ensure_registry_remainder
        ensure_registry_remainder(db, card)
    db.commit()
    db.refresh(card)
    save_version(db, "cards", card.id,
        {"title": card.title, "status": card.status, "total_amount": float(card.total_amount or 0)},
        user_id=current_user.id, change_type="update", tenant_id=current_user.tenant_id)
    from routers.webhooks_router import notify_webhooks_async
    # Фикс аудита 10.09: `or 0` подменял None (главная база) на 0,
    # под который вебхуки не создаются никогда, — «card.updated» с
    # доски не уходил ни одному подписчику. Остальные роутеры
    # передают tenant_id как есть.
    with contextlib.suppress(Exception):
        notify_webhooks_async(current_user.tenant_id, "card.updated",
            {"id": card.id, "title": card.title, "status": card.status})
    return card


@router.patch("/cards/{card_id}/restore", response_model=schemas.CardResponse)
def restore_card(card_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    card = get_tenant_object(
        db, models.Card, card_id, current_user, detail="Карточка не найдена"
    )
    if not card:
        raise HTTPException(status_code=404, detail="Карточка не найдена")
    card.is_deleted = False
    db.commit()
    db.refresh(card)
    return card


def _repoint_invoice_documents_of_card(db, card, current_user):
    """Перенести копии накладных сделки на живые доли тех же накладных.

    FIX 2026-11-24 (прод-баг «накладная пропала из Документов»). Копия
    накладной в «Документах» привязана к карточке; карточка из корзины в
    реестре не видна, поэтому накладная с такой привязкой исчезает из
    «Документов» целиком. Если у той же физической накладной есть живая
    доля на другой сделке — копия переезжает на неё.
    """
    from services.invoices import repoint_invoice_document

    numbers: list[str] = []
    for doc in tenant_query(db, models.Transaction, current_user).filter(
        models.Transaction.card_id == card.id,
        models.Transaction.is_document == True,  # noqa: E712
    ).all():
        number = (doc.invoice_number or "").strip()
        if number and number not in numbers:
            numbers.append(number)
    for number in numbers:
        repoint_invoice_document(db, card.tenant_id, number)


@router.delete("/cards/{card_id}")
def delete_card(card_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    card = get_tenant_object(
        db, models.Card, card_id, current_user, detail="Карточка не найдена"
    )
    if not card:
        raise HTTPException(status_code=404, detail="Карточка не найдена")
    card.is_deleted = True
    # flush: сессия создана с autoflush=False, поэтому без него запросы ниже
    # видели бы сделку ещё живой — и копия накладной осталась бы на ней.
    db.flush()
    # FIX 2026-11-24 (прод-баг «накладная пропала из Документов»).
    #
    # Копия накладной в «Документах» привязана к карточке. Убранная в корзину
    # карточка исключается из реестра оплат, а «Документы» показывают только
    # строки реестра — поэтому накладная, чья копия осталась на этой сделке,
    # исчезала из «Документов» целиком. Для накладной, у которой есть ЖИВАЯ
    # доля на другой сделке («2 сделки — 1 накладная»), копия переезжает на
    # эту долю, и накладная остаётся видимой.
    _repoint_invoice_documents_of_card(db, card, current_user)
    db.commit()
    # Волна D: card.deleted для архива (постоянное удаление шлёт своё событие
    # с permanent=true — подписчику важно отличать «в корзине» от «сгорело»).
    with contextlib.suppress(Exception):
        from routers.webhooks_router import notify_webhooks_async
        notify_webhooks_async(current_user.tenant_id, "card.deleted",
            {"id": card_id, "permanent": False})
    return {"detail": "Карточка перемещена в архив"}


def _snapshot_deleted_card(db, card, rows) -> str | None:
    """Положить содержимое сделки в JSON рядом с базой — страховка отката.

    FIX 2026-09-30 (аудит, Д-1). Отдельный снимок именно этих данных, а не копия
    всей базы: при удалении навсегда пропадают транзакции (включая выписанные
    накладные) и след правок, по которому суммы можно было бы восстановить.
    Копия базы целиком весит столько, что на бое её перестают делать регулярно, а
    именно этот файл нужен сразу и точечно.

    Путь возвращается, чтобы показать его в ответе и записи в ленту. Ошибка
    снимка ЛОГИРУЕТСЯ и не отменяет удаление: иначе неисправный диск запретил бы
    админу приводить в порядок корзину, и снимок тихо перестал бы страховкой
    ровно тогда, когда он нужен.
    """
    target = None
    try:
        # Путь к БД берём из самой сессии (PRAGMA database_list) — тот же
        # приём, что в payments_router._backup_db_snapshot. Именно этот файл
        # сейчас открыт приложением, и в multi-tenant раскладке он не обязан
        # лежать рядом с CRM_DATA_DIR.
        path_rows = db.connection().exec_driver_sql("PRAGMA database_list").fetchall()
        db_path = next((r[2] for r in path_rows if r[1] == "main" and r[2]), None)
        if not db_path:
            logger.warning(
                "Путь к базе не определён, снимок сделки не записан "
                "code=purge_backup_no_db_path card_id=%s", card.id,
            )
            return None
        backup_dir = os.path.join(os.path.dirname(db_path), "backups")
        os.makedirs(backup_dir, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')
        target = os.path.join(backup_dir, f"before_card_purge_{card.id}_{stamp}.json")
        payload = {
            "deleted_at": datetime.now(timezone.utc).isoformat(),
            "card_id": card.id,
            "tenant_id": card.tenant_id,
            "card": {c.name: _jsonable(getattr(card, c.name))
                     for c in card.__table__.columns},
            "transactions": [
                {c.name: _jsonable(getattr(t, c.name))
                 for c in t.__table__.columns}
                for t in rows
            ],
        }
        with open(target, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        return target
    except Exception:
        logger.error(
            "Снимок сделки перед удалением не записан code=purge_backup_failed "
            "card_id=%s", card.id, exc_info=True,
        )
        return None


def _jsonable(value):
    """SQLite не знает datetime/Decimal — приводим к тому, чем умеет json."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


@router.delete("/cards/{card_id}/permanent", dependencies=[Depends(require_role("admin", "superadmin"))])
def permanent_delete_card(card_id: int, force: bool = False, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    card = get_tenant_object(
        db, models.Card, card_id, current_user, detail="Карточка не найдена"
    )
    if not card:
        raise HTTPException(status_code=404, detail="Карточка не найдена")

    # FIX 2026-09-30 (аудит, Д-1), часть 1: ГЕЙТ и ПОРЯДОК.
    #
    # Гейт. Сделка с выписанными накладными — это реальные деньги и документы
    # контрагента. Раньше один клик по «Удалить навсегда» сносил их вместе с
    # аудит-трейлом, и «Восстановить будет невозможно» из диалога было чистой
    # правдой. Теперь такая сделка отвечает 409 с перечислением того, что
    # пропадёт, и требует force=1 — то есть второго, осознанного подтверждения.
    # Сделка без транзакций удаляется как раньше, без лишнего клика.
    rows = tenant_query(db, models.Transaction, current_user).filter(
        models.Transaction.card_id == card_id
    ).all()
    if rows and not force:
        raise HTTPException(
            status_code=409,
            detail=(
                f"У сделки {len(rows)} записей в реестре оплат, они будут удалены "
                f"вместе с накладными. Повторите с подтверждением, если это нужно."
            ),
        )

    # Порядок. Раньше файлы вложений и накладных удалялись ПЕРВЫМИ, а коммит
    # базы — в самом конце. Любой сбой между этими точками (переполнение
    # диска, блокировка SQLite, исключение) оставлял БД с живой ссылкой на
    # файл, которого уже нет: снимок в CRM ведёт в никуда, восстановить счёт
    # нечем. Теперь сначала коммитится база, и только потом снимаются файлы.
    # Обратный порядок тоже терпим: неудалённый файл — это осиротевший мусор,
    # а не битая ссылка в работающей системе.
    upload_dir = os.path.realpath(os.fspath(runtime_config.uploads_dir()))
    doomed_files = []
    for att in card.attachments:
        doomed_files.append(att.file_path)
    for cl in card.checklists:
        if cl.invoice_file_path:
            doomed_files.append(cl.invoice_file_path)

    # Снимок содержимого — до того, как что-либо разрушено.
    backup_path = _snapshot_deleted_card(db, card, rows)

    # FIX 2026-11-24 (прод-баг «накладная пропала из Документов»): копия
    # накладной может быть общей — доли одной физической накладной лежат на
    # нескольких сделках («2 сделки — 1 накладная»). Удаление сделки навсегда
    # не должно уносить такую накладную целиком: если есть живая доля на
    # другой сделке, копия остаётся и переезжает на неё. Иначе накладная
    # исчезла бы из «Документов» вместе со сделкой, на которой её доля была
    # записана.
    from services.invoices import live_invoice_parts, repoint_invoice_document

    shared_numbers: list[str] = []
    for doc in tenant_query(db, models.Transaction, current_user).filter(
        models.Transaction.card_id == card_id,
        models.Transaction.is_document == True,  # noqa: E712
    ).all():
        number = (doc.invoice_number or "").strip()
        if not number:
            continue
        others = [
            p for p in live_invoice_parts(db, doc.tenant_id, number)
            if p.card_id != card_id
        ]
        if not others:
            continue
        target = min(others, key=lambda p: p.id)
        doc.card_id = target.card_id
        doc.company_name = target.company_name or doc.company_name
        doc.store_location = target.store_location or doc.store_location
        if number not in shared_numbers:
            shared_numbers.append(number)
    if shared_numbers:
        # Перенос должен попасть в БД ДО массового DELETE по card_id, иначе
        # удаление снесёт и перенесённую копию.
        db.flush()

    tx_ids = [t.id for t in rows]
    tenant_query(db, models.Transaction, current_user).filter(
        models.Transaction.card_id == card_id
    ).delete(synchronize_session=False)
    # Сумма общей накладной после удаления доли — по уцелевшим долям.
    for number in shared_numbers:
        repoint_invoice_document(db, card.tenant_id, number)
    # FIX 2026-08-29 (FK ON) + V3 (аудит прода 19.09): карточка удалена навсегда —
    # её собственность удаляется вместе с ней, а не остаётся сиротой. Ленту
    # (activity_log) раньше зануляли: сироты без card_id были источником редких
    # 500-х, чистка закреплена миграцией 0010. Задачи по-прежнему отвязываются,
    # а не удаляются — это чужие поручения, а не собственность сделки.
    # Группа запоминается до удаления: после db.delete(card) карточка недоступна.
    group_id = card.writeoff_group_id
    # Транзакции (остаток, накладные, копии в документах) удаляем физически:
    # FK transactions.card_id имеет ondelete="SET NULL", ORM занулил бы card_id,
    # и записи остались бы в «Реестре оплат» как «старые записи без привязки»
    # (V3, аудит прода 19.09). Кассу клиента (client_payments) не трогаем —
    # это реальные деньги, её card_id занулится сам по своему FK.
    #
    # ВАЖНО: rows и tx_ids выше уже собраны ОДИН раз — до снимка и до удаления.
    # Дубль запроса после delete возвращал бы пустоту, из-за чего в ответе и в
    # ленте показывалось бы «удалено записей: 0» при реально удалённых
    # накладных, а чистка record_versions по tx_ids не задевала бы ничего.
    # Транзакции удаляются ниже, одним запросом.
    # История версий карточки и её транзакций без самой записи бессмысленна.
    tenant_query(db, models.RecordVersion, current_user).filter(
        models.RecordVersion.table_name == "cards",
        models.RecordVersion.record_id == card_id,
    ).delete(synchronize_session=False)
    if tx_ids:
        tenant_query(db, models.RecordVersion, current_user).filter(
            models.RecordVersion.table_name == "transactions",
            models.RecordVersion.record_id.in_(tx_ids),
        ).delete(synchronize_session=False)
    # FIX (аудит импорта почты, 2026-11-24): строки ленты импорта (с
    # email_message_id) удалять нельзя — в них хранится ключ дедупликации
    # импорта (Message-ID). Раньше permanent-delete сносил всю ленту карточки
    # вместе с ними, и после удаления сделки тот же Message-ID снова считался
    # «не импортированным»: следующий прогон синка создавал вторую сделку из
    # того же письма, уже без защиты от дубля.
    #
    # Теперь обычные строки ленты удаляются как раньше, а строки импорта
    # остаются: привязка к сделке обнуляется (card_id → NULL, как и делает
    # FK ON DELETE SET NULL), а сам Message-ID остаётся в базе и продолжает
    # защищать от повторного импорта — уникальный частичный индекс
    # ux_activity_log_email_message_id на пару (tenant_id, email_message_id).
    tenant_query(db, models.ActivityLog, current_user).filter(
        models.ActivityLog.card_id == card_id,
        models.ActivityLog.email_message_id.is_(None),
    ).delete(synchronize_session=False)
    tenant_query(db, models.ActivityLog, current_user).filter(
        models.ActivityLog.card_id == card_id,
        models.ActivityLog.email_message_id.isnot(None),
    ).update({"card_id": None}, synchronize_session=False)
    tenant_query(db, models.Task, current_user).filter(
        models.Task.card_id == card_id
    ).update({"card_id": None}, synchronize_session=False)
    # Снимок сделки и счёт её транзакций читаем ДО db.delete(card): после
    # удаления ORM-объект уже недоступен, а эти два значения нужны и для записи
    # в ленту, и для ответа.
    card_title = card.title
    tx_total = sum(float(t.amount or 0) for t in rows)
    db.delete(card)
    # flush, а не commit: карточка уходит из сессии в БД, чтобы group.cards
    # ниже отразил её отсутствие, но транзакция оставалась атомарной.
    db.flush()
    # Сумма группы — агрегат ОСТАТКОВ карточек-участников (см.
    # recompute_group_total); после удаления
    # последнего участника группа стала бы плиткой-призраком (такие уже чистит
    # POST /payments/repair-writeoffs — здесь то же правило на месте события).
    if group_id is not None:
        from services.writeoffs import recompute_group_total
        group = tenant_query(db, models.WriteoffGroup, current_user).filter(
            models.WriteoffGroup.id == group_id
        ).first()
        if group is not None:
            recompute_group_total(db, group)
            if not group.cards:
                db.delete(group)
    # FIX 2026-09-30 (аудит, Д-1), часть 2: ЗАПИСЬ ОБ УДАЛЕНИИ.
    #
    # Лента сделки только что стёрта (строки выше), и потому само удаление не
    # оставляло в базе НИКАКОГО следа: нельзя было даже понять, что сделка
    # была, не говоря о том, кто и когда её снёс. Запись пишется с card_id=None
    # — как раз тот случай, для которого в ActivityLog.card_id и допускает null
    # (миграция 0010 чистила именно такие сироты). Имена и суммы вшиты в текст,
    # потому что самой сделки к моменту просмотра уже не существует.
    db.add(models.ActivityLog(
        action="Удаление сделки навсегда",
        card_id=None,
        user_id=current_user.id,
        tenant_id=current_user.tenant_id,
        details=(
            f"«{card_title}» (id={card_id}) удалена безвозвратно администратором "
            f"{current_user.username}. Удалено записей в реестре оплат: "
            f"{len(rows)}, на сумму {tx_total:.2f}."
            + (f" Снимок содержимого: {backup_path}" if backup_path else
               " Снимок содержимого НЕ записан — см. журнал сервера.")
        ),
    ))
    db.commit()

    # Волна D: удаление навсегда — тоже card.deleted, но с permanent=true и
    # именем в payload: самой сделки уже нет, подписчику больше неоткуда
    # узнать, что именно сгорело.
    with contextlib.suppress(Exception):
        from routers.webhooks_router import notify_webhooks_async
        notify_webhooks_async(current_user.tenant_id, "card.deleted",
            {"id": card_id, "title": card_title, "permanent": True})

    # Финально и только теперь снимаем файлы: база уже приведена в порядок,
    # и ошибка удаления файла не оставит ссылки в никуда.
    for raw_path in doomed_files:
        # FIX 2026-12-27 (аудит, «почтовые вложения не удаляются с диска»):
        # у вложений, импортированных из письма, путь в БД ОТНОСИТЕЛЬНЫЙ
        # («uploads/<имя>»). realpath такого пути считал его относительно
        # рабочего каталога процесса, commonpath с каталогом загрузок не
        # совпадал — и файл оставался на диске навсегда. Относительный путь
        # приводим к каталогу загрузок (по имени файла — как это делает
        # _resolve_file_path в card_details_router).
        candidate = raw_path
        if candidate and not os.path.isabs(candidate):
            candidate = os.path.join(upload_dir, os.path.basename(candidate))
        real_path = os.path.realpath(candidate)
        try:
            inside_uploads = os.path.commonpath((upload_dir, real_path)) == upload_dir
        except ValueError:
            inside_uploads = False
        if inside_uploads and os.path.exists(real_path):
            try:
                os.remove(real_path)
            except OSError:
                # Осиротевший файл — это мусор, а не потерянные деньги.
                logger.warning(
                    "Файл сделки не удалён, остался сиротой code=purge_file_failed "
                    "card_id=%s", card_id, exc_info=True,
                )
    return {
        "detail": "Карточка удалена навсегда",
        "backup": backup_path,
        "transactions_removed": len(rows),
    }


@router.get("/cards/{card_id}/versions")
def get_card_versions(card_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    get_tenant_object(
        db, models.Card, card_id, current_user, detail="Карточка не найдена"
    )
    from versioning import get_versions
    versions = get_versions(db, "cards", card_id, tenant_id=current_user.tenant_id)
    return versions
import csv
import io


@router.get("/export/csv")
def export_cards_csv(db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    cards = tenant_query(db, models.Card, current_user).filter(
        models.Card.is_deleted == False
    ).options(selectinload(models.Card.client)).all()
    output = io.StringIO()
    writer = csv.writer(output, delimiter=';', quoting=csv.QUOTE_ALL)
    writer.writerow(["ID", "Название", "Статус", "Сумма", "Клиент", "Приоритет", "Дата создания", "Описание"])
    for card in cards:
        # FIX 2026-12-27 (аудит безопасности): значения из БД шли в CSV как
        # есть. Ячейка, начинающаяся с «=», «+», «-» или «@», при открытии
        # в Excel/LibreOffice выполняется как формула — название сделки или
        # клиента вида «=HYPERLINK("http://evil","клик")» выполнился бы у
        # получателя выгрузки. Экранирование — общим хелпером
        # export_safety.csv_safe_cell (логика не дублируется здесь).
        writer.writerow([
            csv_safe_cell(card.id),
            csv_safe_cell(card.title),
            csv_safe_cell(card.status),
            csv_safe_cell(card.total_amount or 0),
            csv_safe_cell(card.client.name if card.client else ""),
            csv_safe_cell(card.priority or ""),
            csv_safe_cell(card.created_at.isoformat() if card.created_at else ""),
            csv_safe_cell((card.description or "").replace('\n', ' ').replace('\r', ' '))
        ])
    output.seek(0)
    return StreamingResponse(output, media_type="text/csv", headers={"Content-Disposition": "attachment; filename=cards_export.csv"})


# ============================================================
# Сохранённые виды доски (волна D): сервер — источник правды
# ============================================================
# До этой волны таблица saved_views существовала, но роутов не имела, а фронт
# держал виды в localStorage — привязка к браузеру теряла их при переезде на
# другую машину. Контракт зеркалит фронтовый слепок applySavedView: имя вида
# уникально в пределах пользователя (upsert перезаписывает), чужие виды не
# видны и не удаляемы.

def _sv_response(row: models.SavedView) -> dict:
    try:
        filters = json.loads(row.filters) if row.filters else {}
    except (TypeError, ValueError):
        filters = {}
    return {
        "id": row.id,
        "name": row.name,
        "q": filters.get("q", ""),
        "store": filters.get("store"),
        "statuses": filters.get("statuses", []),
        "assignee": filters.get("assignee"),
        "mode": filters.get("mode", "board"),
        "priority": filters.get("priority"),
        "pay": filters.get("pay"),
    }


@router.get("/saved-views")
def list_saved_views(db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    rows = (
        tenant_query(db, models.SavedView, current_user)
        .filter(models.SavedView.created_by == current_user.id)
        .order_by(models.SavedView.id)
        .all()
    )
    return [_sv_response(r) for r in rows]


@router.post("/saved-views")
def upsert_saved_view(view: schemas.SavedViewCreate, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    name = view.name.strip()[:40]
    if not name:
        raise HTTPException(status_code=400, detail="Название вида не может быть пустым")
    row = (
        tenant_query(db, models.SavedView, current_user)
        .filter(models.SavedView.created_by == current_user.id,
                models.SavedView.name == name)
        .first()
    )
    filters = json.dumps({
        "q": view.q or "",
        "store": view.store,
        "statuses": view.statuses or [],
        "assignee": view.assignee,
        "mode": view.mode or "board",
        "priority": view.priority,
        "pay": view.pay,
    }, ensure_ascii=False)
    if row is None:
        row = assign_tenant(models.SavedView(
            name=name,
            view_type="kanban",
            target_page="kanban",
            filters=filters,
            created_by=current_user.id,
        ), current_user)
        db.add(row)
    else:
        row.filters = filters
        row.view_type = "kanban"
        row.target_page = "kanban"
    db.commit()
    db.refresh(row)
    return _sv_response(row)


@router.delete("/saved-views/{view_id}")
def delete_saved_view(view_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    row = (
        tenant_query(db, models.SavedView, current_user)
        .filter(models.SavedView.id == view_id,
                models.SavedView.created_by == current_user.id)
        .first()
    )
    if not row:
        raise HTTPException(status_code=404, detail="Вид не найден")
    db.delete(row)
    db.commit()
    return {"detail": "Вид удалён"}
