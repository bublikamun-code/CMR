"""Модель оплат клиента (решение владельца 28.12.2026).

Задача: «оплата должна быть отдельно, а при изменении суммы карточки остаток
оставаться на балансе и выводиться в табличке с переплатами и недоплатами».

Здесь закреплены три правила:

1. Правка суммы сделки вниз подтягивает оплату к новой сумме. Раньше
   PATCH /cards/{id} менял только сумму: карточка оставалась в состоянии
   «оплата больше счёта» — то самое, которое сервер запрещает при попытке
   создать его через PATCH /cards/{id}/payment. Лишние привязки аннулируются,
   деньги возвращаются в свободный остаток клиента (остаток на балансе).

2. Свободный остаток клиента считается по привязкам с РЕАЛЬНЫМ приходом.
   Перенос истории (payment_id IS NULL) денег кассы не касается: иначе
   свободный остаток уезжал в минус («Кристаллтрейд»: касса 165,28,
   привязок на 12 025,36 → −11 860,08) и блокировал «закрыть из баланса» —
   это и был «шлейф старых операций».

3. Отчёт GET /clients/balances — переплаты и недоплаты по клиентам:
   переплата = касса − суммы сделок, недоплата = Σ (сумма − оплачено).
"""
import pytest

import models

pytestmark = pytest.mark.money


def _client_row(db, name="ООО Мехаренда"):
    row = models.Client(name=name)
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _payment_row(db, client_id, amount, note="взнос"):
    payment = models.ClientPayment(
        client_id=client_id,
        amount=amount,
        kind="deposit",
        method="рс",
        note=note,
    )
    db.add(payment)
    db.commit()
    db.refresh(payment)
    return payment


def _allocation(db, client_id, card_id, amount, payment_id=None, source="migration"):
    alloc = models.ClientPaymentAllocation(
        client_id=client_id,
        card_id=card_id,
        payment_id=payment_id,
        amount=amount,
        source=source,
        status="active",
    )
    db.add(alloc)
    db.commit()
    db.refresh(alloc)
    return alloc


# ---------------------------------------------------------------------------
# 1. Правка суммы сделки коррелирует с оплатой
# ---------------------------------------------------------------------------

def test_patch_card_amount_below_paid_clamps_payment(client, manager, db, make_card):
    """Сумма сделки меньше оплаченной → оплата подтягивается к сумме.

    Кейс владельца 28.12.2026: сделка 2255 — сумма 491,43, оплачено 3 087,81.
    Такое состояние сервер сам запрещает («Оплата превышает счёт»), а правка
    суммы раньше его создавала.
    """
    _, h = manager
    cl = _client_row(db)
    card = make_card(title="ООО «Мехаренда»", total_amount=3087.81, paid_amount=3087.81,
                     client_id=cl.id, status="Закрыто")
    payment = _payment_row(db, cl.id, 3087.81)
    _allocation(db, cl.id, card.id, 3087.81, payment_id=payment.id, source="cash")

    r = client.patch(f"/cards/{card.id}", headers=h, json={"total_amount": 491.43})
    assert r.status_code == 200, r.text
    body = r.json()

    assert round(float(body["paid_amount"]), 2) == 491.43, \
        "оплата должна подтянуться к новой сумме сделки"
    assert body["payment_status"] == "Оплачен", "статус оплаты пересчитан по новым деньгам"

    # Лишние привязки аннулированы, активная часть — по новой сумме.
    db.expire_all()
    active = db.query(models.ClientPaymentAllocation).filter(
        models.ClientPaymentAllocation.card_id == card.id,
        models.ClientPaymentAllocation.status == "active",
    ).all()
    assert sum(round(float(a.amount), 2) for a in active) == 491.43, \
        "активные привязки должны совпадать с оплатой по сделке"
    annulled = db.query(models.ClientPaymentAllocation).filter(
        models.ClientPaymentAllocation.card_id == card.id,
        models.ClientPaymentAllocation.status == "annulled",
    ).all()
    assert sum(round(float(a.amount), 2) for a in annulled) == 2596.38, \
        "отменённая часть покрытия должна остаться в истории"

    # Деньги не пропали: они вернулись в свободный остаток клиента.
    bal = client.get(f"/clients/{cl.id}/balance", headers=h).json()
    assert round(float(bal["payments_total"]), 2) == 3087.81, "касса клиента не тронута"
    assert round(float(bal["available"]), 2) == 2596.38, \
        "остаток уменьшения суммы должен остаться на балансе клиента"


def test_patch_card_amount_above_paid_keeps_payment(client, manager, db, make_card):
    """Сумма сделки больше оплаченной → оплата не трогается (недоплата)."""
    _, h = manager
    cl = _client_row(db)
    card = make_card(title="Сделка", total_amount=491.43, paid_amount=491.43,
                     client_id=cl.id, status="Закрыто")
    payment = _payment_row(db, cl.id, 491.43)
    _allocation(db, cl.id, card.id, 491.43, payment_id=payment.id, source="cash")

    r = client.patch(f"/cards/{card.id}", headers=h, json={"total_amount": 1000.00})
    assert r.status_code == 200, r.text
    body = r.json()

    assert round(float(body["paid_amount"]), 2) == 491.43, "оплата не должна расти сама"
    assert body["payment_status"] == "Частично"


# ---------------------------------------------------------------------------
# 2. Свободный остаток клиента
# ---------------------------------------------------------------------------

def test_available_reflects_money_taken_by_closed_deals(client, manager, db, make_card):
    """Списанная сделка поглощает деньги клиента: свободных денег нет.

    «Кристаллтрейд»: касса 165,28, сделка на 12 025,36, оплаченная по
    списанию. Денег на 12 025,36 у компании нет — свободных денег не
    остаётся, а нехватка кассы видна отдельной величиной. Иначе «закрыть
    сделку из баланса» разрешало бы списать несуществующие деньги.
    """
    _, h = manager
    cl = _client_row(db)
    make_card(title="кристалтрейд", total_amount=12025.36, paid_amount=12025.36,
              client_id=cl.id, status="Закрыто")
    _payment_row(db, cl.id, 165.28)

    bal = client.get(f"/clients/{cl.id}/balance", headers=h).json()
    assert round(float(bal["payments_total"]), 2) == 165.28
    assert round(float(bal["allocated_from_cash"]), 2) == 12025.36, \
        "зачтено — оплата по сделкам, но не больше её суммы"
    assert round(float(bal["available"]), 2) == 0.0, \
        "свободных денег не бывает отрицательным"
    assert round(float(bal["shortfall"]), 2) == 11860.08, \
        "нехватка кассы должна быть видна отдельной величиной"


def test_available_keeps_overpayment_above_card_sum(client, manager, db, make_card):
    """Излишек оплаты сверх суммы сделки остаётся свободным.

    Сделка 2255: оплачено 3 087,81 при сумме 491,43. Разница — деньги
    клиента, которыми он может оплатить другую сделку («остаток остаётся
    на балансе», решение владельца 28.12.2026).
    """
    _, h = manager
    cl = _client_row(db)
    make_card(title="ООО «Мехаренда»", total_amount=491.43, paid_amount=3087.81,
              client_id=cl.id, status="Закрыто")
    _payment_row(db, cl.id, 3087.81)

    bal = client.get(f"/clients/{cl.id}/balance", headers=h).json()
    assert round(float(bal["allocated_from_cash"]), 2) == 491.43, \
        "в зачёт идёт только сумма сделки"
    assert round(float(bal["available"]), 2) == 2596.38, \
        "излишек оплаты остаётся свободным остатком клиента"


# ---------------------------------------------------------------------------
# 3. Отчёт «Переплаты и недоплаты»
# ---------------------------------------------------------------------------

def test_client_balances_report(client, manager, db, make_card, make_transaction):
    """GET /clients/balances — переплаты и недоплаты по клиентам.

    В счёт позиции клиента входят только ПРЕДЪЯВЛЕННЫЕ сделки — по ним
    выписана накладная либо сделка в «Сборке» (решение владельца
    28.12.2026: «в недоплаты должны попадать только выписанные или карточки
    находящиеся в сборке»).
    """
    _, h = manager
    cl = _client_row(db, name="ООО «Пауза»")
    # Клиент заплатил 3 087,81, а выписанная сделка стоит 491,43 →
    # переплата 2 596,38.
    _payment_row(db, cl.id, 3087.81)
    written = make_card(title="ООО «Мехаренда»", total_amount=491.43, paid_amount=491.43,
                        client_id=cl.id, status="Закрыто")
    make_transaction(written, amount=491.43, invoice_number="ТН-1", invoice_date="2026-12-01")
    # Вторая сделка выписана, но не оплачена → недоплата 1 000,00.
    debt_card = make_card(title="Долг", total_amount=1000.0, paid_amount=0.0,
                          client_id=cl.id, status="На списание")
    make_transaction(debt_card, amount=1000.0, invoice_number="ТН-2", invoice_date="2026-12-02")
    # Сделка в работе клиенту ещё не предъявлена — в недоплату не входит.
    make_card(title="В работе", total_amount=5000.0, paid_amount=0.0,
              client_id=cl.id, status="В работе")

    r = client.get("/clients/balances", headers=h)
    assert r.status_code == 200, r.text
    rows = r.json()
    row = next(x for x in rows if x["client_id"] == cl.id)

    assert round(float(row["cash"]), 2) == 3087.81
    assert round(float(row["deals_total"]), 2) == 1491.43, \
        "в счёт входят только выписанные сделки"
    assert round(float(row["paid_on_cards"]), 2) == 491.43
    # Переплата: касса минус суммы предъявленных сделок.
    assert round(float(row["balance"]), 2) == 1596.38
    # Недоплата: по предъявленным сделкам, которые не оплачены.
    assert round(float(row["debt"]), 2) == 1000.0
    # Свободные деньги: касса минус зачтённое (оплата по сделкам, но не
    # больше их суммы) — 491,43 оплаченной сделки из 3 087,81.
    assert round(float(row["available"]), 2) == 2596.38


def test_client_balances_counts_assembly_deal(client, manager, db, make_card):
    """Сделка в «Сборке» входит в недоплату: товар собран, скоро будет выписан."""
    _, h = manager
    cl = _client_row(db, name="ООО «Сборка»")
    _payment_row(db, cl.id, 0.0 + 100.0)
    make_card(title="В сборке", total_amount=4471.03, paid_amount=0.0,
              client_id=cl.id, status="Сборка")

    r = client.get("/clients/balances", headers=h)
    row = next(x for x in r.json() if x["client_id"] == cl.id)
    assert round(float(row["deals_total"]), 2) == 4471.03
    assert round(float(row["balance"]), 2) == -4371.03, \
        "недоплата по сделке в сборке должна попадать в отчёт"
    assert round(float(row["debt"]), 2) == 4471.03


def test_client_balance_ignores_unpresented_deal(client, manager, db, make_card):
    """Непредъявленная сделка («В работе») не создаёт нехватку и недоплату."""
    _, h = manager
    cl = _client_row(db, name="ООО «В работе»")
    _payment_row(db, cl.id, 100.0)
    make_card(title="В работе", total_amount=5000.0, paid_amount=0.0,
              client_id=cl.id, status="В работе")

    bal = client.get(f"/clients/{cl.id}/balance", headers=h).json()
    # Позиция по предъявленным сделкам — пустая: сделку клиенту ещё не
    # выписывали, обязательств нет.
    assert round(float(bal["presented_deals_total"]), 2) == 0.0, \
        "непредъявленная сделка не входит в позицию клиента"
    assert round(float(bal["presented_balance"]), 2) == 100.0
    assert round(float(bal["presented_debt"]), 2) == 0.0
    # Факты по всем сделкам клиента при этом остаются: сделка есть, она в работе.
    assert round(float(bal["deals_total"]), 2) == 5000.0
    assert round(float(bal["balance"]), 2) == -4900.0


def test_client_balances_route_is_not_client_id(client, manager):
    """/clients/balances не должен попадать в /clients/{client_id}."""
    _, h = manager
    r = client.get("/clients/balances", headers=h)
    assert r.status_code == 200, r.text
    assert isinstance(r.json(), list)


# ---------------------------------------------------------------------------
# 4. Правка прихода денег клиента (решение владельца 28.12.2026)
# ---------------------------------------------------------------------------

def test_patch_client_payment_changes_amount(client, admin, db):
    """Правка суммы прихода меняет кассу клиента."""
    _, h = admin
    cl = _client_row(db)
    payment = _payment_row(db, cl.id, 100.0)

    r = client.patch(f"/clients/{cl.id}/payments/{payment.id}", headers=h,
                     json={"amount": 250.5})
    assert r.status_code == 200, r.text
    assert round(float(r.json()["amount"]), 2) == 250.5

    bal = client.get(f"/clients/{cl.id}/balance", headers=h).json()
    assert round(float(bal["payments_total"]), 2) == 250.5, \
        "касса должна следовать за правкой прихода"


def test_patch_client_payment_updates_date_method_note(client, admin, db):
    """Дата, способ оплаты и примечание правятся."""
    _, h = admin
    cl = _client_row(db)
    payment = _payment_row(db, cl.id, 100.0)

    r = client.patch(f"/clients/{cl.id}/payments/{payment.id}", headers=h, json={
        "paid_at": "2026-12-01",
        "method": "наличные",
        "note": "приход по накладной ТН-1",
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert str(body["paid_at"])[:10] == "2026-12-01"
    assert body["method"] == "наличные"
    assert body["note"] == "приход по накладной ТН-1"


def test_patch_client_payment_rejects_refund(client, admin, db):
    """Возврат не редактируется — его оформляют отдельной операцией."""
    _, h = admin
    cl = _client_row(db)
    refund = models.ClientPayment(
        client_id=cl.id, amount=50.0, kind="refund", note="Возврат прихода #1",
    )
    db.add(refund)
    db.commit()
    db.refresh(refund)

    r = client.patch(f"/clients/{cl.id}/payments/{refund.id}", headers=h, json={"amount": 10.0})
    assert r.status_code == 400, r.text
    assert "возврат" in r.text.lower()


def test_patch_client_payment_below_allocation_is_blocked(client, admin, db, make_card):
    """Сумму прихода, по которому закрыта сделка, уменьшить нельзя."""
    _, h = admin
    cl = _client_row(db)
    card = make_card(title="Сделка", total_amount=491.43, paid_amount=491.43,
                     client_id=cl.id, status="Закрыто")
    payment = _payment_row(db, cl.id, 491.43)
    _allocation(db, cl.id, card.id, 491.43, payment_id=payment.id, source="cash")

    r = client.patch(f"/clients/{cl.id}/payments/{payment.id}", headers=h, json={"amount": 100.0})
    assert r.status_code == 409, r.text
    assert "закрыта сделка" in r.text


def test_patch_client_payment_rejects_rebinding_used_payment(client, admin, db, make_card):
    """Приход, зачтённый в сделку, перепривязать нельзя."""
    _, h = admin
    cl = _client_row(db)
    card = make_card(title="Сделка", total_amount=491.43, paid_amount=491.43,
                     client_id=cl.id, status="Закрыто")
    other = make_card(title="Другая", total_amount=100.0, client_id=cl.id, status="В работе")
    payment = _payment_row(db, cl.id, 491.43)
    _allocation(db, cl.id, card.id, 491.43, payment_id=payment.id, source="cash")

    r = client.patch(f"/clients/{cl.id}/payments/{payment.id}", headers=h,
                     json={"card_id": other.id})
    assert r.status_code == 409, r.text
    assert "зачтён" in r.text


def test_patch_client_payment_rebinds_free_payment(client, admin, db, make_card):
    """Приход без привязок можно перепривязать на другую сделку клиента."""
    _, h = admin
    cl = _client_row(db)
    card = make_card(title="Сделка", total_amount=491.43, client_id=cl.id, status="Закрыто")
    payment = _payment_row(db, cl.id, 491.43)

    r = client.patch(f"/clients/{cl.id}/payments/{payment.id}", headers=h,
                     json={"card_id": card.id})
    assert r.status_code == 200, r.text
    assert r.json()["card_id"] == card.id


def test_patch_client_payment_rejects_foreign_deal(client, admin, db, make_card):
    """Сделку чужого клиента привязать нельзя."""
    _, h = admin
    cl = _client_row(db, name="ООО «Свой»")
    other = _client_row(db, name="ООО «Чужой»")
    card = make_card(title="Сделка чужого", total_amount=100.0, client_id=other.id,
                     status="В работе")
    payment = _payment_row(db, cl.id, 100.0)

    r = client.patch(f"/clients/{cl.id}/payments/{payment.id}", headers=h,
                     json={"card_id": card.id})
    # Сделка чужого клиента для этого прихода не существует — 404 от поиска
    # сделки с фильтром по клиенту.
    assert r.status_code == 404, r.text


def test_patch_client_payment_requires_admin(client, manager, db):
    """Правка прихода — деньги: доступна админу, не менеджеру."""
    _, h = manager
    cl = _client_row(db)
    payment = _payment_row(db, cl.id, 100.0)

    r = client.patch(f"/clients/{cl.id}/payments/{payment.id}", headers=h, json={"amount": 5.0})
    assert r.status_code == 403, r.text


def test_patch_client_payment_rejects_unknown_method(client, admin, db):
    """Неизвестный способ оплаты — ошибка, а не молчаливое обнуление."""
    _, h = admin
    cl = _client_row(db)
    payment = _payment_row(db, cl.id, 100.0)

    r = client.patch(f"/clients/{cl.id}/payments/{payment.id}", headers=h,
                     json={"method": "перевод"})
    assert r.status_code == 422, r.text


def test_patch_client_payment_allows_amount_edit_when_card_unchanged(client, admin, db, make_card):
    """Та же сделка в теле — не перепривязка: сумму править можно.

    Форма правки присылает все поля разом, поэтому сервер не должен рубить
    правку суммы из-за «перепривязки», если сделка не менялась.
    """
    _, h = admin
    cl = _client_row(db)
    card = make_card(title="Сделка", total_amount=491.43, paid_amount=491.43,
                     client_id=cl.id, status="Закрыто")
    payment = _payment_row(db, cl.id, 491.43)
    _allocation(db, cl.id, card.id, 491.43, payment_id=payment.id, source="cash")
    db.query(models.ClientPayment).filter(models.ClientPayment.id == payment.id).update(
        {"card_id": card.id})
    db.commit()

    r = client.patch(f"/clients/{cl.id}/payments/{payment.id}", headers=h,
                     json={"amount": 700.0, "card_id": card.id})
    assert r.status_code == 200, r.text
    assert round(float(r.json()["amount"]), 2) == 700.0
    assert r.json()["card_id"] == card.id
