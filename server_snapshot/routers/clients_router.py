import contextlib
import datetime as _dt
import re
from typing import List

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import and_, case, func, or_
from sqlalchemy.orm import Session, selectinload

import models
import schemas
from auth import get_current_user, require_role
from constants import business_today
from database import get_db
from db_utils import cap_list
from services.sqlite_writer import reserve_model_rows, sqlite_write_transaction
from tenant_policy import (
    assign_tenant,
    get_tenant_object,
    tenant_predicate,
    tenant_query,
    writable_tenant_id,
)
from versioning import save_version

router = APIRouter(
    prefix="/clients",
    tags=["Клиенты"],
    dependencies=[Depends(get_current_user)]
)


def _attach_client_aggregates(clients: list, db: Session, current_user):
    """A11/A14: batch-агрегаты вместо N+1 (6 запросов на клиента × 400).

    Два запроса на ВСЕХ клиентов:
      1. Σ client_payments.amount по client_id → cash_balance;
      2. Σ total_amount и count(due_date < now) по client_id → overdue_deals.
    """
    if not clients:
        return
    cids = [c.id for c in clients]
    # cids уже получены tenant-scoped выборкой, но агрегаты защищаем ещё и
    # собственным предикатом: это не позволяет ID-утечке изменить суммы.

    # Баланс кассы: Σ приходов за вычетом Σ total_amount карточек.
    # Волна C (24.10): сторно-возвраты (kind='refund') идут со знаком минус —
    # касса это живые деньги, а не счётчик строк.
    payments_agg = dict(
        db.query(
            models.ClientPayment.client_id,
            func.coalesce(func.sum(
                case(
                    (models.ClientPayment.kind == "refund", -models.ClientPayment.amount),
                    else_=models.ClientPayment.amount,
                )
            ), 0),
        )
        .filter(
            models.ClientPayment.client_id.in_(cids),
            tenant_predicate(models.ClientPayment, current_user),
        )
        .group_by(models.ClientPayment.client_id)
        .all()
    )

    # Агрегаты по карточкам: сумма сделок и число просроченных.
    # Бизнес-день по Минску, а не UTC-дата сервера: граница «просрочки» —
    # календарный день пользователя (дефект 6 реестра V2-WORKPLAN-2026-09-22).
    now_date = business_today()
    cards_agg = (
        db.query(
            models.Card.client_id,
            func.coalesce(func.sum(models.Card.total_amount), 0),
            func.sum(
                case(
                    (models.Card.due_date < now_date, 1),
                    else_=0,
                )
            ),
        )
        .filter(
            models.Card.client_id.in_(cids),
            models.Card.is_deleted == False,  # noqa: E712
            tenant_predicate(models.Card, current_user),
        )
        .group_by(models.Card.client_id)
        .all()
    )
    cards_map = {row[0]: (float(row[1]), int(row[2] or 0)) for row in cards_agg}

    for c in clients:
        pay_total = float(payments_agg.get(c.id, 0))
        deals_total, overdue = cards_map.get(c.id, (0.0, 0))
        c.cash_balance = round(pay_total - deals_total, 2)
        c.overdue_deals = overdue


@router.get("", response_model=List[schemas.ClientResponse])
def list_clients(q: str = Query(None), response: Response = None, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    query = tenant_query(db, models.Client, current_user)
    if q:
        pattern = f"%{q}%"
        query = query.filter(or_(
            models.Client.name.ilike(pattern),
            models.Client.unp.ilike(pattern),
            models.Client.phone.ilike(pattern),
        ))
    clients = query.order_by(models.Client.name).all()
    # A11/A14: агрегаты одним batch — без N+1.
    _attach_client_aggregates(clients, db, current_user)
    # Н11 (аудит 06.09): предохранитель от неограниченного списка
    return cap_list(clients, response)


@router.get("/balances", response_model=List[schemas.ClientBalanceRow])
def client_balances(db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    """Переплаты и недоплаты по клиентам (модель оплат владельца 28.12.2026).

    Одна строка на клиента: сколько денег у него в кассе, сколько за
    сделками, чем он переплатил (касса больше суммы сделок) или не доплатил
    (сделки не оплачены). Сервер — единственный источник правды: клиент эти
    числа не считает сам.

    ВАЖНО: маршрут объявлен до «/{client_id}», иначе FastAPI отдал бы
    «balances» как client_id.
    """
    clients = tenant_query(db, models.Client, current_user).order_by(
        models.Client.name
    ).all()
    if not clients:
        return []
    cids = [c.id for c in clients]

    # Касса: взносы минус сторно-возвраты (волна C, 24.10).
    payments_agg = dict(
        db.query(
            models.ClientPayment.client_id,
            func.coalesce(func.sum(
                case(
                    (models.ClientPayment.kind == "refund", -models.ClientPayment.amount),
                    else_=models.ClientPayment.amount,
                )
            ), 0),
        )
        .filter(
            models.ClientPayment.client_id.in_(cids),
            tenant_predicate(models.ClientPayment, current_user),
        )
        .group_by(models.ClientPayment.client_id)
        .all()
    )

    # Сделки клиентов: одна выборка карточек, дальше суммы в Python.
    # Так формула позиции клиента («предъявленные» сделки — выписанные
    # накладной или «Сборка») совпадает с _client_balance_payload, а не
    # расходится с ней второй копией в SQL.
    card_rows = db.query(
        models.Card.id,
        models.Card.client_id,
        models.Card.total_amount,
        models.Card.paid_amount,
        models.Card.status,
    ).filter(
        models.Card.client_id.in_(cids),
        models.Card.is_deleted == False,  # noqa: E712
        tenant_predicate(models.Card, current_user),
    ).all()
    issued_ids = _issued_card_ids(db, current_user)
    # По клиенту: предъявленные сделки (deals/paid/debt) и зачтённое из
    # кассы по ВСЕМ сделкам (allocated) — деньги, занятые любой сделкой,
    # свободными не являются.
    cards_agg = {}
    for row in card_rows:
        card_id, client_id, total_amount, paid_amount, status = row
        total = round(float(total_amount or 0), 2)
        paid = round(float(paid_amount or 0), 2)
        entry = cards_agg.setdefault(client_id, {
            "deals": 0.0, "paid": 0.0, "debt": 0.0, "allocated": 0.0,
            "presented_deals": 0.0, "presented_paid": 0.0, "presented_debt": 0.0,
        })
        entry["allocated"] += min(paid, total)
        entry["deals"] += total
        entry["paid"] += paid
        entry["debt"] += max(0.0, round(total - paid, 2))
        if card_id in issued_ids or (status or "") == _ASSEMBLY_STATUS:
            entry["presented_deals"] += total
            entry["presented_paid"] += paid
            entry["presented_debt"] += max(0.0, round(total - paid, 2))

    rows = []
    for c in clients:
        cash = round(float(payments_agg.get(c.id, 0)), 2)
        entry = cards_agg.get(c.id) or {}
        deals = round(float(entry.get("presented_deals") or 0), 2)
        paid = round(float(entry.get("presented_paid") or 0), 2)
        debt = round(float(entry.get("presented_debt") or 0), 2)
        allocated = round(float(entry.get("allocated") or 0), 2)
        raw_available = round(cash - allocated, 2)
        rows.append(schemas.ClientBalanceRow(
            client_id=c.id,
            name=c.name or "",
            cash=cash,
            deals_total=deals,
            paid_on_cards=paid,
            # Переплата (+) / недоплата (−): деньги клиента против суммы
            # ПРЕДЪЯВЛЕННЫХ сделок (выписанные накладной или «Сборка»).
            # При уменьшении суммы сделки разница уходит сюда — остаток
            # остаётся на балансе клиента (решение владельца 28.12.2026).
            balance=round(cash - deals, 2),
            # Позиция по предъявленным сделкам (выписанные или «Сборка»).
            presented_deals_total=deals,
            presented_paid=paid,
            presented_debt=debt,
            # Свободных денег не бывает отрицательным; нехватка кассы —
            # отдельная величина (учётный пробел: приходы за старые периоды
            # не заведены).
            available=max(0.0, raw_available),
            shortfall=max(0.0, round(-raw_available, 2)),
            debt=debt,
        ))
    return rows


@router.get("/{client_id}", response_model=schemas.ClientResponse)
def get_client(client_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    query = tenant_query(db, models.Client, current_user).filter(models.Client.id == client_id)
    client = query.first()
    if not client:
        raise HTTPException(status_code=404, detail="Клиент не найден")
    # A11: агрегаты для одного клиента — тем же batch-хелпером.
    _attach_client_aggregates([client], db, current_user)
    return client


@router.get("/{client_id}/cards", response_model=List[schemas.CardResponse])
def get_client_cards(client_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    get_tenant_object(
        db, models.Client, client_id, current_user, detail="Клиент не найден"
    )
    query = tenant_query(db, models.Card, current_user).filter(
        models.Card.client_id == client_id, models.Card.is_deleted == False
    )
    # Н12 (аудит 06.09): selectinload вместо ленивых SELECT на каждую
    # карточку ( CardResponse тянет вложенные отношения при сериализации).
    return query.options(
        selectinload(models.Card.attachments),
        selectinload(models.Card.checklists).selectinload(models.CardChecklist.supplier),
        selectinload(models.Card.owner),
        selectinload(models.Card.client),
        selectinload(models.Card.tags),
    ).all()


@router.post("", response_model=schemas.ClientResponse)
def create_client(client: schemas.ClientCreate, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    new_client = assign_tenant(models.Client(**client.model_dump()), current_user)
    db.add(new_client)
    db.commit()
    db.refresh(new_client)
    # Версионирование
    save_version(db, "clients", new_client.id,
        {"name": new_client.name, "phone": new_client.phone, "email": new_client.email, "unp": new_client.unp},
        user_id=current_user.id, change_type="create", tenant_id=current_user.tenant_id)
    # save_version делает второй commit — объект становится expired,
    # а finally: db.close() срабатывает ДО сериализации ответа.
    # Без этого refresh — DetachedInstanceError: запись в базе есть,
    # но клиент получает 500 и видит ложную ошибку.
    db.refresh(new_client)
    # Webhook уведомление
    with contextlib.suppress(Exception):
        from routers.webhooks_router import notify_webhooks_async
        notify_webhooks_async(current_user.tenant_id, "client.created",
            {"id": new_client.id, "name": new_client.name})
    # Уведомление администраторам этого тенанта о новом клиенте
    with contextlib.suppress(Exception):
        from notify import admin_ids, notify
        admin_recipients = []
        for aid in admin_ids(db):
            u = db.query(models.User).get(aid)
            if u and (u.tenant_id == current_user.tenant_id or u.role == "superadmin"):
                admin_recipients.append(aid)
        if admin_recipients:
            notify(db, admin_recipients, actor_id=current_user.id,
                   type="client_created", title=f"Новый клиент: {new_client.name}",
                   details=f"Добавил: {current_user.username}",
                   entity_type="client", entity_id=new_client.id)
    return new_client


@router.patch("/{client_id}", response_model=schemas.ClientResponse)
def update_client(client_id: int, update: schemas.ClientUpdate, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    query = tenant_query(db, models.Client, current_user).filter(models.Client.id == client_id)
    client = query.first()
    if not client:
        raise HTTPException(status_code=404, detail="Клиент не найден")
    for key, value in update.model_dump(exclude_unset=True).items():
        setattr(client, key, value)
    db.commit()
    db.refresh(client)
    save_version(db, "clients", client.id,
        {"name": client.name, "phone": client.phone, "email": client.email, "unp": client.unp},
        user_id=current_user.id, change_type="update", tenant_id=current_user.tenant_id)
    # см. комментарий в create_client: refresh обязателен после save_version
    db.refresh(client)
    # Волна D: client.updated не стрелял, хотя заявлен в AVAILABLE_EVENTS.
    with contextlib.suppress(Exception):
        from routers.webhooks_router import notify_webhooks_async
        notify_webhooks_async(current_user.tenant_id, "client.updated",
            {"id": client.id, "name": client.name})
    return client


@router.delete("/{client_id}", dependencies=[Depends(require_role("admin", "superadmin"))])
def delete_client(client_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    query = tenant_query(db, models.Client, current_user).filter(models.Client.id == client_id)
    client = query.first()
    if not client:
        raise HTTPException(status_code=404, detail="Клиент не найден")
    # FIX 2026-12-27 (аудит, «удаление клиента молча уничтожает его кассу»):
    # client_payments.client_id — это ON DELETE CASCADE, поэтому удаление
    # клиента стирало всю его кассу (приходы и сторно-возвраты) одним каскадом,
    # а paid_amount его сделок оставался. Деньги клиента исчезали без
    # предупреждения и без возможности их потом увидеть.
    #
    # Поэтому клиента с движениями по кассе удалить нельзя: сначала деньги
    # надо обнулить или закрыть (снять привязки, удалить приходы). Клиент без
    # единой записи в кассе удаляется как раньше — там терять нечего.
    # Ненулевой остаток — частный случай наличия записей, поэтому гейт один:
    # любая запись client_payments означает «движения по кассе».
    payments = tenant_query(db, models.ClientPayment, current_user).filter(
        models.ClientPayment.client_id == client_id
    ).all()
    if payments:
        # Остаток кассы считается так же, как в /clients/{id}/balance:
        # приходы минус сторно-возвраты (волна C, 24.10).
        cash = round(sum(
            -float(p.amount or 0) if (p.kind or "deposit") == "refund"
            else float(p.amount or 0)
            for p in payments
        ), 2)
        raise HTTPException(
            status_code=409,
            detail=(
                f"У клиента есть движения по кассе ({len(payments)} записей, "
                f"остаток кассы {cash:.2f} BYN) — удаление запрещено: деньги "
                f"пропали бы вместе с клиентом. Сначала обнулите или закройте "
                f"кассу клиента."
            ),
        )
    # FIX 2026-08-29 (FK ON): в фактическом DDL нет ON DELETE — отвязываем
    # детей вручную, иначе удаление клиента с карточками падает.
    db.query(models.Card).filter(
        models.Card.client_id == client_id,
        tenant_predicate(models.Card, current_user),
    ).update({"client_id": None}, synchronize_session=False)
    db.query(models.WriteoffGroup).filter(
        models.WriteoffGroup.client_id == client_id,
        tenant_predicate(models.WriteoffGroup, current_user),
    ).update({"client_id": None}, synchronize_session=False)
    db.query(models.Task).filter(
        models.Task.client_id == client_id,
        tenant_predicate(models.Task, current_user),
    ).update({"client_id": None}, synchronize_session=False)
    db.delete(client)
    db.commit()
    # Волна D: client.deleted — объект уже удалён из сессии, payload только id.
    with contextlib.suppress(Exception):
        from routers.webhooks_router import notify_webhooks_async
        notify_webhooks_async(current_user.tenant_id, "client.deleted",
            {"id": client_id})
    return {"detail": "Клиент удалён"}


@router.get("/{client_id}/versions")
def get_client_versions(client_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    get_tenant_object(
        db, models.Client, client_id, current_user, detail="Клиент не найден"
    )
    from versioning import get_versions
    versions = get_versions(db, "clients", client_id, tenant_id=current_user.tenant_id)
    return versions


# ============================================================
# БАЛАНС КЛИЕНТА (фидбек 18.09)
# Приход денег от клиента — client_payments; баланс = Σ приходов −
# Σ total_amount его неудалённых карточек. Плюс — аванс (клиент может
# «добрать»), минус — долг. Закрытие счёта из баланса не создаёт приход:
# уменьшение баланса происходит само через рост paid_amount карточки.
# ============================================================

# --- Сделки, предъявленные клиенту ----------------------------------------
#
# Позиция клиента (переплата/недоплата) считается НЕ по всем его сделкам, а
# по тем, что уже предъявлены: по ним выписана накладная (номер накладной
# ИЛИ складское списание — ровно та же формула, что «выписано» на доске,
# services/writeoffs.py:_issued_sum) либо сделка в статусе «Сборка» (товар
# собран, скоро будет выписан).
#
# Решение владельца 28.12.2026: «в недоплаты должны попадать только выписанные
# или карточки находящиеся в сборке». Сделки «В работе» и «Ждет оплаты»
# клиенту ещё не предъявлены — до них у него нет обязательств, и из отчёта
# они убираются.
_ASSEMBLY_STATUS = "Сборка"


def _issued_card_ids(db: Session, current_user, card_ids=None) -> set:
    """id сделок, по которым выписана накладная.

    Тот же признак «выписанного», что и на доске списания: номер накладной
    ИЛИ складской флаг. Записи-документы (is_document=True) — копии, они не
    считаются.
    """
    query = db.query(models.Transaction.card_id).filter(
        models.Transaction.is_document == False,  # noqa: E712
        models.Transaction.card_id.isnot(None),
        tenant_predicate(models.Transaction, current_user),
        or_(
            models.Transaction.is_warehouse_writeoff.is_(True),
            and_(
                models.Transaction.invoice_number.isnot(None),
                models.Transaction.invoice_number != "",
            ),
        ),
    )
    if card_ids is not None:
        query = query.filter(models.Transaction.card_id.in_(card_ids))
    return {row[0] for row in query.distinct().all()}


def _client_counted_cards(db: Session, cards: list, current_user) -> list:
    """Сделки, по которым считается позиция клиента (переплата/недоплата)."""
    if not cards:
        return []
    issued = _issued_card_ids(db, current_user, [c.id for c in cards])
    return [c for c in cards
            if c.id in issued or (c.status or "") == _ASSEMBLY_STATUS]


def _client_balance_payload(db: Session, client_id: int, current_user) -> dict:
    payments = tenant_query(db, models.ClientPayment, current_user).filter(
        models.ClientPayment.client_id == client_id
    ).order_by(models.ClientPayment.created_at.desc(), models.ClientPayment.id.desc()).all()
    # Касса — живые деньги: взносы минус сторно-возвраты (волна C, 24.10).
    deposits = round(sum(float(p.amount or 0) for p in payments if p.kind != "refund"), 2)
    refunds = round(sum(float(p.amount or 0) for p in payments if p.kind == "refund"), 2)
    payments_total = round(deposits - refunds, 2)
    cards = tenant_query(db, models.Card, current_user).filter(
        models.Card.client_id == client_id,
        models.Card.is_deleted == False,  # noqa: E712
    ).all()
    # Позиция клиента — по сделкам, которые ему уже предъявлены (выписанные
    # или «Сборка»). Непредъявленные сделки («В работе», «Ждет оплаты») в
    # счёт не входят: до них у клиента нет обязательств.
    counted = _client_counted_cards(db, cards, current_user)
    presented_deals_total = round(sum(float(c.total_amount or 0) for c in counted), 2)
    presented_paid = round(sum(float(c.paid_amount or 0) for c in counted), 2)
    # Недоплата по предъявленным сделкам.
    presented_debt = round(sum(
        max(0.0, round(float(c.total_amount or 0) - float(c.paid_amount or 0), 2))
        for c in counted
    ), 2)
    # Суммы и оплаты по ВСЕМ сделкам клиента — это факты его сделок («сколько
    # счетов закрыто»), они нужны дроверу и не зависят от того, предъявлена
    # сделка клиенту или ещё нет.
    deals_total = round(sum(float(c.total_amount or 0) for c in cards), 2)
    paid_on_cards = round(sum(float(c.paid_amount or 0) for c in cards), 2)
    debt = round(sum(
        max(0.0, round(float(c.total_amount or 0) - float(c.paid_amount or 0), 2))
        for c in cards
    ), 2)
    # Зачтено из КАССЫ клиента: сколько его денег уже засчитано за сделки.
    # Считаем по оплате, но не больше суммы сделки: излишек оплаты (бывает
    # при правке суммы карточки вниз) остаётся свободным остатком клиента —
    # именно это «остаток остаётся на балансе» (решение владельца
    # 28.12.2026).
    #
    # Перенос истории (source='migration') денег кассы не касается: он
    # объясняет оплату списанных сделок, но не лежит в кассе. Считать его
    # вычетом из свободного остатка было нельзя: у клиентов с переносом
    # истории остаток уезжал в минус (например, «Кристаллтрейд»: касса
    # 165,28, привязок на 12 025,36 → −11 860,08) и блокировал «закрыть из
    # баланса» — это и был «шлейф старых операций».
    # Зачтённое из кассы — по ВСЕМ сделкам клиента, а не только по
    # предъявленным: деньги, занятые любой сделкой, свободными не являются
    # (иначе ими можно было бы оплатить сделку второй раз).
    allocated_from_cash = round(sum(
        min(float(c.paid_amount or 0), float(c.total_amount or 0))
        for c in cards
    ), 2)
    allocations = tenant_query(db, models.ClientPaymentAllocation, current_user).filter(
        models.ClientPaymentAllocation.client_id == client_id
    ).order_by(models.ClientPaymentAllocation.id.desc()).limit(50).all()
    # Свободных денег не бывает отрицательным: если касса не покрывает
    # зачтённое, свободных денег просто НЕТ, а нехватка — отдельная величина
    # (shortfall). Иначе в интерфейсе появлялось «свободно −11 860,08 BYN»,
    # а сделку из баланса закрыть нельзя было и без того (денег нет).
    raw_available = round(payments_total - allocated_from_cash, 2)
    return {
        "client_id": client_id,
        # FIX 2026-09-30 (аудит, С-4): «баланс» и «доступно» — разные вещи,
        # и раньше они считались в двух местах по-разному.
        #
        # balance (позиция клиента) = касса − сумма ПРЕДЪЯВЛЕННЫХ сделок
        #   (выписанные накладной или «Сборка»). Отрицательное число означает
        #   долг: клиент должен за то, что мы ему уже выписали.
        #
        # available (чем можно закрыть сделку из баланса) = касса − уже
        #   привязано к его сделкам (по всем, включая непредъявленные).
        #   deals_total здесь не участвует намеренно:
        #   неоплаченные сделки аванс не съедают, они его не забирали.
        "balance": round(payments_total - deals_total, 2),
        # Позиция по ПРЕДЪЯВЛЕННЫМ сделкам (выписанные или «Сборка») — её
        # показывает отчёт «Переплаты и недоплаты» (решение владельца
        # 28.12.2026: «в недоплаты должны попадать только выписанные или
        # карточки находящиеся в сборке»). balance выше — по всем сделкам.
        "presented_balance": round(payments_total - presented_deals_total, 2),
        "presented_deals_total": presented_deals_total,
        "presented_paid": presented_paid,
        "presented_debt": presented_debt,
        "available": max(0.0, raw_available),
        "shortfall": max(0.0, round(-raw_available, 2)),
        "allocated_from_cash": allocated_from_cash,
        "debt": debt,
        "payments_total": payments_total,
        "refunds_total": refunds,
        "deals_total": deals_total,
        "paid_on_cards": paid_on_cards,
        "payments": payments[:50],
        "allocations": allocations,
    }


@router.get("/{client_id}/balance", response_model=schemas.ClientBalanceResponse)
def client_balance(client_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    client = get_tenant_object(
        db, models.Client, client_id, current_user, detail="Клиент не найден"
    )
    if not client:
        raise HTTPException(status_code=404, detail="Клиент не найден")
    return _client_balance_payload(db, client_id, current_user)


@router.post("/{client_id}/payments", response_model=schemas.ClientPaymentResponse)
def add_client_payment(client_id: int, payload: schemas.ClientPaymentCreate, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    client = get_tenant_object(
        db, models.Client, client_id, current_user, detail="Клиент не найден"
    )
    if not client:
        raise HTTPException(status_code=404, detail="Клиент не найден")
    if payload.card_id is not None:
        card = get_tenant_object(
            db,
            models.Card,
            payload.card_id,
            current_user,
            detail="Сделка не принадлежит этому клиенту",
            extra_filters=(models.Card.client_id == client_id,),
        )
        if not card:
            raise HTTPException(status_code=400, detail="Сделка не принадлежит этому клиенту")
    # FIX 2026-10-24 (аудит 2026-10-05, Д-2): writer slot ДО записи и журнал.
    # Раньше это был голый add+commit: повторный тап с мобильного давал
    # двойной кредит, и следа «кто внёс» не оставалось.
    with sqlite_write_transaction(db):
        reserve_model_rows(
            db, models.Client, [client_id],
            not_found_detail="Клиент не найден",
            busy_detail="Касса клиента занята другой операцией. Повторите попытку.",
        )
        paid_at = (
            _dt.datetime.combine(payload.paid_at, _dt.time.min)
            if payload.paid_at is not None else None
        )
        payment = models.ClientPayment(
            client_id=client_id,
            card_id=payload.card_id,
            amount=round(payload.amount, 2),
            kind="deposit",
            method=payload.method,
            paid_at=paid_at,
            note=(payload.note or "").strip() or None,
            created_by=current_user.id,
            tenant_id=current_user.tenant_id,
        )
        db.add(payment)
        db.add(models.ActivityLog(
            user_id=current_user.id,
            action="Приход денег",
            details=(f"Клиент #{client_id}: +{round(payload.amount, 2)} BYN"
                     + (f" ({payload.method})" if payload.method else "")
                     + (f", сделка #{payload.card_id}" if payload.card_id else "")
                     + (f" — {payment.note}" if payment.note else "")),
            tenant_id=current_user.tenant_id,
        ))
        db.commit()
        db.refresh(payment)
    return payment


@router.patch("/{client_id}/payments/{payment_id}", response_model=schemas.ClientPaymentResponse)
def update_client_payment(client_id: int, payment_id: int, payload: schemas.ClientPaymentUpdate,
                          db: Session = Depends(get_db),
                          current_user: models.User = Depends(require_role("admin", "superadmin"))):
    """Правка прихода денег клиента (решение владельца 28.12.2026).

    Править можно: сумму, дату платежа, способ оплаты, примечание и
    привязку к сделке. Нельзя: сторно-возврат (возврат оформляют отдельной
    операцией) и сумму прихода, по которому закрыта сделка, — иначе касса
    разъедется с покрытием сделок.

    Роль — как у возврата и удаления прихода (admin/superadmin): это правка
    денег. Приём оплаты доступен всем, а вот исправление уже записанной
    строки кассы — нет.
    """
    payment = get_tenant_object(
        db, models.ClientPayment, payment_id, current_user, detail="Приход не найден"
    )
    if not payment:
        raise HTTPException(status_code=404, detail="Приход не найден")
    if payment.client_id != client_id:
        raise HTTPException(status_code=400, detail="Приход не принадлежит этому клиенту")
    if payment.kind != "deposit":
        raise HTTPException(
            status_code=400,
            detail="Возврат не редактируется: его оформляют отдельной операцией",
        )
    fields = payload.model_fields_set
    if not fields:
        raise HTTPException(status_code=400, detail="Нет полей для правки")

    with sqlite_write_transaction(db):
        # Writer slot держим до конца операции: чтение привязок и правка
        # прихода должны быть в одной транзакции, иначе между ними успеет
        # пройти оплата сделки (она создаёт привязку) — и касса разъедется.
        reserve_model_rows(
            db, models.Client, [client_id],
            not_found_detail="Клиент не найден",
            busy_detail="Касса клиента занята другой операцией. Повторите попытку.",
        )
        reserve_model_rows(
            db, models.ClientPayment, [payment_id],
            not_found_detail="Приход не найден",
            busy_detail="Касса клиента занята другой операцией. Повторите попытку.",
            reset_session=False,
        )
        # reserve_model_rows завершил read-транзакцию откатом — перечитываем
        # приход по свежим данным, внутри уже занятой write-транзакции.
        db.expire_all()
        payment = get_tenant_object(
            db, models.ClientPayment, payment_id, current_user, detail="Приход не найден"
        )

        # Активные привязки прихода: по ним приход закрывает сделки клиента.
        allocations = db.query(models.ClientPaymentAllocation).filter(
            models.ClientPaymentAllocation.payment_id == payment_id,
            models.ClientPaymentAllocation.status == "active",
        ).all()
        allocated = round(sum(float(a.amount or 0) for a in allocations), 2)

        old = {
            "amount": round(float(payment.amount or 0), 2),
            "paid_at": payment.paid_at,
            "method": payment.method,
            "note": payment.note,
            "card_id": payment.card_id,
        }
        changed = []

        if "amount" in fields:
            new_amount = round(float(payload.amount or 0), 2)
            if new_amount <= 0:
                raise HTTPException(status_code=400, detail="Сумма прихода должна быть больше нуля")
            if allocated and new_amount < allocated - 0.005:
                raise HTTPException(
                    status_code=409,
                    detail=(f"По приходу закрыта сделка на {allocated} BYN — уменьшить сумму "
                            f"нельзя. Сначала отмените привязку или оформите возврат."),
                )
            if new_amount != old["amount"]:
                changed.append(f"сумма {old['amount']} → {new_amount}")
            payment.amount = new_amount

        if "card_id" in fields:
            card_id = payload.card_id
            # Меняем только если сделка действительно другая: форма присылает
            # все поля, и запрет на перепривязку не должен рубить правку
            # суммы или даты.
            if card_id != old["card_id"]:
                if allocations:
                    raise HTTPException(
                        status_code=409,
                        detail="Приход уже зачтён в сделку — перепривязать его нельзя",
                    )
                if card_id is not None:
                    card = get_tenant_object(
                        db,
                        models.Card,
                        card_id,
                        current_user,
                        detail="Сделка не найдена",
                        extra_filters=(
                            models.Card.client_id == client_id,
                            models.Card.is_deleted == False,  # noqa: E712
                        ),
                    )
                    if not card:
                        raise HTTPException(status_code=400, detail="Сделка не найдена у этого клиента")
                changed.append(
                    f"сделка {('#' + str(old['card_id'])) if old['card_id'] else '—'} → "
                    f"{('#' + str(card_id)) if card_id else '—'}"
                )
                payment.card_id = card_id

        if "paid_at" in fields:
            if payload.paid_at is None:
                raise HTTPException(
                    status_code=400,
                    detail="Дату прихода очистить нельзя: по ней считается касса дня",
                )
            paid_at = _dt.datetime.combine(payload.paid_at, _dt.time.min)
            if paid_at != old["paid_at"]:
                changed.append(
                    f"дата {old['paid_at'].date().isoformat() if old['paid_at'] else '—'} → "
                    f"{paid_at.date().isoformat()}"
                )
            payment.paid_at = paid_at

        if "method" in fields:
            if payload.method != old["method"]:
                changed.append(
                    f"способ {old['method'] or '—'} → {payload.method or '—'}"
                )
            payment.method = payload.method

        if "note" in fields:
            note = (payload.note or "").strip() or None
            if note != old["note"]:
                changed.append(f"примечание {old['note'] or '—'} → {note or '—'}")
            payment.note = note

        if changed:
            db.add(models.ActivityLog(
                user_id=current_user.id,
                action="Изменение прихода",
                details=f"Клиент #{client_id}: приход #{payment_id} — " + "; ".join(changed),
                tenant_id=current_user.tenant_id,
            ))
        db.commit()
        db.refresh(payment)
    return payment


@router.post("/{client_id}/payments/{payment_id}/refund",
             response_model=schemas.ClientPaymentResponse)
def refund_client_payment(client_id: int, payment_id: int, payload: schemas.ClientPaymentRefundRequest,
                          db: Session = Depends(get_db),
                          current_user: models.User = Depends(require_role("admin", "superadmin"))):
    """Сторно-возврат денег клиенту (волна C, 24.10; решение владельца — админы).

    Приход не удаляется: возврат — отдельная строка kind='refund' со ссылкой
    на исходный приход в комментарии. Гейт: вернуть можно только живые деньги,
    то есть не больше свободного остатка клиента (касса − привязанное).
    """
    source = get_tenant_object(
        db, models.ClientPayment, payment_id, current_user, detail="Приход не найден"
    )
    if not source:
        raise HTTPException(status_code=404, detail="Приход не найден")
    if source.client_id != client_id:
        raise HTTPException(status_code=400, detail="Приход не принадлежит этому клиенту")
    if source.kind == "refund":
        raise HTTPException(status_code=400, detail="Вернуть можно только взнос, не сторно")

    amount = round(payload.amount if payload.amount is not None else float(source.amount), 2)
    if amount > float(source.amount) + 0.005:
        raise HTTPException(
            status_code=400,
            detail=f"Возврат {amount} BYN больше взноса {round(float(source.amount), 2)} BYN")

    with sqlite_write_transaction(db):
        reserve_model_rows(
            db, models.Client, [client_id],
            not_found_detail="Клиент не найден",
            busy_detail="Касса клиента занята другой операцией. Повторите попытку.",
        )
        bal = _client_balance_payload(db, client_id, current_user)
        if amount > bal["available"] + 0.005:
            raise HTTPException(
                status_code=400,
                detail=(f"Возврат {amount} BYN больше свободного остатка клиента: "
                        f"доступно {bal['available']} BYN (остальное уже привязано к сделкам)"))
        # Возврат — тоже платёж, поэтому у него обязана быть дата платежа:
        # по paid_at считается касса дня, и без неё возврат выпадает из
        # отчёта за день и не датируется задним числом. Отдельной даты в
        # теле запроса возврата нет (ClientPaymentRefundRequest), поэтому
        # дата платежа = дата операции (created_at).
        paid_at = _dt.datetime.now(_dt.timezone.utc)
        refund = models.ClientPayment(
            client_id=client_id,
            card_id=source.card_id,
            amount=amount,
            kind="refund",
            method=source.method,
            paid_at=paid_at,
            created_at=paid_at,
            note=(f"Возврат прихода #{payment_id}" + (f" — {payload.note}" if payload.note else "")),
            created_by=current_user.id,
            tenant_id=current_user.tenant_id,
        )
        db.add(refund)
        db.add(models.ActivityLog(
            user_id=current_user.id,
            action="Возврат денег",
            details=f"Клиент #{client_id}: −{amount} BYN (сторно прихода #{payment_id})",
            tenant_id=current_user.tenant_id,
        ))
        db.commit()
        db.refresh(refund)
    return refund


# Ссылка на исходный приход в сторно-возврате живёт в примечании:
# «Возврат прихода #<id>» (см. refund_client_payment). Отдельной колонки
# в модели нет, поэтому разбираем примечание регуляркой — так граница
# между #1 и #12 не путается.
_REFUND_NOTE_RE = re.compile(r"^Возврат прихода #(\d+)")

# Один текст на оба случая (решение владельца): пользователю важно знать, что
# приход занят другими операциями, а не различать вид связи.
_DELETE_BLOCKED_DETAIL = (
    "Приход нельзя удалить: по нему закрыта сделка (или оформлен возврат). "
    "Сначала отмените/скорректируйте связанные операции"
)

# Сторно-строка удаляется не наравне со взносом: её удаление вернуло бы
# клиенту деньги, которые ему уже отдали (касса пополнится на сумму возврата).
# Честная отмена возврата — встречный приход на ту же сумму.
_DELETE_REFUND_DETAIL = (
    "Возврат нельзя удалить: это запись об отданных клиенту деньгах. "
    "Чтобы отменить возврат, оформите встречный приход на эту сумму"
)


def _payment_blocking_reason(db: Session, payment, current_user) -> str | None:
    """Почему приход удалять нельзя (None — удалять можно).

    Гейт денег (аудит 24.11): у прихода есть связи, и молчаливое удаление
    ломает кассу клиента:

      * активная привязка (``ClientPaymentAllocation.status='active'``) —
        по этому приходу закрыта сделка; ``payment_id`` у привязки сбрасывается
        в NULL, покрытие карточки остаётся, а ``available =
        payments_total − paid_on_cards`` уходит в минус: закрыть сделку из
        баланса уже нельзя;
      * возврат по приходу (``kind='refund'``) — деньги уже отданы клиенту,
        и удаление исходного прихода обнулит обе стороны операции;
      * сам возврат — его удаление вернуло бы клиенту отданные деньги.
    """
    if payment.kind == "refund":
        return _DELETE_REFUND_DETAIL

    active_allocations = (
        db.query(models.ClientPaymentAllocation)
        .filter(
            models.ClientPaymentAllocation.payment_id == payment.id,
            models.ClientPaymentAllocation.status == "active",
            tenant_predicate(models.ClientPaymentAllocation, current_user),
        )
        .count()
    )
    if active_allocations:
        return _DELETE_BLOCKED_DETAIL

    # Возвраты живут в кассе того же клиента; ищем среди них ссылку на этот приход.
    refunds = (
        tenant_query(db, models.ClientPayment, current_user)
        .filter(
            models.ClientPayment.client_id == payment.client_id,
            models.ClientPayment.kind == "refund",
            models.ClientPayment.note.like(f"Возврат прихода #{payment.id}%"),
        )
        .all()
    )
    for refund in refunds:
        match = _REFUND_NOTE_RE.match(refund.note or "")
        if match and int(match.group(1)) == payment.id:
            return _DELETE_BLOCKED_DETAIL
    return None


@router.delete("/payments/{payment_id}")
def delete_client_payment(payment_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(require_role("admin", "superadmin"))):
    """Удаление прихода денег клиента.

    Гейт денег (аудит 24.11): удалять можно только приход без связей.
    Приход, по которому закрыта сделка или оформлен возврат, удалить нельзя
    (409) — иначе касса клиента разъезжается с покрытием сделок и свободный
    остаток уходит в минус.
    """
    payment = get_tenant_object(
        db, models.ClientPayment, payment_id, current_user, detail="Приход не найден"
    )
    client_id = payment.client_id
    with sqlite_write_transaction(db):
        # Writer slot держим до конца операции: проверка связей и удаление
        # должны быть в одной транзакции, иначе между ними успеет пройти
        # оплата карточки (она создаёт привязку) — и касса разъедется.
        reserve_model_rows(
            db, models.Client, [client_id],
            not_found_detail="Клиент не найден",
            busy_detail="Касса клиента занята другой операцией. Повторите попытку.",
        )
        reserve_model_rows(
            db, models.ClientPayment, [payment_id],
            not_found_detail="Приход не найден",
            busy_detail="Касса клиента занята другой операцией. Повторите попытку.",
            reset_session=False,
        )
        # reserve_model_rows завершил read-транзакцию откатом — перечитываем
        # приход по свежим данным, внутри уже занятой write-транзакции.
        db.expire_all()
        payment = get_tenant_object(
            db, models.ClientPayment, payment_id, current_user, detail="Приход не найден"
        )
        reason = _payment_blocking_reason(db, payment, current_user)
        if reason:
            raise HTTPException(status_code=409, detail=reason)
        db.delete(payment)
        db.commit()
    return {"detail": "Приход удалён", "id": payment_id}
