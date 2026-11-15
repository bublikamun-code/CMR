"""Документ накладной в «Документах» — ОДНА строка на номер (контракт 04.11).

Проверяем два свойства:

  1) доли одной физической накладной, разложенные по разным карточкам,
     дают ОДИН документ, и сумма документа = сумма накладной (Σ частей),
     а не сумма одной карточки;
  2) если части одной накладной записаны с РАЗНЫМИ датами — в лог уходит
     предупреждение: при повторе номеров по периодам склейка по номеру
     объединила бы разные физические накладные.

Проверяем через БД, а не по JSON-ответу: нас интересует, что реально
сохранилось.
"""
import logging

import models

import pytest

STORE = "Матусевича 72"


def _docs(db, number):
    """Копии накладной в «Документах» с этим номером."""
    return db.query(models.Transaction).filter(
        models.Transaction.is_document == True,  # noqa: E712
        models.Transaction.invoice_number == number,
    ).all()


def _issue(client, headers, card_id, number, amount, date):
    return client.post(
        f"/payments/cards/{card_id}/issue-invoice", headers=headers,
        json={"invoice_number": number, "amount": amount,
              "invoice_date": date, "store_location": STORE},
    )


@pytest.mark.money
def test_two_cards_one_invoice_make_single_document(client, make_user, make_card, db):
    """«2 карточки — 1 накладная»: в документах одна строка, сумма = Σ частей."""
    _, headers = make_user("manager")
    card_a = make_card(title="Сделка А", total_amount=100.0, status="На списание")
    card_b = make_card(title="Сделка Б", total_amount=50.0, status="На списание")

    r = _issue(client, headers, card_a.id, "ТН4881006", 100.0, "2026-09-01")
    assert r.status_code == 200, r.text
    r = _issue(client, headers, card_b.id, "ТН4881006", 50.0, "2026-09-01")
    assert r.status_code == 200, r.text
    db.expire_all()

    docs = _docs(db, "ТН4881006")
    assert len(docs) == 1, f"документов на накладную: {len(docs)}"
    assert round(float(docs[0].amount), 2) == 150.0, "сумма документа = Σ частей накладной"
    assert docs[0].card_id == card_a.id, "документ показывается по первой карточке"


@pytest.mark.money
def test_parts_with_different_dates_warn_in_log(client, make_user, make_card, db, caplog):
    """Части с разными датами — предупреждение в лог, контракт сохранён.

    Поведение намеренно НЕ меняется: документ по-прежнему один на номер
    (контракт владельца). Меняется только видимость риска — если номер
    начнёт повторяться по периодам, это будет заметно в логе, а не
    обнаружится как «склеились две разные накладные».
    """
    _, headers = make_user("manager")
    card_a = make_card(title="Сделка А", total_amount=100.0, status="На списание")
    card_b = make_card(title="Сделка Б", total_amount=50.0, status="На списание")

    with caplog.at_level(logging.WARNING, logger="services.invoices"):
        r = _issue(client, headers, card_a.id, "ТН4881007", 100.0, "2026-09-01")
        assert r.status_code == 200, r.text
        r = _issue(client, headers, card_b.id, "ТН4881007", 50.0, "2026-09-05")
        assert r.status_code == 200, r.text
    db.expire_all()

    warnings = [rec.getMessage() for rec in caplog.records
                if rec.levelno >= logging.WARNING]
    assert any("разными датами" in msg for msg in warnings), \
        f"ожидалось предупреждение о разных датах, получено: {warnings}"

    docs = _docs(db, "ТН4881007")
    assert len(docs) == 1, f"документов на накладную: {len(docs)}"
    assert round(float(docs[0].amount), 2) == 150.0
