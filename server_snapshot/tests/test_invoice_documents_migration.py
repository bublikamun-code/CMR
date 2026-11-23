"""Тесты миграции 0025 (починка копий накладных в «Документах»).

Миграция гоняется на синтетической sqlite-базе в памяти — прод и стенд не
затрагиваются (тот же приём, что в tests/test_history_rotation.py).

Проверяем два сценария прода:
  * копия накладной висит на сделке из корзины, а живая доля той же
    накладной есть на другой сделке — копия переезжает на неё (накладная
    0002458, «Онлайн Маршрутки»);
  * у накладной копии нет вовсе (выписана до появления копий) — копия
    создаётся, сумма = Σ долей (ТН0002223, «БВМ актив плюс»).
"""
import sqlite3

from migrations import import_migration

MIGRATION = "0025_repair_invoice_documents.py"
_module = import_migration(MIGRATION)

_SCHEMA = """
CREATE TABLE cards (id INTEGER PRIMARY KEY, title TEXT, is_deleted INTEGER DEFAULT 0);
CREATE TABLE transactions (
    id INTEGER PRIMARY KEY,
    date DATETIME,
    company_name TEXT,
    amount REAL,
    store_location TEXT,
    invoice_number TEXT,
    invoice_date TEXT,
    is_calculated INTEGER DEFAULT 0,
    is_invoice_issued INTEGER DEFAULT 0,
    is_written_off INTEGER DEFAULT 0,
    is_secondary_check INTEGER DEFAULT 0,
    print_status TEXT DEFAULT 'Печать',
    note TEXT,
    is_document INTEGER DEFAULT 0,
    is_invoice_doc INTEGER DEFAULT 0,
    is_bill_doc INTEGER DEFAULT 0,
    is_warehouse_writeoff INTEGER DEFAULT 0,
    card_id INTEGER REFERENCES cards(id),
    writeoff_group_id INTEGER,
    tenant_id INTEGER NOT NULL);
"""


def _db():
    conn = sqlite3.connect(":memory:")
    conn.executescript(_SCHEMA)
    conn.commit()
    return conn


def _card(conn, card_id, title, deleted=0):
    conn.execute(
        "INSERT INTO cards (id, title, is_deleted) VALUES (?, ?, ?)",
        (card_id, title, deleted),
    )


def _tx(conn, tx_id, card_id, amount, number, date, is_document=0):
    conn.execute(
        "INSERT INTO transactions (id, card_id, company_name, amount, store_location, "
        "invoice_number, invoice_date, is_document, tenant_id) "
        "VALUES (?, ?, 'Сделка', ?, 'Богдановича', ?, ?, ?, 1)",
        (tx_id, card_id, amount, number, date, is_document),
    )


def test_copy_moves_to_live_part_of_same_invoice():
    conn = _db()
    _card(conn, 1, "Цинконтех", deleted=1)
    _card(conn, 2, "Онлайн Маршрутки")
    _tx(conn, 10, 1, 4318.20, "0002458", "2026-10-22")
    _tx(conn, 11, 2, 147.41, "0002458", "2026-10-22")
    _tx(conn, 12, 1, 4465.61, "0002458", "2026-10-22", is_document=1)
    conn.commit()

    _module.up(conn.cursor())
    conn.commit()

    row = conn.execute(
        "SELECT card_id, amount FROM transactions WHERE id = 12"
    ).fetchone()
    assert row[0] == 2, "копия должна переехать на живую сделку"
    assert round(float(row[1]), 2) == 4465.61, "сумма = Σ долей накладной"


def test_missing_copy_is_created_with_sum_of_parts():
    conn = _db()
    _card(conn, 5, "БВМ актив плюс")
    _tx(conn, 20, 5, 560.82, "ТН0002223", "2026-07-22")
    conn.commit()

    _module.up(conn.cursor())
    conn.commit()

    rows = conn.execute(
        "SELECT card_id, amount, is_document, is_invoice_issued FROM transactions "
        "WHERE is_document = 1"
    ).fetchall()
    assert len(rows) == 1, f"копия должна быть создана, а не найдена: {rows}"
    assert rows[0][0] == 5
    assert round(float(rows[0][1]), 2) == 560.82
    assert rows[0][3] == 1, "копия помечена как выписанная накладная"


def test_migration_is_idempotent():
    conn = _db()
    _card(conn, 1, "Цинконтех", deleted=1)
    _card(conn, 2, "Онлайн Маршрутки")
    _tx(conn, 10, 1, 4318.20, "0002458", "2026-10-22")
    _tx(conn, 11, 2, 147.41, "0002458", "2026-10-22")
    _tx(conn, 12, 1, 4465.61, "0002458", "2026-10-22", is_document=1)
    conn.commit()

    _module.up(conn.cursor())
    conn.commit()
    first = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
    _module.up(conn.cursor())
    conn.commit()
    second = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]

    assert first == second, "повторный прогон не должен плодить записи"


def test_invoice_without_live_part_keeps_its_copy():
    """Сделка удалена целиком — переносить накладную некуда."""
    conn = _db()
    _card(conn, 1, "ИСГТехно", deleted=1)
    _tx(conn, 30, 1, 420.71, "4881004", "2026-06-22")
    _tx(conn, 31, 1, 420.71, "4881004", "2026-06-22", is_document=1)
    conn.commit()

    _module.up(conn.cursor())
    conn.commit()

    row = conn.execute(
        "SELECT card_id FROM transactions WHERE id = 31"
    ).fetchone()
    assert row[0] == 1, "копия остаётся на своей сделке"
