#!/usr/bin/env python3
"""Подготовка стенда аудита v2: ролевые учётки и уведомления.

Зачем это нужно
---------------
Аудит меряет экраны «взглядом другой роли» (ролевая ось, заход 15), поэтому
на стенде нужны учётки нужных ролей. В боевой копии БД таких учёток нет —
пароли неизвестны, — и создать их через API нечем: войти суперадмином
невозможно (пароль владельца нам неизвестен). Поэтому учётки создаются прямо
в копии БД стенда: это стенд, копия боевой базы, её можно менять. Хеш
пароля считает тот же код, что и бэк (`server_snapshot/auth.py`).

Второе, о чём молчал прошлый гейт: панель уведомлений у стендовых учёток
была ПУСТОЙ. Уведомления фильтруются по текущему пользователю
(routers/notifications_router.py:52 — Notification.user_id ==
current_user.id), а у наших учёток уведомлений в боевой копии не было:
в таблице notifications их 226, и все belonged пользователям ManagerY,
ManagerA, ManagerN и ManagerD — то есть тем, чьи пароли нам неизвестны.
Итог прошлого гейта: состояние «уведомления» и «уведомления-пусто» мерили
одно и то же пустое состояние, а непустая панель и переход по уведомлению
не измерялись ни разу.

Создать уведомление через API тоже нельзя (ручки POST /notifications в бэке
нет — только GET, POST /read и DELETE), поэтому уведомление дописывается
прямо в копию БД стенда.

Запуск:
    python3 tools/v2_stand_prepare.py --base http://127.0.0.1:8281 \\
        --db /tmp/stand_r1/crm_app.db
"""
import argparse
import datetime
import os
import sqlite3
import sys

BACKEND = os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "server_snapshot")
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)


def _add_backend_deps():
    """Подключает site-packages окружения бэка, если их нет в текущем.

    Хеш пароля считает bcrypt/passlib (auth.py: CryptContext со схемой
    bcrypt) — эти пакеты живут в окружении бэка
    (server_snapshot/.venv). Скрипт должен запускаться обычным python3,
    поэтому путь к site-packages добавляется сам.
    """
    import glob
    import logging
    # passlib при bcrypt 4.x ругается на отсутствующий __about__ — шум в
    # выводе скрипта, на хеш пароля не влияет.
    logging.getLogger("passlib").setLevel(logging.ERROR)
    for path in glob.glob(os.path.join(BACKEND, ".venv", "lib", "*",
                                       "site-packages")):
        if path not in sys.path:
            sys.path.append(path)
            return


_add_backend_deps()

# Учётки стенда: имя, пароль, роль. Первая — админ, которым аудит входит
# в админскую ось.
ACCOUNTS = [
    ("Admin", "stand-pass-1", "superadmin"),
    ("AuditManager", "AuditPass15!23", "manager"),
    ("AuditDocs", "AuditDocsPass15!23", "documents"),
    ("AuditWarehouse", "AuditWarehousePass15!23", "warehouse"),
    ("AuditAdmin", "AuditAdminPass15!23", "admin"),
]

TENANT = 1


def password_hash(password):
    """Хеш пароля — тем же кодом, что и бэк."""
    import auth
    return auth.get_password_hash(password)


def ensure_accounts(db_path):
    """Создаёт стендовые учётки прямо в копии БД (идемпотентно)."""
    if not os.path.exists(db_path):
        return "нет файла БД: %s" % db_path
    con = sqlite3.connect(db_path)
    try:
        now = datetime.datetime.now().isoformat(sep=" ", timespec="seconds")
        made = []
        for username, password, role in ACCOUNTS:
            row = con.execute(
                "SELECT id FROM users WHERE username = ?", (username,)).fetchone()
            if row:
                # Учётка есть — приводим роль и пароль к стендовым: копия БД
                # могла достаться от боя с другой учёткой админа.
                con.execute(
                    "UPDATE users SET hashed_password = ?, role = ?, "
                    "tenant_id = ?, is_active = 1 WHERE username = ?",
                    (password_hash(password), role, TENANT, username))
                made.append("%s: обновлена" % username)
            else:
                con.execute(
                    "INSERT INTO users (username, hashed_password, role, "
                    "tenant_id, is_active, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, 1, ?, ?)",
                    (username, password_hash(password), role, TENANT, now, now))
                made.append("%s: создана" % username)
        con.commit()
        return made
    finally:
        con.close()


def ensure_notifications(db_path):
    """Дописывает по одному уведомлению с целью каждой стендовой учётке.

    Цель (entity_type/entity_id) — то, что делает уведомление кликабельным
    и превращает его в переход (кнопка «Открыть сделку»). Без цели панель
    показывает текст, но перехода нет — а именно переход и есть отдельная
    поверхность.
    """
    if not os.path.exists(db_path):
        return "нет файла БД: %s" % db_path
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        names = [a[0] for a in ACCOUNTS]
        users = {}
        for name in names:
            row = con.execute(
                "SELECT id, tenant_id FROM users WHERE username = ?",
                (name,)).fetchone()
            if row:
                users[name] = dict(row)
        if not users:
            return "в БД нет ни одной стендовой учётки"
        # Сделка-цель: свежая, неудалённая и не закрытая — такая есть в
        # выборке доски, и переход по уведомлению её открывает.
        card = con.execute(
            "SELECT id FROM cards WHERE is_deleted = 0 AND status <> 'Закрыто' "
            "ORDER BY id DESC LIMIT 1").fetchone()
        if not card:
            return "в БД нет подходящей сделки для цели уведомления"
        card_id = card["id"]
        made = []
        for name, user in users.items():
            existing = con.execute(
                "SELECT id FROM notifications WHERE user_id = ? "
                "AND entity_type = 'card' AND entity_id = ?",
                (user["id"], card_id)).fetchone()
            if existing:
                made.append("%s: уже есть" % name)
                continue
            con.execute(
                "INSERT INTO notifications (user_id, type, title, details, "
                "entity_type, entity_id, is_read, tenant_id, created_at) "
                "VALUES (?, 'card_overdue', ?, ?, 'card', ?, 0, ?, "
                "datetime('now'))",
                (user["id"], "Просрочена сделка: аудит v2",
                 "Цель уведомления для панели (аудит)", card_id,
                 user["tenant_id"]))
            made.append("%s: создано" % name)
        # Починка записей без created_at: у created_at нет DEFAULT на уровне
        # БД, и такая запись роняет GET /notifications (ResponseValidationError:
        # created_at должен быть datetime) — панель уведомлений отдавала 500.
        broken = con.execute(
            "SELECT COUNT(*) FROM notifications WHERE created_at IS NULL"
        ).fetchone()[0]
        if broken:
            con.execute(
                "UPDATE notifications SET created_at = datetime('now') "
                "WHERE created_at IS NULL")
        made.append("без created_at починено: %d" % broken)
        con.commit()
        return made
    finally:
        con.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base", default="", help="база стенда (для справки, не используется)")
    ap.add_argument("--db", required=True, help="путь к копии БД стенда")
    args = ap.parse_args()

    accounts = ensure_accounts(args.db)
    if isinstance(accounts, str):
        print("учётки: " + accounts)
    else:
        print("учётки: " + ", ".join(accounts))
    notes = ensure_notifications(args.db)
    if isinstance(notes, str):
        print("уведомления: " + notes)
    else:
        print("уведомления: " + ", ".join(notes))


if __name__ == "__main__":
    main()
