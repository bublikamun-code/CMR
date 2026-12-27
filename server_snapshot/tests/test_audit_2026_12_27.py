"""Регрессии по итогам аудита 27.12.2026 (бэкенд, вне денежной логики).

Каждый тест закрывает одну конкретную находку аудита:

1. ``GET /tasks?status=…`` — неизвестный статус молча игнорировался, фильтр
   не срабатывал, а список отдавался весь. Теперь это явный 400.
2. Суперадмин не видел и не мог править вебхуки: выборка шла мимо
   tenant_query, а у суперадмина tenant_id = NULL. Tenant-policy прямо
   оставляет за суперадмином глобальную видимость — теперь выборка идёт
   через общий tenant_query.
3. Создание вебхука суперадмином давало невнятное «Tenant пользователя не
   настроен» — теперь объяснение, что вебхук принадлежит компании.
4. Связывание карточки письма переносило только тему: тело импортированного
   письма лежит в записи журнала «Импорт почты», а не в описании сделки.
"""
import json
import os

import pytest
from fastapi import HTTPException

import models


# ---------------------------------------------------------------------------
# 1. Фильтр задач по неизвестному статусу
# ---------------------------------------------------------------------------

@pytest.mark.access
def test_task_filter_with_unknown_status_is_400(client, manager):
    """Неизвестный статус — отказ со списком допустимых, а не тихий игнор."""
    _user, headers = manager

    response = client.get("/tasks", headers=headers, params={"status": "закрыта"})

    assert response.status_code == 400, response.text
    detail = response.json()["detail"]
    assert "закрыта" in detail, detail
    for allowed in ("todo", "in_work", "done"):
        assert allowed in detail, detail


@pytest.mark.access
def test_task_filter_with_known_status_still_works(client, manager):
    """Штатные статусы фильтруются как раньше — правка не сломала фильтр."""
    _user, headers = manager

    response = client.get("/tasks", headers=headers, params={"status": "done"})

    assert response.status_code == 200, response.text
    assert isinstance(response.json(), list)


# ---------------------------------------------------------------------------
# 2-3. Вебхуки и суперадмин
# ---------------------------------------------------------------------------

def _webhook(db, tenant_id, url="https://example.com/hook", events=None):
    hook = models.Webhook(
        url=url,
        secret=None,
        events=json.dumps(events or ["card.updated"]),
        tenant_id=tenant_id,
        is_active=True,
    )
    db.add(hook)
    db.commit()
    db.refresh(hook)
    return hook


@pytest.fixture
def global_admin(make_user):
    """Суперадмин своей компании.

    После миграции 0018 tenant_id у пользователя NOT NULL, поэтому суперадмин
    назначен в свой tenant — а глобальную видимость получает по РОЛИ
    (tenant_policy.has_global_scope). Именно это и проверяем: суперадмин
    должен видеть и править вебхуки чужой компании.
    """
    return make_user("superadmin", username="super_global")


@pytest.mark.access
def test_superadmin_sees_webhooks_of_all_tenants(
        client, db, global_admin, two_tenant_users):
    """Суперадмин видит вебхуки всех компаний (глобальная видимость по policy)."""
    _super_user, super_headers = global_admin
    foreign = _webhook(db, two_tenant_users["second_tenant_id"])

    response = client.get("/webhooks/", headers=super_headers)

    assert response.status_code == 200, response.text
    assert foreign.id in [item["id"] for item in response.json()]


@pytest.mark.access
def test_superadmin_can_patch_webhook_of_tenant(
        client, db, global_admin, two_tenant_users):
    """Суперадмин правит вебхук чужого tenant'а (tenant-policy: глобальная видимость)."""
    _super_user, super_headers = global_admin
    hook = _webhook(db, two_tenant_users["second_tenant_id"])

    response = client.patch(
        f"/webhooks/{hook.id}", headers=super_headers,
        json={"url": "https://example.com/changed"},
    )

    assert response.status_code == 200, response.text
    db.expire_all()
    assert db.get(models.Webhook, hook.id).url == "https://example.com/changed"


@pytest.mark.access
def test_tenant_admin_still_cannot_see_foreign_webhook(
        client, db, admin, two_tenant_users):
    """Видимость суперадмина не spreadилась на обычных админов."""
    _admin_user, admin_headers = admin
    foreign = _webhook(db, two_tenant_users["second_tenant_id"])

    response = client.get("/webhooks/", headers=admin_headers)

    assert response.status_code == 200, response.text
    assert foreign.id not in [item["id"] for item in response.json()]


@pytest.mark.access
def test_webhook_create_without_tenant_is_refused_with_readable_text(db):
    """Учётная запись без tenant'а не может создать вебхук — и отказ понятен.

    Такой пользователь в бою не появится (после миграции 0018 tenant_id у
    пользователя NOT NULL), но на старой базе он возможен — и тогда отказ
    должен объяснять причину, а не выглядеть поломкой.
    """
    from routers import webhooks_router

    class _UserWithoutTenant:
        role = "admin"
        tenant_id = None

    with pytest.raises(HTTPException) as excinfo:
        webhooks_router.create_webhook(
            wh=webhooks_router.WebhookCreate(
                url="https://example.com/hook", events=["card.updated"]
            ),
            db=db,
            current_user=_UserWithoutTenant(),
        )

    assert excinfo.value.status_code == 403
    detail = excinfo.value.detail
    assert "tenant" in detail.lower(), detail
    assert "компан" in detail.lower() or "администратор" in detail.lower(), detail


# ---------------------------------------------------------------------------
# 4. Связывание карточки письма переносит ТЕЛО письма
# ---------------------------------------------------------------------------

@pytest.mark.integrity
def test_link_moves_letter_body_from_import_log(client, db, manager):
    """Тело импортированного письма переносится в целевую сделку.

    Описание сделки, созданной из письма, пустое (desc=""), а текст письма
    лежит в записи журнала «Импорт почты». Раньше переносилась только тема,
    то есть содержимое письма при связывании терялось.
    """
    _user, headers = manager
    src = models.Card(title="Заявка: люстра", description="", status="Новый запрос",
                      total_amount=0.0, paid_amount=0.0,
                      payment_status="Не оплачен", is_deleted=False)
    dst = models.Card(title="Сделка", description="Уже работаем.", status="В работе",
                      total_amount=0.0, paid_amount=0.0,
                      payment_status="Не оплачен", is_deleted=False)
    db.add_all([src, dst])
    db.commit()
    db.refresh(src)
    db.refresh(dst)
    body_text = "Добрый день, пришлите счёт на 12 000 рублей."
    db.add(models.ActivityLog(
        user_id=None,
        card_id=src.id,
        action="Импорт почты",
        details=f"Message-ID: <m1>\nОт: klient@example.com\nТема: Заявка: люстра\n\n{body_text}",
        tenant_id=manager[0].tenant_id,
    ))
    db.commit()

    response = client.post(
        f"/email-parser/link/{src.id}", headers=headers,
        json={"target_card_id": dst.id},
    )

    assert response.status_code == 200, response.text
    db.expire_all()
    fresh = db.query(models.Card).filter(models.Card.id == dst.id).first()
    assert body_text in fresh.description, fresh.description
    assert "Заявка: люстра" in fresh.description


# ---------------------------------------------------------------------------
# 5. Вложения из почты удаляются с диска
# ---------------------------------------------------------------------------

@pytest.fixture
def uploads_dir(tmp_path, monkeypatch):
    """Изолированный каталог загрузок вместо боевого."""
    from routers import card_details_router as card_router
    directory = tmp_path / "uploads"
    directory.mkdir()
    monkeypatch.setattr(card_router, "UPLOAD_DIR", str(directory))
    return directory


@pytest.mark.integrity
def test_attachment_with_relative_path_is_removed_from_disk(
        client, db, manager, make_card, uploads_dir):
    """Вложение из письма (путь относительный) удаляется с диска.

    Импорт из почты пишет в БД относительный путь («uploads/<имя>»).
    Удаление считало его относительно рабочего каталога процесса, файл
    не находился — и оставался на диске навсегда (аудит 27.12.2026).
    """
    _user, headers = manager
    card = make_card()
    stored = uploads_dir / "letter.png"
    stored.write_bytes(b"\x89PNG\r\n\x1a\n")
    attachment = models.CardAttachment(
        file_name="letter.png",
        file_path=os.path.join("uploads", "letter.png"),
        card_id=card.id,
    )
    db.add(attachment)
    db.commit()
    db.refresh(attachment)
    attachment_id = attachment.id

    response = client.delete(f"/attachments/{attachment_id}", headers=headers)

    assert response.status_code == 200, response.text
    assert not stored.exists(), "файл вложения остался на диске"
    db.expire_all()
    assert db.query(models.CardAttachment).filter(
        models.CardAttachment.id == attachment_id).first() is None
