"""Вычисляемые денежные поля карточки (A12 — сервер единственный источник правды).

Все формулы в одном месте; роутеры вызывают compute_card_money и не дублируют
логику. Правило определения issued/remaining повторяет writeoff_status_for
(services/writeoffs.py) и логику доски списания: «выписано» = записи реестра
с номером накладной ИЛИ складским флагом; «остаток» = сумма сделки минус
выписанное.

v2-контракт (план V2-FIX-PLAN-2026-09-19):
  remaining       — остаток к выписке в рублях (float);
  remaining_kop   — то же в копейках (int);
  writeoff_status — not_written | partially_written | written;
  issued_total    — сумма непустых документов сделки.
"""

from constants import MONEY_EPSILON
from services.writeoffs import money_is_zero


def _is_issued_row(t) -> bool:
    """Запись реестра считается «выписанным документом», если у неё есть
    номер накладной или складской флаг. Запись-остаток — не документ."""
    return bool(t.is_warehouse_writeoff) or bool((t.invoice_number or "").strip())


def compute_card_money(card, ledger_rows: list) -> dict:
    """Вычисляет денежные поля карточки по её записям реестра (без документов-копий).

    Parameters
    ----------
    card : models.Card
        ORM-объект карточки. Нужны total_amount.
    ledger_rows : list[models.Transaction]
        Записи Transaction с is_document=False для этой карточки.

    Returns
    -------
    dict с полями: remaining, remaining_kop, writeoff_status, issued_total.
    """
    total = round(float(card.total_amount or 0), 2)
    issued = round(sum(float(t.amount or 0) for t in ledger_rows if _is_issued_row(t)), 2)

    if total > 0:
        remaining = max(0.0, round(total - issued, 2))
    else:
        remaining = 0.0

    remaining_kop = int(round(remaining * 100))

    # Аудит денег 2026-09-26: «выписан / не выписан / частично» решается по
    # округлению до копеек, а не по MONEY_EPSILON. Иначе остаток в одну копейку
    # (валидные деньги) объявлялся выписанным, и сделка выглядела закрытой.
    if not ledger_rows or money_is_zero(issued):
        status = "not_written"
    elif money_is_zero(remaining):
        status = "written"
    else:
        status = "partially_written"

    return {
        "remaining": remaining,
        "remaining_kop": remaining_kop,
        "writeoff_status": status,
        "issued_total": issued,
    }


def set_card_money(card, ledger_rows: list) -> dict:
    """Вычисляет денежные поля карточки и записывает их в ORM-объект.

    Роутеры, которые отдают карточку клиенту, берут цифры отсюда: клиент
    остаток не считает сам (A12). Ответ PATCH /cards/{id} тоже обязан нести
    эти поля — иначе правка суммы сделки в интерфейсе оставляет «Выписано»
    и «Осталось выписать» прежними, пока база уже пересчитала их
    (жалоба владельца 28.12.2026).
    """
    money = compute_card_money(card, ledger_rows)
    card.remaining = money["remaining"]
    card.remaining_kop = money["remaining_kop"]
    card.writeoff_status = money["writeoff_status"]
    card.issued_total = money["issued_total"]
    return money


def derive_payment_status(total, paid, payment_due_date) -> str:
    """Единственный источник правды статуса оплаты (решение владельца 24.10).

    Статус «Не оплачен / Частично / Оплачен / Отсрочка» — ВЫЧИСЛЯЕМОЕ поле,
    а не выбор пользователя: выбор статуса без денег — пустая операция.
    Выводится из пары (сумма сделки, покрытие счёта) и даты отсрочки:

      нет счёта (total ≤ 0)              → «Не оплачен»
      покрытие покрывает счёт            → «Оплачен»
      есть дата отсрочки и счёт открыт   → «Отсрочка» (сколько ждать остаток)
      есть частичное покрытие            → «Частично»
      иначе                              → «Не оплачен»

    Порог — как у остального денежного кода: копейка (money_is_zero).
    Полная оплата главнее даты: счёт закрыт — отсрочка не показывается,
    даже если дата не стёрта.
    """
    total = round(float(total or 0), 2)
    paid = round(float(paid or 0), 2)
    if total <= 0 or money_is_zero(total):
        return "Не оплачен"
    # FIX (2026-11-24): хардкод 0.005 → MONEY_EPSILON из constants.py.
    # Допуск применяется к ДОЛГУ (разнице), а не к сумме сделки: «Оплачен» —
    # это долг меньше копейки, то есть после округления до копеек ровно ноль.
    # Именно поэтому сравнение идёт как round(total - paid, 2) < MONEY_EPSILON,
    # а не paid >= total - MONEY_EPSILON: во втором случае долг ровно в одну
    # копейку (999.99 из 1000) считался бы оплаченным, а копейка — это деньги
    # (см. money_is_zero и services/writeoffs.py).
    if round(total - paid, 2) < MONEY_EPSILON:
        return "Оплачен"
    if payment_due_date is not None:
        return "Отсрочка"
    if not money_is_zero(paid):
        return "Частично"
    return "Не оплачен"
