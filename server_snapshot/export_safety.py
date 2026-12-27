"""Безопасная запись значений в выгрузки CSV и XLSX.

Аудит безопасности 27.12.2026: значения из БД попадали в выгрузки как есть.
Ячейка, начинающаяся с «=», в Excel/LibreOffice выполняется как формула — так
клиент с названием «=HYPERLINK("http://evil","клик")» выполнил бы код у
получателя выгрузки (CSV открывают в Excel чаще всего).

Правила:
* CSV — опасный ведущий символ экранируется апострофом: «'» + значение.
  Excel/LibreOffice показывают апостроф как префикс и ячейку не выполняют.
* XLSX — значение, начинающееся с «=», пишется как ТЕКСТ (openpyxl по
  умолчанию делает из него формулу — элемент `<f>` в XML). Остальные строки
  Excel в формате xlsx не выполняет, поэтому достаточно одного знака «=».

Здесь же — мягкое приведение к числу: одна битая позиция товара не должна
ронять выгрузку целиком (аудит 27.12.2026: qty="abc" давал 500 на
GET /nakladnye/export/products-excel).
"""

import re

# Ведущие символы, с которых Excel/LibreOffice считают ячейку формулой.
FORMULA_LEAD_CHARS = ("=", "+", "-", "@", "\t", "\r")

# Число — не формула: «-500,00» Excel разбирает как число, и с апострофом оно
# стало бы текстом (и сломало бы итоги в таблице). Опасен не сам знак минус,
# а текст, который Excel не может разобрать как число («-2+3+cmd|' /C calc'!A0»).
NUMBER_LIKE = re.compile(r"^[+-]?\d+([.,]\d+)?$")


def is_formula_text(value) -> bool:
    """Начинается ли значение с символа, который Excel считает формулой."""
    if value is None:
        return False
    text = str(value)
    if text[:1] not in FORMULA_LEAD_CHARS:
        return False
    return not NUMBER_LIKE.match(text.strip())


def csv_safe_cell(value) -> str:
    """Значение для CSV: опасный ведущий символ экранируется апострофом."""
    if value is None:
        return ""
    text = str(value)
    if is_formula_text(text):
        return "'" + text
    return text


def write_xlsx_cell(ws, row, col, value):
    """Записывает значение в ячейку так, чтобы Excel не выполнил его формулой.

    openpyxl сам догадывается о типе ячейки: строка, начинающаяся с «=»,
    превращается в формулу и выполняется при открытии книги. Поэтому такие
    строки пишем принудительно как текст.
    """
    cell = ws.cell(row=row, column=col)
    cell.value = value
    if isinstance(value, str) and value.startswith("="):
        cell.data_type = "s"
    return cell


def to_number(value):
    """Мягкое приведение к числу: float либо None, если это не число.

    Исключение не поднимается намеренно: битые данные (qty="abc") в одной
    позиции товара не должны ронять выгрузку целиком. Пустая строка и None —
    тоже «не число»: их место занимает ноль (товар без количества).

    Число, записанное по-русски («1 234,50»), разбирается: пробелы — разделители
    тысяч, запятая — десятичная, если после неё 1-2 цифры («2,5» → 2.5,
    «1234,50» → 1234.5), и разделитель тысяч, если цифр три («1,234» → 1234).
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(" ", "").replace(" ", "")
    if not text:
        return None
    try:
        return float(text)
    except (TypeError, ValueError):
        pass
    # Русская запись с запятой.
    if "," in text:
        head, _, tail = text.rpartition(",")
        if "." not in text and head and tail.isdigit():
            if len(tail) == 3:
                # Три цифры после запятой — разделитель тысяч: «1,234» → 1234.
                try:
                    return float(head + tail)
                except (TypeError, ValueError):
                    return None
            if len(tail) in (1, 2):
                try:
                    return float(head + "." + tail)
                except (TypeError, ValueError):
                    return None
    return None
