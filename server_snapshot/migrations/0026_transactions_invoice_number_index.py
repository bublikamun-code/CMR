"""0026: индекс transactions(tenant_id, invoice_number).

Зачем. Индекса по номеру накладной не было НИГДЕ — ни в models.py, ни в
боевой БД (проверено по фактическому DDL таблицы transactions: там есть
индексы по id, tenant_id, card_id, company_name, is_document, date и
writeoff_group_id, но индекса по invoice_number нет).

Из-за этого services/invoices.py (find_invoice_document, invoice_parts,
live_invoice_parts) при каждой операции с накладной — выписка, отмена,
починка — вычитывал ВСЕ не-документные транзакции tenant'а и фильтровал
их по номеру уже в Python. На боевой базе это 768 строк (проверено на копии
прода), и каждая такая операция стоила полного скана таблицы.

Что делает миграция. Создаёт индекс по (tenant_id, invoice_number) — ровно
тот префикс, по которому идёт поиск долей накладной. Имя индекса
ix_transactions_tenant_invoice_number совпадает с тем, что объявляет
models.py, поэтому create_all-схема и боевая БД не расходятся (тот же
принцип, что у uq_remainder_per_card: индекс из миграции 0004 и из
models.py — одно и то же имя).

Идемпотентна: перед созданием проверяется sqlite_master, повторный прогон
ничего не меняет и не падает. Если таблицы transactions нет (свежая база,
где её ещё создаст create_all) — миграция пропускает шаг и не падает.

Чего миграция НЕ делает. Не переписывает фильтрацию services/invoices.py на
SQL: сравнение номеров идёт по цифрам («ТТН4881006», «ТТН 4881006» и
«4881006» — одна накладная), а такой нормализации в SQL-условии не
выразить без изменения схемы. Это отдельная, рискованная задача.
"""
INDEX_NAME = "ix_transactions_tenant_invoice_number"
TABLE = "transactions"


def _index_exists(cur, name):
    cur.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", (name,)
    )
    return cur.fetchone() is not None


def _table_exists(cur, table):
    cur.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    )
    return cur.fetchone() is not None


def _columns(cur, table):
    cur.execute(f'PRAGMA table_info("{table}")')
    return {row[1] for row in cur.fetchall()}


def up(cur):
    if not _table_exists(cur, TABLE):
        print(f"  {TABLE}: таблицы нет — пропускаю (её создаст create_all)")
        return
    columns = _columns(cur, TABLE)
    missing = {"tenant_id", "invoice_number"} - columns
    if missing:
        print(f"  {TABLE}: нет колонок {sorted(missing)} — пропускаю")
        return
    if _index_exists(cur, INDEX_NAME):
        return
    cur.execute(
        f'CREATE INDEX "{INDEX_NAME}" ON "{TABLE}" ("tenant_id", "invoice_number")'
    )
    print(f"  {TABLE}: создан индекс {INDEX_NAME}")
