"""Бизнес-правила списаний и записей-остатков реестра оплат.

Вынесено из routers/payments_router.py и routers/writeoff_groups_router.py
(Фаза 4). Механический перенос без изменения логики.
"""

import models

# FIX 2026-09-26 (аудит денег): MONEY_EPSILON — это ДОПУСК СРАВНЕНИЯ («почти
# равно»), а не «существует ли остаток». Смешивать эти два смысла нельзя:
# 0.01 — это одна копейка, валидная сумма сделки, но `rest > MONEY_EPSILON`
# даёт False, сделка закрывается, а запись-остаток УДАЛЯЕТСЯ — деньги исчезают
# без возврата клиенту. Обратная защита тоже нужна: после ряда вычитаний float
# накапливает хвост (0.010000000000000009 или 1e-15), и такой мусор не должен
# висеть в реестре вечно.
#
# Поэтому решение «остаток равен нулю / сделка закрыта» принимается по
# ОКРУГЛЕНИЮ ДО КОПЕЕК, а сравнения «почти равно» остаются на MONEY_EPSILON.
# FIX 2026-09-30 (аудит денег): сравнение было `<= 0`, и это вторая половина того
# же бага, что чинился 26.09. При остатке -0.01 функция отвечала «остатка нет»,
# поэтому запись-остаток УДАЛЯЛАСЬ, а сделка помечалась «Закрыто» — переизбыток
# не оставался ни в одной строке реестра и не попадал ни в один отчёт. Обнаружить
# его можно было только пересчётом суммы накладных против суммы сделки.
#
# Отрицательный остаток — это не ноль, это ошибка данных, и он обязан быть виден.
# Поэтому «остатка нет» означает ровно ноль; всё, что не ноль, — остаток есть
# (в том числе отрицательный, который видно и который можно разобрать).
def money_is_zero(value) -> bool:
    """Остаток в денежном смысле равен нулю.

    Копейка (0.01) — деньги, двоичный хвост (1e-15, 0.0100000000001) — нет,
    отрицательный остаток — не ноль, а переизбыток, который нельзя прятать.
    """
    return round(float(value or 0), 2) == 0


def money_is_present(value) -> bool:
    """Остаток в денежном смысле существует (есть что выписывать/списывать)."""
    return not money_is_zero(value)


def writeoff_status_for(card, ledger):
    """Статус списания по факту выписки.

    Сделка закрыта, когда выписанными накладными покрыта вся сумма сделки
    (остатка к выписке нет). Непомеченные «списанием со склада» накладные
    статус не держат: выписка и складское списание — раздельные действия
    (фидбек 04.09), а в колонке «На списание» сделке нечего делать, когда
    выписано полностью (фидбек 09.09, «Свидеал»). Без суммы сделки эталона
    нет — работает старое правило по складским флажкам. Нет записей —
    «Сборка»: списывать нечего.
    """
    if not ledger:
        return "Сборка"
    if float(card.total_amount or 0) > 0:
        issued = round(sum(float(t.amount or 0) for t in ledger
                           if t.is_warehouse_writeoff or (t.invoice_number or "").strip()), 2)
        rest = round(float(card.total_amount or 0) - issued, 2)
        # «Закрыто» — остатка в денежном смысле нет. Копейка (0.01) остаток
        # ЕСТЬ: сделка остаётся «На списание» (см. money_is_zero).
        return "На списание" if money_is_present(rest) else "Закрыто"
    return "На списание" if any(not t.is_warehouse_writeoff for t in ledger) else "Закрыто"


def ensure_registry_remainder(session, card):
    """Сделка в «Сборке» обязана иметь запись-остаток в реестре оплат.

    Запись создавали только кнопки карточки («В Сборку» / «В Списание» →
    trigger_from_card), а перетаскивание в «Сборку» и кнопки переноса
    запись не создавали — сделка пропадала из «Реестра оплат», хотя висела
    в «Сборке» (кейс «ТрансЛИДИЯсервис», фидбек 09.09). Функция идемпотентна:
    при существующих записях ничего не делает. Групповые сделки и сделки
    без суммы пропускаются — первыми управляет группа, вторые по правилам
    фронта дальше «Нового запроса» не двигаются.
    """
    if card is None or card.is_deleted or card.writeoff_group_id is not None:
        return None
    if float(card.total_amount or 0) <= 0:
        return None
    # FIX 2026-09-11 (Фаза 2): SessionLocal работает с autoflush=False, поэтому
    # SELECT ниже не видит строки, добавленные в этой же транзакции, но ещё не
    # отправленные в базу. При удалении накладной ветка возврата суммы уже
    # добавляла запись-остаток, этот SELECT её не находил и создавал вторую,
    # а частичный unique-индекс uq_remainder_per_card (миграция 0004) отвечал
    # IntegrityError → необработанный 500. flush() делает заявленную в докстринге
    # идемпотентность настоящей.
    session.flush()
    existing = session.query(models.Transaction).filter(
        models.Transaction.card_id == card.id,
        models.Transaction.is_document == False,
    ).first()
    if existing:
        return None
    tx = models.Transaction(
        company_name=card.title,
        amount=float(card.total_amount),
        store_location=card.store_location,
        card_id=card.id,
        # Запись-остаток живёт в tenant той же сделки.
        tenant_id=card.tenant_id,
    )
    session.add(tx)
    session.flush()
    return tx


def card_group_key(card: models.Card):
    """Ключ группировки: клиент + магазин."""
    return (card.client_id, card.store_location)


def card_issued_total(session, card: models.Card) -> float:
    """Сумма уже выписанных документов сделки (та же формула, что у доски).

    «Выписано» = записи реестра с номером накладной ИЛИ складским флагом
    (_is_issued_row в services/card_money.py); записи-документы-копии
    (is_document) не считаются. Совпадение формул обязательно: иначе сумма
    группы разойдётся с остатками, которые видит менеджер на доске списания.
    """
    rows = session.query(models.Transaction).filter(
        models.Transaction.card_id == card.id,
        models.Transaction.is_document == False,  # noqa: E712
    ).all()
    issued = sum(
        float(t.amount or 0) for t in rows
        if t.is_warehouse_writeoff or (t.invoice_number or "").strip()
    )
    return round(issued, 2)


def card_remaining_amount(session, card: models.Card) -> float:
    """Остаток сделки к выписке: сумма сделки минус выписанное, не меньше 0."""
    total = round(float(card.total_amount or 0), 2)
    return max(0.0, round(total - card_issued_total(session, card), 2))


def recompute_group_total(session, group: models.WriteoffGroup):
    """Сумма группы = Σ ОСТАТКОВ карточек, а не их полных сумм.

    Жалоба 04.11 (кейс ВТФ/АВКО): по карточке выписана часть суммы одной
    накладной, остаток собирается в группу — и групповая накладная тянула
    полную сумму карточки, переоформляя уже выписанное второй раз. Группа
    закрывает только то, что ещё не выписано; карточка с полностью
    выписанной суммой добавляет в группу 0.
    """
    group.total_amount = round(
        sum(card_remaining_amount(session, c) for c in group.cards), 2
    )
    return group.total_amount
