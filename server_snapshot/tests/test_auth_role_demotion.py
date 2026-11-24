"""Админ не может понизить роль другого администратора.

Находка: гейт в ``PATCH /auth/users/{id}`` смотрел только на ПОВЫШЕНИЕ до
admin/superadmin. Понижение другого админа до manager проходило: это отзыв
доступа одним чужим запросом, без ведома владельца — и без единой записи в
ленте. Зеркало повышения теперь и понижение: роль коллеги-админа меняет
только владелец (superadmin).

Понижение СЕБЯ остаётся разрешённым — это добровольный отказ от своих прав
(как «Нельзя отключить самого себя» запрещает отключение, но не смену роли).
"""
import pytest

import models


def _role_of(db, user_id):
    db.expire_all()
    return db.query(models.User).filter(
        models.User.id == user_id
    ).one().role


@pytest.mark.access
def test_admin_cannot_demote_another_admin(client, admin, make_user, db):
    """Admin → manager у коллеги-админа: 403, роль не тронута."""
    _, headers = admin
    victim, _ = make_user("admin", username="colleague_admin")

    response = client.patch(
        f"/auth/users/{victim.id}", headers=headers, json={"role": "manager"}
    )

    assert response.status_code == 403, response.text
    assert "владелец" in response.json()["detail"], response.text
    assert _role_of(db, victim.id) == "admin"


@pytest.mark.access
def test_admin_cannot_demote_another_admin_to_any_lower_role(client, admin, make_user, db):
    """Понижение до любой более низкой роли — тоже 403."""
    _, headers = admin
    victim, _ = make_user("admin", username="colleague_admin2")

    response = client.patch(
        f"/auth/users/{victim.id}", headers=headers, json={"role": "warehouse"}
    )

    assert response.status_code == 403, response.text
    assert _role_of(db, victim.id) == "admin"


@pytest.mark.access
def test_admin_cannot_demote_superadmin(client, admin, make_user, db):
    """Суперадмина не трогает даже смена роли — гейт владельца."""
    _, headers = admin
    boss, _ = make_user("superadmin", username="boss")

    response = client.patch(
        f"/auth/users/{boss.id}", headers=headers, json={"role": "manager"}
    )

    assert response.status_code == 403, response.text
    assert _role_of(db, boss.id) == "superadmin"


def test_admin_can_demote_self(client, admin, db):
    """Понижение СЕБЯ разрешено: добровольный отказ от своих прав."""
    user, headers = admin

    response = client.patch(
        f"/auth/users/{user.id}", headers=headers, json={"role": "manager"}
    )

    assert response.status_code == 200, response.text
    assert _role_of(db, user.id) == "manager"


@pytest.mark.access
def test_superadmin_can_demote_admin(client, superadmin, make_user, db):
    """Владелец роль админа понизить может."""
    _, headers = superadmin
    victim, _ = make_user("admin", username="managed_admin")

    response = client.patch(
        f"/auth/users/{victim.id}", headers=headers, json={"role": "manager"}
    )

    assert response.status_code == 200, response.text
    assert _role_of(db, victim.id) == "manager"


def test_admin_can_demote_manager(client, admin, make_user, db):
    """Обычная поддержка не сломана: админ понижает менеджера."""
    _, headers = admin
    worker, _ = make_user("manager", username="worker")

    response = client.patch(
        f"/auth/users/{worker.id}", headers=headers, json={"role": "documents"}
    )

    assert response.status_code == 200, response.text
    assert _role_of(db, worker.id) == "documents"


@pytest.mark.access
def test_admin_can_confirm_same_role_of_manager(client, admin, make_user, db):
    """Повторная отправка ТОЙ ЖЕ роли — не понижение, и проходит."""
    _, headers = admin
    worker, _ = make_user("manager", username="worker_same_role")

    response = client.patch(
        f"/auth/users/{worker.id}", headers=headers, json={"role": "manager"}
    )

    assert response.status_code == 200, response.text
    assert _role_of(db, worker.id) == "manager"


@pytest.mark.access
def test_admin_still_cannot_assign_admin_role(client, admin, make_user, db):
    """Гейт повышения (существовавший и раньше) на месте: admin не назначает admin."""
    _, headers = admin
    worker, _ = make_user("manager", username="worker_to_admin")

    response = client.patch(
        f"/auth/users/{worker.id}", headers=headers, json={"role": "admin"}
    )

    assert response.status_code == 403, response.text
    assert _role_of(db, worker.id) == "manager"
