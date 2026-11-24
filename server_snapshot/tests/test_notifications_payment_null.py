"""Просроченная оплата со статусом NULL — тоже просрочка.

Находка: выборка просроченных оплат отсекала сделки условием
``payment_status NOT IN ('Оплачен', 'Оплачено')``, а NULL этим условием
отсекался тоже — то есть сделка с NULL-статусом оплаты и истёкшим
payment_due_date молча не попадала в уведомления. В боевой схеме колонка
nullable (ORM ставит DEFAULT, но сырой INSERT/ALTER мог оставить NULL), так
что сделка с «пустым» статусом просто исчезала из рассылки.

Теперь NULL — это «не оплачено» и попадает в выборку.
"""
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import text

import models


def _yesterday() -> date:
    """Вчера по UTC — колонка payment_due_date хранит дату, а не строку."""
    return (datetime.now(timezone.utc) - timedelta(days=1)).date()


def _set_payment_status_null(db, card_id):
    """NULL ставим сырым UPDATE: ORM подставил бы свой DEFAULT."""
    db.execute(
        text("UPDATE cards SET payment_status = NULL WHERE id = :cid"),
        {"cid": card_id},
    )
    db.commit()


def _payment_notes(db, user_id):
    db.expire_all()
    return db.query(models.Notification).filter(
        models.Notification.user_id == user_id,
        models.Notification.type == "card_payment",
    ).all()


def test_overdue_payment_with_null_status_is_notified(client, manager, db, make_card, cron_headers):
    """Сделка с payment_status IS NULL и истёкшим сроком оплаты уведомляется."""
    user, _ = manager
    card = make_card(
        title="Сделка без статуса оплаты",
        owner_id=user.id,
        payment_due_date=_yesterday(),
        payment_status="Не оплачен",
    )
    _set_payment_status_null(db, card.id)

    response = client.post("/notifications/sync-overdue", headers=cron_headers)

    assert response.status_code == 200, response.text
    notes = _payment_notes(db, user.id)
    assert len(notes) == 1, notes
    assert notes[0].entity_id == card.id
    assert notes[0].entity_type == "card"


def test_overdue_payment_with_paid_status_is_not_notified(client, manager, db, make_card, cron_headers):
    """Контроль: оплаченная сделка уведомления не получает."""
    user, _ = manager
    make_card(
        title="Оплаченная сделка",
        owner_id=user.id,
        payment_due_date=_yesterday(),
        payment_status="Оплачен",
    )

    response = client.post("/notifications/sync-overdue", headers=cron_headers)

    assert response.status_code == 200, response.text
    assert _payment_notes(db, user.id) == []


def test_overdue_payment_with_regular_status_is_notified(client, manager, db, make_card, cron_headers):
    """Контроль: обычный «Не оплачен» уведомляется, как и раньше."""
    user, _ = manager
    card = make_card(
        title="Обычная просрочка",
        owner_id=user.id,
        payment_due_date=_yesterday(),
        payment_status="Не оплачен",
    )

    response = client.post("/notifications/sync-overdue", headers=cron_headers)

    assert response.status_code == 200, response.text
    notes = _payment_notes(db, user.id)
    assert len(notes) == 1, notes
    assert notes[0].entity_id == card.id
