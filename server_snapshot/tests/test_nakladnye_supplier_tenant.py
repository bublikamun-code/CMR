"""Поставщик накладной должен принадлежать tenant'у.

Находка: ``supplier_id`` искался через tenant_query, но при отсутствии
поставщика (нет такого id или он из чужого tenant'а) сам id всё равно уходил
в INSERT — накладная ссылалась на чужого или несуществующего поставщика, и
в сверке с поставщиком такая строка потом не находилась.

Теперь — 404 «Поставщик не найден», как у чеклистов
(tests/test_checklists_api.py). Проверены все четыре точки: создание,
правка, приём ботом и правка ботом.
"""
import pytest

import models
import routers.nakladnye_router as nak_router

DEFAULT_TEST_TENANT_ID = 101


@pytest.fixture
def make_supplier(db):
    """Поставщик напрямую в ORM — справочник tenant-scoped."""

    def _factory(name="ООО «Ромашка»", tenant_id=DEFAULT_TEST_TENANT_ID):
        supplier = models.Supplier(name=name, tenant_id=tenant_id)
        db.add(supplier)
        db.commit()
        db.refresh(supplier)
        return supplier

    return _factory


def test_create_nakladnaya_with_unknown_supplier_is_404(client, manager, db):
    """Несуществующий поставщик — 404, а не запись с битым supplier_id."""
    _, headers = manager

    response = client.post("/nakladnye", headers=headers,
                           json={"supplier_id": 999999})

    assert response.status_code == 404, response.text
    assert response.json()["detail"] == "Поставщик не найден"
    db.expire_all()
    assert db.query(models.Nakladnaya).count() == 0


@pytest.mark.access
def test_create_nakladnaya_with_foreign_supplier_is_404(
        client, manager, db, two_tenant_users, make_supplier):
    """Поставщик чужого tenant — 404, и накладной не появляется."""
    foreign = make_supplier("Чужой поставщик",
                             tenant_id=two_tenant_users["second_tenant_id"])
    _, headers = manager

    response = client.post("/nakladnye", headers=headers,
                           json={"supplier_id": foreign.id})

    assert response.status_code == 404, response.text
    assert response.json()["detail"] == "Поставщик не найден"
    db.expire_all()
    assert db.query(models.Nakladnaya).count() == 0


def test_create_nakladnaya_with_own_supplier_fills_name(client, manager, db, make_supplier):
    """Свой поставщик принимается, а имя подставляется само."""
    supplier = make_supplier("ООО «Ромашка»")
    _, headers = manager

    response = client.post("/nakladnye", headers=headers,
                           json={"supplier_id": supplier.id})

    assert response.status_code == 200, response.text
    db.expire_all()
    nak = db.query(models.Nakladnaya).one()
    assert nak.supplier_id == supplier.id
    assert nak.supplier_name == "ООО «Ромашка»"


@pytest.mark.access
def test_update_nakladnaya_with_foreign_supplier_is_404(
        client, manager, db, two_tenant_users, make_supplier):
    """Правка накладной на чужого поставщика — 404, и поставщик не меняется."""
    own = make_supplier("Свой поставщик")
    foreign = make_supplier("Чужой поставщик",
                             tenant_id=two_tenant_users["second_tenant_id"])
    _, headers = manager
    created = client.post("/nakladnye", headers=headers,
                           json={"supplier_id": own.id})
    assert created.status_code == 200, created.text
    nak_id = created.json()["id"]

    response = client.patch(f"/nakladnye/{nak_id}", headers=headers,
                            json={"supplier_id": foreign.id})

    assert response.status_code == 404, response.text
    assert response.json()["detail"] == "Поставщик не найден"
    db.expire_all()
    nak = db.query(models.Nakladnaya).filter(models.Nakladnaya.id == nak_id).one()
    assert nak.supplier_id == own.id, "поставщик накладной изменился"


@pytest.mark.access
def test_bot_create_with_foreign_supplier_is_404(
        client, bot_headers, db, two_tenant_users, make_supplier, monkeypatch):
    """Бот тоже не примет накладную с чужим поставщиком."""
    foreign = make_supplier("Чужой поставщик",
                             tenant_id=two_tenant_users["second_tenant_id"])
    monkeypatch.setenv(nak_router.BOT_TENANT_ENV, str(DEFAULT_TEST_TENANT_ID))

    response = client.post("/nakladnye/bot/create", headers=bot_headers,
                           json={"supplier_id": foreign.id})

    assert response.status_code == 404, response.text
    assert response.json()["detail"] == "Поставщик не найден"
    db.expire_all()
    assert db.query(models.Nakladnaya).count() == 0


@pytest.mark.access
def test_bot_update_with_foreign_supplier_is_404(
        client, bot_headers, db, two_tenant_users, make_supplier, monkeypatch):
    """Правка ботом на чужого поставщика — 404, и поставщик не меняется."""
    own = make_supplier("Свой поставщик")
    foreign = make_supplier("Чужой поставщик",
                             tenant_id=two_tenant_users["second_tenant_id"])
    monkeypatch.setenv(nak_router.BOT_TENANT_ENV, str(DEFAULT_TEST_TENANT_ID))
    created = client.post("/nakladnye/bot/create", headers=bot_headers,
                           json={"supplier_id": own.id})
    assert created.status_code == 200, created.text
    nak_id = created.json()["id"]

    response = client.patch(f"/nakladnye/bot/{nak_id}", headers=bot_headers,
                            json={"supplier_id": foreign.id})

    assert response.status_code == 404, response.text
    db.expire_all()
    nak = db.query(models.Nakladnaya).filter(models.Nakladnaya.id == nak_id).one()
    assert nak.supplier_id == own.id
