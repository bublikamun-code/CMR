"""Перенос карточки между группами списания (жалоба владельца 03.12.2026).

Модель владельца: карточка, которая частично выписана, может уйти в отдельную
накладную. «1 частично выписанная карточка + карточка = 1 накладная,
2-я часть карточки + карточка = 2 накладная отдельная».

Из-за этого карточка должна уметь ПЕРЕЙТИ из прежней группы в новую: раньше
все три выхода были закрыты — одиночная накладная по ней отвергалась
(«Карточка объединена в групповое списание»), в новую группу она не
попадала («Карточка уже в другой группе»), а выписать накладную по прежней
группе в v2 нечем.

Проверяется:
  * перенос в новую группу (create_group) — прежняя группа теряет карточку,
    её сумма пересчитывается, опустевшая группа распускается;
  * перенос при прикреплении к существующей группе (add_card_to_group);
  * отказ по ВЫПИСАННОЙ прежней группе: накладная уже выдана, её не правят;
  * карточка, уже стоящая в той же группе, не дублируется в составе.

Стиль и фикстуры — tests/test_writeoff_groups_guards.py.
"""
import models

STORE = "Богдановича"
GROUP_TN = "ТТН9200"
OTHER_TN = "ТТН9201"


def _reload(db):
    db.expire_all()


def _rows(db, card_id):
    """Не-документные записи реестра карточки (остатки и накладные)."""
    return db.query(models.Transaction).filter(
        models.Transaction.card_id == card_id,
        models.Transaction.is_document == False,  # noqa: E712
    ).order_by(models.Transaction.id.asc()).all()


def _mk_cards(client, db, make_card, headers, totals=(100.0, 200.0)):
    """Карточки одной группы (клиент+магазин совпадают) с записями реестра."""
    cards = []
    for index, total in enumerate(totals):
        card = make_card(title=f"Сделка {index}", total_amount=total, status="Сборка",
                         store_location=STORE)
        response = client.post(f"/payments/trigger_from_card/{card.id}",
                                headers=headers, json={"store_location": STORE})
        assert response.status_code == 200, response.text
        cards.append(card)
    return cards


def _mk_group(client, db, make_card, headers, totals=(100.0, 200.0)):
    """Группа без накладной. Возвращает (group_id, cards)."""
    cards = _mk_cards(client, db, make_card, headers, totals)
    response = client.post("/writeoffs/groups/", headers=headers,
                            json={"card_ids": [card.id for card in cards], "name": "Группа"})
    assert response.status_code == 200, response.text
    return response.json()["id"], cards


def _partially_written(client, headers, card, number, amount):
    """Одиночная накладная на часть суммы карточки — карточка частично выписана."""
    response = client.post(f"/payments/cards/{card.id}/issue-invoice", headers=headers,
                           json={"invoice_number": number, "amount": amount,
                                 "invoice_date": "2026-12-01", "store_location": STORE})
    assert response.status_code == 200, response.text
    return response.json()


# ---------------------------------------------------------------------------
# 1. Перенос в новую группу
# ---------------------------------------------------------------------------

def test_card_from_open_group_moves_to_new_group(client, manager, db, make_card):
    """Карточка из открытой группы уходит в новую — прежняя её теряет.

    Сценарий владельца: карточка частично выписана (400 из 1000), стоит в
    открытой группе. Её «вторая часть» должна попасть в отдельную накладную —
    значит, она должна войти в новую группу, а прежняя — остаться без неё.
    """
    _, mh = manager
    a = make_card(title="А", total_amount=1000.0, status="Сборка", store_location=STORE)
    b = make_card(title="Б", total_amount=200.0, status="Сборка", store_location=STORE)
    c = make_card(title="В", total_amount=300.0, status="Сборка", store_location=STORE)
    for card in (a, b, c):
        assert client.post(f"/payments/trigger_from_card/{card.id}", headers=mh,
                           json={"store_location": STORE}).status_code == 200
    # Карточка А частично выписана одиночной накладной.
    _partially_written(client, mh, a, "ТТН400", 400.0)

    old_group = client.post("/writeoffs/groups/", headers=mh,
                            json={"card_ids": [a.id, b.id], "name": "Прежняя"})
    assert old_group.status_code == 200, old_group.text
    old_group_id = old_group.json()["id"]
    assert round(float(old_group.json()["total_amount"]), 2) == 800.0

    new_group = client.post("/writeoffs/groups/", headers=mh,
                            json={"card_ids": [a.id, c.id], "name": "Новая"})
    assert new_group.status_code == 200, new_group.text
    body = new_group.json()
    new_group_id = body["id"]
    # Итог новой группы — остатки её карточек: А (1000 − 400) + В (300).
    assert round(float(body["total_amount"]), 2) == 900.0, body["total_amount"]
    assert sorted(card["id"] for card in body["cards"]) == sorted([a.id, c.id])

    _reload(db)
    # Карточка перешла в новую группу.
    assert db.get(models.Card, a.id).writeoff_group_id == new_group_id
    # Прежняя группа осталась без карточки, её итог пересчитан.
    old = db.get(models.WriteoffGroup, old_group_id)
    assert [card.id for card in old.cards] == [b.id]
    assert round(float(old.total_amount), 2) == 200.0, old.total_amount


def test_move_dissolves_emptied_old_group(client, manager, db, make_card):
    """Прежняя группа без карточек распускается — как при выходе из группы."""
    _, mh = manager
    a = make_card(title="А", total_amount=1000.0, status="Сборка", store_location=STORE)
    b = make_card(title="Б", total_amount=200.0, status="Сборка", store_location=STORE)
    c = make_card(title="В", total_amount=300.0, status="Сборка", store_location=STORE)
    for card in (a, b, c):
        assert client.post(f"/payments/trigger_from_card/{card.id}", headers=mh,
                           json={"store_location": STORE}).status_code == 200
    _partially_written(client, mh, a, "ТТН400", 400.0)

    old_group = client.post("/writeoffs/groups/", headers=mh,
                            json={"card_ids": [a.id, b.id], "name": "Прежняя"})
    assert old_group.status_code == 200, old_group.text
    old_group_id = old_group.json()["id"]

    # Обе карточки прежней группы уходят в новую — прежняя пустеет.
    new_group = client.post("/writeoffs/groups/", headers=mh,
                            json={"card_ids": [a.id, b.id, c.id], "name": "Новая"})
    assert new_group.status_code == 200, new_group.text

    _reload(db)
    assert db.get(models.WriteoffGroup, old_group_id) is None, \
        "опустевшая прежняя группа не распущена"
    assert db.get(models.Card, a.id).writeoff_group_id == new_group.json()["id"]
    assert db.get(models.Card, b.id).writeoff_group_id == new_group.json()["id"]


def test_move_from_issued_group_rejected(client, manager, db, make_card):
    """Прежняя группа ВЫПИСАНА — перенос запрещён: накладная уже выдана."""
    _, mh = manager
    a = make_card(title="А", total_amount=1000.0, status="Сборка", store_location=STORE)
    b = make_card(title="Б", total_amount=200.0, status="Сборка", store_location=STORE)
    for card in (a, b):
        assert client.post(f"/payments/trigger_from_card/{card.id}", headers=mh,
                           json={"store_location": STORE}).status_code == 200
    _partially_written(client, mh, a, "ТТН400", 400.0)

    old_group = client.post("/writeoffs/groups/", headers=mh,
                            json={"card_ids": [a.id, b.id], "name": "Прежняя"})
    old_group_id = old_group.json()["id"]
    issued = client.post(f"/writeoffs/groups/{old_group_id}/issue-invoice", headers=mh,
                         json={"invoice_number": GROUP_TN, "invoice_date": "2026-12-01"})
    assert issued.status_code == 200, issued.text

    # Карточка А выписана и закрыта групповой накладной — в новую группу
    # она не идёт и по статусу («Закрыто»).
    new_group = client.post("/writeoffs/groups/", headers=mh,
                            json={"card_ids": [a.id, b.id], "name": "Новая"})
    assert new_group.status_code == 400, new_group.text

    _reload(db)
    assert db.get(models.Card, a.id).writeoff_group_id == old_group_id
    assert db.get(models.Card, a.id).status == "Закрыто"


def test_move_from_closed_group_with_remainder_rejected(client, manager, db, make_card):
    """Выписанная группа с остатком по карточке — перенос запрещён.

    Данные правленого остатка (сумма сделки разошлась с реестром) — редкий
    случай, но перенос из выписанной группы всё равно недопустим: накладная
    уже выдана.
    """
    _, mh = manager
    a = make_card(title="А", total_amount=1000.0, status="Сборка", store_location=STORE)
    b = make_card(title="Б", total_amount=200.0, status="Сборка", store_location=STORE)
    for card in (a, b):
        assert client.post(f"/payments/trigger_from_card/{card.id}", headers=mh,
                           json={"store_location": STORE}).status_code == 200
    _partially_written(client, mh, a, "ТТН400", 400.0)

    old_group = client.post("/writeoffs/groups/", headers=mh,
                            json={"card_ids": [a.id, b.id], "name": "Прежняя"})
    old_group_id = old_group.json()["id"]

    # Группа выписана, но карточка А осталась с остатком и не «Закрыто»:
    # так выглядят боевые данные с разошедшейся суммой сделки.
    _reload(db)
    group = db.get(models.WriteoffGroup, old_group_id)
    group.written_off = True
    group.invoice_number = GROUP_TN
    card_a = db.get(models.Card, a.id)
    card_a.status = "На списание"
    db.commit()

    new_group = client.post("/writeoffs/groups/", headers=mh,
                            json={"card_ids": [a.id, b.id], "name": "Новая"})
    assert new_group.status_code == 400, new_group.text
    detail = new_group.json()["detail"]
    assert "уже выписана" in detail, detail
    assert "Прежняя" in detail, detail

    _reload(db)
    assert db.get(models.Card, a.id).writeoff_group_id == old_group_id


# ---------------------------------------------------------------------------
# 2. Перенос при прикреплении к существующей группе
# ---------------------------------------------------------------------------

def test_attach_moves_card_between_open_groups(client, manager, db, make_card):
    """Прикрепление карточки из другой открытой группы переносит её."""
    _, mh = manager
    a, b = _mk_cards(client, db, make_card, mh)
    c = make_card(title="В", total_amount=300.0, status="Сборка", store_location=STORE)
    d = make_card(title="Г", total_amount=100.0, status="Сборка", store_location=STORE)
    for card in (c, d):
        assert client.post(f"/payments/trigger_from_card/{card.id}", headers=mh,
                           json={"store_location": STORE}).status_code == 200

    old_group = client.post("/writeoffs/groups/", headers=mh,
                            json={"card_ids": [a.id, b.id], "name": "Прежняя"})
    old_group_id = old_group.json()["id"]
    new_group = client.post("/writeoffs/groups/", headers=mh,
                            json={"card_ids": [c.id, d.id], "name": "Новая"})
    assert new_group.status_code == 200, new_group.text
    new_group_id = new_group.json()["id"]

    attached = client.post(f"/writeoffs/groups/{new_group_id}/cards/{a.id}", headers=mh)
    assert attached.status_code == 200, attached.text
    # Итог новой группы: В (300) + Г (100) + А (100).
    assert round(float(attached.json()["total_amount"]), 2) == 500.0

    _reload(db)
    assert db.get(models.Card, a.id).writeoff_group_id == new_group_id
    old = db.get(models.WriteoffGroup, old_group_id)
    assert [card.id for card in old.cards] == [b.id]
    assert round(float(old.total_amount), 2) == 200.0


def test_attach_same_card_twice_keeps_total(client, manager, db, make_card):
    """Повторное прикрепление карточки в ту же группу не дублирует её.

    Раньше карточка, уже лежащая в коллекции группы, добавлялась в неё
    ещё раз, и итог группы считал остаток карточки ДВАЖДЫ.
    """
    _, mh = manager
    group_id, (a, _b) = _mk_group(client, db, make_card, mh)

    again = client.post(f"/writeoffs/groups/{group_id}/cards/{a.id}", headers=mh)
    assert again.status_code == 200, again.text
    assert round(float(again.json()["total_amount"]), 2) == 300.0, \
        "итог группы разошёлся из-за повторного прикрепления"

    _reload(db)
    group = db.get(models.WriteoffGroup, group_id)
    assert len(group.cards) == 2, f"карточка продублирована: {len(group.cards)}"
    assert round(float(group.total_amount), 2) == 300.0


# ---------------------------------------------------------------------------
# 3. Сквозной сценарий владельца: две накладные
# ---------------------------------------------------------------------------

def test_second_invoice_for_card_part_is_separate(client, manager, db, make_card):
    """«2-я часть карточки + карточка = 2 накладная отдельная».

    Первая накладная — групповая (частично закрывает карточку), вторая —
    отдельная, по остатку карточки и другой сделке.
    """
    _, mh = manager
    a = make_card(title="А", total_amount=1000.0, status="Сборка", store_location=STORE)
    b = make_card(title="Б", total_amount=200.0, status="Сборка", store_location=STORE)
    c = make_card(title="В", total_amount=300.0, status="Сборка", store_location=STORE)
    for card in (a, b, c):
        assert client.post(f"/payments/trigger_from_card/{card.id}", headers=mh,
                           json={"store_location": STORE}).status_code == 200

    # Первая накладная: А и Б в одной группе, А закрыта частично.
    first = client.post("/writeoffs/groups/", headers=mh,
                        json={"card_ids": [a.id, b.id], "name": "Первая"})
    first_id = first.json()["id"]
    issued = client.post(f"/writeoffs/groups/{first_id}/issue-invoice", headers=mh,
                         json={"invoice_number": GROUP_TN, "invoice_date": "2026-12-01",
                               "parts": [{"card_id": a.id, "amount": 400.0},
                                         {"card_id": b.id, "amount": 200.0}]})
    assert issued.status_code == 200, issued.text

    _reload(db)
    a_fresh = db.get(models.Card, a.id)
    assert a_fresh.status == "На списание", a_fresh.status
    assert a_fresh.writeoff_group_id is None, "карточка должна выйти из группы"

    # Вторая накладная: остаток карточки А + карточка В, отдельная группа.
    second = client.post("/writeoffs/groups/", headers=mh,
                         json={"card_ids": [a.id, c.id], "name": "Вторая"})
    assert second.status_code == 200, second.text
    second_id = second.json()["id"]
    assert round(float(second.json()["total_amount"]), 2) == 900.0

    issued2 = client.post(f"/writeoffs/groups/{second_id}/issue-invoice", headers=mh,
                          json={"invoice_number": OTHER_TN, "invoice_date": "2026-12-02",
                                "parts": [{"card_id": a.id, "amount": 600.0},
                                          {"card_id": c.id, "amount": 300.0}]})
    assert issued2.status_code == 200, issued2.text

    _reload(db)
    a_fresh = db.get(models.Card, a.id)
    assert a_fresh.status == "Закрыто", a_fresh.status
    rows = _rows(db, a.id)
    numbers = {(t.invoice_number or "").strip() for t in rows}
    assert numbers == {GROUP_TN, OTHER_TN}, numbers
    # Первая накладная закрыла 400, вторая — остаток 600: сделка 1000.
    assert round(sum(float(t.amount or 0) for t in rows
                     if (t.invoice_number or "").strip()), 2) == 1000.0
