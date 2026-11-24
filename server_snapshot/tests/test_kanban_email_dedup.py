"""Ключ дедупликации импорта почты переживает удаление сделки навсегда.

Находка: ``DELETE /kanban/cards/{id}/permanent`` удалял ВСЮ ленту карточки,
включая строку «Импорт почты», в которой хранится ключ дедупликации
(``ActivityLog.email_message_id``, миграция 0019). После удаления сделки тот
же Message-ID снова считался «не импортированным» — и следующий прогон синка
создавал вторую карточку из того же письма.

Теперь строки импорта при permanent-delete остаются: привязка к сделке
обнуляется (card_id → NULL), а сам Message-ID продолжает защищать от дубля
(частичный уникальный индекс ux_activity_log_email_message_id).

Сеть не используется: IMAP мокается.
"""
from email.message import EmailMessage

import pytest

import models
import routers.email_parser_router as epr

DEFAULT_TEST_TENANT_ID = 101
MESSAGE_ID = "<dedup-letter@example.com>"


class _FakeImap:
    """Отдаёт заранее заданные письма."""

    def __init__(self, messages):
        self._messages = list(messages)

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
        return "BYE", [b""]


def _mail(message_id=MESSAGE_ID):
    message = EmailMessage()
    message["Subject"] = "Письмо с дедупликацией"
    message["From"] = "sender@example.com"
    message["To"] = "sale@example.com"
    message["Message-ID"] = message_id
    message.set_content("Нужна люстра в гостиную.")
    return message.as_bytes()


@pytest.fixture
def imap_stub(monkeypatch):
    monkeypatch.setenv("CRM_SMTP_PASSWORD", "test-password")
    monkeypatch.delenv("CRM_LEGACY_TENANT_ID", raising=False)
    monkeypatch.setattr(epr, "save_settings", lambda settings, tenant_id, **kw: None)

    def _factory(messages):
        client = _FakeImap(messages)
        monkeypatch.setattr(epr.imaplib, "IMAP4_SSL", lambda *a, **kw: client)
        return client

    return _factory


def _settings():
    return {
        "email": "sale@example.com",
        "password": "",
        "imap_server": "imap.example.com",
        "target_status": "Новый запрос",
    }


def _import_logs(db):
    return db.query(models.ActivityLog).filter(
        models.ActivityLog.action == epr.IMPORT_LOG_ACTION
    ).all()


def test_permanent_delete_keeps_email_dedup_key(client, admin, db, imap_stub):
    """После удаления сделки ключ импорта жив, а сделка удалена."""
    imap_stub([_mail()])
    result = epr._sync_tenant_emails(DEFAULT_TEST_TENANT_ID, _settings(), db)
    assert result["count"] == 1, result

    db.expire_all()
    card = db.query(models.Card).one()
    card_id = card.id
    _, headers = admin

    response = client.delete(f"/kanban/cards/{card_id}/permanent", headers=headers)

    assert response.status_code == 200, response.text
    db.expire_all()
    assert db.query(models.Card).filter(models.Card.id == card_id).count() == 0
    logs = _import_logs(db)
    assert len(logs) == 1, "ключ дедупликации удалён вместе со сделкой"
    assert logs[0].card_id is None, "строка импорта осталась привязана к удалённой сделке"
    assert logs[0].email_message_id == "dedup-letter@example.com"


def test_sync_after_permanent_delete_does_not_duplicate_card(client, admin, db, imap_stub):
    """Тот же Message-ID после удаления сделки не создаёт вторую карточку."""
    imap_stub([_mail()])
    result = epr._sync_tenant_emails(DEFAULT_TEST_TENANT_ID, _settings(), db)
    assert result["count"] == 1, result

    db.expire_all()
    card = db.query(models.Card).one()
    card_id = card.id
    _, headers = admin
    assert client.delete(
        f"/kanban/cards/{card_id}/permanent", headers=headers
    ).status_code == 200

    # Второй прогон синка на то же письмо.
    second = epr._sync_tenant_emails(DEFAULT_TEST_TENANT_ID, _settings(), db)
    assert second["count"] == 0, second
    db.expire_all()
    assert db.query(models.Card).count() == 0, "создана вторая карточка из того же письма"
    assert len(_import_logs(db)) == 1


def test_permanent_delete_removes_ordinary_log_rows(client, admin, db, make_card):
    """Обычные строки ленты (без ключа импорта) удаляются как раньше."""
    card = make_card(title="Сделка без импорта")
    db.add(models.ActivityLog(
        action="Комментарий", card_id=card.id, details="Просто комментарий",
        tenant_id=card.tenant_id,
    ))
    db.commit()
    _, headers = admin

    response = client.delete(f"/kanban/cards/{card.id}/permanent", headers=headers)

    assert response.status_code == 200, response.text
    db.expire_all()
    remaining = db.query(models.ActivityLog).filter(
        models.ActivityLog.action == "Комментарий"
    ).all()
    assert remaining == [], "обычная лента карточки должна быть удалена"
