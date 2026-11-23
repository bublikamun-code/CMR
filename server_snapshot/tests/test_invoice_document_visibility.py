"""Накладная видна в «Документах», даже если её доля лежит на удалённой сделке.

Прод-баг 24.11.2026: копия накладной в «Документах» привязана к сделке, а
строка реестра удалённой сделки из реестра исключена. Накладная, чья копия
осталась на сделке из корзины, исчезала из «Документов» целиком — вместе с
живой долей на другой сделке (кейс «Онлайн Маршрутки», накладная 0002458).

Три правила, которые проверяет файл:
  1. архивирование сделки переносит её копию накладной на живую долю;
  2. удаление сделки навсегда НЕ уносит общую накладную;
  3. накладная, добавленная в сделку вручную, получает копию — иначе её не
     видно в «Документах» и нельзя отметить «ТН у нас».
"""
import models

import pytest


STORE = "Богдановича"
NUMBER = "0002458"


def _docs(db, number=NUMBER):
    return db.query(models.Transaction).filter(
        models.Transaction.is_document == True,  # noqa: E712
        models.Transaction.invoice_number == number,
    ).all()


def _parts(db, number=NUMBER):
    return db.query(models.Transaction).filter(
        models.Transaction.is_document == False,  # noqa: E712
        models.Transaction.invoice_number == number,
    ).all()


@pytest.mark.money
def test_archiving_card_moves_invoice_copy_to_live_part(client, make_user, make_card,
                                                         make_transaction, db):
    """Сделка в корзине — копия накладной переезжает на живую долю."""
    _, headers = make_user("manager")
    dead = make_card(title="Цинконтех", total_amount=4318.20, status="На списание")
    live = make_card(title="Онлайн Маршрутки", total_amount=147.41, status="На списание")
    make_transaction(dead, amount=4318.20, invoice_number=NUMBER,
                     invoice_date="2026-10-22", store_location=STORE)
    make_transaction(live, amount=147.41, invoice_number=NUMBER,
                     invoice_date="2026-10-22", store_location=STORE)
    # Копия накладной «висит» на сделке, которая уйдёт в корзину.
    db.add(models.Transaction(
        company_name=dead.title, amount=4318.20 + 147.41, store_location=STORE,
        invoice_number=NUMBER, invoice_date="2026-10-22", is_document=True,
        card_id=dead.id, tenant_id=dead.tenant_id,
    ))
    db.commit()

    r = client.delete(f"/kanban/cards/{dead.id}", headers=headers)
    assert r.status_code == 200, r.text
    db.expire_all()

    docs = _docs(db)
    assert len(docs) == 1, "копия накладной должна остаться одна"
    assert docs[0].card_id == live.id, "копия должна висеть на живой сделке"
    assert round(float(docs[0].amount), 2) == 4465.61, "сумма = Σ долей накладной"


@pytest.mark.money
def test_permanent_delete_keeps_invoice_copy_for_live_part(client, make_user, make_card,
                                                            make_transaction, db):
    """Удаление сделки навсегда не уносит накладную, у которой есть живая доля."""
    _, headers = make_user("admin")
    dead = make_card(title="Цинконтех", total_amount=4318.20, status="На списание")
    live = make_card(title="Онлайн Маршрутки", total_amount=147.41, status="На списание")
    make_transaction(dead, amount=4318.20, invoice_number=NUMBER,
                     invoice_date="2026-10-22", store_location=STORE)
    make_transaction(live, amount=147.41, invoice_number=NUMBER,
                     invoice_date="2026-10-22", store_location=STORE)
    db.add(models.Transaction(
        company_name=dead.title, amount=4318.20 + 147.41, store_location=STORE,
        invoice_number=NUMBER, invoice_date="2026-10-22", is_document=True,
        card_id=dead.id, tenant_id=dead.tenant_id,
    ))
    db.commit()

    r = client.delete(f"/kanban/cards/{dead.id}/permanent?force=1", headers=headers)
    assert r.status_code == 200, r.text
    db.expire_all()

    docs = _docs(db)
    assert len(docs) == 1, "накладная с живой долей не должна исчезнуть"
    assert docs[0].card_id == live.id
    assert round(float(docs[0].amount), 2) == 147.41, "сумма пересчитана по живым долям"


@pytest.mark.money
def test_manual_invoice_gets_document_copy(client, make_user, make_card, db):
    """Накладная, добавленная в сделку вручную, видна в «Документах»."""
    _, headers = make_user("manager")
    card = make_card(title="БВМ актив плюс", total_amount=560.82, status="На списание")

    r = client.post(f"/payments/cards/{card.id}/invoices", headers=headers, json={
        "amount": 560.82, "invoice_number": "ТН0002223",
        "invoice_date": "2026-07-22", "store_location": STORE,
    })
    assert r.status_code == 200, r.text
    db.expire_all()

    docs = _docs(db, "ТН0002223")
    assert len(docs) == 1, "у накладной должна быть копия в «Документах»"
    assert docs[0].card_id == card.id
    assert round(float(docs[0].amount), 2) == 560.82


@pytest.mark.money
def test_two_cards_one_invoice_single_document_still_holds(client, make_user, make_card,
                                                           make_transaction, db):
    """Контракт владельца 04.11 не сломан: одна накладная — одна строка."""
    _, headers = make_user("manager")
    card_a = make_card(title="Сделка А", total_amount=100.0, status="На списание")
    card_b = make_card(title="Сделка Б", total_amount=50.0, status="На списание")

    for card, amount in ((card_a, 100.0), (card_b, 50.0)):
        r = client.post(f"/payments/cards/{card.id}/issue-invoice", headers=headers, json={
            "invoice_number": "ТН4881099", "amount": amount,
            "invoice_date": "2026-09-01", "store_location": STORE,
        })
        assert r.status_code == 200, r.text
    db.expire_all()

    docs = _docs(db, "ТН4881099")
    assert len(docs) == 1, f"документов на накладную: {len(docs)}"
    assert round(float(docs[0].amount), 2) == 150.0
