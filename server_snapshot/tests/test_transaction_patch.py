"""V4 (аудит прода 19.09): PATCH /payments/transactions/{id} и инварианты сделки.

Дефект: правка суммы ТН не пересчитывала запись-остаток и статус карточки,
а правка номера не проверяла дубли — реестр оплат расходился с напечатанными
накладными.

Здесь закреплено поведение после починки:
  - инвариант «запись-остаток = сумма сделки − выписанное» держится и на
    правке суммы (формула как в add_invoice и в PATCH /cards/{id});
  - дубль номера на одной сделке — 409, в том числе в другом написании
    (сравнение по цифрам, как в issue_invoice/add_invoice);
  - документы (is_document) и записи без карточки правятся как раньше,
    без пересчёта: номер документа повторяет оригинал по дизайну.
"""
import pytest

import models

pytestmark = pytest.mark.money


def _reload(db):
    """Сбросить кэш сессии, чтобы увидеть изменения, сделанные через API."""
    db.expire_all()


def _patch(client, headers, tx_id, payload):
    return client.patch(f"/payments/transactions/{tx_id}", headers=headers, json=payload)


def _ledger(db, card_id):
    """Записи реестра по сделке, без копий-документов."""
    return db.query(models.Transaction).filter(
        models.Transaction.card_id == card_id,
        models.Transaction.is_document == False,
    ).order_by(models.Transaction.id).all()


def _base_layout(make_card, make_transaction, total=1000.0):
    """Базовая раскладка: карточка «На списание», накладная ТН-1 + остаток."""
    card = make_card(title="Сделка V4", total_amount=total, status="На списание")
    tx1 = make_transaction(card, amount=400.0, invoice_number="ТН-1")
    tx2 = make_transaction(card, amount=round(total - 400.0, 2))
    return card, tx1, tx2


# ---------------------------------------------------------------------------
# Дубль номера на правке
# ---------------------------------------------------------------------------

def test_duplicate_number_on_patch_rejected_with_409(client, manager, db,
                                                     make_card, make_transaction):
    """Поставить запись-остатку номер уже выписанной накладной — 409.

    Тот же замок, что в issue_invoice/add_invoice: без него дубль номера
    обходился через соседнюю дверь — правку записи. Сравнение по цифрам:
    «ттн 1» и «ТН-1» — одна накладная.
    """
    _, h = manager
    card, _tx1, tx2 = _base_layout(make_card, make_transaction)

    r = _patch(client, h, tx2.id, {"invoice_number": "ТН-1"})
    assert r.status_code == 409, r.text

    r2 = _patch(client, h, tx2.id, {"invoice_number": " ттн 1 "})
    assert r2.status_code == 409, r2.text

    _reload(db)
    fresh = db.query(models.Transaction).filter(
        models.Transaction.id == tx2.id).first()
    assert not (fresh.invoice_number or "").strip(), \
        "отклонённая правка всё равно записалась"


# ---------------------------------------------------------------------------
# Правка суммы и пересчёт остатка
# ---------------------------------------------------------------------------

def test_amount_over_available_rejected_with_400(client, manager, db,
                                                 make_card, make_transaction):
    """Сумма накладной больше непокрытого остатка сделки — 400 (паритет с add_invoice).

    Доступно = сумма сделки − выписанное по ДРУГИМ записям: карточка на 500,
    других накладных нет → 600 не проходит.
    """
    _, h = manager
    card, tx1, _tx2 = _base_layout(make_card, make_transaction, total=500.0)

    r = _patch(client, h, tx1.id, {"amount": 600.0})
    assert r.status_code == 400, r.text
    assert "больше остатка" in r.json()["detail"]


def test_amount_decrease_recomputes_remainder(client, manager, db,
                                              make_card, make_transaction):
    """Меньшая сумма накладной → остаток пересчитан (1000 − 100 = 900)."""
    _, h = manager
    card, tx1, _tx2 = _base_layout(make_card, make_transaction)

    r = _patch(client, h, tx1.id, {"amount": 100.0})
    assert r.status_code == 200, r.text

    _reload(db)
    fresh_card = db.query(models.Card).filter(models.Card.id == card.id).first()
    remainder = next(t for t in _ledger(db, card.id)
                     if not (t.invoice_number or "").strip())
    assert round(float(remainder.amount), 2) == 900.0
    assert fresh_card.status == "На списание"


def test_full_coverage_deletes_remainder_and_closes_card(client, manager, db,
                                                         make_card, make_transaction):
    """Накладная покрыла сделку целиком → запись-остаток удалена, статус «Закрыто».

    Нулевая запись-остаток — мусор в реестре, поэтому удаляется, а не остаётся.
    """
    _, h = manager
    card, tx1, tx2 = _base_layout(make_card, make_transaction)

    r = _patch(client, h, tx1.id, {"amount": 1000.0})
    assert r.status_code == 200, r.text

    _reload(db)
    ledger = _ledger(db, card.id)
    assert [t.id for t in ledger] == [tx1.id], "запись-остаток должна быть удалена"
    fresh_card = db.query(models.Card).filter(models.Card.id == card.id).first()
    assert fresh_card.status == "Закрыто"


# ---------------------------------------------------------------------------
# Случаи, которые пересчёт не должен затрагивать
# ---------------------------------------------------------------------------

def test_document_amount_patch_moves_money_to_parts(client, manager, db,
                                                    make_card, make_transaction):
    """Правка суммы КОПИИ-документа переносится на долю накладной.

    Дефект (жалоба владельца 27.12.2026): карточка сделки правит сумму
    копии в «Документах» («Накладные» → «Изменить») — а копия не деньги.
    Ответ был 200, интерфейс показывал новую сумму, а остаток сделки и
    «выписано» оставались прежними: по деньгам ничего не менялось.

    Теперь новая сумма раскладывается по долям накладной, а остаток
    сделки пересчитывается.
    """
    _, h = manager
    card, tx1, tx2 = _base_layout(make_card, make_transaction)
    doc = make_transaction(card, is_document=True, invoice_number="ТН-1",
                           amount=400.0)

    r = _patch(client, h, doc.id, {"amount": 250.0})
    assert r.status_code == 200, r.text

    _reload(db)
    fresh_tx1 = db.query(models.Transaction).filter(
        models.Transaction.id == tx1.id).first()
    assert round(float(fresh_tx1.amount), 2) == 250.0, "доля накладной не переехала"
    remainder = next(t for t in _ledger(db, card.id)
                     if not (t.invoice_number or "").strip())
    assert round(float(remainder.amount), 2) == 750.0, "остаток сделки не пересчитан"
    fresh_card = db.query(models.Card).filter(models.Card.id == card.id).first()
    assert fresh_card.status == "На списание"
    # Копия в «Документах» осталась в согласии с долями.
    fresh_doc = db.query(models.Transaction).filter(
        models.Transaction.id == doc.id).first()
    assert round(float(fresh_doc.amount), 2) == 250.0


def test_part_amount_patch_syncs_document_copy(client, manager, db,
                                               make_card, make_transaction):
    """Правка суммы ДОЛИ — копия накладной в «Документах» подтягивает.

    Симметричная часть предыдущего: накладная — одна сущность, и её сумма
    = Σ долей по сделкам. Раньше копия оставалась с прежней суммой, и
    «Документы» показывали не то, что в реестре.
    """
    _, h = manager
    card, tx1, tx2 = _base_layout(make_card, make_transaction)
    doc = make_transaction(card, is_document=True, invoice_number="ТН-1",
                           amount=400.0)

    r = _patch(client, h, tx1.id, {"amount": 100.0})
    assert r.status_code == 200, r.text

    _reload(db)
    fresh_doc = db.query(models.Transaction).filter(
        models.Transaction.id == doc.id).first()
    assert round(float(fresh_doc.amount), 2) == 100.0, "копия не подтянула сумму"
    remainder = next(t for t in _ledger(db, card.id)
                     if not (t.invoice_number or "").strip())
    assert round(float(remainder.amount), 2) == 900.0


def test_document_amount_patch_splits_between_cards(client, manager, db,
                                                   make_card, make_transaction):
    """Накладная на двух сделках: новая сумма раскладывается по долям.

    Накладная — физический документ: её сумма = Σ долей («2 сделки — 1
    накладная»). Правка суммы накладной делится между сделками в прежнем
    соотношении, и у каждой сделки пересчитывается свой остаток.
    """
    _, h = manager
    a = make_card(title="А", total_amount=1000.0, status="На списание")
    b = make_card(title="Б", total_amount=1000.0, status="На списание")
    part_a = make_transaction(a, amount=600.0, invoice_number="ТН-9")
    make_transaction(a, amount=400.0)
    part_b = make_transaction(b, amount=200.0, invoice_number="ТН-9")
    make_transaction(b, amount=800.0)
    doc = make_transaction(a, is_document=True, invoice_number="ТН-9",
                           amount=800.0)

    r = _patch(client, h, doc.id, {"amount": 400.0})
    assert r.status_code == 200, r.text

    _reload(db)
    fresh_a = db.query(models.Transaction).filter(
        models.Transaction.id == part_a.id).first()
    fresh_b = db.query(models.Transaction).filter(
        models.Transaction.id == part_b.id).first()
    # 600 и 200 из 800 → 300 и 100 из 400.
    assert round(float(fresh_a.amount), 2) == 300.0
    assert round(float(fresh_b.amount), 2) == 100.0
    rest_a = next(t for t in _ledger(db, a.id)
                  if not (t.invoice_number or "").strip())
    rest_b = next(t for t in _ledger(db, b.id)
                  if not (t.invoice_number or "").strip())
    assert round(float(rest_a.amount), 2) == 700.0
    assert round(float(rest_b.amount), 2) == 900.0


def test_document_amount_patch_without_parts_rejected(client, manager, db,
                                                      make_card, make_transaction):
    """Копия накладной без долей по сделкам — 400, а не «применилось в пустоту».

    Раньше такая правка отвечала 200 и меняла только копию: деньги не
    двигались, а интерфейс показывал новую сумму.
    """
    _, h = manager
    card = make_card(title="Сделка", total_amount=500.0, status="На списание")
    doc = make_transaction(card, is_document=True, invoice_number="ТН-77",
                           amount=100.0)

    r = _patch(client, h, doc.id, {"amount": 250.0})
    assert r.status_code == 400, r.text
    assert "долей" in r.json()["detail"], r.json()["detail"]


def test_row_without_card_is_patched_without_recalc(client, manager, db,
                                                    make_card, make_transaction):
    """Запись без карточки (card_id IS NULL) правится как раньше — ничего не падает."""
    _, h = manager
    card, tx1, tx2 = _base_layout(make_card, make_transaction)
    orphan = make_transaction(card, card_id=None, company_name="Свободная запись",
                              amount=300.0)

    r = _patch(client, h, orphan.id, {"amount": 150.0})
    assert r.status_code == 200, r.text
    assert r.json()["amount"] == 150.0

    _reload(db)
    fresh_card = db.query(models.Card).filter(models.Card.id == card.id).first()
    assert fresh_card.status == "На списание"
    ledger = {t.id: t for t in _ledger(db, card.id)}
    assert round(float(ledger[tx1.id].amount), 2) == 400.0
    assert round(float(ledger[tx2.id].amount), 2) == 600.0


# ---------------------------------------------------------------------------
# Регресс: копеечная новая сумма не должна дать отрицательную долю
# ---------------------------------------------------------------------------

def test_split_invoice_amount_never_negative():
    """Распределение суммы по долям не даёт отрицательных долей.

    Прежний вариант округлял каждую долю, а последней отдавал «остаток»
    (`new_total − acc`). При копеечной новой сумме округления
    накапливались, и последняя доля становилась отрицательной. Такая
    строка реестра роняла ВЕСЬ реестр оплат: TransactionResponse.amount
    не принимает минус, и сериализация падала с 500 на весь tenant
    (аудит 27.12.2026, критичная находка).
    """
    from services.payments import split_invoice_amount

    class _Part:
        def __init__(self, amount):
            self.amount = amount

    for parts_amount, new_total in (
        ([100.0, 100.0, 100.0, 100.0], 0.02),
        ([100.0, 100.0, 100.0, 100.0], 0.01),
        ([100.0, 100.0, 100.0, 100.0], 0.03),
        ([1000.0, 2000.0, 3000.0], 0.05),
        ([100.0, 100.0, 100.0, 100.0], 2500.0),
        ([33.33, 33.33, 33.34], 99.99),
    ):
        shares = split_invoice_amount([_Part(a) for a in parts_amount], new_total)
        assert len(shares) == len(parts_amount), (parts_amount, new_total, shares)
        assert all(s >= 0 for s in shares), (parts_amount, new_total, shares)
        assert round(sum(shares), 2) == round(new_total, 2), (
            parts_amount, new_total, shares)


def test_document_amount_patch_with_tiny_amount_keeps_registry_valid(
        client, manager, db, make_card, make_transaction):
    """Копеечная правка накладной не ломает реестр оплат.

    Сценарий: одна накладная на четырёх сделках, сумму опускают до 0,02 —
    доли должны остаться неотрицательными, а реестр — отдавать 200, а не
    500 (раньше в нём появлялась строка с amount = −0,01, и сериализация
    реестра падала).
    """
    _, h = manager
    parts = []
    for i in range(4):
        card = make_card(title=f"Копейка {i}", total_amount=100.0,
                         status="На списание")
        part = make_transaction(card, amount=100.0, invoice_number="ТН-К")
        parts.append((card, part))
    doc = make_transaction(parts[0][0], is_document=True, invoice_number="ТН-К",
                           amount=400.0)

    r = _patch(client, h, doc.id, {"amount": 0.02})
    assert r.status_code == 200, r.text

    _reload(db)
    total = 0.0
    for card, part in parts:
        fresh = db.query(models.Transaction).filter(
            models.Transaction.id == part.id).first()
        assert float(fresh.amount) >= 0, f"доля отрицательная: {fresh.amount}"
        total += round(float(fresh.amount), 2)
    assert round(total, 2) == 0.02, total

    # Реестр обязан отдаваться: отрицательных сумм в нём нет.
    reg = client.get("/payments/transactions", headers=h)
    assert reg.status_code == 200, reg.text


# ---------------------------------------------------------------------------
# Регресс: прежнее поведение правки номера сохраняется
# ---------------------------------------------------------------------------

def test_unique_renumber_syncs_document_copy(client, manager, db,
                                             make_card, make_transaction):
    """Законная перенумеровка проходит, копия в «Документах» подтягивает номер.

    Регресс-тест прежнего поведения: пара «накладная + копия» — одна сущность,
    правка номера с любой стороны касается обеих.
    """
    _, h = manager
    card, tx1, _tx2 = _base_layout(make_card, make_transaction)
    doc = make_transaction(card, is_document=True, invoice_number="ТН-1",
                           amount=400.0)

    r = _patch(client, h, tx1.id, {"invoice_number": "ТН-2"})
    assert r.status_code == 200, r.text

    _reload(db)
    fresh_tx1 = db.query(models.Transaction).filter(
        models.Transaction.id == tx1.id).first()
    fresh_doc = db.query(models.Transaction).filter(
        models.Transaction.id == doc.id).first()
    assert fresh_tx1.invoice_number == "ТН-2"
    assert fresh_doc.invoice_number == "ТН-2", "копия-документ должна подтянуть номер"
