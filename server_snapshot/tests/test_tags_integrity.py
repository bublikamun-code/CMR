"""Дублирующийся тег — 400, а не 500.

Находка: ``POST /tags`` проверял дубликат чтением («прочитали, не нашли») и
писал запись без обработки ``IntegrityError``. Уникальность имени обеспечивает
индекс (ix_tags_name на пару (tenant_id, name)), поэтому при гонке — два
одновременных запроса с одинаковым именем — ``commit()`` падал с
IntegrityError, наружу уходил 500, а UI показывал «ошибка сервера» вместо
понятного ответа. Плюс откат: сессия после IntegrityError остаётся в
pending-rollback, и следующий запрос в ней падает с PendingRollbackError.
"""
import pytest
from sqlalchemy import text

import models
import routers.tags_router as tags_router

DEFAULT_TEST_TENANT_ID = 101


class _BlindQuery:
    """Запрос, который ничего не находит — имитация гонки двух запросов."""

    def filter(self, *args, **kwargs):
        return self

    def first(self):
        return None


def _tags_name_is_unique(db) -> bool:
    """Есть ли в этой схеме уникальность имени тега (индекс или UNIQUE)."""
    for row in db.execute(text("PRAGMA index_list(tags)")).fetchall():
        if not row[2]:
            continue
        columns = [
            info[2] for info in
            db.execute(text(f"PRAGMA index_info('{row[1]}')")).fetchall()
        ]
        if "name" in columns:
            return True
    return False


def test_duplicate_tag_is_400(client, admin, db):
    """Дубль в том же tenant — понятный 400 (проверка до вставки)."""
    _, headers = admin
    assert client.post("/tags", headers=headers,
                       json={"name": "Срочный"}).status_code == 200

    response = client.post("/tags", headers=headers, json={"name": "Срочный"})

    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "Тег уже существует"


def test_duplicate_tag_race_is_400_not_500(client, admin, db, monkeypatch):
    """Гонка (дубликат появился после проверки) — 400, а не 500.

    Предпроверку в роутере ослебляем — так же выглядит гонка двух запросов:
    второй прочитал базу до того, как первый записал тег. Дальше решает
    индекс, а роутер должен перевести нарушение в 400 с откатом.
    """
    if not _tags_name_is_unique(db):
        pytest.skip("в этой схеме нет уникальности имени тега — гонку не воспроизвести")
    db.add(models.Tag(name="Гонка", tenant_id=DEFAULT_TEST_TENANT_ID))
    db.commit()
    _, headers = admin
    monkeypatch.setattr(
        tags_router, "tenant_query", lambda *a, **kw: _BlindQuery()
    )

    response = client.post("/tags", headers=headers, json={"name": "Гонка"})

    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "Тег с таким названием уже есть"
    db.expire_all()
    same_name = db.query(models.Tag).filter(
        models.Tag.name == "Гонка",
        models.Tag.tenant_id == DEFAULT_TEST_TENANT_ID,
    ).all()
    assert len(same_name) == 1, same_name


def test_session_usable_after_duplicate_tag(client, admin, db, monkeypatch):
    """После отказа сессия не осталась в pending-rollback."""
    if not _tags_name_is_unique(db):
        pytest.skip("в этой схеме нет уникальности имени тега — гонку не воспроизвести")
    db.add(models.Tag(name="Гонка2", tenant_id=DEFAULT_TEST_TENANT_ID))
    db.commit()
    _, headers = admin
    monkeypatch.setattr(
        tags_router, "tenant_query", lambda *a, **kw: _BlindQuery()
    )
    assert client.post("/tags", headers=headers,
                       json={"name": "Гонка2"}).status_code == 400
    monkeypatch.undo()

    # Следующий запрос в той же сессии проходит — откат сработал.
    assert client.post("/tags", headers=headers,
                       json={"name": "Свежий"}).status_code == 200


def test_new_tag_is_created(client, admin, db):
    """Контроль: обычное создание тега не сломано."""
    _, headers = admin

    response = client.post("/tags", headers=headers, json={"name": "Новый тег"})

    assert response.status_code == 200, response.text
    db.expire_all()
    tag = db.query(models.Tag).filter(
        models.Tag.name == "Новый тег",
        models.Tag.tenant_id == DEFAULT_TEST_TENANT_ID,
    ).one()
    assert tag.id == response.json()["id"]
