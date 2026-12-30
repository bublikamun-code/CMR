#!/usr/bin/env python3
"""Пустой стенд аудита v2: CRM без данных.

Зачем это нужно
---------------
Канон захода 16 требует: «у каждой панели — два кадра: с данными и пустой».
Данные есть на боевой копии, а пустые кадры части панелей на ней не
достижимы: сделок без вложений почти нет, «Сделок нет.» не появляется
пока есть хоть одна сделка, «Входящих накладных от поставщиков нет.» —
пока есть хоть одна накладная на списании. Обход всех этих состояний по
одному (засевом, подменой ответа API, поиском в пустом списке) дорог и
хрупок.

Пустой стенд закрывает их разом: в CRM без данных показываются именно те
пустые состояния, которые на живых данных никогда не появляются. Это
вторая половина «двух кадров» — не отдельные экраны, а тот же интерфейс
без данных.

Как устроен
-----------
Схема — та же, что на проде: create_all по models.py, затем все миграции
(server_snapshot/migrate.py). Дальше — ролевые учётки, как в
tools/v2_stand_prepare.py: пароли боевых учёток неизвестны, войти
суперадмином нечем, а аудиту нужны все роли (админ, менеджер, склад,
документы).

Стенд одноразовый: как и остальные стенды, он живёт минуты и падает
(segfault в libsqlite3) на 15–20 минутах работы.

Запуск:
    python3 tools/v2_stand_empty.py --dir /tmp/stand_r1
    python3 tools/v2_stand_empty.py --dir /tmp/stand_r1 --check
"""
import argparse
import datetime
import glob
import importlib.util
import os
import re
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND = os.path.join(ROOT, "server_snapshot")
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)

_NAME_RE = re.compile(r"^\d{4}_[a-z0-9_]+\.py$")


def _add_backend_deps():
    """Подключает site-packages окружения бэка (bcrypt/passlib)."""
    import logging
    logging.getLogger("passlib").setLevel(logging.ERROR)
    for path in glob.glob(os.path.join(BACKEND, ".venv", "lib", "*",
                                       "site-packages")):
        if path not in sys.path:
            sys.path.append(path)
            return


_add_backend_deps()


def create_schema(db_path):
    """Схема прод-вида: create_all по моделям, затем все миграции."""
    from sqlalchemy import create_engine
    import models  # noqa: F401
    import models_tenant  # noqa: F401
    from database import Base

    # Свой engine на путь стенда: общий engine модуля database смотрит на
    # CRM_DATA_DIR на момент импорта, и схема уехала бы в каталог бэка.
    engine = create_engine("sqlite:///%s" % db_path)
    Base.metadata.create_all(bind=engine)
    engine.dispose()

    migrations_dir = os.path.join(BACKEND, "migrations")
    files = sorted(f for f in os.listdir(migrations_dir) if _NAME_RE.match(f))
    con = sqlite3.connect(db_path)
    try:
        con.execute("PRAGMA busy_timeout=10000")
        con.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " name TEXT PRIMARY KEY, applied_at TEXT NOT NULL)")
        done = {row[0] for row in con.execute("SELECT name FROM schema_migrations")}
        cur = con.cursor()
        ran = 0
        for fname in files:
            if fname in done:
                continue
            spec = importlib.util.spec_from_file_location(
                "crm_migration_" + fname[:-3], os.path.join(migrations_dir, fname))
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            mod.up(cur)
            cur.execute(
                "INSERT INTO schema_migrations (name, applied_at) VALUES (?, ?)",
                (fname, datetime.datetime.now(datetime.timezone.utc).isoformat()))
            con.commit()
            ran += 1
        return len(files), ran
    finally:
        con.close()


def ensure_accounts(db_path):
    """Ролевые учётки стенда — тем же кодом, что и на боевой копии."""
    import importlib.util as iu
    spec = iu.spec_from_file_location(
        "v2_stand_prepare", os.path.join(ROOT, "tools", "v2_stand_prepare.py"))
    mod = iu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.ensure_accounts(db_path)


def check(db_path):
    """Проверка: схема на месте, данных нет."""
    con = sqlite3.connect(db_path)
    try:
        tables = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")]
        counts = {}
        for table in ("cards", "clients", "tasks", "suppliers", "notifications"):
            if table in tables:
                counts[table] = con.execute(
                    "SELECT COUNT(*) FROM %s" % table).fetchone()[0]
        users = con.execute(
            "SELECT username, role FROM users ORDER BY username").fetchall()
    finally:
        con.close()
    return {"tables": len(tables), "counts": counts, "users": users}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dir", required=True,
                    help="каталог данных стенда (там же будет crm_app.db)")
    ap.add_argument("--check", action="store_true",
                    help="только проверить готовый стенд")
    args = ap.parse_args()

    db_path = os.path.join(args.dir, "crm_app.db")
    if args.check:
        info = check(db_path)
        print("таблиц: %d | записи: %s" % (info["tables"], info["counts"]))
        print("учётки: %s" % ", ".join(
            "%s (%s)" % (u, r) for u, r in info["users"]))
        return 0

    os.makedirs(args.dir, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        path = db_path + suffix
        if os.path.exists(path):
            os.remove(path)
    total, ran = create_schema(db_path)
    print("схема: миграций всего %d, применено %d" % (total, ran))
    made = ensure_accounts(db_path)
    print("учётки: %s" % (", ".join(made) if isinstance(made, list) else made))
    info = check(db_path)
    print("таблиц: %d | записи: %s" % (info["tables"], info["counts"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
