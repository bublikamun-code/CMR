"""Защиты группового и складского списания (24.11.2026).

Четыре независимых дефекта, закрытые в этом наборе:

  1. отмена групповой накладной общей ручкой
     (DELETE /payments/transactions/{id}) сносила ТОЛЬКО документ группы:
     written_off оставался True, карточки — в «Закрыто», повторная выписка
     запрещена. Теперь такая удалялка отвечает 409 и отправляет в отмену
     группы (POST /writeoffs/groups/{id}/annul);
  2. удалённая (в корзине) сделка попадала в группу и в групповую накладную
     вместе со своей суммой — теперь 400;
  3. «Списать» со склада не брало writer slot и закрывало сделку даже при
     пустом реестре — теперь слот берётся, а пустой реестр даёт 400;
  4. отмена накладной не пересчитывала агрегат группы
     (writeoff_groups.total_amount) — теперь пересчитывает.

Фикстуры и стиль — tests/test_group_annul.py и tests/test_writeoff_queue.py.
"""
import threading
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import event

import database
import models

STORE = "Богдановича"
GROUP_TN = "ТТН9100"
SINGLE_TN = "ТТН400"


def _reload(db):
    db.expire_all()


def _rows(db, card_id):
    """Не-документные записи реестра карточки (остатки и одиночные накладные)."""
    return db.query(models.Transaction).filter(
        models.Transaction.card_id == card_id,
        models.Transaction.is_document == False,  # noqa: E712
    ).order_by(models.Transaction.id.asc()).all()


def _group_doc(db, group_id):
    return db.query(models.Transaction).filter(
        models.Transaction.writeoff_group_id == group_id,
        models.Transaction.is_document == True,  # noqa: E712
    ).first()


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


def _mk_issued_group(client, db, make_card, headers, totals=(100.0, 200.0)):
    """Группа + выписанная групповая накладная. Возвращает (group_id, cards, doc_id)."""
    group_id, cards = _mk_group(client, db, make_card, headers, totals)
    response = client.post(f"/writeoffs/groups/{group_id}/issue-invoice", headers=headers,
                            json={"invoice_number": GROUP_TN, "invoice_date": "2026-11-20"})
    assert response.status_code == 200, response.text
    doc_id = response.json()["invoice_transaction_id"]
    assert doc_id is not None, "ответ выписки без id документа группы"
    return group_id, cards, doc_id


# ---------------------------------------------------------------------------
# 1. Отмена групповой накладной общей ручкой
# ---------------------------------------------------------------------------

def test_delete_group_document_is_forbidden(client, manager, admin, db, make_card):
    """Документ закрытой группы общей ручкой не удаляется (409).

    До правки ручка сносила строку документа, а группа оставалась
    «выписанной»: номер и дата накладной на месте, карточки — в «Закрыто»,
    повторная выписка запрещена («По группе уже выписана накладная»), документ
    из «Документов» исчез.
    """
    _, mh = manager
    _, ah = admin
    group_id, cards, doc_id = _mk_issued_group(client, db, make_card, mh)

    r = client.delete(f"/payments/transactions/{doc_id}", headers=ah)
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert "annul" in detail, detail
    assert "Отмените групповую накладную" in detail, detail

    _reload(db)
    group = db.get(models.WriteoffGroup, group_id)
    assert group.written_off is True, "группа не должна была остаться выписанной"
    assert group.invoice_number == GROUP_TN
    assert group.invoice_date is not None
    assert db.get(models.Transaction, doc_id) is not None, "документ группы снесён"
    assert _group_doc(db, group_id) is not None
    for card in cards:
        assert db.get(models.Card, card.id).status == "Закрыто"


def test_annul_after_forbidden_delete_unwinds_group(client, manager, admin, db,
                                                     make_card):
    """После запрещённого удаления группу можно разматывать штатной отменой."""
    _, mh = manager
    _, ah = admin
    group_id, cards, doc_id = _mk_issued_group(client, db, make_card, mh)

    assert client.delete(f"/payments/transactions/{doc_id}", headers=ah).status_code == 409

    r = client.post(f"/writeoffs/groups/{group_id}/annul", headers=ah)
    assert r.status_code == 200, r.text
    assert r.json()["written_off"] is False

    _reload(db)
    group = db.get(models.WriteoffGroup, group_id)
    assert group.written_off is False, "группа осталась выписанной"
    assert group.invoice_number is None
    assert db.get(models.Transaction, doc_id) is None
    for card in cards:
        assert db.get(models.Card, card.id).status != "Закрыто"


def test_orphan_group_document_can_still_be_deleted(client, manager, admin, db,
                                                     make_card):
    """«Осиротевший» документ группы (written_off уже снят) общей ручкой сносится.

    Этот путь использует фронт для уборки осиротевшей записи (shell-v2-board.js,
    фолбэк «одиночный документ группы БЕЗ written_off»), и на состояние
    «выписана» группы он не влияет — запрет его бы не ломал.
    """
    _, mh = manager
    _, ah = admin
    group_id, cards, doc_id = _mk_issued_group(client, db, make_card, mh)

    _reload(db)
    group = db.get(models.WriteoffGroup, group_id)
    group.written_off = False
    db.commit()

    r = client.delete(f"/payments/transactions/{doc_id}", headers=ah)
    assert r.status_code == 200, r.text

    _reload(db)
    assert db.get(models.Transaction, doc_id) is None
    assert db.get(models.WriteoffGroup, group_id).written_off is False


# ---------------------------------------------------------------------------
# 2. Удалённая (в корзине) сделка в группу не идёт
# ---------------------------------------------------------------------------

def test_create_group_rejects_deleted_card(client, manager, db, make_card):
    """Создание группы с удалённой сделкой — 400, группа не создаётся."""
    _, mh = manager
    alive = make_card(title="Живая", total_amount=100.0, status="Сборка",
                      store_location=STORE)
    trash = make_card(title="В корзине", total_amount=200.0, status="Сборка",
                      store_location=STORE, is_deleted=True)

    r = client.post("/writeoffs/groups/", headers=mh,
                    json={"card_ids": [alive.id, trash.id], "name": "Группа"})
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert "удалена" in detail, detail
    assert "групповую накладную" in detail, detail

    _reload(db)
    assert db.get(models.Card, trash.id).writeoff_group_id is None
    assert db.query(models.WriteoffGroup).count() == 0


def test_add_deleted_card_to_group_rejected(client, manager, db, make_card):
    """Добавление удалённой сделки в существующую группу — 400."""
    _, mh = manager
    group_id, _cards = _mk_group(client, db, make_card, mh)
    trash = make_card(title="В корзине", total_amount=50.0, status="Сборка",
                      store_location=STORE, is_deleted=True)

    r = client.post(f"/writeoffs/groups/{group_id}/cards/{trash.id}", headers=mh)
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert "удалена" in detail, detail
    assert "групповую накладную" in detail, detail

    _reload(db)
    assert db.get(models.Card, trash.id).writeoff_group_id is None
    group = db.get(models.WriteoffGroup, group_id)
    assert len(group.cards) == 2, "состав группы не изменился"


# ---------------------------------------------------------------------------
# 3. Списание со склада: writer slot и пустой реестр
# ---------------------------------------------------------------------------

def test_execute_without_registry_rows_rejected(client, manager, db, make_card):
    """Пустой реестр по сделке — 400, сделка не закрывается.

    Раньше статус «Закрыто» ставился ВСЕГДА: сумма сделки пропадала из
    «Реестра оплат», а списать было нечего.
    """
    _, mh = manager
    card = make_card(title="Без реестра", total_amount=100.0, status="На списание")

    r = client.post(f"/writeoffs/{card.id}/execute", headers=mh)
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert "нечего списывать" in detail, detail

    _reload(db)
    fresh = db.get(models.Card, card.id)
    assert fresh.status != "Закрыто", "сделка закрыта без записей реестра"
    assert fresh.status == "На списание"
    assert db.query(models.ActivityLog).filter(
        models.ActivityLog.card_id == card.id).count() == 0
    # Остаток сам не заводим: это меняет учётную модель, решение за владельцем.
    assert db.query(models.Transaction).filter(
        models.Transaction.card_id == card.id).count() == 0


def test_execute_takes_writer_slot(manager, db, make_card, monkeypatch):
    """«Списать» берёт writer slot: при занятой базе — 503, а не гонка.

    Проверка та же, что у группового списания (tests/test_group_concurrency.py):
    реальная блокировка SQLite (BEGIN IMMEDIATE) плюс короткий busy_timeout.
    Без слота запрос прошёл бы мимо блокировки и записал деньги по устаревшим
    строкам реестра.

    Плюс прямая проверка: слот берёт именно эта ручка (spy на
    reserve_model_rows) — только по коду ответа гонка не отличима от
    блокировки на самой записи флагов.
    """
    import main
    import routers.writeoffs_router as writeoffs_router

    _, headers = manager
    card = make_card(title="Списание", total_amount=100.0, status="На списание")

    calls = []
    real_reserve = writeoffs_router.reserve_model_rows

    def spy(session, model, row_ids, **kwargs):
        calls.append((model, tuple(row_ids)))
        return real_reserve(session, model, row_ids, **kwargs)

    monkeypatch.setattr(writeoffs_router, "reserve_model_rows", spy)

    def set_short_busy_timeout(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA busy_timeout=50")
        cursor.close()

    event.listen(database.engine, "connect", set_short_busy_timeout)
    database.engine.dispose()
    locker = database.engine.raw_connection()
    try:
        locker.execute("BEGIN IMMEDIATE")
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(
                _request, "POST", f"/writeoffs/{card.id}/execute", headers,
            )
            response = future.result(timeout=20)
    finally:
        locker.rollback()
        locker.close()
        event.remove(database.engine, "connect", set_short_busy_timeout)
        database.engine.dispose()

    assert calls, "писательский слот не взят"
    assert calls[0][0] is models.Card, calls
    assert calls[0][1] == (card.id,), calls

    assert response.status_code == 503, response.text
    assert response.headers.get("Retry-After") == "1"

    db.expire_all()
    assert db.get(models.Card, card.id).status == "На списание", \
        "списание прошло мимо занятой базы"


def _request(method, path, headers, json=None):
    import main

    with TestClient(main.app, raise_server_exceptions=False) as client:
        return client.request(method, path, headers=headers, json=json)


# ---------------------------------------------------------------------------
# 4. Отмена накладной пересчитывает агрегат группы
# ---------------------------------------------------------------------------

def _group_with_single_invoice(client, db, make_card, headers):
    """Группа, у карточки которой до группировки выписана одиночная накладная.

    Остаток карточки А = 1000 − 400 = 600, карточки Б — 200, итог группы 800.
    """
    a = make_card(title="А", total_amount=1000.0, status="Сборка", store_location=STORE)
    b = make_card(title="Б", total_amount=200.0, status="Сборка", store_location=STORE)
    invoice = client.post(f"/payments/cards/{a.id}/issue-invoice", headers=headers,
                           json={"invoice_number": SINGLE_TN, "amount": 400.0,
                                 "invoice_date": "2026-11-18", "store_location": STORE})
    assert invoice.status_code == 200, invoice.text

    response = client.post("/writeoffs/groups/", headers=headers,
                            json={"card_ids": [a.id, b.id], "name": "Группа"})
    assert response.status_code == 200, response.text
    group_id = response.json()["id"]

    _reload(db)
    assert round(float(db.get(models.WriteoffGroup, group_id).total_amount), 2) == 800.0
    return group_id, a, b, invoice.json()["invoice_id"]


def test_group_total_recomputed_after_invoice_cancelled(client, manager, admin, db,
                                                         make_card):
    """Отмена накладной карточки группы пересчитывает итог группы.

    Удаление документа из «Документов» сносит накладную целиком (часть +
    копию), сумма возвращается в остаток карточки — итог группы обязан
    стать 1000 + 200 = 1200, а не остаться прежними 800.
    """
    _, mh = manager
    _, ah = admin
    group_id, a, b, _invoice_id = _group_with_single_invoice(client, db, make_card, mh)

    doc = db.query(models.Transaction).filter(
        models.Transaction.invoice_number == SINGLE_TN,
        models.Transaction.is_document == True,  # noqa: E712
    ).first()
    assert doc is not None, "предусловие: копия накладной в «Документах» есть"

    r = client.delete(f"/payments/transactions/{doc.id}", headers=ah)
    assert r.status_code == 200, r.text

    _reload(db)
    assert round(float(db.get(models.WriteoffGroup, group_id).total_amount), 2) == 1200.0, \
        "итог группы не пересчитан после отмены накладной"
    assert round(float(db.get(models.Card, a.id).total_amount or 0), 2) == 1000.0


def test_group_total_kept_after_group_annul(client, manager, admin, db, make_card):
    """Отмена ГРУППОВОЙ накладной тоже оставляет итог группы согласованным.

    Итог группы = Σ остатков её карточек; после разматки групповой накладной
    остатки возвращаются, значит и агрегат должен совпадать с ними.
    """
    _, mh = manager
    _, ah = admin
    group_id, cards = _mk_group(client, db, make_card, mh)
    a, b = cards

    issued = client.post(f"/writeoffs/groups/{group_id}/issue-invoice", headers=mh,
                          json={"invoice_number": GROUP_TN})
    assert issued.status_code == 200, issued.text

    r = client.post(f"/writeoffs/groups/{group_id}/annul", headers=ah)
    assert r.status_code == 200, r.text

    _reload(db)
    group = db.get(models.WriteoffGroup, group_id)
    expected = round(sum(
        float(db.get(models.Card, card.id).total_amount or 0) for card in (a, b)
    ), 2)
    assert round(float(group.total_amount), 2) == expected, \
        "итог группы разошёлся с остатками её карточек"
