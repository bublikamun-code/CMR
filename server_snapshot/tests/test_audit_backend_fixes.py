"""Регрессы по аудиту бэка 27.12.2026 — четыре дефекта.

Что закрыто здесь:

1. ``POST /kanban/cards`` со статусом «Сборка» не создавал запись-остаток
   в реестре оплат: сделка, минуя корзину, была невидима для списания.
2. ``DELETE /clients/{id}`` каскадом стирал кассу клиента (client_payments),
   а ``paid_amount`` его сделок оставался — деньги пропали молча.
3. ``POST /checklists/{id}/invoice`` удалял прежний счёт ДО записи нового:
   сбой записи оставлял сделку вообще без счёта.
4. ``GET /kanban/export/csv`` писал значения из БД как есть — ячейка,
   начинающаяся с «=», «+», «-» или «@», выполнялась в Excel как формула.

Файлы-источники правок: routers/kanban_router.py, routers/clients_router.py,
routers/card_details_router.py.
"""
import csv
import io
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

import models
import routers.card_details_router as card_router
from conftest import DEFAULT_TEST_TENANT_ID

# Минимальное валидное содержимое PDF: _validate_upload_content смотрит
# первые 16 байт, поэтому хватает заголовка формата.
PDF_BYTES = b"%PDF-1.4\n% schet\n%%EOF\n"


# ---------------------------------------------------------------------------
# 1. Сделка, созданная сразу в «Сборке», попадает в реестр оплат
# ---------------------------------------------------------------------------

def _remainders(db, card_id):
    """Записи реестра (не документы) по сделке."""
    return (db.query(models.Transaction)
            .filter(models.Transaction.card_id == card_id,
                    models.Transaction.is_document == False)  # noqa: E712
            .all())


def test_card_created_in_assembly_gets_registry_remainder(client, manager, db):
    """Создание сделки сразу в «Сборке» даёт запись-остаток в реестре оплат.

    До правки запись создавали только PATCH статуса и кнопка «В Сборку»:
    сделка, созданная сразу в «Сборке», оставалась без остатка и по ней
    было невозможно списание.
    """
    _, headers = manager
    r = client.post("/kanban/cards", headers=headers, json={
        "title": "Сделка сразу в сборке",
        "status": "Сборка",
        "total_amount": 1500.0,
    })
    assert r.status_code == 200, r.text
    card_id = r.json()["id"]

    db.expire_all()
    rows = _remainders(db, card_id)
    assert len(rows) == 1, "в реестре должна появиться запись-остаток сделки"
    assert float(rows[0].amount) == pytest.approx(1500.0, abs=0.01)
    assert rows[0].company_name == "Сделка сразу в сборке"


def test_registry_remainder_is_not_duplicated_by_status_change(client, manager, db):
    """Повторный заход в «Сборку» не плодит вторую запись остатка."""
    _, headers = manager
    r = client.post("/kanban/cards", headers=headers, json={
        "title": "Сделка сразу в сборке",
        "status": "Сборка",
        "total_amount": 1500.0,
    })
    card_id = r.json()["id"]

    moved = client.patch(f"/kanban/cards/{card_id}/status", headers=headers,
                         json={"status": "В работе"})
    assert moved.status_code == 200, moved.text
    back = client.patch(f"/kanban/cards/{card_id}/status", headers=headers,
                        json={"status": "Сборка"})
    assert back.status_code == 200, back.text

    db.expire_all()
    assert len(_remainders(db, card_id)) == 1, "остаток должен остаться один"


def test_registry_remainder_of_new_card_belongs_to_card_tenant(client, db,
                                                                two_tenant_users):
    """Запись остатка живёт в tenant той же сделки."""
    headers = two_tenant_users["second_headers"]
    r = client.post("/kanban/cards", headers=headers, json={
        "title": "Сделка второго tenant",
        "status": "Сборка",
        "total_amount": 800.0,
    })
    assert r.status_code == 200, r.text
    card_id = r.json()["id"]

    db.expire_all()
    rows = _remainders(db, card_id)
    assert len(rows) == 1
    assert rows[0].tenant_id == two_tenant_users["second_tenant_id"]


def test_card_without_amount_in_assembly_gets_no_remainder(client, manager, db):
    """Правило сохранено: сделка без суммы в реестр не попадает."""
    _, headers = manager
    r = client.post("/kanban/cards", headers=headers, json={
        "title": "Сделка без суммы",
        "status": "Сборка",
        "total_amount": 0.0,
    })
    assert r.status_code == 200, r.text

    db.expire_all()
    assert _remainders(db, r.json()["id"]) == []


# ---------------------------------------------------------------------------
# 2. Удаление клиента с кассой запрещено (деньги не пропадают молча)
# ---------------------------------------------------------------------------

def _make_client(db, name="Клиент с кассой"):
    c = models.Client(name=name, tenant_id=DEFAULT_TEST_TENANT_ID)
    db.add(c)
    db.commit()
    db.refresh(c)
    return c


def test_delete_client_with_cash_is_forbidden(client, admin, db):
    """У клиента с приходом удаление — 409: деньги не пропадают молча."""
    _, headers = admin
    cl = _make_client(db)
    client_id = cl.id
    pay = client.post(f"/clients/{client_id}/payments", headers=headers,
                      json={"amount": 250.0})
    assert pay.status_code == 200, pay.text

    r = client.delete(f"/clients/{client_id}", headers=headers)
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert "касс" in detail.lower(), "пользователь должен понять причину"

    # Ни клиент, ни его приход не пропали.
    db.expire_all()
    assert db.query(models.Client).filter(
        models.Client.id == client_id).first() is not None
    assert db.query(models.ClientPayment).filter(
        models.ClientPayment.client_id == client_id).count() == 1


def test_delete_client_with_refunded_cash_is_forbidden(client, admin, db):
    """Даже нулевой остаток при наличии движений по кассе — 409.

    История приходов и возвратов — тоже деньги: стереть её молча нельзя,
    поэтому администратор сначала разбирается с кассой.
    """
    _, headers = admin
    cl = _make_client(db)
    client_id = cl.id
    pay = client.post(f"/clients/{client_id}/payments", headers=headers,
                      json={"amount": 300.0}).json()
    ref = client.post(f"/clients/{client_id}/payments/{pay['id']}/refund",
                      headers=headers, json={"amount": 300.0})
    assert ref.status_code == 200, ref.text

    r = client.delete(f"/clients/{client_id}", headers=headers)
    assert r.status_code == 409, r.text
    db.expire_all()
    assert db.query(models.Client).filter(
        models.Client.id == client_id).first() is not None


def test_delete_client_without_cash_still_works(client, admin, db):
    """Клиент без движений по кассе удаляется как раньше."""
    _, headers = admin
    cl = _make_client(db, name="Клиент без кассы")
    client_id = cl.id

    r = client.delete(f"/clients/{client_id}", headers=headers)
    assert r.status_code == 200, r.text
    db.expire_all()
    assert db.query(models.Client).filter(
        models.Client.id == client_id).first() is None


def test_delete_client_with_cash_keeps_paid_amount_of_cards(client, admin, db,
                                                              make_card):
    """Сделка клиента не теряет оплаченную сумму при запрете удаления."""
    _, headers = admin
    cl = _make_client(db)
    client_id = cl.id
    card = make_card(title="Сделка клиента", client_id=client_id,
                     total_amount=1000.0, paid_amount=400.0,
                     payment_status="Частично")
    card_id = card.id
    client.post(f"/clients/{client_id}/payments", headers=headers,
                json={"amount": 400.0})

    r = client.delete(f"/clients/{client_id}", headers=headers)
    assert r.status_code == 409, r.text

    db.expire_all()
    stored = db.query(models.Card).filter(models.Card.id == card_id).first()
    assert stored is not None
    assert float(stored.paid_amount) == pytest.approx(400.0)


# ---------------------------------------------------------------------------
# 3. Загрузка счёта в чек-лист: новый файл пишется ДО удаления прежнего
# ---------------------------------------------------------------------------

@pytest.fixture
def uploads_dir(tmp_path, monkeypatch):
    """Изолированный каталог загрузок вместо боевого."""
    directory = tmp_path / "uploads"
    directory.mkdir()
    monkeypatch.setattr(card_router, "UPLOAD_DIR", str(directory))
    return directory


@pytest.fixture
def make_checklist(db, make_card):
    def _factory(card=None, **kw):
        card = card if card is not None else make_card()
        defaults = {"company_name": "Поставщик", "amount": 0.0}
        defaults.update(kw)
        item = models.CardChecklist(card_id=card.id, **defaults)
        db.add(item)
        db.commit()
        db.refresh(item)
        return item
    return _factory


def _pdf(name="schet.pdf", content=PDF_BYTES):
    return {"file": (name, content, "application/pdf")}


def test_invoice_reupload_keeps_new_file_and_removes_old(client, manager, db,
                                                          make_checklist,
                                                          uploads_dir):
    """Успешный порядок: новый файл записан, в БД он, старый — удалён."""
    _, headers = manager
    item = make_checklist()

    first = client.post(f"/checklists/{item.id}/invoice", headers=headers,
                        files=_pdf("schet-1.pdf"))
    assert first.status_code == 200, first.text
    first_path = Path(first.json()["invoice_file_path"])

    second = client.post(f"/checklists/{item.id}/invoice", headers=headers,
                         files=_pdf("schet-2.pdf"))
    assert second.status_code == 200, second.text
    second_path = Path(second.json()["invoice_file_path"])

    assert second_path.exists(), "новый счёт должен лежать на диске"
    assert not first_path.exists(), "прежний счёт убирается после записи нового"
    db.expire_all()
    stored = db.get(models.CardChecklist, item.id)
    assert stored.invoice_file_path == str(second_path)
    assert stored.invoice_file_name == "schet-2.pdf"


def test_invoice_upload_failure_keeps_previous_file(client, manager, db,
                                                     make_checklist,
                                                     uploads_dir, monkeypatch):
    """Сбой записи нового файла не стирает прежний счёт.

    До правки старый файл удалялся первым, поэтому сбой (диск) оставлял
    пункт чек-листа вообще без счёта, а в БД — ссылку на удалённый файл.
    """
    _, headers = manager
    item = make_checklist()

    first = client.post(f"/checklists/{item.id}/invoice", headers=headers,
                        files=_pdf("schet-1.pdf"))
    assert first.status_code == 200, first.text
    first_path = Path(first.json()["invoice_file_path"])
    assert first_path.exists()

    class _BoomPath:
        """Замена Path: запись файла падает как при переполненном диске."""

        def __init__(self, *args, **kwargs):
            pass

        def open(self, *args, **kwargs):
            raise OSError("нет места на диске")

    monkeypatch.setattr(card_router, "Path", _BoomPath)

    r = client.post(f"/checklists/{item.id}/invoice", headers=headers,
                    files=_pdf("schet-2.pdf"))
    # Необработанная ошибка пишется приложением в лог и отдаётся как 500.
    assert r.status_code == 500, r.text

    # Прежний счёт на месте — и на диске, и в БД.
    assert first_path.exists(), "прежний счёт не должен пропасть при сбое"
    assert first_path.read_bytes() == PDF_BYTES
    db.expire_all()
    stored = db.get(models.CardChecklist, item.id)
    assert stored.invoice_file_path == str(first_path)
    assert stored.invoice_file_name == "schet-1.pdf"
    # Огрызка нового файла не осталась мусором.
    assert [p.name for p in uploads_dir.iterdir()] == [first_path.name]


def test_invoice_commit_failure_keeps_previous_file(client, manager, db,
                                                    make_checklist,
                                                    uploads_dir, monkeypatch):
    """Сбой записи в БД откатывается, прежний счёт остаётся целым."""
    _, headers = manager
    item = make_checklist()

    first = client.post(f"/checklists/{item.id}/invoice", headers=headers,
                        files=_pdf("schet-1.pdf"))
    assert first.status_code == 200, first.text
    first_path = Path(first.json()["invoice_file_path"])

    def _boom_commit(self):
        raise RuntimeError("БД недоступна")

    monkeypatch.setattr(Session, "commit", _boom_commit)

    r = client.post(f"/checklists/{item.id}/invoice", headers=headers,
                    files=_pdf("schet-2.pdf"))
    assert r.status_code == 500, r.text

    assert first_path.exists(), "прежний счёт не должен пропасть при сбое БД"
    db.expire_all()
    stored = db.get(models.CardChecklist, item.id)
    assert stored.invoice_file_path == str(first_path)
    assert [p.name for p in uploads_dir.iterdir()] == [first_path.name]


# ---------------------------------------------------------------------------
# 4. Формульная инъекция в CSV-выгрузке доски
# ---------------------------------------------------------------------------

def _csv_rows(text):
    return list(csv.reader(io.StringIO(text), delimiter=";"))


HEADER = ["ID", "Название", "Статус", "Сумма", "Клиент", "Приоритет",
          "Дата создания", "Описание"]


def test_export_csv_escapes_formula_lead(client, manager, db, make_card):
    """Ячейка, начинающаяся с «=», «+», «-» или «@», экранируется апострофом."""
    _, headers = manager
    client_row = models.Client(name="=HYPERLINK(\"http://evil\",\"клик\")",
                              tenant_id=DEFAULT_TEST_TENANT_ID)
    db.add(client_row)
    db.commit()
    db.refresh(client_row)

    make_card(title="=1+1", client_id=client_row.id,
              description="@SUM(1+1)", priority=1)

    r = client.get("/kanban/export/csv", headers=headers)
    assert r.status_code == 200, r.text
    rows = _csv_rows(r.text)
    assert rows[0] == HEADER
    by_header = dict(zip(HEADER, rows[1]))

    assert by_header["Название"] == "'=1+1", "формула в названии должна быть экранирована"
    assert by_header["Клиент"].startswith("'=HYPERLINK"), "формула в клиенте должна быть экранирована"
    assert by_header["Описание"] == "'@SUM(1+1)"


def test_export_csv_keeps_ordinary_values_intact(client, manager, make_card):
    """Обычные значения не меняются: экранируется только опасный ведущий символ."""
    _, headers = manager
    make_card(title="Люстра в гостиную", status="В работе", total_amount=1234.56,
              description="обычное описание")

    r = client.get("/kanban/export/csv", headers=headers)
    assert r.status_code == 200, r.text
    by_header = dict(zip(HEADER, _csv_rows(r.text)[1]))

    assert by_header["Название"] == "Люстра в гостиную"
    assert by_header["Статус"] == "В работе"
    assert by_header["Описание"] == "обычное описание"
    assert float(by_header["Сумма"]) == pytest.approx(1234.56, abs=0.01)
