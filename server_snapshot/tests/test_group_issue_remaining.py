"""Сумма группы = Σ остатков карточек (кейс ВТФ/АВКО, жалоба 04.11).

Сценарий: по карточке выписана ЧАСТЬ суммы одиночной накладной (ВТФ),
остаток собирается в группу со второй карточкой — групповая накладная
(АВКО) должна выписываться на Σ остатков, а не на Σ полных сумм карточек.
Раньше группа тянула полную сумму карточки: уже выписанное задваивалось
в групповом документе, а реальный остаток не закрывался.

Стиль и фикстуры — tests/test_group_annul.py.
"""
import models

STORE = "Богдановича"


def _mk_card(client, db, make_card, headers, total, title):
    c = make_card(title=title, total_amount=total, status="Сборка",
                  store_location=STORE)
    r = client.post(f"/payments/trigger_from_card/{c.id}", headers=headers,
                    json={"store_location": STORE})
    assert r.status_code == 200, r.text
    return c


def _remaining(db, card_id):
    """Остаток карточки той же формулой, что и доска (services/card_money)."""
    rows = db.query(models.Transaction).filter(
        models.Transaction.card_id == card_id,
        models.Transaction.is_document == False,  # noqa: E712
    ).all()
    total = db.query(models.Card).filter(models.Card.id == card_id).first().total_amount
    issued = sum(float(t.amount or 0) for t in rows
                 if t.is_warehouse_writeoff or (t.invoice_number or "").strip())
    return round(max(0.0, round(float(total or 0) - issued, 2)), 2)


def test_group_total_is_sum_of_remainders(client, manager, db, make_card):
    """Создание группы: total_amount = Σ остатков (60 + 200 = 260, не 300)."""
    _, h = manager
    a = _mk_card(client, db, make_card, h, 100.0, "ВТФ — часть выписана")
    b = _mk_card(client, db, make_card, h, 200.0, "АВКО")

    # Частичная выписка ВТФ: 40 из 100, остаток 60.
    r = client.post(f"/payments/cards/{a.id}/issue-invoice", headers=h,
                    json={"invoice_number": "ВТФ-1", "amount": 40.0})
    assert r.status_code == 200, r.text
    assert _remaining(db, a.id) == 60.0

    r = client.post("/writeoffs/groups/", headers=h,
                    json={"card_ids": [a.id, b.id], "name": "АВКО группа"})
    assert r.status_code == 200, r.text
    group = r.json()
    # Старая формула дала бы 300 и переоформила бы выписанные 40 вторым разом.
    assert group["total_amount"] == 260.0, group["total_amount"]


def test_group_issue_closes_remainder_and_annul_restores_it(client, manager, db, make_card, superadmin):
    """Выписка группы закрывает именно остатки; отмена возвращает их.

    Полную (не остатковую) сумму сервер больше не принимает: старое поведение
    и было дефектом — групповая ТН на 300 при реальном остатке 260.
    """
    _, h = manager
    _, admin_h = superadmin
    a = _mk_card(client, db, make_card, h, 100.0, "ВТФ — часть выписана")
    b = _mk_card(client, db, make_card, h, 200.0, "АВКО")
    client.post(f"/payments/cards/{a.id}/issue-invoice", headers=h,
                json={"invoice_number": "ВТФ-1", "amount": 40.0})

    r = client.post("/writeoffs/groups/", headers=h,
                    json={"card_ids": [a.id, b.id], "name": "АВКО группа"})
    assert r.status_code == 200, r.text
    group_id = r.json()["id"]

    # Попытка выписать по старой полной сумме — отказ (это и был дефект).
    r = client.post(f"/writeoffs/groups/{group_id}/issue-invoice", headers=h,
                    json={"invoice_number": "АВКО-1", "amount": 300.0})
    assert r.status_code == 400, r.text
    assert "остаток" in r.json()["detail"]

    # Выписка без суммы — сервер сам берёт остаток группы (260).
    r = client.post(f"/writeoffs/groups/{group_id}/issue-invoice", headers=h,
                    json={"invoice_number": "АВКО-1", "invoice_date": "2026-11-04"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total_amount"] == 260.0

    doc = db.query(models.Transaction).filter(
        models.Transaction.writeoff_group_id == group_id,
        models.Transaction.is_document == True,  # noqa: E712
    ).first()
    assert doc is not None and round(float(doc.amount), 2) == 260.0
    assert _remaining(db, a.id) == 0.0 and _remaining(db, b.id) == 0.0

    # Отмена групповой ТН возвращает ровно остатки: 60 карточке с ВТФ, 200 — АВКО.
    r = client.post(f"/writeoffs/groups/{group_id}/annul", headers=admin_h)
    assert r.status_code == 200, r.text
    db.expire_all()
    assert _remaining(db, a.id) == 60.0, _remaining(db, a.id)
    assert _remaining(db, b.id) == 200.0
    group = db.query(models.WriteoffGroup).filter(models.WriteoffGroup.id == group_id).first()
    assert round(float(group.total_amount), 2) == 260.0


def test_group_of_zero_remainder_cards_is_rejected(client, manager, db, make_card):
    """Группа из карточек без остатка не создаётся — выписывать нечего.

    Через API нулевой остаток при допустимом для группировки статусе не
    собирается (полная выписка переводит карточку в «Закрыто» и её отвергает
    проверка статуса), поэтому сумма сделки обнуляется напрямую в БД — это
    защита от расхождений, которые чинит POST /payments/repair-writeoffs.
    """
    _, h = manager
    a = _mk_card(client, db, make_card, h, 100.0, "Нулевой остаток 1")
    b = _mk_card(client, db, make_card, h, 200.0, "Нулевой остаток 2")
    for c in (a, b):
        row = db.query(models.Card).filter(models.Card.id == c.id).first()
        row.total_amount = 0.0
    db.commit()

    r = client.post("/writeoffs/groups/", headers=h,
                    json={"card_ids": [a.id, b.id], "name": "Пустая группа"})
    assert r.status_code == 400, r.text
    assert "остатка" in r.json()["detail"]
