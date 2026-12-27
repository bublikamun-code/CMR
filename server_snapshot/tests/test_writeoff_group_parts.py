"""Частичная выписка групповой накладной (доли по карточкам).

До этого сценария групповая накладная выписывалась ТОЛЬКО на остаток группы
целиком: routers/writeoff_groups_router.py отклонял любую меньшую сумму.
Теперь выписка задаётся ПО КАЖДОЙ карточке группы:

  * доля = остатку карточки — карточка закрыта и остаётся в группе;
  * 0 < доля < остатка — по карточке записана доля с номером накладной,
    остаток уменьшен, карточка выходит из группы («На списание») и дальше по
    ней идёт обычная одиночная накладная;
  * доля = 0 — ничего не выписывается, карточка выходит из группы со своим
    остатком.

Проверяется и обратный ход: отмена такой накладной удаляет доли, возвращает
остатки и возвращает карточки в группу.

Стиль и фикстуры — tests/test_writeoff_groups_guards.py.
"""
import contextlib

import pytest
from fastapi import HTTPException

import models
from services.writeoffs import card_remaining_amount, validate_group_parts

STORE = "Богдановича"
GROUP_TN = "ТТН9200"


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


def _issue_parts(client, headers, group_id, parts, number=GROUP_TN):
    """Выписка групповой накладной по долям."""
    return client.post(f"/writeoffs/groups/{group_id}/issue-invoice", headers=headers,
                       json={"invoice_number": number, "invoice_date": "2026-11-26",
                             "parts": parts})


# ---------------------------------------------------------------------------
# 1. Успешная частичная выписка
# ---------------------------------------------------------------------------

def test_partial_issue_closes_full_card_and_releases_partial_one(client, manager, db,
                                                                 make_card):
    """Карточка А покрыта целиком, Б — частично.

    А: «Закрыто», остаётся в группе, её запись-остаток стала накладной.
    Б: «На списание», вне группы, остаток уменьшен, доля выписана отдельной
       записью с номером накладной.
    """
    _, mh = manager
    group_id, (a, b) = _mk_group(client, db, make_card, mh)

    r = _issue_parts(client, mh, group_id, [
        {"card_id": a.id, "amount": 100.0},
        {"card_id": b.id, "amount": 50.0},
    ])
    assert r.status_code == 200, r.text
    body = r.json()

    # Ответ несёт доли накладной по карточкам.
    assert body["parts"] == [
        {"card_id": a.id, "amount": 100.0},
        {"card_id": b.id, "amount": 50.0},
    ], body["parts"]
    assert body["written_off"] is True
    assert body["invoice_number"] == GROUP_TN
    assert body["invoice_transaction_id"] is not None
    # Итог группы — сумма выписанной накладной (Σ долей).
    assert round(float(body["total_amount"]), 2) == 150.0

    _reload(db)
    # Карточка А закрыта и осталась в группе.
    a_fresh = db.get(models.Card, a.id)
    assert a_fresh.status == "Закрыто", a_fresh.status
    assert a_fresh.writeoff_group_id == group_id
    rows_a = _rows(db, a.id)
    assert len(rows_a) == 1, f"у А ждём одну накладную, получили {len(rows_a)}"
    assert (rows_a[0].invoice_number or "").strip() == GROUP_TN
    assert round(float(rows_a[0].amount or 0), 2) == 100.0
    assert rows_a[0].is_invoice_issued is True
    assert rows_a[0].is_warehouse_writeoff is True

    # Карточка Б вышла из группы, её остаток уменьшен, доля выписана.
    b_fresh = db.get(models.Card, b.id)
    assert b_fresh.status == "На списание", b_fresh.status
    assert b_fresh.writeoff_group_id is None, "карточка должна выйти из группы"
    rows_b = _rows(db, b.id)
    assert len(rows_b) == 2, f"у Б ждём остаток и долю, получили {len(rows_b)}"
    rest = next(t for t in rows_b if not (t.invoice_number or "").strip())
    share = next(t for t in rows_b if (t.invoice_number or "").strip())
    assert round(float(rest.amount or 0), 2) == 150.0, "остаток Б не уменьшен"
    assert round(float(share.amount or 0), 2) == 50.0, "доля Б не записана"
    assert (share.invoice_number or "").strip() == GROUP_TN
    assert share.is_invoice_issued is True
    assert share.is_warehouse_writeoff is False
    assert share.writeoff_group_id == group_id

    # В составе группы осталась только закрытая карточка А.
    assert [c["id"] for c in body["cards"]] == [a.id]

    # Документ групповой накладной — одна запись на Σ долей.
    doc = db.get(models.Transaction, body["invoice_transaction_id"])
    assert doc is not None
    assert doc.is_document is True
    assert doc.card_id is None
    assert doc.writeoff_group_id == group_id
    assert round(float(doc.amount or 0), 2) == 150.0

    group = db.get(models.WriteoffGroup, group_id)
    assert group.written_off is True
    assert group.invoice_number == GROUP_TN
    assert round(float(group.total_amount), 2) == 150.0


def test_zero_share_leaves_group_with_intact_remainder(client, manager, db, make_card):
    """Доля 0: ничего не выписываем, карточка вне группы, остаток цел."""
    _, mh = manager
    group_id, (a, b) = _mk_group(client, db, make_card, mh)

    r = _issue_parts(client, mh, group_id, [
        {"card_id": a.id, "amount": 0.0},
        {"card_id": b.id, "amount": 200.0},
    ])
    assert r.status_code == 200, r.text

    _reload(db)
    a_fresh = db.get(models.Card, a.id)
    assert a_fresh.writeoff_group_id is None, "карточка с долей 0 выходит из группы"
    assert a_fresh.status == "На списание", a_fresh.status
    rows_a = _rows(db, a.id)
    assert len(rows_a) == 1, "доля 0 не должна создавать записей"
    assert round(float(rows_a[0].amount or 0), 2) == 100.0, "остаток не тронут"
    assert not (rows_a[0].invoice_number or "").strip()

    b_fresh = db.get(models.Card, b.id)
    assert b_fresh.writeoff_group_id == group_id, "полностью покрытая карточка в группе"
    assert b_fresh.status == "Закрыто"


def test_partial_issue_after_single_invoice_keeps_prior_part(client, manager, db,
                                                             make_card):
    """Карточка с ранее выписанной накладной: доля считается от ОСТАТКА.

    У А сумма сделки 1000, одиночной накладной выписано 400 — остаток 600.
    Доля 600 закрывает остаток целиком (А остаётся в группе), а её одиночная
    накладная на 400 не переписывается.
    """
    _, mh = manager
    a = make_card(title="А", total_amount=1000.0, status="Сборка", store_location=STORE)
    b = make_card(title="Б", total_amount=200.0, status="Сборка", store_location=STORE)
    single = client.post(f"/payments/cards/{a.id}/issue-invoice", headers=mh,
                         json={"invoice_number": "ТТН400", "amount": 400.0,
                               "invoice_date": "2026-11-20", "store_location": STORE})
    assert single.status_code == 200, single.text
    created = client.post("/writeoffs/groups/", headers=mh,
                           json={"card_ids": [a.id, b.id], "name": "Группа"})
    assert created.status_code == 200, created.text
    group_id = created.json()["id"]

    r = _issue_parts(client, mh, group_id, [
        {"card_id": a.id, "amount": 600.0},
        {"card_id": b.id, "amount": 50.0},
    ])
    assert r.status_code == 200, r.text
    assert round(float(r.json()["total_amount"]), 2) == 650.0

    _reload(db)
    a_fresh = db.get(models.Card, a.id)
    assert a_fresh.status == "Закрыто", a_fresh.status
    assert a_fresh.writeoff_group_id == group_id
    rows_a = _rows(db, a.id)
    numbers = {(t.invoice_number or "").strip() for t in rows_a}
    assert numbers == {"ТТН400", GROUP_TN}, numbers
    group_row = next(t for t in rows_a if (t.invoice_number or "").strip() == GROUP_TN)
    assert round(float(group_row.amount or 0), 2) == 600.0, "остаток А переписан"

    b_fresh = db.get(models.Card, b.id)
    assert b_fresh.status == "На списание"
    assert b_fresh.writeoff_group_id is None
    rows_b = _rows(db, b.id)
    rest = next(t for t in rows_b if not (t.invoice_number or "").strip())
    assert round(float(rest.amount or 0), 2) == 150.0


def test_full_share_aligned_to_card_remaining(client, manager, db, make_card,
                                             make_transaction):
    """Доля = остатку: накладная приводится к остатку карточки.

    В боевых данных запись-остаток иногда расходится с суммой сделки
    (правки суммы в обход реестра, опечатки). Если такую карточку закрыть
    долей, равной её остатку, запись должна стать накладной именно на
    остаток карточки: иначе сделка помечена «Закрыто», а выписано меньше
    её суммы — деньги пропадают из оборота.
    """
    _, mh = manager
    a = make_card(title="А", total_amount=321.23, status="Сборка", store_location=STORE)
    # Запись-остаток с расхождением: 100.00 против суммы сделки 321.23.
    make_transaction(a, amount=100.0, store_location=STORE)
    b = make_card(title="Б", total_amount=200.0, status="Сборка", store_location=STORE)
    assert client.post(f"/payments/trigger_from_card/{b.id}", headers=mh,
                       json={"store_location": STORE}).status_code == 200
    created = client.post("/writeoffs/groups/", headers=mh,
                           json={"card_ids": [a.id, b.id], "name": "Группа"})
    assert created.status_code == 200, created.text
    group_id = created.json()["id"]

    r = _issue_parts(client, mh, group_id, [
        {"card_id": a.id, "amount": 321.23},
        {"card_id": b.id, "amount": 0.0},
    ])
    assert r.status_code == 200, r.text

    _reload(db)
    rows_a = _rows(db, a.id)
    assert len(rows_a) == 1, f"у А ждём одну накладную, получили {len(rows_a)}"
    assert (rows_a[0].invoice_number or "").strip() == GROUP_TN
    assert round(float(rows_a[0].amount or 0), 2) == 321.23, \
        "накладная выписана не на остаток карточки"
    a_fresh = db.get(models.Card, a.id)
    assert a_fresh.status == "Закрыто", a_fresh.status
    assert round(card_remaining_amount(db, a_fresh), 2) == 0.0, \
        "по деньгам остаток не закрыт"


# ---------------------------------------------------------------------------
# 2. Отказы
# ---------------------------------------------------------------------------
def test_share_greater_than_remaining_rejected(client, manager, db, make_card):
    """Доля больше остатка карточки — 400."""
    _, mh = manager
    group_id, (a, b) = _mk_group(client, db, make_card, mh)

    r = _issue_parts(client, mh, group_id, [
        {"card_id": a.id, "amount": 100.0},
        {"card_id": b.id, "amount": 250.0},
    ])
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert "больше остатка" in detail, detail
    assert f"#{b.id}" in detail, detail

    _reload(db)
    assert db.get(models.WriteoffGroup, group_id).written_off is False
    assert db.get(models.Card, b.id).writeoff_group_id == group_id


def test_card_outside_group_rejected(client, manager, db, make_card):
    """Карточка не из группы в списке долей — 400."""
    _, mh = manager
    group_id, (a, b) = _mk_group(client, db, make_card, mh)
    outsider = make_card(title="Чужая", total_amount=50.0, status="Сборка",
                         store_location=STORE)

    r = _issue_parts(client, mh, group_id, [
        {"card_id": a.id, "amount": 100.0},
        {"card_id": outsider.id, "amount": 10.0},
    ])
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert "не входит в группу" in detail, detail

    _reload(db)
    assert db.get(models.WriteoffGroup, group_id).written_off is False


def test_missing_card_in_parts_rejected(client, manager, db, make_card):
    """Не указана сумма по карточке группы — 400."""
    _, mh = manager
    group_id, (a, b) = _mk_group(client, db, make_card, mh)

    r = _issue_parts(client, mh, group_id, [{"card_id": a.id, "amount": 100.0}])
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert "Не указана сумма" in detail, detail
    assert f"#{b.id}" in detail, detail

    _reload(db)
    assert db.get(models.WriteoffGroup, group_id).written_off is False


def test_duplicate_card_id_rejected(client, manager, db, make_card):
    """Повтор card_id в списке долей — 400."""
    _, mh = manager
    group_id, (a, b) = _mk_group(client, db, make_card, mh)

    r = _issue_parts(client, mh, group_id, [
        {"card_id": a.id, "amount": 100.0},
        {"card_id": a.id, "amount": 10.0},
        {"card_id": b.id, "amount": 200.0},
    ])
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert f"#{a.id}" in detail, detail

    _reload(db)
    assert db.get(models.WriteoffGroup, group_id).written_off is False


def test_zero_total_rejected(client, manager, db, make_card):
    """Σ долей = 0 — 400, накладная без денег не выписывается."""
    _, mh = manager
    group_id, (a, b) = _mk_group(client, db, make_card, mh)

    r = _issue_parts(client, mh, group_id, [
        {"card_id": a.id, "amount": 0.0},
        {"card_id": b.id, "amount": 0.0},
    ])
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert "больше нуля" in detail, detail

    _reload(db)
    assert db.get(models.WriteoffGroup, group_id).written_off is False


def test_sum_greater_than_group_remaining_rejected(db, make_card):
    """Σ долей больше остатка группы — 400.

    Проверка сервисная: на уровне API доля не может превысить остаток своей
    карточки, а значит и сумма долей не может превысить остаток группы.
    Сумма, превышающая остаток группы, — это защита от рассинхрона
    (например, если остаток группы посчитан по устаревшим данным).
    """
    card = make_card(title="Сделка", total_amount=100.0, status="Сборка",
                     store_location=STORE)
    group = models.WriteoffGroup(name="Группа", store_location=STORE, total_amount=100.0)
    db.add(group)
    db.commit()
    card.writeoff_group_id = group.id
    db.commit()

    part = type("Part", (), {"card_id": card.id, "amount": 100.0})()
    with pytest.raises(HTTPException) as exc:
        validate_group_parts(db, group, [part], group_total=50.0)
    assert exc.value.status_code == 400
    assert "остатка группы" in str(exc.value.detail)


# ---------------------------------------------------------------------------
# 3. Старое поведение без parts не изменилось
# ---------------------------------------------------------------------------

def test_full_issue_without_parts_unchanged(client, manager, db, make_card):
    """Без parts — выписка на остаток группы целиком, карточки закрыты."""
    _, mh = manager
    group_id, cards = _mk_group(client, db, make_card, mh)

    r = client.post(f"/writeoffs/groups/{group_id}/issue-invoice", headers=mh,
                    json={"invoice_number": GROUP_TN})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["parts"] == [], body["parts"]
    assert round(float(body["total_amount"]), 2) == 300.0

    _reload(db)
    for card in cards:
        fresh = db.get(models.Card, card.id)
        assert fresh.status == "Закрыто"
        assert fresh.writeoff_group_id == group_id
    doc = db.get(models.Transaction, body["invoice_transaction_id"])
    assert round(float(doc.amount or 0), 2) == 300.0


def test_partial_amount_without_parts_still_rejected(client, manager, db, make_card):
    """Сумма меньше остатка группы без parts — по-старому 400."""
    _, mh = manager
    group_id, _cards = _mk_group(client, db, make_card, mh)

    r = client.post(f"/writeoffs/groups/{group_id}/issue-invoice", headers=mh,
                    json={"invoice_number": GROUP_TN, "amount": 50.0})
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert "остаток группы целиком" in detail, detail

    _reload(db)
    assert db.get(models.WriteoffGroup, group_id).written_off is False


def test_parts_are_empty_in_other_group_responses(client, manager, db, make_card):
    """У группы без выписанной накладной доли пустые."""
    _, mh = manager
    group_id, _cards = _mk_group(client, db, make_card, mh)

    one = client.get(f"/writeoffs/groups/{group_id}", headers=mh)
    assert one.status_code == 200, one.text
    assert one.json()["parts"] == []

    lst = client.get("/writeoffs/groups/", headers=mh)
    assert lst.status_code == 200, lst.text
    row = next(g for g in lst.json() if g["id"] == group_id)
    assert row["parts"] == []


def test_parts_survive_reload_after_partial_issue(client, manager, db, make_card):
    """После перезагрузки страницы доли группы не теряются.

    Ответы чтения группы отдают те же доли, что и ответ выписки: они
    собраны из записей реестра, помеченных writeoff_group_id группы.
    """
    _, mh = manager
    group_id, (a, b) = _mk_group(client, db, make_card, mh)

    issued = _issue_parts(client, mh, group_id, [
        {"card_id": a.id, "amount": 100.0},
        {"card_id": b.id, "amount": 50.0},
    ])
    assert issued.status_code == 200, issued.text
    expected = [{"card_id": a.id, "amount": 100.0},
                {"card_id": b.id, "amount": 50.0}]

    one = client.get(f"/writeoffs/groups/{group_id}", headers=mh)
    assert one.status_code == 200, one.text
    assert one.json()["parts"] == expected, one.json()["parts"]

    lst = client.get("/writeoffs/groups/", headers=mh)
    assert lst.status_code == 200, lst.text
    row = next(g for g in lst.json() if g["id"] == group_id)
    assert row["parts"] == expected, row["parts"]


@contextlib.contextmanager
def _count_sql(pattern):
    """Считать SELECT'ы, содержащие подстроку SQL, во время блока."""
    import sqlalchemy
    from database import engine

    state = {"count": 0}

    def _before(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT") and pattern in statement:
            state["count"] += 1

    sqlalchemy.event.listen(engine, "before_cursor_execute", _before)
    try:
        yield state
    finally:
        sqlalchemy.event.remove(engine, "before_cursor_execute", _before)


def test_group_list_reads_parts_in_one_query(client, manager, db, make_card):
    """Список групп читает доли ОДНИМ запросом, а не по запросу на группу.

    Инвариант тот же, что у отмены групповой накладной
    (tests/test_payments_tenant.py): число запросов к реестру не растёт
    вместе с числом групп.
    """
    _, mh = manager
    for _ in range(3):
        group_id, (a, b) = _mk_group(client, db, make_card, mh)
        r = _issue_parts(client, mh, group_id, [
            {"card_id": a.id, "amount": 100.0},
            {"card_id": b.id, "amount": 50.0},
        ])
        assert r.status_code == 200, r.text

    with _count_sql("FROM transactions") as state:
        response = client.get("/writeoffs/groups/", headers=mh)
    assert response.status_code == 200, response.text
    assert len(response.json()) == 3
    assert state["count"] <= 1, (
        f"список групп сделал {state['count']} запросов к реестру — вернулся N+1"
    )


# ---------------------------------------------------------------------------
# 5. Регрессы: дубль номера, складской флаг, агрегат чужой группы
# ---------------------------------------------------------------------------

def test_duplicate_invoice_number_in_group_rejected(client, manager, db, make_card):
    """Групповая выписка с номером, уже занятым на карточке, — 400.

    Одиночная выписка такой номер отвергает (find_duplicate_invoice,
    FIX 2026-09-12). Групповая выписка по долям обязана вести себя так же:
    иначе на карточке остаются две записи с одним номером, «выписано»
    считается по сумме записей (сумма закрывается дважды), а починить
    можно только удалением.
    """
    _, mh = manager
    a = make_card(title="А", total_amount=1000.0, status="Сборка", store_location=STORE)
    single = client.post(f"/payments/cards/{a.id}/issue-invoice", headers=mh,
                         json={"invoice_number": "ТТН777", "amount": 400.0,
                               "invoice_date": "2026-11-20", "store_location": STORE})
    assert single.status_code == 200, single.text
    b = make_card(title="Б", total_amount=200.0, status="Сборка", store_location=STORE)
    assert client.post(f"/payments/trigger_from_card/{b.id}", headers=mh,
                       json={"store_location": STORE}).status_code == 200
    created = client.post("/writeoffs/groups/", headers=mh,
                           json={"card_ids": [a.id, b.id], "name": "Группа"})
    assert created.status_code == 200, created.text
    group_id = created.json()["id"]

    _reload(db)
    before = [(t.id, round(float(t.amount or 0), 2), (t.invoice_number or "").strip())
              for t in _rows(db, a.id)]

    r = _issue_parts(client, mh, group_id, [
        {"card_id": a.id, "amount": 600.0},
        {"card_id": b.id, "amount": 200.0},
    ], number="ТТН777")
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert "уже выписана" in detail, detail
    assert "ТТН777" in detail, detail

    _reload(db)
    after = [(t.id, round(float(t.amount or 0), 2), (t.invoice_number or "").strip())
             for t in _rows(db, a.id)]
    assert after == before, "реестр карточки изменился при отказе"
    assert db.get(models.WriteoffGroup, group_id).written_off is False, \
        "группа закрылась при отказе"
    numbers = [t[2] for t in after]
    assert numbers.count("ТТН777") == 1, f"две записи с одним номером: {numbers}"


def test_full_share_with_warehouse_flag_does_not_close_card(client, manager, db,
                                                            make_card, make_transaction):
    """Доля = остатку, но остаток карточки не обнуляется — карточка не закрыта.

    Запись-остаток помечена складским флагом («Списать со склада»): тогда
    «выписано» считает эту же строку, и доли на остаток НЕ хватает, чтобы
    закрыть сделку. Жёсткое «Закрыто» в этой ветке выбрасывало бы 500 BYN
    из оборота — карточка обязана остаться «На списание» и выйти из группы.
    """
    _, mh = manager
    a = make_card(title="А", total_amount=1000.0, status="Сборка", store_location=STORE)
    make_transaction(a, amount=500.0, store_location=STORE, is_warehouse_writeoff=True)
    b = make_card(title="Б", total_amount=200.0, status="Сборка", store_location=STORE)
    assert client.post(f"/payments/trigger_from_card/{b.id}", headers=mh,
                       json={"store_location": STORE}).status_code == 200
    created = client.post("/writeoffs/groups/", headers=mh,
                           json={"card_ids": [a.id, b.id], "name": "Группа"})
    assert created.status_code == 200, created.text
    group_id = created.json()["id"]

    r = _issue_parts(client, mh, group_id, [
        {"card_id": a.id, "amount": 500.0},
        {"card_id": b.id, "amount": 0.0},
    ])
    assert r.status_code == 200, r.text

    _reload(db)
    a_fresh = db.get(models.Card, a.id)
    assert a_fresh.status != "Закрыто", "карточка закрыта, хотя остаток не покрыт"
    assert a_fresh.status == "На списание", a_fresh.status
    assert a_fresh.writeoff_group_id is None, "карточка обязана выйти из группы"
    assert round(card_remaining_amount(db, a_fresh), 2) == 500.0, \
        "остаток карточки потерян"


def test_annul_recomputes_group_of_moved_card(client, manager, admin, db, make_card):
    """Отмена пересчитывает агрегат группы, куда ушла затронутая карточка.

    Карточка вышла из группы при частичной выписке и ушла в другую группу.
    Отмена возвращает ей остаток — итог ТОЙ группы обязан измениться, иначе
    её плитка на доске показывает устаревшую сумму.
    """
    _, mh = manager
    _, ah = admin
    a = make_card(title="А", total_amount=1000.0, status="Сборка", store_location=STORE)
    b = make_card(title="Б", total_amount=100.0, status="Сборка", store_location=STORE)
    c = make_card(title="В", total_amount=50.0, status="Сборка", store_location=STORE)
    for card in (a, b, c):
        assert client.post(f"/payments/trigger_from_card/{card.id}", headers=mh,
                           json={"store_location": STORE}).status_code == 200

    first = client.post("/writeoffs/groups/", headers=mh,
                         json={"card_ids": [a.id, b.id], "name": "Группа 1"})
    assert first.status_code == 200, first.text
    group1 = first.json()["id"]
    # А выписана частично (400 из остатка 1000) → выходит из группы;
    # Б покрыта целиком → остаётся в группе.
    issued = _issue_parts(client, mh, group1, [
        {"card_id": a.id, "amount": 400.0},
        {"card_id": b.id, "amount": 100.0},
    ])
    assert issued.status_code == 200, issued.text

    # А уходит в другую группу.
    second = client.post("/writeoffs/groups/", headers=mh,
                          json={"card_ids": [a.id, c.id], "name": "Группа 2"})
    assert second.status_code == 200, second.text
    group2 = second.json()["id"]
    _reload(db)
    assert round(float(db.get(models.WriteoffGroup, group2).total_amount), 2) == 650.0, \
        "предусловие: итог второй группы до отмены"

    r = client.post(f"/writeoffs/groups/{group1}/annul", headers=ah)
    assert r.status_code == 200, r.text

    _reload(db)
    # Остаток А вернулся (1000 вместо 600) — итог второй группы пересчитан.
    assert round(float(db.get(models.WriteoffGroup, group2).total_amount), 2) == 1050.0, \
        "итог группы, куда ушла карточка, не пересчитан"
    assert round(card_remaining_amount(db, db.get(models.Card, a.id)), 2) == 1000.0


# ---------------------------------------------------------------------------
# 4. Отмена частичной накладной
# ---------------------------------------------------------------------------
def test_annul_partial_invoice_restores_group(client, manager, admin, db, make_card):
    """Отмена частичной накладной: доли удалены, остатки вернулись, группа открыта."""
    _, mh = manager
    _, ah = admin
    group_id, (a, b, c) = _mk_group(client, db, make_card, mh, totals=(100.0, 200.0, 300.0))

    issued = _issue_parts(client, mh, group_id, [
        {"card_id": a.id, "amount": 100.0},
        {"card_id": b.id, "amount": 50.0},
        {"card_id": c.id, "amount": 0.0},
    ])
    assert issued.status_code == 200, issued.text

    r = client.post(f"/writeoffs/groups/{group_id}/annul", headers=ah)
    assert r.status_code == 200, r.text
    assert r.json()["written_off"] is False

    _reload(db)
    group = db.get(models.WriteoffGroup, group_id)
    assert group.written_off is False
    assert group.invoice_number is None
    assert group.invoice_date is None
    assert round(float(group.total_amount), 2) == 600.0, "остатки группы не вернулись"

    # Доли и документ группы удалены.
    assert db.query(models.Transaction).filter(
        models.Transaction.writeoff_group_id == group_id,
    ).count() == 0, "доли и документ группы не удалены"

    # Карточки снова в группе, с прежними остатками и статусом «На списание».
    for card, total in ((a, 100.0), (b, 200.0), (c, 300.0)):
        fresh = db.get(models.Card, card.id)
        assert fresh.writeoff_group_id == group_id, f"карточка {card.id} не вернулась в группу"
        assert fresh.status == "На списание", f"карточка {card.id}: {fresh.status}"
        rows = _rows(db, card.id)
        assert len(rows) == 1, f"карточка {card.id}: записей реестра {len(rows)}"
        assert round(float(rows[0].amount or 0), 2) == total, "остаток не вернулся"
        assert not (rows[0].invoice_number or "").strip()
        assert rows[0].is_warehouse_writeoff is False
        assert rows[0].is_invoice_issued is False

    # Журнал отмены упоминает возвращённую долю.
    logs = db.query(models.ActivityLog).filter(
        models.ActivityLog.action == "Групповая накладная отменена").all()
    assert {log.card_id for log in logs} == {a.id, b.id, c.id}
    assert any("доля" in (log.details or "") for log in logs), \
        "журнал не упоминает возвращённые доли"


# ---------------------------------------------------------------------------
# 4. Итог выписанной группы (27.12.2026)
# ---------------------------------------------------------------------------

def test_written_off_group_total_is_invoice_sum(client, manager, db, make_card):
    """Итог выписанной группы — сумма её накладной, а не сумма остатков.

    Дефект (жалоба владельца 27.12.2026): итог группы считался как Σ остатков
    карточек ВСЕГДА, и любая правка суммы сделки в выписанной группе
    переписывала его: накладная на 300,00 превращалась в «50,00» — число,
    не относящееся ни к накладной, ни к группе.
    """
    _, mh = manager
    group_id, (a, b) = _mk_group(client, db, make_card, mh)

    r = _issue_parts(client, mh, group_id, [
        {"card_id": a.id, "amount": 100.0},
        {"card_id": b.id, "amount": 200.0},
    ])
    assert r.status_code == 200, r.text
    assert round(float(r.json()["total_amount"]), 2) == 300.0

    # Правка суммы сделки, оставшейся в выписанной группе.
    changed = client.patch(f"/cards/{a.id}", headers=mh, json={"total_amount": 150.0})
    assert changed.status_code == 200, changed.text

    _reload(db)
    group = db.get(models.WriteoffGroup, group_id)
    assert group.written_off is True
    assert round(float(group.total_amount), 2) == 300.0, \
        "итог выписанной группы переписан остатками карточек"


def test_card_amount_change_updates_open_group_total(client, manager, db, make_card):
    """Открытая группа: итог = Σ остатков её карточек (как раньше)."""
    _, mh = manager
    group_id, (a, b) = _mk_group(client, db, make_card, mh)

    changed = client.patch(f"/cards/{a.id}", headers=mh, json={"total_amount": 150.0})
    assert changed.status_code == 200, changed.text

    _reload(db)
    group = db.get(models.WriteoffGroup, group_id)
    assert group.written_off is False
    assert round(float(group.total_amount), 2) == 350.0, \
        "итог открытой группы не пересчитан (150 + 200)"


# ---------------------------------------------------------------------------
# Регрессы аудита 27.12.2026: группа, документ и список групп не расходятся
# ---------------------------------------------------------------------------

def test_full_issue_without_parts_keeps_group_total_equal_invoice(
        client, manager, db, make_card):
    """Выписка «целиком» (legacy, без долей): итог группы = сумма накладной.

    У выписки без долей у группы нет записей с writeoff_group_id, поэтому
    итог выписанной группы не из долей — он берётся из документа
    групповой накладной. Раньше итог был 0,00 при накладной на 300,00
    (аудит 27.12.2026).
    """
    _, mh = manager
    group_id, (a, b) = _mk_group(client, db, make_card, mh)

    r = client.post(f"/writeoffs/groups/{group_id}/issue-invoice", headers=mh,
                    json={"invoice_number": "ТН-БЕЗ-ДОЛЕЙ",
                          "invoice_date": "2026-12-27"})
    assert r.status_code == 200, r.text

    _reload(db)
    group = db.get(models.WriteoffGroup, group_id)
    assert group.written_off is True
    assert round(float(group.total_amount), 2) == 300.0, \
        "итог выписанной группы должен совпадать с суммой её накладной"


def test_written_off_group_without_cards_still_in_list(client, manager, db, make_card):
    """Выписанная группа без карточек остаётся в списке — её ТН можно отменить.

    Раньше группа без участников отфильтровывалась, и вместе с ней из
    интерфейса исчезала групповая накладная: кнопку «Отменить» было
    негде нажать (жалоба владельца 27.12.2026).
    """
    _, mh = manager
    group_id, (a, b) = _mk_group(client, db, make_card, mh)
    r = _issue_parts(client, mh, group_id,
                     [{"card_id": a.id, "amount": 100.0},
                      {"card_id": b.id, "amount": 50.0}])
    assert r.status_code == 200, r.text

    # Все карточки выходят из группы (частичная выписка).
    _reload(db)
    for card in (a, b):
        fresh = db.get(models.Card, card.id)
        fresh.writeoff_group_id = None
    db.commit()

    listed = client.get("/writeoffs/groups/", headers=mh)
    assert listed.status_code == 200, listed.text
    ids = [g["id"] for g in listed.json()]
    assert group_id in ids, "выписанная группа без карточек пропала из списка"


def test_deleting_group_part_syncs_group_document(client, manager, admin, db, make_card):
    """Удаление доли уменьшает сумму групповой накладной.

    Накладная — физический документ: её сумма = Σ долей по сделкам.
    Раньше удаление доли оставляло документ группы и итог группы прежними
    (аудит 27.12.2026). Удаление записи реестра — админская операция
    (DELETE /payments/transactions/{id}), поэтому удаляет админ.
    """
    _, mh = manager
    _, ah = admin
    group_id, (a, b) = _mk_group(client, db, make_card, mh)
    r = _issue_parts(client, mh, group_id,
                     [{"card_id": a.id, "amount": 100.0},
                      {"card_id": b.id, "amount": 50.0}])
    assert r.status_code == 200, r.text

    _reload(db)
    part_b = db.query(models.Transaction).filter(
        models.Transaction.writeoff_group_id == group_id,
        models.Transaction.card_id == b.id,
        models.Transaction.is_document == False,
    ).first()
    assert part_b is not None

    deleted = client.delete(f"/payments/transactions/{part_b.id}", headers=ah)
    assert deleted.status_code == 200, deleted.text

    _reload(db)
    doc = db.query(models.Transaction).filter(
        models.Transaction.writeoff_group_id == group_id,
        models.Transaction.is_document == True,
    ).first()
    assert doc is not None, "документ групповой накладной исчез"
    assert round(float(doc.amount), 2) == 100.0, \
        "сумма накладной не равна сумме оставшихся долей"

    group = db.get(models.WriteoffGroup, group_id)
    assert round(float(group.total_amount), 2) == 100.0, \
        "итог группы не пересчитан после удаления доли"


def test_duplicate_group_part_does_not_create_second_document(
        client, manager, db, make_card):
    """Дублирование доли групповой накладной не плодит вторую копию.

    По контракту владельца 04.11 «в документах должна появляться только
    одна строчка, так как накладная только одна». У групповой накладной
    копия одна — запись-документ группы (аудит 27.12.2026).
    """
    _, mh = manager
    group_id, (a, b) = _mk_group(client, db, make_card, mh)
    r = _issue_parts(client, mh, group_id,
                     [{"card_id": a.id, "amount": 100.0},
                      {"card_id": b.id, "amount": 50.0}])
    assert r.status_code == 200, r.text

    _reload(db)
    part_a = db.query(models.Transaction).filter(
        models.Transaction.writeoff_group_id == group_id,
        models.Transaction.card_id == a.id,
        models.Transaction.is_document == False,
    ).first()

    dup = client.post(
        f"/payments/transactions/{part_a.id}/duplicate_as_document", headers=mh)
    assert dup.status_code == 200, dup.text

    _reload(db)
    docs = db.query(models.Transaction).filter(
        models.Transaction.writeoff_group_id == group_id,
        models.Transaction.is_document == True,
    ).all()
    assert len(docs) == 1, f"у групповой накладной появилось копий: {len(docs)}"


def test_add_invoice_without_number_rejected(client, manager, db, make_card):
    """Накладная без номера через добавление — 400, а не 500 и не тихая подмена.

    Раньше запись без номера попадала в инвариантный блок как «остаток»,
    и тот переписывал её сумму на всю сумму сделки; а при уже
    существующем остатке вставка падала в 500 (аудит 27.12.2026).
    """
    _, mh = manager
    card = make_card(title="Без номера", total_amount=1000.0, status="Сборка",
                     store_location=STORE)
    trigger = client.post(f"/payments/trigger_from_card/{card.id}", headers=mh,
                           json={"store_location": STORE})
    assert trigger.status_code == 200, trigger.text

    r = client.post(f"/payments/cards/{card.id}/invoices", headers=mh,
                    json={"amount": 100.0})
    assert r.status_code == 400, r.text
    assert "номер" in r.json()["detail"], r.json()["detail"]
