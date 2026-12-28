"""Правка суммы сделки двигает остаток (жалоба владельца 28.12.2026).

Сделка 2344: изменили сумму карточки и сумму накладной — «Осталось выписать»
продолжало показывать прежние 414,54 BYN.

Где была поломка (две половины одного дефекта):
  * сервер пересчитывал остаток правильно, но ответ PATCH /cards/{id} отдавал
    карточку БЕЗ денежных полей (remaining/remaining_kop/issued_total) —
    клиенту нечего было показать;
  * доска после правки суммы меняла в модели только card.amount, а
    remaining_kop/issued_total оставались прежними до перезагрузки страницы.

Здесь закреплено поведение сервера: ответ PATCH несёт те же деньги, что и
GET /kanban/cards/{id}, и они соответствуют формуле «сумма сделки − выписано».
"""
import pytest

import models

pytestmark = pytest.mark.money


def _patch_card(client, headers, card_id, payload):
    return client.patch(f"/cards/{card_id}", headers=headers, json=payload)


def _board_money(client, headers, card_id):
    r = client.get(f"/kanban/cards/{card_id}", headers=headers)
    assert r.status_code == 200, r.text
    body = r.json()
    return {
        "issued_total": body.get("issued_total"),
        "remaining": body.get("remaining"),
        "remaining_kop": body.get("remaining_kop"),
        "writeoff_status": body.get("writeoff_status"),
        "status": body.get("status"),
    }


def _ledger(db, card_id):
    return db.query(models.Transaction).filter(
        models.Transaction.card_id == card_id,
        models.Transaction.is_document == False,
    ).order_by(models.Transaction.id).all()


def test_patch_card_amount_returns_money_fields(client, manager, db,
                                                 make_card, make_transaction):
    """Ответ PATCH карточки несёт остаток и выписанное — как доска."""
    _, h = manager
    card = make_card(title="Сделка 2344", total_amount=6934.33, status="На списание")
    make_transaction(card, amount=6519.79, invoice_number="ТН-1")
    make_transaction(card, amount=414.54)

    r = _patch_card(client, h, card.id, {"total_amount": 6519.79})
    assert r.status_code == 200, r.text
    body = r.json()

    assert body["remaining"] == 0.0, "остаток в ответе PATCH не пересчитан"
    assert body["remaining_kop"] == 0
    assert round(float(body["issued_total"]), 2) == 6519.79
    assert body["writeoff_status"] == "written"

    # Ответ PATCH и доска показывают одно и то же.
    board = _board_money(client, h, card.id)
    assert round(float(board["remaining"]), 2) == round(float(body["remaining"]), 2)
    assert round(float(board["issued_total"]), 2) == round(float(body["issued_total"]), 2)


def test_patch_card_amount_increase_recomputes_remainder(client, manager, db,
                                                          make_card, make_transaction):
    """Сумма сделки больше — остаток больше на ту же разницу."""
    _, h = manager
    card = make_card(title="Сделка 2344", total_amount=6934.33, status="На списание")
    make_transaction(card, amount=6519.79, invoice_number="ТН-1")
    make_transaction(card, amount=414.54)

    r = _patch_card(client, h, card.id, {"total_amount": 7000.00})
    assert r.status_code == 200, r.text
    body = r.json()

    # 7000,00 − 6519,79 = 480,21
    assert round(float(body["remaining"]), 2) == 480.21
    assert body["remaining_kop"] == 48021
    assert round(float(body["issued_total"]), 2) == 6519.79
    assert body["writeoff_status"] == "partially_written"

    db.expire_all()
    remainder = next(t for t in _ledger(db, card.id)
                     if not (t.invoice_number or "").strip())
    assert round(float(remainder.amount), 2) == 480.21, \
        "запись-остаток в реестре не пересчитана"


def test_patch_card_amount_does_not_touch_invoice_amounts(client, manager, db,
                                                           make_card, make_transaction):
    """Правка суммы сделки не трогает суммы выписанных накладных."""
    _, h = manager
    card = make_card(title="Сделка 2344", total_amount=6934.33, status="На списание")
    tn = make_transaction(card, amount=6519.79, invoice_number="ТН-1")
    make_transaction(card, amount=414.54)

    r = _patch_card(client, h, card.id, {"total_amount": 8000.00})
    assert r.status_code == 200, r.text

    db.expire_all()
    fresh = db.query(models.Transaction).filter(
        models.Transaction.id == tn.id).first()
    assert round(float(fresh.amount), 2) == 6519.79


def test_patch_card_amount_equal_to_issued_closes_card(client, manager, db,
                                                       make_card, make_transaction):
    """Сумма сделки = выписанной → остаток 0, сделка «Закрыто».

    Жалоба владельца 28.12.2026: «кристал трейд» (остаток 38,10) и «Рацио
    Домус» (остаток 0,01) нельзя было закрыть правкой суммы сделки — фронт
    отвергал значение, равное выписанной сумме. Равенство — это и есть
    «остаток обнулился»: сделка закрыта.
    """
    _, h = manager
    card = make_card(title="кристал трейд", total_amount=2279.20, status="На списание")
    make_transaction(card, amount=2241.10, invoice_number="ТН-1")
    make_transaction(card, amount=38.10)

    r = _patch_card(client, h, card.id, {"total_amount": 2241.10})
    assert r.status_code == 200, r.text
    body = r.json()

    assert body["remaining"] == 0.0, "остаток не обнулился"
    assert body["remaining_kop"] == 0
    assert body["writeoff_status"] == "written"
    assert body["status"] == "Закрыто", "сделка должна закрыться"

    # Запись-остаток — мусор, её удаляют (как при полной выписке).
    db.expire_all()
    assert len(_ledger(db, card.id)) == 1, "запись-остаток не удалена"
