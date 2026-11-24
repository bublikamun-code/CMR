"""Статус импортируемых писем (target_status) должен быть из списка сделок.

Находка: POST /email-parser/settings принимал ЛЮБУЮ строку в target_status, а
импорт создавал карточки с этим статусом. Статусы вне schemas.CARD_STATUSES
не попадают ни на одну доску канабана (см. schemas.py:383 — набор, из
которого собраны доски и фильтры реестра оплат), то есть сделка есть, а её
не видно: карточка «теряется» без единого следа.

Теперь:
  * POST /email-parser/settings → 400 с перечислением допустимых статусов,
    и в настройки ничего не пишется;
  * синк с испорченным статусом в настройках → явная ошибка и ноль писем,
    а не карточки в никуда (защита импорта);
  * прямой вызов импорта с чужим статусом → отказ, карточка не создаётся.

Сеть не используется: IMAP мокается (см. _FakeImap ниже).
"""
import json
from email.message import EmailMessage

import pytest

import models
import routers.email_parser_router as epr

DEFAULT_TEST_TENANT_ID = 101


# --- окружение настроек ---------------------------------------------------


def _use_temp_email_data(monkeypatch, tmp_path):
    """Настройки почты пишем во временный каталог, а не в общий тестовый."""
    monkeypatch.setenv("CRM_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("database.DATA_DIR", str(tmp_path))


def _settings_path(tmp_path, user):
    return tmp_path / "tenants" / f"email_settings_{user.tenant_id}.json"


# --- мини-mock IMAP -------------------------------------------------------


class _FakeImap:
    """Отдаёт заранее заданные письма и считает, к нему вообще ходили."""

    def __init__(self, messages):
        self._messages = list(messages)
        self.logged_out = False

    def login(self, email_addr, password):
        return "OK", [b""]

    def select(self, mailbox):
        return "OK", [str(len(self._messages)).encode()]

    def search(self, charset, criteria):
        ids = b" ".join(str(i + 1).encode() for i in range(len(self._messages)))
        return "OK", [ids]

    def fetch(self, message_id, query):
        return "OK", [(message_id, self._messages[int(message_id) - 1])]

    def store(self, message_id, command, flags):
        return "OK", [b""]

    def logout(self):
        self.logged_out = True
        return "BYE", [b""]


def _mail(subject="Тестовое письмо", message_id="<letter-1@example.com>"):
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = "sender@example.com"
    message["To"] = "sale@example.com"
    message["Message-ID"] = message_id
    message.set_content("Нужна люстра в гостиную.")
    return message.as_bytes()


@pytest.fixture
def imap_stub(monkeypatch):
    """Подменить IMAP и заглушку сохранения last_sync."""
    monkeypatch.setenv("CRM_SMTP_PASSWORD", "test-password")
    monkeypatch.delenv("CRM_LEGACY_TENANT_ID", raising=False)
    monkeypatch.setattr(epr, "save_settings", lambda settings, tenant_id, **kw: None)
    created = []

    def _factory(messages):
        client = _FakeImap(messages)
        created.append(client)
        monkeypatch.setattr(epr.imaplib, "IMAP4_SSL", lambda *a, **kw: client)
        return client

    return _factory


# --- 1. Сохранение настроек ----------------------------------------------


def test_settings_reject_unknown_target_status(client, admin, monkeypatch, tmp_path):
    """Статус вне списка — 400, и в настройках ничего не меняется."""
    _use_temp_email_data(monkeypatch, tmp_path)
    user, headers = admin
    payload = {
        "email": "mailbox@example.test",
        "password": "Пароль123!",
        "imap_server": "imap.example.test",
        "target_status": "Нет такого статуса",
    }

    response = client.post("/email-parser/settings", headers=headers, json=payload)

    assert response.status_code == 400, response.text
    detail = response.json()["detail"]
    assert "Недопустимый статус сделки" in detail, detail
    # В ответе перечислены допустимые статусы — оператор видит, что выбрать.
    for status in ("Новый запрос", "Ждет оплаты", "Закрыто"):
        assert status in detail, detail
    # Настройки не записаны: невалидный статус не должен попасть в файл.
    assert not _settings_path(tmp_path, user).exists()


def test_settings_accept_known_target_status(client, admin, monkeypatch, tmp_path):
    """Статус из списка сохраняется как есть."""
    _use_temp_email_data(monkeypatch, tmp_path)
    user, headers = admin
    payload = {
        "email": "mailbox@example.test",
        "password": "Пароль123!",
        "imap_server": "imap.example.test",
        "target_status": "Ждет оплаты",
    }

    response = client.post("/email-parser/settings", headers=headers, json=payload)

    assert response.status_code == 200, response.text
    saved = json.loads(
        _settings_path(tmp_path, user).read_text(encoding="utf-8")
    )
    assert saved["target_status"] == "Ждет оплаты", saved


def test_settings_reject_status_with_empty_string(client, admin, monkeypatch, tmp_path):
    """Пустой статус — тоже 400: импортировать некуда."""
    _use_temp_email_data(monkeypatch, tmp_path)
    _, headers = admin
    payload = {
        "email": "mailbox@example.test",
        "password": "Пароль123!",
        "imap_server": "imap.example.test",
        "target_status": "",
    }

    response = client.post("/email-parser/settings", headers=headers, json=payload)

    assert response.status_code == 400, response.text
    assert "Недопустимый статус сделки" in response.json()["detail"]


# --- 2. Защита импорта ----------------------------------------------------


def test_sync_with_invalid_target_status_imports_nothing(db, imap_stub):
    """Испорченный статус в настройках — явная ошибка, ни одной карточки."""
    client = imap_stub([_mail()])
    settings = {
        "email": "sale@example.com",
        "password": "",
        "imap_server": "imap.example.com",
        "target_status": "Статус из прошлой жизни",
    }

    result = epr._sync_tenant_emails(DEFAULT_TEST_TENANT_ID, settings, db)

    assert result["success"] is False, result
    assert "Недопустимый статус импортируемых писем" in result["error"], result
    assert result["count"] == 0, result
    db.expire_all()
    assert db.query(models.Card).count() == 0, "карточка со статусом вне списка"
    # До почты даже не дошли: статус проверяется до подключения.
    assert client.logged_out is False


def test_import_rejects_status_outside_list(db, imap_stub):
    """Прямой вызов импорта с чужим статусом карточку не создаёт."""
    imap_stub([_mail()])
    import email as email_module

    msg = email_module.message_from_bytes(_mail())

    with pytest.raises(ValueError) as exc:
        epr._import_email_message(
            db, msg, b"1", tenant_id=DEFAULT_TEST_TENANT_ID,
            target_status="Статус из прошлой жизни",
        )

    assert "Недопустимый статус сделки" in str(exc.value)
    db.expire_all()
    assert db.query(models.Card).count() == 0


def test_sync_with_valid_target_status_imports_card(db, imap_stub):
    """Контроль: со статусом из списка импорт работает как раньше."""
    imap_stub([_mail()])
    settings = {
        "email": "sale@example.com",
        "password": "",
        "imap_server": "imap.example.com",
        "target_status": "Новый запрос",
    }

    result = epr._sync_tenant_emails(DEFAULT_TEST_TENANT_ID, settings, db)

    assert result["success"] is True, result
    assert result["count"] == 1, result
    db.expire_all()
    card = db.query(models.Card).one()
    assert card.status == "Новый запрос", card.status
