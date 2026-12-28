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

def test_client_balances_report(client, manager, db, make_card):
    """GET /clients/balances — переплаты и недоплаты по клиентам."""
    _, h = manager
    cl = _client_row(db, name="ООО «Пауза»")
    # Клиент заплатил 3 087,81, а сделка стоит 491,43 → переплата 2 596,38.
    _payment_row(db, cl.id, 3087.81)
    make_card(title="ООО «Мехаренда»", total_amount=491.43, paid_amount=491.43,
              client_id=cl.id, status="Закрыто")
    # Вторая сделка не оплачена → недоплата 1 000,00.
    make_card(title="Долг", total_amount=1000.0, paid_amount=0.0,
              client_id=cl.id, status="В работе")

    r = client.get("/clients/balances", headers=h)
    assert r.status_code == 200, r.text
    rows = r.json()
    row = next(x for x in rows if x["client_id"] == cl.id)

    assert round(float(row["cash"]), 2) == 3087.81
    assert round(float(row["deals_total"]), 2) == 1491.43
    assert round(float(row["paid_on_cards"]), 2) == 491.43
    # Переплата: касса минус суммы сделок.
    assert round(float(row["balance"]), 2) == 1596.38
    # Недоплата: по сделкам, которые не оплачены.
    assert round(float(row["debt"]), 2) == 1000.0
    # Свободные деньги: касса минус зачтённое (оплата по сделкам, но не
    # больше их суммы) — 491,43 оплаченной сделки из 3 087,81.
    assert round(float(row["available"]), 2) == 2596.38


def test_client_balances_route_is_not_client_id(client, manager):
    """/clients/balances не должен попадать в /clients/{client_id}."""
    _, h = manager
    r = client.get("/clients/balances", headers=h)
    assert r.status_code == 200, r.text
    assert isinstance(r.json(), list)
