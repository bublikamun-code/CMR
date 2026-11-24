"""0026: индекс transactions(tenant_id, invoice_number).

Гоняется на синтетической sqlite-базе (боевые данные не затрагиваются).

Что проверяем:
  - миграция создаёт индекс с тем же именем, что объявляет models.py
    (иначе create_all-схема и боевая БД разойдутся по DDL);
  - повторный прогон ничего не ломает (идемпотентность);
  - на базе без таблицы transactions миграция не падает.
"""
import sqlite3

from migrations import import_migration

INDEX_NAME = "ix_transactions_tenant_invoice_number"


def _db_with_transactions():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE transactions ("
        " id INTEGER PRIMARY KEY, tenant_id INTEGER, invoice_number VARCHAR)"
    )
    conn.commit()
    return conn


def _indexes(conn):
    return {
        row[0]: row[1]
        for row in conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='index' "
            "AND tbl_name='transactions'"
        ).fetchall()
    }


def test_creates_index_named_like_in_models():
    conn = _db_with_transactions()
    cur = conn.cursor()

    import_migration("0026_transactions_invoice_number_index.py").up(cur)
    conn.commit()

    indexes = _indexes(conn)
    assert INDEX_NAME in indexes, indexes
    sql = indexes[INDEX_NAME]
    assert "tenant_id" in sql and "invoice_number" in sql, sql
    conn.close()


def test_is_idempotent():
    conn = _db_with_transactions()
    cur = conn.cursor()
    migration = import_migration("0026_transactions_invoice_number_index.py")

    migration.up(cur)
    conn.commit()
    first = _indexes(conn)[INDEX_NAME]

    migration.up(cur)
    conn.commit()
    second = _indexes(conn)[INDEX_NAME]

    assert first == second
    conn.close()


def test_skips_database_without_transactions_table():
    conn = sqlite3.connect(":memory:")
    cur = conn.cursor()

    # Не падает и не создаёт индекс в пустой базе: таблицу создаст create_all.
    import_migration("0026_transactions_invoice_number_index.py").up(cur)
    conn.commit()

    assert INDEX_NAME not in _indexes(conn)
    conn.close()


def test_models_declare_the_same_index():
    """models.py и миграция должны называть индекс одинаково."""
    import models

    declared = {
        index.name
        for index in models.Transaction.__table__.indexes
    }
    assert INDEX_NAME in declared, declared
