"""Разбор счёта (выгрузка из 1С) из PDF или Excel → нормализованные данные.

Зачем: менеджер загружает файл счёта, а CRM сама заводит клиента (если его
ещё нет) и карточку с суммой. Разбор делается ДВАЖДЫ:

  1. предпросмотр — файл разобран, но в БД ничего не пишется;
  2. подтверждение — сервер разбирает файл заново (серверная истина) и
     применяет правки, которые пользователь внёс в форму.

Поддерживаемые форматы:
  PDF  — pypdf, текст в режиме layout (сохраняет колонки таблицы);
  XLSX — openpyxl, поиск подписей («Покупатель», «Итого с НДС», …).

Деньги и даты разбираются одинаково для обоих форматов. Модуль ничего не
знает про БД — только чистые функции и dataclass'ы.
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Optional

# --- Деньги ---------------------------------------------------------------

_CURRENCY_NOISE = re.compile(r"(?:руб(?:\.|лей|ля)?|бел(?:орус)?\.?\s*руб(?:\.|ля)?|byn|с\.?р\.?|р\.)", re.IGNORECASE)


def parse_money(raw) -> Optional[float]:
    """Строка с суммой → float. None, если это не число.

    Форматы 1С: «12 697,60» (пробел-тысячи + запятая), «12,697.60»,
    «12697.6», «1 234,56 BYN», «12 697,60 руб.».

    Правила:
      * обе запятые/точки есть — разделителем дробной части считается ТА,
        которая стоит правее (12,697.60 → 12697.60; 12.697,60 → 12697.60);
      * только запятая — запятая дробная (1 234,56 → 1234.56);
      * только точка и вид «1.234.567» — точки разделители тысяч;
      * мусорные слова (руб., BYN) отбрасываются.
    """
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return round(float(raw), 2)
    text = str(raw).replace("\u00a0", " ").replace("\u202f", " ").strip()
    if not text:
        return None
    text = _CURRENCY_NOISE.sub(" ", text)
    text = text.replace(" ", "").replace("'", "")
    text = re.sub(r"[^\d,.\-]", "", text)
    if not text or not re.search(r"\d", text):
        return None
    has_comma, has_dot = "," in text, "." in text
    if has_comma and has_dot:
        decimal_sep = "," if text.rfind(",") > text.rfind(".") else "."
        thousands_sep = "." if decimal_sep == "," else ","
        text = text.replace(thousands_sep, "").replace(decimal_sep, ".")
    elif has_comma:
        text = text.replace(",", ".")
    elif has_dot and re.fullmatch(r"\d{1,3}(?:\.\d{3})+", text):
        # Вид «1.234.567» — точки разделители тысяч, дробной части нет.
        text = text.replace(".", "")
    try:
        value = float(text)
    except ValueError:
        return None
    return round(value, 2)


# --- Даты -----------------------------------------------------------------

_MONTHS_RU = {
    "января": 1, "февраля": 2, "марта": 3, "апреля": 4, "мая": 5, "июня": 6,
    "июля": 7, "августа": 8, "сентября": 9, "октября": 10, "ноября": 11,
    "декабря": 12,
    "январь": 1, "февраль": 2, "март": 3, "апрель": 4, "июнь": 6,
    "июль": 7, "август": 8, "сентябрь": 9, "октябрь": 10, "ноябрь": 11,
    "декабрь": 12,
}


def parse_date(raw) -> Optional[date]:
    """Строка с датой → date. Понимает «28.07.2026», «28 июля 2026 г.»,
    «2026-07-28» и datetime из Excel."""
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    text = str(raw).replace("\u00a0", " ").strip()
    if not text:
        return None
    iso = re.search(r"(\d{4})-(\d{2})-(\d{2})", text)
    if iso:
        try:
            return date(int(iso.group(1)), int(iso.group(2)), int(iso.group(3)))
        except ValueError:
            return None
    dotted = re.search(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", text)
    if dotted:
        try:
            return date(int(dotted.group(3)), int(dotted.group(2)), int(dotted.group(1)))
        except ValueError:
            return None
    month_m = re.search(r"(\d{1,2})\s+([А-Яа-яЁё]+)\s+(\d{4})", text)
    if month_m:
        month = _MONTHS_RU.get(month_m.group(2).lower())
        if month:
            try:
                return date(int(month_m.group(3)), month, int(month_m.group(1)))
            except ValueError:
                return None
    return None


# --- Названия и сравнение --------------------------------------------------

_LEGAL_FORMS = re.compile(
    r"\b(ООО|ОАО|ЗАО|ПАО|ООО\s*и\s*Ко|ЧУП|ЧП|УП|ИП|ГУП|МУП|ФЛ|ЗАО\s*«|"
    r"общество\s+с\s+ограниченной\s+ответственностью|"
    r"частное\s+предприятие|индивидуальный\s+предприниматель|"
    r"государственное\s+предприятие)\b",
    re.IGNORECASE,
)


def normalize_name(value: Optional[str]) -> str:
    """Ключ для сопоставления клиентов и поставщиков: без кавычек, без ОПФ,
    без хвостовых знаков. «ООО "Разумова групп"» → «РАЗУМОВА ГРУПП»,
    «Частное предприятие "Электромаркетплюс"» → «ЭЛЕКТРОМАРКЕТПЛЮС»."""
    if not value:
        return ""
    text = str(value).replace("\u00a0", " ")
    text = text.replace('"', " ").replace("«", " ").replace("»", " ").replace("'", " ")
    text = _LEGAL_FORMS.sub(" ", text)
    text = re.sub(r"[^0-9A-Za-zА-Яа-яЁё]+", " ", text)
    return re.sub(r"\s+", " ", text).strip().upper()


def normalize_unp(value: Optional[str]) -> str:
    """УНП только цифрами: «193 835 633» → «193835633».

    УНП в 1С и в CRM может быть записан по-разному (с пробелами, с
    маской, с ведущими нулями), поэтому сравнивать УНП имеет смысл только
    по цифрам.
    """
    if not value:
        return ""
    return re.sub(r"\D", "", str(value))


# Названия поселений: клиент с таким названием — не организация.
_PLACE_WORDS = (
    "сельсовет", "сельскийсовет", "сельсксовет", "поселковыйсовет",
    "агрогородок", "деревня", "деревни", "деревню",
    "поселок", "поселка", "поселке", "село", "хутор", "городок",
)


def looks_like_place_name(value: Optional[str]) -> bool:
    """Похоже ли название на название поселения, а не на организацию.

    В счёте «Фермерское хозяйство "Важное"» название покупателя стояло
    строкой выше подписи «Покупатель:», и разбор принял за название хвост
    адреса — «Молотковичский сельсовет». Такое имя — не организация:
    клиента с таким названием нельзя заводить молча.
    """
    normalized = normalize_name(value)
    if not normalized:
        return False
    return any(word.lower() in _PLACE_WORDS for word in normalized.split())


# --- Блоки «Покупатель» / «Поставщик» -------------------------------------

_UNP_RE = re.compile(r"УНП\s*[:.\-]?\s*(\d{6,15})", re.IGNORECASE)
_PHONE_RE = re.compile(r"тел\.?\s*:?\s*([+()\d][\d\s\-()]{6,24})", re.IGNORECASE)
_EMAIL_RE = re.compile(r"[\w.\-+]+@[\w.\-]+\.[\w]{2,}")


def _first_comma_outside_quotes(text: str) -> int:
    """Индекс первой запятой вне кавычек (-1, если такой нет).

    Название клиента может содержать запятую внутри кавычек
    («ООО "Разумова, групп"»), и резать по ней нельзя.

    Кавычки бывают двух видов, и раньше они считались одним:
      • прямые — «"»;
      • типографские — «ёлочки» («…»).
    Закрывающая «ёлочка» не закрывала прямую кавычку (и наоборот), из-за
    чего запятая после названия считалась «внутри кавычек» и название
    проглатывало адрес: «Общество с ограниченной ответственностью
    «Свет в доме», 220140, г. Минск» → имя с адресом, адрес — None.
    Теперь «ёлочки» — своя пара: « открывает, » закрывает.
    """
    in_quotes = False
    quote_char = ""
    for index, char in enumerate(text):
        if char == "«":
            in_quotes, quote_char = True, "«"
        elif char == "»":
            if quote_char == "«":
                in_quotes, quote_char = False, ""
        elif char == '"':
            if not in_quotes:
                in_quotes, quote_char = True, '"'
            elif quote_char == '"':
                in_quotes, quote_char = False, ""
        elif char == "," and not in_quotes:
            return index
    return -1


def parse_party_block(block: str) -> dict:
    """Разбор строки вида «ООО "Разумова групп", УНП 193835633, Республика
    Беларусь, ..., тел.: +375291112121, р/с ...».

    Возвращает dict: name / unp / address / phone / email.

    Имя — до первой запятой вне кавычек: без УНП в счёте иначе в название
    клиента уезжал весь адрес («ООО Разумова группы, Республика Беларусь,
    г. Минск»).
    """
    result = {"name": None, "unp": None, "address": None, "phone": None, "email": None}
    if not block:
        return result
    block = block.replace("\u00a0", " ")
    unp_m = _UNP_RE.search(block)
    phone_m = _PHONE_RE.search(block)
    email_m = _EMAIL_RE.search(block)
    if unp_m:
        result["unp"] = unp_m.group(1)
    if phone_m:
        result["phone"] = re.sub(r"\s+", " ", phone_m.group(1)).strip(" ,;")
    if email_m:
        result["email"] = email_m.group(0)

    if unp_m:
        head_raw = block[:unp_m.start()]
        address_start = unp_m.end()
    else:
        head_raw = block[:phone_m.start()] if phone_m else block
        address_start = None

    comma = _first_comma_outside_quotes(head_raw)
    if comma >= 0:
        result["name"] = head_raw[:comma].strip(" ,;")
        if address_start is None:
            address_start = comma + 1
    else:
        result["name"] = head_raw.strip(" ,;")
        if address_start is None:
            address_start = len(head_raw)

    address = ""
    if phone_m and phone_m.start() > address_start:
        address = block[address_start:phone_m.start()]
    elif not phone_m and address_start < len(block):
        address = block[address_start:]
    # Хвостовые банковские реквизиты в адрес не попадают.
    address = re.split(r"\s*р/с\b|\s*р\.с\.", address)[0].strip(" ,;:")
    result["address"] = address or None
    return result


# --- Позиции счёта ---------------------------------------------------------

_MONEY_TOKEN_RE = re.compile(r"^[-+]?\d[\d\u00a0 ,.]*\d$|^[-+]?\d$")
_PERCENT_TOKEN_RE = re.compile(r"^[-+]?\d+(?:[.,]\d+)?\s*%$")


def _merge_numeric_tokens(tokens: list) -> list:
    """Склеивает «2» + «350,21» → «2 350,21».

    Текст PDF разбит по пробелам, поэтому «2 350,21» приходит двумя
    токенами. Склеиваем только если первый токен — голые цифры, а второй
    начинается с цифры и содержит запятую или точку (т.е. дробное число).

    Токен — тройка (текст, начало, конец).
    """
    merged: list = []
    for token in tokens:
        if merged:
            prev = merged[-1]
            if (prev[0].isdigit()
                    and token[0][:1].isdigit()
                    and ("," in token[0] or "." in token[0])
                    and not token[0].endswith("%")):
                merged[-1] = (prev[0] + " " + token[0], prev[1], token[2])
                continue
        merged.append(token)
    return merged


def _parse_item_line(line: str):
    """Строка позиции счёта → dict или None.

    Разбор с конца: у 1С строка позиции заканчивается «цена, стоимость,
    ставка НДС, сумма НДС, всего с НДС». Перед ценой идут количество и
    единица измерения, а до них — наименование (может быть на нескольких
    строках выше — их собирает вызывающий код).

    Токен — тройка (текст, начало, конец).
    """
    raw_tokens = [(m.group(), m.start(), m.end()) for m in re.finditer(r"\S+", line)]
    if not raw_tokens:
        return None
    tokens = _merge_numeric_tokens(raw_tokens)

    percent_index = None
    for index, (text, _s, _e) in enumerate(tokens):
        if _PERCENT_TOKEN_RE.match(text.replace(" ", "")):
            percent_index = index
            break
    if percent_index is None or percent_index + 2 >= len(tokens):
        return None
    vat_token = tokens[percent_index + 1]
    total_token = tokens[percent_index + 2]
    if not _MONEY_TOKEN_RE.match(vat_token[0]) or not _MONEY_TOKEN_RE.match(total_token[0]):
        return None

    money_before = [
        index for index in range(percent_index)
        if _MONEY_TOKEN_RE.match(tokens[index][0])
    ]
    if len(money_before) < 2:
        return None
    cost_index = money_before[-1]
    price_index = money_before[-2]
    if cost_index <= price_index:
        return None

    # Количество и единица измерения — прямо перед ценой.
    qty = None
    unit = None
    qty_start = tokens[price_index][1]
    if price_index >= 1 and _MONEY_TOKEN_RE.match(tokens[price_index - 1][0]):
        qty_token = tokens[price_index - 1]
        qty = parse_money(qty_token[0])
        qty_start = qty_token[1]
    elif price_index >= 2 and _MONEY_TOKEN_RE.match(tokens[price_index - 2][0]):
        qty_token = tokens[price_index - 2]
        unit_token = tokens[price_index - 1]
        qty = parse_money(qty_token[0])
        unit = unit_token[0]
        qty_start = qty_token[1]

    # Наименование — от конца номера позиции до начала количества.
    name_start = 0
    if tokens[0][0].isdigit():
        name_start = tokens[0][2]
    name_part = line[name_start:qty_start].strip(" ,;|")

    return {
        "name": name_part,
        "qty": qty,
        "unit": unit,
        "price": parse_money(tokens[price_index][0]),
        "amount": parse_money(tokens[cost_index][0]),
        "vat_rate": parse_money(tokens[percent_index][0].rstrip("%").strip()),
        "vat": parse_money(vat_token[0]),
        "total": parse_money(total_token[0]),
    }


# Слова шапки таблицы: по ним отсеиваются перенесённые подписи колонок
# («Коли-» / «чество», «Ставка» / «НДС»), которые иначе попали бы в
# наименование первой позиции.
_HEADER_WORDS = {
    "товары", "товар", "работы", "услуги", "количество", "коли", "честв",
    "чество", "ед", "изм", "цена", "стоимость", "ставка", "ндс", "сумма",
    "всего", "итого", "покупатель", "поставщик", "счет", "счёт",
}


def _is_header_continuation(line: str) -> bool:
    """Перенесённая подпись колонки, а не наименование позиции."""
    stripped = line.strip()
    if not stripped or any(char.isdigit() for char in stripped):
        return False
    words = [word.strip(" ,;:.()\"'").lower() for word in stripped.split()]
    words = [word for word in words if word]
    if not words or len(words) > 4:
        return False
    return all(word in _HEADER_WORDS for word in words)


def parse_item_lines(lines: list) -> list:
    """Позиции из строк таблицы.

    Наименование может занимать несколько строк: строки, которые не
    разобрались как позиция, копятся и приклеиваются к следующей позиции.
    """
    items: list = []
    pending: list = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        low = stripped.lower()
        if low.startswith(("итого", "всего к оплате", "сумма ндс", "подписывая")):
            break
        if _is_header_continuation(stripped):
            continue
        # Шапка таблицы («№ Товары … Цена …») — не позиция.
        low_cells = stripped.lower()
        if ("товар" in low_cells or "наименован" in low_cells) and "цена" in low_cells:
            continue
        parsed = _parse_item_line(stripped)
        if parsed is None:
            pending.append(stripped)
            continue
        name = " ".join(pending + [parsed["name"]]).strip()
        parsed["name"] = re.sub(r"\s+", " ", name)
        pending = []
        if not parsed["name"]:
            continue
        items.append(parsed)
    return items


# --- Итоги счёта -----------------------------------------------------------

_TOTAL_PATTERNS = (
    r"Итого\s+с\s+НДС\s*:?\s*([\d\u00a0 ,.]+)",
    r"Итого\s*:?\s*([\d\u00a0 ,.]+)",
    r"Всего\s+к\s+оплате\s+сумма\s+с\s+НДС\s*:?\s*([\d\u00a0 ,.]+)",
    r"Всего\s+к\s+оплате\s*:?\s*([\d\u00a0 ,.]+)",
)
_VAT_PATTERN = r"Сумма\s+НДС\s*:?\s*([\d\u00a0 ,.]+)"
_TITLE_PATTERN = re.compile(
    r"(?:Счет|Счёт|СЧЕТ)\s*(?:на\s+оплату)?\s*№\s*([^\s,;]+)\s*(?:от\s+(.+))?",
    re.IGNORECASE,
)


def _find_total(text: str) -> Optional[float]:
    for pattern in _TOTAL_PATTERNS:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            value = parse_money(match.group(1))
            if value is not None:
                return value
    return None


def _find_vat(text: str) -> Optional[float]:
    match = re.search(_VAT_PATTERN, text, re.IGNORECASE)
    if match:
        return parse_money(match.group(1))
    return None


# --- Результат разбора -----------------------------------------------------


@dataclass
class ParsedParty:
    name: Optional[str] = None
    unp: Optional[str] = None
    address: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None


@dataclass
class ParsedItem:
    name: str
    qty: Optional[float] = None
    unit: Optional[str] = None
    price: Optional[float] = None
    amount: Optional[float] = None


@dataclass
class ParsedInvoice:
    file_name: str = ""
    source_format: str = ""
    number: Optional[str] = None
    date: Optional[date] = None
    supplier: ParsedParty = field(default_factory=ParsedParty)
    buyer: ParsedParty = field(default_factory=ParsedParty)
    total: Optional[float] = None
    vat_total: Optional[float] = None
    currency: str = "BYN"
    items: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    # Название покупателя похоже на название поселения («сельсовет»)
    # — клиента с таким именем нельзя заводить молча.
    buyer_name_suspicious: bool = False

    def add_warning(self, text: str) -> None:
        if text and text not in self.warnings:
            self.warnings.append(text)


class InvoiceParseError(Exception):
    """Файл не похож на счёт (или не читается)."""


def _check_buyer_name(invoice: ParsedInvoice) -> None:
    """Название покупателя не похоже на организацию — предупредить.

    Разбор может отдать названием покупателя хвост адреса («Молотковичский
    сельсовет» вместо «Фермерское хозяйство "Важное"»). Такого клиента
    нельзя заводить молча — интерфейс должен показать предупреждение и
    попросить подтвердить имя.
    """
    name = invoice.buyer.name
    if not name:
        return
    if looks_like_place_name(name):
        invoice.buyer_name_suspicious = True
        invoice.add_warning(
            f"Название покупателя «{name}» похоже на название поселения — "
            "проверьте, что это за клиент"
        )
        return
    if _looks_like_address_fragment(name):
        # Название не нашлось — остался кусок адреса. Молча заводить
        # такого клиента нельзя: имя надо подтвердить глазами.
        invoice.buyer_name_suspicious = True
        invoice.add_warning(
            f"Название покупателя «{name}» похоже на часть адреса — "
            "проверьте, что это за клиент"
        )


# --- PDF -------------------------------------------------------------------

_PDF_BLOCK_END_MARKERS = (
    "поставщик:",
    "счет на оплату является",
    "счёт на оплату является",
    "товары (работы",
    "товары(работы",
    "итого",
    "сумма ндс",
    "всего к оплате",
    "подписывая",
)


def _pdf_text_blocks(text: str, label: str) -> str:
    """Текст блока «Покупатель: …» / «Поставщик: …»."""
    return _pdf_party_regions(text).get(label, "")


# Подписи сторон в печатной форме 1С.
_PARTY_LABELS = ("Поставщик:", "Покупатель:", "Заказчик:")
# Строки, которые не могут быть частью блока стороны: заголовок документа.
_TITLE_HINTS = ("счет на оплату", "счет-фактура", "счёт-фактура", "счет №", "счёт №")
# Начала строк с реквизитами — они принадлежат блоку, а не его началу.
_BANK_LINE_STARTS = (
    "р/с", "р.с.", "р/сч", "р.с.ч", "к/с", "бик", "в банке", "в «", "в \"",
    "адрес банка", "корреспондент", "unn", "by",
)


def _looks_like_bank_details(line: str) -> bool:
    """Хвост банковских реквизитов («р/с … в банке …»), а не начало блока."""
    text = line.strip().lower()
    if text.startswith(_BANK_LINE_STARTS):
        return True
    if text.startswith("by") and len(text) > 2 and text[2].isdigit():
        return True
    return " в банке " in text or " бик " in text


# Улицы и проезды в адресах: «пр-д», «ул.», «мкр.»… Название организации
# такой приметы не имеет, а обрывок адреса — имеет.
_ADDRESS_TOKENS = frozenset({
    "пр-д", "прд", "пр-т", "прт", "ул", "улица", "пер", "переулок",
    "мкр", "микрорайон", "бул", "бульвар", "наб", "набережная",
    "тракт", "проезд", "шоссе", "спуск", "подъезд", "проспект",
    "этаж", "кабинет", "комната", "помещение", "офис",
})

# Номер дома с буквой: «Тарасовский 2А», «д. 5Б». Только кириллица —
# «МТС 5G» названием адреса не является.
_HOUSE_NUMBER_RE = re.compile(r"(?:^|[\s,;])\d{1,4}[А-Яа-я](?=$|[\s,;()])")


def _looks_like_address_fragment(value: Optional[str]) -> bool:
    """Похоже ли «название» на обрывок адреса, а не на организацию.

    В печатной форме 1С подпись «Покупатель:» бывает прижата к последней
    строке блока: название с УНП стоит строкой выше, а строка с подписью
    начинается с хвоста адреса. Так напечатан счёт № 1898 от 29.12.2026 —
    строка с подписью начиналась с «Тарасово пр-д Тарасовский 2А
    (многофункциональный комплекс», и разбор отдавал этот обрывок адреса
    клиенту вместо «ООО "ВинГлав"».

    Признаки обрывка адреса:
      • открытая скобка — адрес обрезан на середине («… 2А (многофункциональный»);
      • улица/проезд/этаж отдельным словом;
      • номер дома с буквой («2А»);
      • название поселения (сельсовет, деревня).
    """
    head = (value or "").strip()
    if not head:
        return False
    if head.count("(") > head.count(")"):
        # Скобка открыта и не закрыта — строка обрезана.
        return True
    for token in re.split(r"[\s,;()]+", head):
        cleaned = token.strip("«»\"'").rstrip(".").lower()
        if cleaned in _ADDRESS_TOKENS:
            return True
    if _HOUSE_NUMBER_RE.search(head):
        return True
    return looks_like_place_name(head)


def _looks_like_party_name(value: Optional[str]) -> bool:
    """Похоже ли начало блока на название организации.

    Название в счёте 1С — с ОПФ («ООО "Разумова групп"»), в кавычках или
    «Имя Фамилия»; хвост адреса («сельсовет», «д. Домашицы») под это не
    подходит. По нему мы понимаем, что название блока стоит строкой выше.
    """
    head = (value or "").strip()
    if not head:
        return False
    first = head.split(",")[0].strip()
    if not first:
        return False
    if first[:1].isalpha() and not first[:1].isupper():
        # Начинается со строчной буквы — это обрывок адреса или хвост фразы.
        return False
    low = first.lower()
    if low.startswith(("тел", "факс", "e-mail", "email", "р/с", "р.с", "унп",
                       "у.н.п", "банк", "в банке", "бик", "адрес", "корр",
                       "инн", "www", "д.", "ул.", "сч", "к/с", "счет")):
        return False
    if _looks_like_address_fragment(head):
        # Обрывок адреса вместо названия — название строкой выше.
        return False
    return first[:1].isalpha()


def _pdf_party_regions(text: str) -> dict:
    """Блоки сторон из шапки PDF: подпись → текст блока.

    Зачем: в печатной форме 1С подпись стороны не всегда стоит в начале
    блока, и это ломало разбор:

      • подпись на первой строке блока (обычный случай);
      • подпись на отдельной строке, блок идёт ниже (форма «Элсви»);
      • подпись прижата к ПОСЛЕДНЕЙ строке блока, а название с УНП стоят
        строкой выше. Так напечатан счёт «Фермерское хозяйство "Важное"»:
        строка с подписью «Покупатель:» начиналась с хвоста адреса
        («Молотковичский сельсовет, д. Домашицы…»), а название и УНП стояли
        строкой выше. Разбор брал блок от подписи — и получал клиента
        «сельсовет» вместо «Фермерское хозяйство "Важное"».

    Разбор двухпроходный. Сначала блок собирается как есть — от строки с
    подписью и дальше. Если название из него похоже на организацию, всё
    хорошо. Если нет («сельсовет», «д. Домашицы»), значит блок начался
    выше: пробуем добавить строки сверху (по одной, подряд, в той же
    колонке) и смотрим, появится ли название организации. Такой порядок
    важен: колонка сама по себе не отличает «название строкой выше» от
    «хвоста блока предыдущей стороны» (в форме «ТехЛинк» данные поставщика
    стоят в той же колонке, что и текст покупателя).
    """
    lines = text.splitlines()
    marks = []
    seen = set()
    for index, line in enumerate(lines):
        low = line.lower()
        for label in _PARTY_LABELS:
            if label in seen:
                continue
            position = low.find(label.lower())
            if position < 0:
                continue
            seen.add(label)
            marks.append({"index": index, "pos": position, "label": label})
            break
    if not marks:
        return {}

    # Базовые границы блока: от строки с подписью до следующей подписи или
    # до метки конца шапки.
    for position, mark in enumerate(marks):
        end = len(lines)
        if position + 1 < len(marks):
            end = marks[position + 1]["index"]
        for index in range(mark["index"] + 1, end):
            low = lines[index].lower()
            if any(marker in low for marker in _PDF_BLOCK_END_MARKERS):
                end = index
                break
        mark["end"] = end
        mark["start"] = mark["index"]

    def block_text(mark, start, end):
        """Текст блока: строки[start:end], подпись убрана, строки склеены."""
        pieces = []
        for index in range(start, end):
            piece = lines[index].strip()
            if index == mark["index"]:
                piece = (
                    lines[index][:mark["pos"]]
                    + lines[index][mark["pos"] + len(mark["label"]):]
                ).strip()
            if piece:
                pieces.append(piece)
        return " ".join(pieces)

    # Второй проход: если название из базового блока не похоже на
    # организацию — пробуем начать блок строкой выше.
    for position, mark in enumerate(marks):
        base = block_text(mark, mark["start"], mark["end"])
        if _looks_like_party_name(parse_party_block(base)["name"]):
            continue
        line = lines[mark["index"]]
        after = line[mark["pos"] + len(mark["label"]):]
        offset = len(after) - len(after.lstrip())
        content_column = mark["pos"] + len(mark["label"]) + offset
        for step in range(1, 4):
            up = mark["index"] - step
            if up < 0:
                break
            candidate = lines[up]
            if not candidate.strip():
                break
            low = candidate.lower()
            if any(label.lower() in low for label in _PARTY_LABELS):
                break
            if any(hint in low for hint in _TITLE_HINTS):
                break
            if _looks_like_bank_details(candidate):
                break
            first = len(candidate) - len(candidate.lstrip())
            if abs(first - content_column) > 4:
                break
            extended = block_text(mark, up, mark["end"])
            if not _looks_like_party_name(parse_party_block(extended)["name"]):
                continue
            mark["start"] = up
            if position > 0:
                # Строки сверху принадлежали предыдущей стороне — отдаём их.
                previous = marks[position - 1]
                previous["end"] = min(previous["end"], up)
            break

    regions = {}
    for mark in marks:
        regions[mark["label"]] = block_text(mark, mark["start"], mark["end"])
    return regions


def parse_pdf(data: bytes, file_name: str = "") -> ParsedInvoice:
    """Разбор счёта из PDF."""
    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover — зависимость в requirements
        raise InvoiceParseError("PDF-разбор недоступен: не установлен pypdf") from exc

    try:
        reader = PdfReader(io.BytesIO(data))
    except Exception as exc:
        raise InvoiceParseError(f"Не удалось прочитать PDF: {exc}") from exc

    page_texts: list = []
    for page in reader.pages:
        text = ""
        try:
            text = page.extract_text(extraction_mode="layout") or ""
        except Exception:
            text = ""
        if not text.strip():
            try:
                text = page.extract_text() or ""
            except Exception:
                text = ""
        page_texts.append(text)

    full_text = "\n".join(page_texts)
    if not full_text.strip():
        raise InvoiceParseError("PDF без текстового слоя — нужен скан или другой файл")

    invoice = ParsedInvoice(file_name=file_name, source_format="pdf")

    title_match = _TITLE_PATTERN.search(full_text)
    if title_match:
        invoice.number = title_match.group(1).strip(" .,:;")
        invoice.date = parse_date(title_match.group(2))
    if not invoice.number:
        stem = re.sub(r"\.[Pp][Dd][Ff]$", "", file_name or "")
        digits = re.search(r"(\d{2,})", stem)
        if digits:
            invoice.number = digits.group(1)
            invoice.add_warning("Номер счёта взят из имени файла")

    supplier_block = _pdf_text_blocks(full_text, "Поставщик:")
    buyer_block = _pdf_text_blocks(full_text, "Покупатель:")
    if not buyer_block:
        buyer_block = _pdf_text_blocks(full_text, "Заказчик:")
    supplier = parse_party_block(supplier_block)
    buyer = parse_party_block(buyer_block)
    invoice.supplier = ParsedParty(**supplier)
    invoice.buyer = ParsedParty(**buyer)
    _check_buyer_name(invoice)

    invoice.total = _find_total(full_text)
    invoice.vat_total = _find_vat(full_text)

    # Позиции: строки таблицы. Шапка таблицы начинается с «Товары»,
    # итоги — с «Итого».
    table_lines: list = []
    started = False
    for page_text in page_texts:
        for line in page_text.splitlines():
            low = line.strip().lower()
            if not started:
                if "товары" in low and ("цена" in low or "количеств" in low or "ед. изм" in low):
                    started = True
                continue
            table_lines.append(line)
    invoice.items = parse_item_lines(table_lines)

    if invoice.total is None and invoice.items:
        invoice.total = round(sum(item["total"] or 0 for item in invoice.items), 2)
        invoice.add_warning("Итог счёта посчитан по позициям")
    if invoice.vat_total is None and invoice.items:
        invoice.vat_total = round(sum(item.get("vat") or 0 for item in invoice.items), 2)

    if not invoice.buyer.name:
        invoice.add_warning("Покупатель не распознан — заполните вручную")
    if invoice.total is None:
        invoice.add_warning("Сумма счёта не распознана — заполните вручную")
    return invoice


# --- XLSX ------------------------------------------------------------------

_XLSX_NUMBER_LABELS = ("номер счета", "номер счёта", "№ счета", "№ счёта", "счет №", "счёт №", "счет на оплату", "счёт на оплату")
_XLSX_DATE_LABELS = ("дата счета", "дата счёта", "дата", "от ")
_XLSX_TOTAL_LABELS = ("итого с ндс", "итого", "всего к оплате", "всего с ндс")
_XLSX_VAT_LABELS = ("сумма ндс", "ндс")

# Заголовок документа: «Счет-фактура № 00ЦБ-35446 от 28 декабря 2026 г.».
# Номер в счёте-фактуре буквенный («00ЦБ-35446»), поэтому в класс входят и
# буквы, и цифры.
_XLSX_TITLE_PATTERN = re.compile(
    r"№\s*([0-9A-Za-zА-Яа-я][0-9A-Za-zА-Яа-я\-/]*)\s+от\s+([^,;\n]{4,40})"
)

# Признаки названия организации в шапке «Счет-фактуры»: форма собственности
# или слово «общество/предприятие/компания». Одиночные «АО» и «УП» сюда не
# входят: ими полно адресов и названий банков.
_COMPANY_NAME_MARKERS = (
    "ооо", "оао", "зао", "пао", "нпо", "одо", "чуп", "гуп", "муп", "фл",
    "общество", "предприятие", "компания", "фирма", "трейдинг", "комбинат",
    "завод", "агрофирма", "производство",
)

_ITEM_HEADER_KEYS = {
    "name": ("товары", "товар ", "наименование", "номенклатура", "описание"),
    "qty": ("количество", "кол-во", "кол.о", "количество,"),
    "unit": ("ед. изм", "ед изм", "единица", "ед."),
    "price": ("цена",),
    "cost": ("стоимость",),
    "rate": ("ставка",),
    "vat": ("сумма ндс", "ндс"),
    "total": ("всего", "итого"),
}


def _cell_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%d.%m.%Y")
    if isinstance(value, date):
        return value.strftime("%d.%m.%Y")
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _xlsx_rows(data: bytes) -> list:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:  # pragma: no cover — зависимость в requirements
        raise InvoiceParseError("Excel-разбор недоступен: не установлен openpyxl") from exc
    try:
        workbook = load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    except Exception as exc:
        raise InvoiceParseError(f"Не удалось прочитать Excel: {exc}") from exc
    rows: list = []
    try:
        for sheet in workbook.worksheets:
            for row in sheet.iter_rows(values_only=True):
                rows.append([_cell_text(cell) for cell in row])
    finally:
        try:
            workbook.close()
        except Exception:
            pass
    return rows


def _xlsx_value_after(rows: list, row_index: int, col_index: int, rest: str) -> str:
    """Значение подписи: хвост ячейки, иначе соседняя ячейка, иначе
    следующая непустая строка."""
    if rest:
        return rest.strip(" ,;:")
    row = rows[row_index] if row_index < len(rows) else []
    for col in range(col_index + 1, len(row)):
        if row[col].strip():
            return row[col].strip()
    for next_index in range(row_index + 1, min(row_index + 3, len(rows))):
        for cell in rows[next_index]:
            if cell.strip():
                return cell.strip()
    return ""


def _xlsx_match_label(cell: str, labels) -> tuple:
    """Совпадение подписи в начале ячейки → (метка, хвост ячейки).

    Двоеточие режем только если его нет в самой подписи: иначе у ячейки
    «Покупатель: ООО "Ромашка", тел.: +375…» хвост отрезался бы по
    «тел.:» и в имя клиента попал бы телефон.
    """
    low = cell.strip().lower()
    if not low:
        return None, ""
    for label in labels:
        if low.startswith(label):
            rest = cell.strip()[len(label):]
            if not label.endswith(":") and ":" in rest:
                rest = rest.split(":", 1)[1]
            return label, rest
    return None, ""


def _xlsx_party_label_ok(cell: str, row_index: int, header_index) -> bool:
    """Похоже ли «Покупатель:»/«Поставщик:» на подпись стороны, а не на
    подпись под подписью.

    В «Счет-фактуре» внизу есть блок подписей: «Поставщик» и «Покупатель»
    без значения. Такая подпись стоит НИЖЕ таблицы позиций — и если её
    принять за подпись стороны, продавцом становится слово «Покупатель»
    (было: в базу попадал поставщик «Покупатель» с суммой из количества
    товаров). Настоящая подпись стороны — либо с двоеточием, либо стоит
    в шапке документа, выше таблицы.
    """
    if ":" in cell:
        return True
    if header_index is None:
        return True
    return row_index < header_index


def _looks_like_company_name(text: str) -> bool:
    """Похоже ли на название организации, а не на адрес или строку реквизитов.

    Название узнаём по форме собственности («ООО», «ЧП», «Общество…») или по
    кавычкам вокруг имени. Адрес начинается с индекса и города, телефон — с
    «тел.» — такие строки названием не считаются.
    """
    low = text.strip().lower()
    if not low:
        return False
    if '"' in text or "«" in text or "»" in text:
        return True
    if any(marker in low for marker in _COMPANY_NAME_MARKERS):
        return True
    if low.startswith(("тел", "факс", "e-mail", "www", "сайт", "р/с", "унп", "банк")):
        return False
    if re.match(r"^\d{6}\b", low):  # индекс в начале адреса
        return False
    return False


def _xlsx_issuer(rows: list, limit: int) -> str:
    """Продавец из шапки документа — когда подписи «Поставщик:» нет.

    В «Счет-фактуре» продавец стоит в шапке без подписи: название, адрес
    с телефоном и УНП — в одной колонке. Ищем ячейку с УНП (не в строке
    стороны — там УНП покупателя) и берём ту же колонку: выше — название
    (первая ячейка, похожая на название организации) и адрес, ниже — УНП.
    """
    head = rows[:limit] if limit and limit > 0 else rows
    for row_index, row in enumerate(head):
        for col, cell in enumerate(row):
            if "унп" not in cell.lower():
                continue
            low_row = " ".join(value.lower() for value in head[row_index])
            if any(word in low_row for word in ("покупател", "заказчик", "поставщик")):
                continue  # это УНП другой стороны
            name_row = None
            fallback_row = None
            for up in range(row_index - 1, -1, -1):
                if col >= len(head[up]) or not head[up][col].strip():
                    continue
                if fallback_row is None:
                    fallback_row = up
                if _looks_like_company_name(head[up][col]):
                    name_row = up
                    break
            if name_row is None:
                name_row = fallback_row
            if name_row is None:
                continue
            parts = []
            for index in range(name_row, row_index + 1):
                if col < len(head[index]) and head[index][col].strip():
                    parts.append(head[index][col].strip())
            if parts:
                return ", ".join(parts)
    return ""


def _xlsx_items_header(rows: list):
    """Шапка таблицы позиций → (индекс строки, {поле: колонка})."""
    for index, row in enumerate(rows):
        low_cells = [cell.lower() for cell in row]
        if not any("товар" in cell or "наименован" in cell or "номенклатур" in cell for cell in low_cells):
            continue
        if not any("цена" in cell for cell in low_cells):
            continue
        columns: dict = {}
        for col, cell in enumerate(low_cells):
            for key, keys in _ITEM_HEADER_KEYS.items():
                if key in columns:
                    continue
                if any(marker in cell for marker in keys):
                    columns[key] = col
                    break
        return index, columns
    return None, {}


def _xlsx_table_end(rows: list, header_index: int) -> int:
    """Индекс строки, где таблица позиций заканчивается («Итого …»)."""
    for index in range(header_index + 1, len(rows)):
        joined = " ".join(cell.lower() for cell in rows[index]).strip()
        if joined.startswith(("итого", "всего к оплате", "сумма ндс")):
            return index
    return len(rows)


def _xlsx_items(rows: list, header_index: int, columns: dict) -> list:
    """Позиции из Excel: строки под шапкой до строки итогов."""
    items: list = []
    name_col = columns.get("name")
    if name_col is None:
        return items
    for row in rows[header_index + 1:_xlsx_table_end(rows, header_index)]:
        if not any(cell.strip() for cell in row):
            continue
        if name_col >= len(row):
            continue
        name = row[name_col].strip()
        if not name:
            continue
        qty = parse_money(row[columns["qty"]]) if "qty" in columns and columns["qty"] < len(row) else None
        unit = row[columns["unit"]].strip() if "unit" in columns and columns["unit"] < len(row) else None
        price = parse_money(row[columns["price"]]) if "price" in columns and columns["price"] < len(row) else None
        amount = parse_money(row[columns["cost"]]) if "cost" in columns and columns["cost"] < len(row) else None
        total = parse_money(row[columns["total"]]) if "total" in columns and columns["total"] < len(row) else None
        if total is None and amount is None and price is None:
            continue
        items.append({
            "name": re.sub(r"\s+", " ", name),
            "qty": qty,
            "unit": unit or None,
            "price": price,
            "amount": amount if amount is not None else total,
            "total": total if total is not None else amount,
        })
    return items


def parse_xlsx(data: bytes, file_name: str = "") -> ParsedInvoice:
    """Разбор счёта из Excel (выгрузка 1С)."""
    rows = _xlsx_rows(data)
    if not rows:
        raise InvoiceParseError("Excel-файл пуст")

    invoice = ParsedInvoice(file_name=file_name, source_format="xlsx")
    buyer_text = ""
    supplier_text = ""
    number_text = ""
    date_text = ""
    total_text = ""
    vat_text = ""

    # Таблица позиций: подписи внутри неё («Всего с НДС» в шапке) не должны
    # перехватывать итог счёта — их пропускаем.
    header_index, columns = _xlsx_items_header(rows)
    table_end = _xlsx_table_end(rows, header_index) if header_index is not None else -1

    # Итог и НДС — из строки «Итого» по КОЛОНКАМ таблицы. В «Счет-фактуре»
    # там стоят ещё количество и масса, и «следующая ячейка» после слова
    # «Итого» — это количество товаров, а не сумма (было: в сделку уходила
    # сумма 100,00 вместо 1 182,95).
    total_value = None
    vat_value = None
    if header_index is not None and 0 <= table_end < len(rows):
        totals_row = rows[table_end]
        if "total" in columns and columns["total"] < len(totals_row):
            total_value = parse_money(totals_row[columns["total"]])
        if "vat" in columns and columns["vat"] < len(totals_row):
            vat_value = parse_money(totals_row[columns["vat"]])

    for row_index, row in enumerate(rows):
        if header_index is not None and header_index <= row_index < table_end:
            continue
        for col, cell in enumerate(row):
            if not cell.strip():
                continue
            if not buyer_text:
                matched, rest = _xlsx_match_label(cell, ("покупатель:", "покупатель", "заказчик:", "заказчик"))
                if matched and _xlsx_party_label_ok(cell, row_index, header_index):
                    buyer_text = _xlsx_value_after(rows, row_index, col, rest)
            if not supplier_text:
                matched, rest = _xlsx_match_label(cell, ("поставщик:", "поставщик"))
                if matched and _xlsx_party_label_ok(cell, row_index, header_index):
                    supplier_text = _xlsx_value_after(rows, row_index, col, rest)
            if not number_text:
                matched, rest = _xlsx_match_label(cell, _XLSX_NUMBER_LABELS)
                if matched:
                    number_text = _xlsx_value_after(rows, row_index, col, rest)
            if not date_text:
                matched, rest = _xlsx_match_label(cell, ("дата счета", "дата счёта", "дата"))
                if matched:
                    date_text = _xlsx_value_after(rows, row_index, col, rest)
            if not total_text:
                matched, rest = _xlsx_match_label(cell, _XLSX_TOTAL_LABELS)
                if matched:
                    total_text = _xlsx_value_after(rows, row_index, col, rest)
            if not vat_text:
                matched, rest = _xlsx_match_label(cell, ("сумма ндс",))
                if matched:
                    vat_text = _xlsx_value_after(rows, row_index, col, rest)

    # Продавец без подписи («Счет-фактура»): берём из шапки документа.
    if not supplier_text:
        supplier_text = _xlsx_issuer(rows, header_index if header_index is not None else len(rows))

    buyer = parse_party_block(buyer_text)
    supplier = parse_party_block(supplier_text)
    invoice.buyer = ParsedParty(**buyer)
    invoice.supplier = ParsedParty(**supplier)
    _check_buyer_name(invoice)

    if number_text:
        number_match = re.search(r"№?\s*([0-9A-Za-zА-Яа-я\-/]+)", number_text)
        if number_match:
            invoice.number = number_match.group(1).strip(" .,:;")
    if date_text:
        invoice.date = parse_date(date_text)
    if invoice.date is None:
        # Дата часто стоит в заголовке: «Счет на оплату № 1002 от 28.07.2026».
        joined = " ".join(" ".join(row) for row in rows[:5])
        date_match = re.search(r"от\s+([^,;]{4,40})", joined, re.IGNORECASE)
        if date_match:
            invoice.date = parse_date(date_match.group(1))
    if invoice.number is None or invoice.date is None:
        # Заголовок «Счет-фактура № 00ЦБ-35446 от 28 декабря 2026 г.» —
        # он ниже пятой строки, и подписи «номер счёта» в нём нет.
        for row in rows[:20]:
            joined = " ".join(cell for cell in row if cell.strip())
            title_match = _XLSX_TITLE_PATTERN.search(joined)
            if not title_match:
                continue
            if invoice.number is None:
                invoice.number = title_match.group(1).strip(" .,:;")
            if invoice.date is None:
                invoice.date = parse_date(title_match.group(2))
            break
    if total_value is not None:
        invoice.total = total_value
    elif total_text:
        invoice.total = parse_money(total_text)
    if vat_value is not None:
        invoice.vat_total = vat_value
    elif vat_text:
        invoice.vat_total = parse_money(vat_text)

    invoice.items = _xlsx_items(rows, header_index, columns) if header_index is not None else []
    if invoice.total is None and invoice.items:
        invoice.total = round(sum(item.get("total") or 0 for item in invoice.items), 2)
        invoice.add_warning("Итог счёта посчитан по позициям")

    if not invoice.buyer.name:
        invoice.add_warning("Покупатель не распознан — заполните вручную")
    if invoice.total is None:
        invoice.add_warning("Сумма счёта не распознана — заполните вручную")
    return invoice


# --- Точка входа -----------------------------------------------------------

SUPPORTED_EXTENSIONS = {".pdf", ".xlsx", ".xlsm"}


def parse_invoice_file(file_name: str, data: bytes) -> ParsedInvoice:
    """Разбор счёта по расширению файла."""
    name = (file_name or "").lower()
    if name.endswith(".pdf"):
        return parse_pdf(data, file_name)
    if name.endswith((".xlsx", ".xlsm")):
        return parse_xlsx(data, file_name)
    if name.endswith(".xls"):
        raise InvoiceParseError(
            "Формат .xls (старый Excel) не поддерживается — выгрузите счёт из 1С в .xlsx или .pdf"
        )
    raise InvoiceParseError(
        "Поддерживаются только .pdf и .xlsx (выгрузка счёта из 1С)"
    )
