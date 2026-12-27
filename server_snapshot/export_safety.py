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

# Ведущие символы, с которых Excel/LibreOffice считают ячейку формулой.
FORMULA_LEAD_CHARS = ("=", "+", "-", "@", "\t", "\r")


def is_formula_text(value) -> bool:
    """Начинается ли значение с символа, который Excel считает формулой."""
    if value is None:
        return False
    return str(value)[:1] in FORMULA_LEAD_CHARS


def csv_safe_cell(value) -> str:
    """Значение для CSV: опасный ведущий символ экранируется апострофом."""
    if value is None:
        return ""
    text = str(value)
    if text[:1] in FORMULA_LEAD_CHARS:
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
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except (TypeError, ValueError):
        return None
