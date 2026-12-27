from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, field_validator
from sqlalchemy import or_
from sqlalchemy.orm import Session, selectinload

import models
import schemas
from auth import get_current_user, require_role
from constants import MONEY_EPSILON
from database import get_db
from services.payments import annul_group_writeoff
from services.sqlite_writer import reserve_model_rows, sqlite_write_transaction
from services.writeoffs import (
    attach_card_to_group,
    card_group_key,
    card_remaining_amount,
    detach_card_from_group,
    group_parts_by_group,
    issue_group_invoice_parts,
    recompute_group_total,
    validate_group_parts,
)
from tenant_policy import assign_tenant, get_tenant_object, tenant_query

router = APIRouter(
    prefix="/writeoffs/groups",
    tags=["Групповое списание"],
    dependencies=[Depends(get_current_user)]
)


class GroupCreateRequest(BaseModel):
    card_ids: List[int]
    name: Optional[str] = None


class AddCardRequest(BaseModel):
    card_id: int


class GroupPartRequest(BaseModel):
    """Доля карточки в групповой накладной (рублями)."""

    card_id: int
    amount: float

    @field_validator("amount", mode="before")
    @classmethod
    def validate_amount(cls, v):
        # Ноль допустим: карточка с долей 0 выходит из группы, остаток цел.
        return schemas.validate_money(
            v, field_name="Сумма по карточке", allow_zero=True
        )


class IssueGroupInvoiceRequest(BaseModel):
    invoice_number: str
    invoice_date: Optional[str] = None
    amount: Optional[float] = None
    # НОВОЕ: доли выписки по КАЖДОЙ карточке группы. Если список передан и
    # непустой — работает частичная выписка (сумма задаётся по карточкам);
    # если не передан — старое поведение (выписка на весь остаток группы).
    parts: Optional[List[GroupPartRequest]] = None

    @field_validator("amount", mode="before")
    @classmethod
    def validate_amount(cls, v):
        return schemas.validate_money(
            v, field_name="Сумма групповой накладной", allow_zero=False
        )


ALLOWED_GROUP_STATUSES = {"Сборка", "На списание"}


def _reserve_group_write(
    db: Session,
    group_id: int,
    extra_card_ids=(),
    *,
    current_user,
    missing_card_detail="Карточка группы не найдена",
):
    """Захватывает writer slot и перечитывает группу после резервирования.

    UPDATE самой группы сериализует все операции с ней во всех процессах.
    Карточки группы резервируются после повторного чтения по возрастанию id;
    writer slot к этому моменту уже удерживается, поэтому состав не может
    измениться из-под операции.
    """
    reserve_model_rows(
        db,
        models.WriteoffGroup,
        [group_id],
        not_found_detail="Группа не найдена",
        busy_detail="Группа занята другой операцией. Повторите попытку.",
    )
    group = tenant_query(db, models.WriteoffGroup, current_user).options(
        selectinload(models.WriteoffGroup.cards)
    ).filter(models.WriteoffGroup.id == group_id).first()
    if not group:
        raise HTTPException(status_code=404, detail="Группа не найдена")
    reserve_model_rows(
        db,
        models.Card,
        [card.id for card in group.cards] + list(extra_card_ids),
        not_found_detail=missing_card_detail,
        busy_detail="Группа занята другой операцией. Повторите попытку.",
        reset_session=False,
    )
    return group


def _claim_group_issue(db: Session, group_id: int) -> bool:
    """Атомарно переводит открытую группу в состояние выписки.

    Условный UPDATE работает и для кода, который по какой-то причине начал
    операцию без предварительного no-op UPDATE. В пределах уже захваченного
    writer slot он также не даёт второй выписке пройти на устаревшем ORM-объекте.
    """
    claimed = db.query(models.WriteoffGroup).filter(
        models.WriteoffGroup.id == group_id,
        or_(
            models.WriteoffGroup.written_off == False,  # noqa: E712
            models.WriteoffGroup.written_off.is_(None),
        ),
    ).update(
        {models.WriteoffGroup.written_off: True},
        synchronize_session=False,
    )
    return claimed == 1


@router.post("/", response_model=schemas.WriteoffGroupResponse)
def create_group(payload: GroupCreateRequest, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    if len(payload.card_ids) < 2:
        raise HTTPException(status_code=400, detail="Группа объединяет минимум две карточки")

    with sqlite_write_transaction(db):
        tenant_id = current_user.tenant_id
        reserve_model_rows(
            db,
            models.Card,
            payload.card_ids,
            not_found_detail="Одна или несколько карточек не найдены",
            busy_detail="Карточки заняты другой операцией. Повторите попытку.",
        )
        cards = tenant_query(db, models.Card, current_user).filter(models.Card.id.in_(payload.card_ids)).all()
        if len(cards) != len(payload.card_ids):
            raise HTTPException(status_code=404, detail="Одна или несколько карточек не найдены")

        # Прежние группы карточек — одним запросом на все id: по ним решаем,
        # можно ли карточку перенести (выписанная группа — нельзя).
        old_group_ids = sorted({c.writeoff_group_id for c in cards
                                if c.writeoff_group_id is not None})
        old_groups = {}
        if old_group_ids:
            old_groups = {
                g.id: g for g in tenant_query(db, models.WriteoffGroup, current_user).filter(
                    models.WriteoffGroup.id.in_(old_group_ids)
                ).all()
            }

        key = card_group_key(cards[0])
        for c in cards:
            if card_group_key(c) != key:
                raise HTTPException(
                    status_code=400,
                    detail="Все карточки группы должны принадлежать одному клиенту и одному магазину"
                )
            # FIX 2026-11-24: удалённая (в корзине) сделка в группу не идёт.
            # DELETE /kanban/cards/{id} ставит только is_deleted=True, все
            # остальные гейты (клиент, магазин, статус) у такой карточки
            # проходят, и она попадала в групповую накладную вместе со своей
            # суммой — при том, что сделка удалена из оборота.
            if c.is_deleted:
                raise HTTPException(
                    status_code=400,
                    detail=f"Сделка #{c.id} удалена — в групповую накладную её включить нельзя"
                )
            if c.writeoff_group_id is not None:
                # Карточка из ПРЕЖНЕЙ группы — она уходит в новую (см.
                # detach_card_from_group). Прежняя группа должна быть
                # открытой: по выписанной группе накладная уже выдана и
                # покрыла карточку, перенос оттуда — правка выданной
                # накладной.
                old_group = old_groups.get(c.writeoff_group_id)
                if old_group is not None and old_group.written_off:
                    raise HTTPException(
                        status_code=400,
                        detail=(f"Карточка #{c.id} уже выписана в группе "
                                f"«{old_group.name}» — сначала отмените накладную группы"),
                    )
            if c.status not in ALLOWED_GROUP_STATUSES:
                raise HTTPException(
                    status_code=400,
                    detail=f"Карточка #{c.id} в статусе «{c.status}». Группировать можно только «Сборку» и «На списание»"
                )

        client = cards[0].client
        name = (payload.name or "").strip()
        if not name:
            name = f"{client.name} (группа)" if client else f"Группа сделок ({len(cards)})"

        group = models.WriteoffGroup(
            name=name,
            client_id=cards[0].client_id,
            store_location=cards[0].store_location,
            tenant_id=tenant_id,
        )
        db.add(group)
        db.flush()

        # Карточки из прежних групп уходят в новую: прежняя группа теряет
        # карточку и пересчитывается, опустевшая — распускается. Так
        # частично выписанная карточка может уйти в отдельную накладную
        # (жалоба владельца 03.12.2026).
        for c in cards:
            if c.writeoff_group_id is not None:
                detach_card_from_group(db, c)
            attach_card_to_group(c, group)

        # Сумма группы — Σ остатков карточек, а не их полных сумм: карточка
        # с частично выписанной накладной входит группой только остатком
        # (жалоба 04.11, кейс ВТФ/АВКО). Группа из полностью выписанных
        # карточек бессмысленна — выписывать нечего.
        group.total_amount = round(sum(card_remaining_amount(db, c) for c in cards), 2)
        if group.total_amount <= 0:
            raise HTTPException(
                status_code=400,
                detail="У выбранных карточек нет остатка к выписке — группировать нечего",
            )
        db.commit()
    db.refresh(group)
    return group


@router.get("/", response_model=List[schemas.WriteoffGroupResponse])
def list_groups(db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    groups = tenant_query(db, models.WriteoffGroup, current_user).options(selectinload(models.WriteoffGroup.cards)).order_by(models.WriteoffGroup.id.desc()).all()
    # Группа без участников не отдаётся: участники могли быть выведены
    # в обход API, и пустая плитка с устаревшей total_amount рисовалась
    # на доске списания, раздувая итог «к списанию» склада.
    #
    # ИСКЛЮЧЕНИЕ (аудит 27.12.2026): выписанная группа, у которой все
    # карточки вышли, в списке тоже исчезала — а вместе с ней исчезала
    # и групповая накладная из интерфейса: кнопку «Отменить» было негде
    # нажать, и выписанную ТН нечем было отменить. Такие группы
    # возвращаем — у них есть документ накладной.
    groups = [g for g in groups if g.cards or g.written_off]
    # Доли выписанной накладной — ОДНИМ запросом на все группы (без N+1).
    parts_by_group = group_parts_by_group(db, [g.id for g in groups])
    for g in groups:
        g.parts = parts_by_group.get(g.id, [])
    return groups


@router.get("/{group_id}", response_model=schemas.WriteoffGroupResponse)
def get_group(group_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    group = get_tenant_object(db, models.WriteoffGroup, group_id, current_user, detail="Группа не найдена")
    if not group:
        raise HTTPException(status_code=404, detail="Группа не найдена")
    # Доли выписанной накладной — те же, что и в ответе выписки (единый
    # источник: записи реестра, помеченные writeoff_group_id группы).
    group.parts = group_parts_by_group(db, [group.id]).get(group.id, [])
    return group


@router.post("/{group_id}/cards/{card_id}", response_model=schemas.WriteoffGroupResponse)
def add_card_to_group(group_id: int, card_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    with sqlite_write_transaction(db):
        group = _reserve_group_write(
            db,
            group_id,
            [card_id],
            current_user=current_user,
            missing_card_detail="Карточка не найдена",
        )
        if group.written_off:
            raise HTTPException(status_code=400, detail="Нельзя добавлять карточки в уже закрытую группу")

        card = get_tenant_object(db, models.Card, card_id, current_user, detail="Карточка не найдена")
        # FIX 2026-11-24: удалённая (в корзине) сделка в группу не идёт —
        # тот же запрет, что при создании группы.
        if card.is_deleted:
            raise HTTPException(
                status_code=400,
                detail=f"Сделка #{card.id} удалена — в групповую накладную её включить нельзя"
            )
        if (card.client_id, card.store_location) != (group.client_id, group.store_location):
            raise HTTPException(status_code=400, detail="Клиент или магазин карточки не совпадает с группой")
        if card.status not in ALLOWED_GROUP_STATUSES:
            raise HTTPException(status_code=400, detail=f"Статус карточки «{card.status}» не позволяет добавить её в группу")

        if card.writeoff_group_id != group_id:
            if card.writeoff_group_id is not None:
                # Карточка из ДРУГОЙ группы — переносим её сюда (жалоба
                # владельца 03.12.2026): прежняя группа теряет карточку,
                # её сумма пересчитывается, опустевшая — распускается.
                # Прежняя группа выписана — отказ (накладная уже выдана).
                detach_card_from_group(db, card)
            # Загрузка relationship произошла до проверки карточки. Синхронизируем
            # обе стороны, иначе второй последовательный add посчитает только первую
            # добавленную карточку и закрепит устаревший total_amount.
            attach_card_to_group(card, group)
            recompute_group_total(db, group)
        db.commit()
    db.refresh(group)
    return group


@router.delete("/{group_id}/cards/{card_id}")
def remove_card_from_group(group_id: int, card_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    with sqlite_write_transaction(db):
        group = _reserve_group_write(
            db,
            group_id,
            [card_id],
            current_user=current_user,
            missing_card_detail="Карточка не найдена в группе",
        )
        if group.written_off:
            raise HTTPException(status_code=400, detail="Нельзя менять состав закрытой группы")

        card = get_tenant_object(
            db, models.Card, card_id, current_user,
            detail="Карточка не найдена в группе",
            extra_filters=[models.Card.writeoff_group_id == group_id],
        )

        # Фикс аудита 10.09: раньше ставили card.writeoff_group_id = NULL
        # напрямую, но загруженная коллекция group.cards об этом не узнавала —
        # recompute_group_total считала сумму вместе с удалённой карточкой,
        # а «последняя карточка» не распускала группу. remove() обновляет
        # обе стороны back_populates (FK уйдёт в NULL сам).
        group.cards.remove(card)
        recompute_group_total(db, group)

        # Ветки взаимоисключающие, но commit один на обеих (Фаза 4): удаление
        # пустой группы и обычный выход карточки уходят в БД одним commit'ом.
        dissolved = not group.cards
        if dissolved:
            db.delete(group)
        db.commit()
    if dissolved:
        return {"detail": "Группа распущена"}
    db.refresh(group)
    return group


def _issue_group_invoice_whole(db: Session, group: models.WriteoffGroup, amount: float,
                              number: str, invoice_date, actor_id, actor_tenant_id):
    """Полная выписка групповой накладной — старый сценарий (без долей).

    Выписка идёт на остаток группы целиком, все карточки закрываются.
    Частичная выписка (доли по карточкам) — отдельная ветка, в services.
    """
    # Единственное условное изменение состояния: только один запрос может
    # перевести открытую группу в закрытое/идущее состояние. Всё остальное
    # внутри той же транзакции откатится вместе с проигравшим contender'ом.
    if not _claim_group_issue(db, group.id):
        raise HTTPException(status_code=400, detail="По группе уже выписана накладная")
    group.written_off = True

    # Закрываем все отдельные записи по карточкам группы.
    # Фидбек 18.09: is_written_off НЕ трогаем — галочка «Списание» в
    # реестре оплат ставится только вручную менеджером и не привязана
    # к выписке накладных (ни одиночной, ни групповой).
    card_ids = sorted(card.id for card in group.cards)
    db.query(models.Transaction).filter(
        models.Transaction.card_id.in_(card_ids),
        models.Transaction.is_document == False  # noqa: E712
    ).update({
        "is_warehouse_writeoff": True,
        "is_invoice_issued": True,
    }, synchronize_session=False)

    # Документ групповой накладной.
    doc = models.Transaction(
        company_name=group.name,
        amount=amount,
        store_location=group.store_location,
        invoice_number=number,
        invoice_date=invoice_date or None,
        is_document=True,
        is_invoice_issued=True,
        is_warehouse_writeoff=True,
        is_written_off=True,
        writeoff_group_id=group.id,
        tenant_id=actor_tenant_id,
    )
    db.add(doc)

    group.invoice_number = number
    group.invoice_date = invoice_date or None

    cards = sorted(group.cards, key=lambda card: card.id)
    for card in cards:
        card.status = "Закрыто"
        db.add(models.ActivityLog(
            user_id=actor_id,
            card_id=card.id,
            action="Групповая накладная",
            details=f"{number} на {amount:.2f} BYN (группа #{group.id})",
            tenant_id=actor_tenant_id,
        ))
    return doc


@router.post("/{group_id}/issue-invoice", response_model=schemas.WriteoffGroupResponse)
def issue_group_invoice(group_id: int, payload: IssueGroupInvoiceRequest, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    with sqlite_write_transaction(db):
        actor_id = current_user.id
        actor_tenant_id = current_user.tenant_id
        group = _reserve_group_write(db, group_id, current_user=current_user)
        if group.written_off:
            raise HTTPException(status_code=400, detail="По группе уже выписана накладная")
        if not group.cards:
            raise HTTPException(status_code=400, detail="В группе нет карточек")

        number = (payload.invoice_number or "").strip()
        if not number:
            raise HTTPException(status_code=400, detail="Укажите номер накладной")

        # Сумма группы пересчитывается из остатков карточек НА МОМЕНТ выписки:
        # total_amount мог записаться до того, как по карточке выписали часть
        # суммы одиночной накладной (кейс ВТФ/АВКО), и доверять устаревшему
        # полю нельзя — выписка должна закрыть именно остаток группы.
        group_total = recompute_group_total(db, group)
        if group_total <= 0:
            raise HTTPException(
                status_code=400,
                detail="У карточек группы нет остатка к выписке — накладная не нужна",
            )
        if payload.parts:
            # ЧАСТИЧНАЯ выписка: сумма задаётся ПО КАЖДОЙ карточке группы.
            # Список долей проверяется ДО изменения состояния — ошибка не
            # должна оставить за собой ни одной записи.
            validated, _parts_total = validate_group_parts(
                db, group, payload.parts, group_total=group_total,
            )
            if not _claim_group_issue(db, group.id):
                raise HTTPException(status_code=400, detail="По группе уже выписана накладная")
            group.written_off = True
            doc = issue_group_invoice_parts(
                db, group, validated,
                number=number,
                invoice_date=payload.invoice_date,
                actor_id=actor_id,
                actor_tenant_id=actor_tenant_id,
            )
        else:
            # ПОЛНАЯ выписка — старое поведение, без изменений.
            amount = round(float(payload.amount or group_total), 2)
            if amount <= 0:
                raise HTTPException(status_code=400, detail="Сумма накладной должна быть больше нуля")
            if abs(amount - group_total) > MONEY_EPSILON:
                raise HTTPException(
                    status_code=400,
                    detail=f"Групповая накладная выписывается на остаток группы целиком: {group_total:.2f} BYN "
                           "(частичную выписку делайте одиночной накладной до объединения в группу)"
                )
            doc = _issue_group_invoice_whole(
                db, group, amount, number, payload.invoice_date,
                actor_id, actor_tenant_id,
            )
        db.commit()
    db.refresh(group)
    # P0-хотфикс 23.09 (часть B): настоящий id документа группы в ответе.
    # Ad-hoc атрибут (колонки у writeoff_groups нет) — pydantic подхватывает
    # его через from_attributes в WriteoffGroupResponse.invoice_transaction_id.
    # Без него клиент знал только id группы и отменял групповую ТН через
    # DELETE /payments/transactions/{id группы}, снося постороннюю запись
    # реестра с тем же номером (дефект 1 реестра V2-WORKPLAN-2026-09-22).
    group.invoice_transaction_id = doc.id
    # Доли выписанной накладной по карточкам — для фронта. Источник тот же,
    # что и в ответах чтения группы (записи реестра, помеченные
    # writeoff_group_id группы), поэтому после перезагрузки страницы
    # покрытие по карточкам не теряется.
    group.parts = group_parts_by_group(db, [group.id]).get(group.id, [])
    return group


@router.post("/{group_id}/annul", response_model=schemas.WriteoffGroupResponse)
def annul_group_invoice(group_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    """Отмена групповой накладной: разматывает выписку группы целиком.

    P0-хотфикс 23.09 (часть B). До него отмена группы шла общим роутом
    DELETE /payments/transactions/{id}: документ группы — запись реестра с
    card_id=NULL, поэтому одиночная отмена не возвращала ни written_off группы,
    ни карточки из «Закрыто» (дефект 2 реестра), а клиент в сессии выписки
    вообще слал туда id группы и удалял постороннюю транзакцию (дефект 1).

    Роль (решение владельца 27.12.2026): отмену групповой накладной может
    выполнить любой сотрудник, а не только администратор. Выписать
    групповую ТН (POST /{id}/issue-invoice) может любой авторизованный —
    и убрать ошибочную должен быть способен тот же, кто её выписал. Отмена
    здесь полностью обратима: документ удаляется, доли возвращаются в
    остатки сделок, флаги снимаются, карточки возвращаются в группу и в
    очередь «На списание» (services.payments.annul_group_writeoff). Раньше
    гейт был админским — «как у одиночной отмены» (решение 23.09), и из-за
    этого сотрудник не мог убрать ошибочно выписанную групповую накладную
    (жалоба владельца 27.12.2026).

    Роспуск группы (DELETE /{group_id}) — по-прежнему админская операция:
    он снимает группу со всех карточек сразу, и сборка «кто что складывал
    в одну накладную» теряется.

    Идемпотентность: повторный вызов для уже разматанной группы — 400 с
    причиной, а не 500 (см. services.payments.annul_group_writeoff).
    """
    with sqlite_write_transaction(db):
        group = _reserve_group_write(db, group_id, current_user=current_user)
        if not group.written_off:
            raise HTTPException(
                status_code=400,
                detail=(f"Группа #{group.id} не закрыта накладной — отменять нечего. "
                        "Повторная отмена не требуется (или групповая ТН ещё не выписана).")
            )

        annul_group_writeoff(db, group, current_user)
    db.refresh(group)
    return group


# FIX 2026-09-23 (пункт 17, решение владельца): роспуск группы — админская
# ручка, тот же механизм и тот же уровень, что у /annul выше. Роспуск
# разрушителен и притом над чужой группой: он снимает writeoff_group_id у всех
# карточек сразу, и сборка «кто что складывал в одну накладную» теряется —
# восстанавливать её приходится переносом по одной. Прикрепление
# (POST /{group_id}/cards/{card_id}) и выход из группы
# (DELETE /{group_id}/cards/{card_id}) остаются открытыми всем ролям: это
# рабочая операция менеджера и склада над составом, она ничего не удаляет и
# отменяется обратным действием.
@router.delete("/{group_id}",
               dependencies=[Depends(require_role("admin", "superadmin"))])
def disband_group(group_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    with sqlite_write_transaction(db):
        group = _reserve_group_write(db, group_id, current_user=current_user)
        if group.written_off:
            raise HTTPException(status_code=400, detail="Закрытую группу нельзя распустить")

        for card in sorted(group.cards, key=lambda item: item.id):
            card.writeoff_group_id = None
        db.delete(group)
        db.commit()
    return {"detail": "Группа распущена"}
