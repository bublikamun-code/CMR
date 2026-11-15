"""Тесты SSE-потока изменений (routers/events_router.py).

Поток решает жалобу «изменения появляются только после обновления страницы
у других пользователей»: пока соединение открыто, любая запись в tenant-БД
(из любого воркера/процесса) должна приводить к событию change у клиента.

Сам поток бесконечен по дизайну, и TestClient не умеет чисто закрывать
StreamResponse посередине — поэтому живой поток здесь проверяется на
укороченном лимите (monkeypatch MAX_STREAM_SECONDS): генератор завершается
сам, GET дочитывает тело до конца. Полный цикл «запись → событие change»
принимается живой проверкой на стенде.
"""
import models
import database
import routers.events_router as events_router
from routers.events_router import read_data_version


def test_events_requires_auth(client):
    """Без токена и без cookie поток не открывается."""
    response = client.get("/events")
    assert response.status_code == 401


def test_data_version_changes_on_write(db):
    """PRAGMA data_version видит запись из другого соединения — на этом
    держится весь механизм: поток читает прагму, а пишут роутеры своими
    сессиями. Читаем так же, как поток: с одного выделенного соединения,
    пока писатель коммитит со своего."""
    with database.engine.connect() as reader:
        before = read_data_version(reader)
        db.add(models.User(
            username="ver_user",
            hashed_password="not-a-real-hash",
            role="manager",
            tenant_id=101,
        ))
        db.commit()
        after = read_data_version(reader)
    assert after != before


def test_events_stream_hello_and_bye(client, make_user, monkeypatch):
    """Живой поток: text/event-stream, приветствие сразу, вежливое
    завершение по лимиту жизни (клиент пере-подключится сам)."""
    monkeypatch.setattr(events_router, "POLL_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(events_router, "MAX_STREAM_SECONDS", 0.2)
    _, headers = make_user("admin")
    response = client.get("/events", headers=headers)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers.get("x-accel-buffering") == "no"
    body = response.text
    assert "event: hello" in body
    assert "event: bye" in body
