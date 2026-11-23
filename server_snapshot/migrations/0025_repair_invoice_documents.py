"""0025: починка копий накладных в разделе «Документы».

Зачем. «Документы» показывают накладные, а накладная — физический документ,
доли которого могут лежать на нескольких сделках («2 сделки — 1 накладная»).
Копия накладной в «Документах» привязана к карточке, и эта привязка ломалась
двумя способами:

  1. Копия осталась на сделке, которую убрали в корзину. Строка реестра
     удалённой сделки из реестра исключена, а «Документы» показывают только
     строки реестра — накладная исчезала из «Документов» ЦЕЛИКОМ, вместе с
     живой долей на другой сделке. Прод-кейс: накладная 0002458 от 22.10 —
     доли на «Цинконтех» (в корзине) и «Онлайн Маршрутки» (живая); в
     «Документах» накладной не было вообще, карточка «Онлайн Маршрутки»
     показывалась без своей ТН.

  2. Копии не было вовсе: накладная выписана до того, как копия появилась
     (или добавлена в сделку вручную, минуя выписку). Прод-кейс: ТН0002223
     от 22.07 («БВМ актив плюс») — номер в реестре есть, копии нет, значит
     накладной не видно в «Документах» и её нельзя отметить как «ТН у нас».

Что делает миграция (обе части идемпотентны):

  1. Копию накладной с удалённой сделки переносит на живую долю той же
     накладной (если живая доля есть; если нет — сделка удалена целиком, и
     накладная принадлежит ей, переносить некуда).
  2. Для накладных без копии создаёт копию: сумма = Σ долей (сумма
     физической накладной), реквизиты — от самой ранней доли.

Номера сравниваются по цифрам: «ТТН4881006», «ТТН 4881006» и «4881006» — это
одна и та же накладная (то же правило, что в services/invoices.py).
"""

PART_COLUMNS = (
    "id, card_id, tenant_id, company_name, amount, store_location, invoice_number, "
    "invoice_date, date, is_calculated, print_status, note"
)


def _norm(value):
    """Номер накладной, приведённый к цифрам."""
    return "".join(ch for ch in (value or "") if ch.isdigit())


def up(cur):
    cur.execute("SELECT id, is_deleted FROM cards")
    cards = {row[0]: bool(row[1]) for row in cur.fetchall()}

    def live(card_id):
        """Сделка есть и не убрана в корзину."""
        return card_id is not None and card_id in cards and not cards[card_id]

    cur.execute(
        "SELECT " + PART_COLUMNS + " FROM transactions WHERE is_document = 0"
    )
    parts = cur.fetchall()
    cur.execute(
        "SELECT " + PART_COLUMNS + " FROM transactions WHERE is_document = 1"
    )
    docs = cur.fetchall()

    # Доли накладной — по (tenant, цифры номера).
    by_number: dict[tuple, list] = {}
    for row in parts:
        number = _norm(row[6])
        if number:
            by_number.setdefault((row[2], number), []).append(row)

    doc_keys = set()
    for row in docs:
        number = _norm(row[6])
        if number:
            doc_keys.add((row[2], number))

    # 1. Копия на удалённой сделке → живая доля той же накладной.
    for row in docs:
        number = _norm(row[6])
        if not number or live(row[1]):
            continue
        alive = [
            p for p in by_number.get((row[2], number), []) if live(p[1])
        ]
        if not alive:
            continue
        target = min(alive, key=lambda p: p[0])
        cur.execute(
            "UPDATE transactions SET card_id = ?, company_name = ?, store_location = ? "
            "WHERE id = ?",
            (
                target[1],
                target[3] or row[3],
                target[4] or row[4],
                row[0],
            ),
        )

    # 2. Накладная без копии — копию создаём.
    for key, group in by_number.items():
        if key in doc_keys:
            continue
        alive = [p for p in group if live(p[1])] or group
        target = min(alive, key=lambda p: p[0])
        total = round(sum(float(p[4] or 0) for p in group), 2)
        cur.execute(
            "INSERT INTO transactions (company_name, amount, store_location, "
            "invoice_number, invoice_date, is_calculated, is_invoice_issued, "
            "is_written_off, print_status, note, is_document, card_id, tenant_id, "
            "date) VALUES (?, ?, ?, ?, ?, ?, 1, 1, ?, ?, 1, ?, ?, ?)",
            (
                target[3],
                total,
                target[4],
                target[6],
                target[7],
                1 if target[9] else 0,
                target[10] or "Печать",
                target[11],
                target[1],
                target[2],
                target[8],
            ),
        )
