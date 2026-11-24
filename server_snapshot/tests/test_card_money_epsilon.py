"""Денежный допуск в derive_payment_status — из constants.py, а не хардкод.

Находка: в services/card_money.py порог «почти оплачено» был зашит числом
0.005 — тем же, что лежит в constants.py как MONEY_EPSILON, но отдельным
значением. Любая правка масштаба допуска (решение владельца от 11.09:
«значение в одном месте») обходила этот файл, и две копии одного допуска
расходились.

Смысл сравнения сохранён: «Оплачен» — это долг МЕНЬШЕ копейки, то есть после
округления до копеек ровно ноль. Копейка (999.99 из 1000) — это долг, а не
оплата: копейка — деньги (services/writeoffs.py, money_is_zero).
"""
import inspect
from datetime import date

import constants
import services.card_money as card_money
from services.card_money import derive_payment_status


def test_module_uses_money_epsilon_constant():
    """Допуск берётся из constants.py, а не из зашитого числа."""
    assert card_money.MONEY_EPSILON == constants.MONEY_EPSILON == 0.01
    source = inspect.getsource(card_money)
    # Комментарии про сам хардкод не считаются: важны строки кода.
    code = "\n".join(
        line for line in source.splitlines() if not line.strip().startswith("#")
    )
    assert "0.005" not in code, "в коде остался хардкод допуска"


def test_fully_paid_is_paid():
    assert derive_payment_status(1000, 1000, None) == "Оплачен"


def test_overpaid_is_paid():
    assert derive_payment_status(1000, 1500, None) == "Оплачен"


def test_one_kopeck_debt_is_not_paid():
    """Копейка — деньги: недоплата в копейку остаётся «Частично»."""
    assert derive_payment_status(1000, 999.99, None) == "Частично"


def test_rounding_to_kopecks_is_paid():
    """Хвост копейки округляется: 999.999 — это 1000.00."""
    assert derive_payment_status(1000, 999.999, None) == "Оплачен"


def test_debt_with_deferral_date_is_deferred():
    """Отсрочка важнее долга, но не важнее полной оплаты."""
    assert derive_payment_status(1000, 999.99, date(2030, 1, 1)) == "Отсрочка"
    assert derive_payment_status(1000, 1000, date(2030, 1, 1)) == "Оплачен"


def test_no_money_is_not_paid():
    assert derive_payment_status(1000, 0, None) == "Не оплачен"
    assert derive_payment_status(0, 0, None) == "Не оплачен"
