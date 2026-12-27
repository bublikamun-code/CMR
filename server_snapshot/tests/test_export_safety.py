"""Защита выгрузок от формульной инъекции — export_safety.py.

Аудит безопасности 27.12.2026: значения из БД попадали в CSV и XLSX как есть.
Ячейка, начинающаяся с «=», в Excel/LibreOffice выполняется как формула — так
клиент с названием «=HYPERLINK("http://evil","клик")» выполнил бы код у того,
кто открыл выгрузку.

Отдельно проверяется, что ЧИСЛА не ломаются: «-500,00» — это число, и с
апострофом оно стало бы текстом (и сломало бы итоги в таблице).
"""
import pytest

from export_safety import csv_safe_cell, is_formula_text, to_number, write_xlsx_cell


@pytest.mark.parametrize("value", [
    '=HYPERLINK("http://evil.example","клик")',
    '@SUM(A1:A9)',
    "-2+3+cmd|' /C calc'!A0",
    "+cmd|' /C calc'!A0",
    "\t=1+1",
])
def test_formula_text_is_escaped(value):
    """Опасный текст получает апостроф — Excel ячейку не выполнит."""
    assert csv_safe_cell(value).startswith("'")
    assert is_formula_text(value) is True


@pytest.mark.parametrize("value", [
    "-500,00",
    "-500.00",
    "1234,56",
    "+79101234567",
    1234.5,
    -1234.5,
    0,
])
def test_numbers_stay_numbers(value):
    """Числа не экранируются: иначе Excel считал бы их текстом."""
    assert csv_safe_cell(value) == str(value)
    assert is_formula_text(value) is False


def test_plain_text_is_untouched():
    """Обычный текст идёт как есть."""
    assert csv_safe_cell("ООО «Ромашка»") == "ООО «Ромашка»"
    assert csv_safe_cell(None) == ""


def test_xlsx_cell_with_formula_is_written_as_text():
    """В XLSX значение с «=» пишется текстом, а не формулой."""
    openpyxl = pytest.importorskip("openpyxl")
    workbook = openpyxl.Workbook()
    sheet = workbook.active

    write_xlsx_cell(sheet, 1, 1, "=1+1")
    write_xlsx_cell(sheet, 1, 2, "обычный")

    cell = sheet.cell(row=1, column=1)
    assert cell.value == "=1+1"
    assert cell.data_type == "s", "значение должно быть текстом, а не формулой"
    assert sheet.cell(row=1, column=2).data_type != "f"


def test_to_number_is_forgiving():
    """Битое значение не должно ронять выгрузку — оно просто не число."""
    assert to_number("2") == 2.0
    assert to_number(" 2,5 ") == 2.5
    assert to_number(3) == 3.0
    assert to_number(None) is None
    assert to_number("") is None
    assert to_number("abc") is None
    assert to_number(True) is None
