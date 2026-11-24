"""Гейт кассы клиента: удаление прихода и дата возврата.

Задача (аудит 24.11, решение владельца):

  * ``DELETE /clients/payments/{id}`` не должен молча убирать деньги, которые
    уже в работе. Если по приходу есть активная привязка (счёт закрыт за счёт
    этих денег) или по нему прошёл возврат — удаление запрещено (409).
    Иначе ``available = payments_total − paid_on_cards`` уходит в минус, и
    закрыть сделку из баланса уже нельзя;
  * без связей удаление работает как раньше;
  * сторно-возврат (``kind='refund'``) обязан иметь ``paid_at`` — по нему
    считается касса дня, и без даты возврат выпадает из отчёта за день.
"""
import pytest

import models

pytestmark = pytest.mark.money


def _client_row(db, name="Клиент кассы"):
    c = models.Client(name=name)
    db.add(c)
    db.commit()
    db.refresh(c)
    return c


def _payment_row(db, client_id, amount, note=None, kind="deposit"):
    p = models.ClientPayment(
        client_id=client_id,
        amount=amount,
        kind=kind,
        note=note,
    )
    db.add(p)
    db.commit()
    db.refresh(p)
    return p


# ---------------------------------------------------------------------------
# Happy path: приход без связей удаляется как раньше
# ---------------------------------------------------------------------------

def test_delete_payment_without_links_still_works(client, db, admin, manager):
    _, h = admin
    _, hm = manager
    cl = _client_row(db)

    r = client.post(f"/clients/{cl.id}/payments", headers=hm, json={"amount": 100.0})
    assert r.status_code == 200, r.text
    pid = r.json()["id"]

    d = client.delete(f"/clients/payments/{pid}", headers=h)
    assert d.status_code == 200, d.text
    assert d.json()["detail"] == "Приход удалён"

    db.expire_all()
    assert db.query(models.ClientPayment).filter(
        models.ClientPayment.id == pid).first() is None, "приход должен быть удалён"
    bal = client.get(f"/clients/{cl.id}/balance", headers=hm).json()
    assert bal["payments_total"] == 0.0


def test_delete_payment_keeps_other_payments_of_client(client, db, admin, manager):
    """Удаление одного прихода не трогает остальные строки кассы."""
    _, h = admin
    _, hm = manager
    cl = _client_row(db)

    first = client.post(f"/clients/{cl.id}/payments", headers=hm,
                        json={"amount": 100.0}).json()
    second = client.post(f"/clients/{cl.id}/payments", headers=hm,
                         json={"amount": 250.0}).json()

    d = client.delete(f"/clients/payments/{first['id']}", headers=h)
    assert d.status_code == 200, d.text

    bal = client.get(f"/clients/{cl.id}/balance", headers=hm).json()
    assert bal["payments_total"] == 250.0
    assert [p["id"] for p in bal["payments"]] == [second["id"]]


# ---------------------------------------------------------------------------
# Запрет при активной привязке (счёт закрыт за счёт этих денег)
# ---------------------------------------------------------------------------

def test_delete_payment_with_active_allocation_is_forbidden(client, db, admin, manager, make_card):
    _, h = admin
    _, hm = manager
    cl = _client_row(db)
    card = make_card(title="Сделка", total_amount=1000.0, paid_amount=0.0,
                     payment_status="Не оплачен", client_id=cl.id)

    # Оплата деньгами: приход + привязка к карточке одной операцией.
    r = client.post(f"/cards/{card.id}/pay", headers=hm,
                    json={"amount": 400.0, "source": "cash"})
    assert r.status_code == 200, r.text
    db.expire_all()
    payment = (db.query(models.ClientPayment)
                 .filter(models.ClientPayment.card_id == card.id).one())
    alloc = (db.query(models.ClientPaymentAllocation)
             .filter(models.ClientPaymentAllocation.card_id == card.id,
                     models.ClientPaymentAllocation.status == "active").one())
    assert alloc.payment_id == payment.id

    d = client.delete(f"/clients/payments/{payment.id}", headers=h)
    assert d.status_code == 409, d.text
    detail = d.json()["detail"]
    assert "нельзя удалить" in detail
    assert "сделк" in detail, "пользователь должен понять причину"

    # Приход и привязка на месте: касса не разъехалась.
    db.expire_all()
    assert db.query(models.ClientPayment).filter(
        models.ClientPayment.id == payment.id).first() is not None
    still = (db.query(models.ClientPaymentAllocation)
             .filter(models.ClientPaymentAllocation.id == alloc.id).one())
    assert still.payment_id == payment.id, "FK не должен обнулиться молча"
    bal = client.get(f"/clients/{cl.id}/balance", headers=hm).json()
    assert bal["payments_total"] == 400.0
    assert bal["available"] == 0.0, "свободный остаток не ушёл в минус"


def test_delete_payment_with_legacy_allocation_is_forbidden(client, db, admin, make_card):
    """Привязка, созданная напрямую в БД (исторический сценарий), тоже запрет."""
    _, h = admin
    cl = _client_row(db)
    card = make_card(title="Сделка", total_amount=1000.0, paid_amount=500.0,
                     payment_status="Частично", client_id=cl.id)
    payment = _payment_row(db, cl.id, 500.0, note="старый взнос")
    db.add(models.ClientPaymentAllocation(
        client_id=cl.id,
        card_id=card.id,
        payment_id=payment.id,
        amount=500.0,
        source="payment",
        status="active",
    ))
    db.commit()

    d = client.delete(f"/clients/payments/{payment.id}", headers=h)
    assert d.status_code == 409, d.text
    assert "нельзя удалить" in d.json()["detail"]


def test_delete_payment_with_annulled_allocation_is_allowed(client, db, admin, make_card):
    """Отменённая (annulled) привязка денег не держит — удаление проходит."""
    _, h = admin
    cl = _client_row(db)
    card = make_card(title="Сделка", total_amount=1000.0, paid_amount=0.0,
                     payment_status="Не оплачен", client_id=cl.id)
    payment = _payment_row(db, cl.id, 500.0, note="взнос")
    db.add(models.ClientPaymentAllocation(
        client_id=cl.id,
        card_id=card.id,
        payment_id=payment.id,
        amount=500.0,
        source="payment",
        status="annulled",
    ))
    db.commit()

    d = client.delete(f"/clients/payments/{payment.id}", headers=h)
    assert d.status_code == 200, d.text


# ---------------------------------------------------------------------------
# Запрет при возврате по приходу
# ---------------------------------------------------------------------------

def test_delete_payment_with_refund_is_forbidden(client, db, admin, manager):
    _, h = admin
    _, hm = manager
    cl = _client_row(db)

    pay = client.post(f"/clients/{cl.id}/payments", headers=hm,
                      json={"amount": 300.0}).json()
    ref = client.post(f"/clients/{cl.id}/payments/{pay['id']}/refund", headers=h,
                      json={"amount": 100.0})
    assert ref.status_code == 200, ref.text

    d = client.delete(f"/clients/payments/{pay['id']}", headers=h)
    assert d.status_code == 409, d.text
    detail = d.json()["detail"]
    assert "нельзя удалить" in detail
    assert "возврат" in detail.lower()

    db.expire_all()
    assert db.query(models.ClientPayment).filter(
        models.ClientPayment.id == pay["id"]).first() is not None
    bal = client.get(f"/clients/{cl.id}/balance", headers=hm).json()
    assert bal["payments_total"] == 200.0, "касса не изменилась"


def test_refund_blocks_only_its_own_payment(client, db, admin, manager):
    """Возврат по одному приходу не запрещает удалять другой."""
    _, h = admin
    _, hm = manager
    cl = _client_row(db)

    first = client.post(f"/clients/{cl.id}/payments", headers=hm,
                        json={"amount": 300.0}).json()
    second = client.post(f"/clients/{cl.id}/payments", headers=hm,
                         json={"amount": 300.0}).json()
    assert client.post(f"/clients/{cl.id}/payments/{first['id']}/refund", headers=h,
                       json={"amount": 50.0}).status_code == 200

    d = client.delete(f"/clients/payments/{second['id']}", headers=h)
    assert d.status_code == 200, d.text


# ---------------------------------------------------------------------------
# Возврат получает paid_at (касса дня)
# ---------------------------------------------------------------------------

def test_refund_gets_paid_at(client, db, admin, manager):
    _, h = admin
    _, hm = manager
    cl = _client_row(db)

    pay = client.post(f"/clients/{cl.id}/payments", headers=hm,
                      json={"amount": 300.0}).json()
    r = client.post(f"/clients/{cl.id}/payments/{pay['id']}/refund", headers=h,
                    json={"amount": 100.0})
    assert r.status_code == 200, r.text
    assert r.json()["paid_at"] is not None, "возврат обязан иметь дату платежа"

    db.expire_all()
    refund = (db.query(models.ClientPayment)
              .filter(models.ClientPayment.client_id == cl.id,
                      models.ClientPayment.kind == "refund").one())
    assert refund.paid_at is not None, "paid_at не должен остаться пустым"
    assert refund.paid_at == refund.created_at, "дата платежа = дата операции"
    assert refund.paid_at.date() == refund.created_at.date(), (
        "возврат должен попасть в кассу того же дня, что и операция")


def test_refund_paid_at_is_visible_in_balance_payload(client, db, admin, manager):
    _, h = admin
    _, hm = manager
    cl = _client_row(db)

    pay = client.post(f"/clients/{cl.id}/payments", headers=hm,
                      json={"amount": 300.0}).json()
    assert client.post(f"/clients/{cl.id}/payments/{pay['id']}/refund", headers=h,
                       json={"amount": 100.0}).status_code == 200

    bal = client.get(f"/clients/{cl.id}/balance", headers=hm).json()
    refunds = [p for p in bal["payments"] if p["kind"] == "refund"]
    assert len(refunds) == 1
    assert refunds[0]["paid_at"] is not None
