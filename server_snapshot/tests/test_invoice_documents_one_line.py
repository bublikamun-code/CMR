"""«Документы»: одна строка на номер накладной (контракт владельца 04.11).

«В документах должна появляться только одна строчка с одной записью, так как
накладная только одна», «сумма именно накладной, а не всей карточки». Штатный
сценарий «2 карточки — 1 накладная» раньше рисовал строку на каждую карточку;
теперь копия одна на номер, сумма = Σ частей.

Стиль и фикстуры — tests/test_nakladnye_dedup.py.
"""
import models

STORE = "Богдановича"
NUMBER = "ТТН7770100"


def _mk_card(client, db, make_card, headers, total, title):
    c = make_card(title=title, total_amount=total, status="Сборка",
                  store_location=STORE)
    r = client.post(f"/payments/trigger_from_card/{c.id}", headers=headers,
                    json={"store_location": STORE})
    assert r.status_code == 200, r.text
    return c


def _docs(db, number):
    rows = db.query(models.Transaction).filter(
        models.Transaction.is_document == True,  # noqa: E712
    ).all()
    return [d for d in rows if (d.invoice_number or "").strip() == number]


def _ledger(db, card_id):
    return db.query(models.Transaction).filter(
        models.Transaction.card_id == card_id,
        models.Transaction.is_document == False,  # noqa: E712
    ).all()


def test_one_invoice_two_cards_one_document_line(client, manager, db, make_card):
    """Две карточки, один номер → ОДНА строка в документах на Σ частей."""
    _, h = manager
    c1 = _mk_card(client, db, make_card, h, 100.0, "Доля 1")
    c2 = _mk_card(client, db, make_card, h, 200.0, "Доля 2")
    assert client.post(f"/payments/cards/{c1.id}/issue-invoice", headers=h,
                       json={"invoice_number": NUMBER, "amount": 40.0}).status_code == 200
    assert client.post(f"/payments/cards/{c2.id}/issue-invoice", headers=h,
                       json={"invoice_number": NUMBER, "amount": 60.0}).status_code == 200

    db.expire_all()
    docs = _docs(db, NUMBER)
    assert len(docs) == 1, f"документов с номером {NUMBER}: {len(docs)}"
    assert round(float(docs[0].amount), 2) == 100.0  # Σ частей = сумма накладной


def test_delete_part_keeps_document_with_rest_sum(client, manager, db, make_card, superadmin):
    """Удаление одной части: документ живёт, сумма = оставшиеся части."""
    _, h = manager
    _, admin_h = superadmin
    c1 = _mk_card(client, db, make_card, h, 100.0, "Доля 1")
    c2 = _mk_card(client, db, make_card, h, 200.0, "Доля 2")
    client.post(f"/payments/cards/{c1.id}/issue-invoice", headers=h,
                json={"invoice_number": NUMBER, "amount": 40.0})
    client.post(f"/payments/cards/{c2.id}/issue-invoice", headers=h,
                json={"invoice_number": NUMBER, "amount": 60.0})

    db.expire_all()
    doc = _docs(db, NUMBER)[0]
    r = client.delete(f"/payments/transactions/{doc.card_id}", headers=admin_h)
    # удаляем ЧАСТЬ из реестра первой карточки (id записи, не документа):
    part = next(t for t in _ledger(db, c1.id) if (t.invoice_number or "") == NUMBER)
    r = client.delete(f"/payments/transactions/{part.id}", headers=admin_h)
    assert r.status_code == 200, r.text

    db.expire_all()
    docs = _docs(db, NUMBER)
    assert len(docs) == 1, "документ должен пережить удаление одной части"
    assert round(float(docs[0].amount), 2) == 60.0  # осталась только доля 2
    assert docs[0].card_id == c2.id, "документ перевязан на оставшуюся часть"
    # остаток первой карточки получил свои 40 обратно
    rest1 = [t for t in _ledger(db, c1.id) if not t.is_warehouse_writeoff and not (t.invoice_number or "").strip()]
    assert round(sum(float(t.amount or 0) for t in rest1), 2) == 40.0


def test_delete_document_removes_all_parts_and_restores_remainders(client, manager, db, make_card, superadmin):
    """Удаление документа сносит накладную целиком: части по всем карточкам,
    каждая карточка получает свою часть обратно в остаток."""
    _, h = manager
    _, admin_h = superadmin
    c1 = _mk_card(client, db, make_card, h, 100.0, "Доля 1")
    c2 = _mk_card(client, db, make_card, h, 200.0, "Доля 2")
    client.post(f"/payments/cards/{c1.id}/issue-invoice", headers=h,
                json={"invoice_number": NUMBER, "amount": 40.0})
    client.post(f"/payments/cards/{c2.id}/issue-invoice", headers=h,
                json={"invoice_number": NUMBER, "amount": 60.0})

    db.expire_all()
    doc = _docs(db, NUMBER)[0]
    r = client.delete(f"/payments/transactions/{doc.id}", headers=admin_h)
    assert r.status_code == 200, r.text

    db.expire_all()
    assert _docs(db, NUMBER) == [], "документ удалён вместе с накладной"
    for card, expected in ((c1, 100.0), (c2, 200.0)):
        rest = [t for t in _ledger(db, card.id)
                if not t.is_warehouse_writeoff and not (t.invoice_number or "").strip()]
        assert round(sum(float(t.amount or 0) for t in rest), 2) == expected


def test_group_document_direct_delete_is_rejected(client, manager, db, make_card, superadmin):
    """Групповой документ сносится только аннулированием группы."""
    _, h = manager
    _, admin_h = superadmin
    c1 = _mk_card(client, db, make_card, h, 100.0, "Группа 1")
    c2 = _mk_card(client, db, make_card, h, 200.0, "Группа 2")
    r = client.post("/writeoffs/groups/", headers=h,
                    json={"card_ids": [c1.id, c2.id], "name": "Группа доков"})
    assert r.status_code == 200, r.text
    group_id = r.json()["id"]
    r = client.post(f"/writeoffs/groups/{group_id}/issue-invoice", headers=h,
                    json={"invoice_number": "ГРУПП-1", "invoice_date": "2026-11-04"})
    assert r.status_code == 200, r.text

    db.expire_all()
    doc = db.query(models.Transaction).filter(
        models.Transaction.writeoff_group_id == group_id,
        models.Transaction.is_document == True,  # noqa: E712
    ).first()
    r = client.delete(f"/payments/transactions/{doc.id}", headers=admin_h)
    assert r.status_code == 400, r.text
    assert "annul" in r.json()["detail"]
