"""Импорт счёта из 1С: разбор файла и контракт API.

Что закрыто:

* разбор денег и дат в форматах 1С («12 697,60», «28 июля 2026 г.»,
  «28.07.2026») — это основа, из которой собираются все остальные числа;
* разбор блока «Покупатель: ООО "Разумова групп", УНП 193835633, …»:
  имя, УНП, адрес, телефон;
* разбор таблицы позиций PDF (строки в режиме layout: наименование может
  занимать несколько строк, «2 350,21» приходит двумя токенами) — сумма
  позиций должна сойтись с итогом счёта;
* разбор выгрузки 1С в Excel: подписи в ячейках, шапка таблицы позиций и
  строка «Итого с НДС» (подпись «Всего с НДС» из ШАПКИ таблицы не должна
  перехватывать итог счёта);
* API: предпросмотр ничего не пишет в БД; подтверждение заводит клиента
  (если его нет) и карточку с суммой; повторный импорт того же счёта не
  плодит клиентов; чужой tenant и нулевая сумма отвергаются.

Позиции (товары) счёта в описание карточки по умолчанию НЕ пишутся — флаг
CRM_INVOICE_ITEMS выключен (решение владельца).
"""
import io
import os
from datetime import date

import pytest

import models
import routers.invoice_import_router as invoice_router
from conftest import DEFAULT_TEST_TENANT_ID
from services.invoice_parser import (
    _looks_like_address_fragment,
    _pdf_party_regions,
    looks_like_place_name,
    normalize_name,
    parse_date,
    parse_invoice_file,
    parse_item_lines,
    parse_money,
    parse_party_block,
)


# --- образцы ----------------------------------------------------------------

# Три строки позиции в том виде, в каком их отдаёт PDF (режим layout):
# наименование на нескольких строках, «2 350,21» разделено пробелом.
LAYOUT_LINES = [
    "  №         Товары (работы, услуги)            Коли-      Ед. изм.         Цена             Стоимость             Ставка          Сумма НДС                 Всего с НДС",
    "                                               чество                                                               НДС",
    "       ВВГ-Пнг(А)-LS 3х1,5 (К)",
    "       кабель,арт.000007661, страна",
    "       ввоза Россия, страна",
    "  1    происх.Россия                               1,15  км                   2 350,21               2 702,74       20%                      540,55                    3 243,29",
    "       Кабель ВВГпнг 2х1,5, страна",
    "       ввоза Россия, страна происх.",
    "  2    Россия                                       400  м                        1,22                 488,00       20%                       97,60                      585,60",
    "Итого с НДС:   12 697,60",
]


def _xlsx_bytes(rows=None):
    """Выгрузка счёта из 1С в Excel (как её делает 1С)."""
    from openpyxl import Workbook
    if rows is None:
        rows = [
            ["Счет на оплату № 1002 от 28.07.2026"],
            ['Поставщик: ООО "Свет в доме", УНП 692141848, г. Минск, тел.: +375292222476'],
            ['Покупатель: ООО "Разумова групп", УНП 193835633, Республика Беларусь, г. Минск, тел.: +375291112121'],
            [],
            ["№", "Товары (работы, услуги)", "Количество", "Ед. изм.", "Цена",
             "Стоимость", "Ставка НДС", "Сумма НДС", "Всего с НДС"],
            [1, "Кабель ВВГпнг 2х1,5", 400, "м", 1.22, 488.00, "20%", 97.60, 585.60],
            [2, "Труба ПВХ гибкая гофрированная", 600, "м", 0.81, 486.00, "20%", 97.20, 583.20],
            [],
            ["Итого с НДС: 12 697,60"],
        ]
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Счет"
    for row in rows:
        sheet.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


# --- разбор чисел и дат ----------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("12 697,60", 12697.60),
    ("12 697,60 руб.", 12697.60),
    ("1 234,56 BYN", 1234.56),
    ("12697.6", 12697.60),
    ("12,697.60", 12697.60),
    ("1.234.567", 1234567.00),
    ("", None),
    (None, None),
    ("б/н", None),
])
def test_parse_money_formats(raw, expected):
    """Деньги 1С: пробел-тысячи + запятая, иногда точка, иногда валюта."""
    assert parse_money(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    ("28.07.2026", date(2026, 7, 28)),
    ("28 июля 2026 г.", date(2026, 7, 28)),
    ("28.07.2026 г.", date(2026, 7, 28)),
    ("2026-07-28", date(2026, 7, 28)),
    ("01.01.2020", date(2020, 1, 1)),
    ("вчера", None),
])
def test_parse_date_formats(raw, expected):
    """Даты 1С в трёх форматах."""
    assert parse_date(raw) == expected


def test_parse_party_block_without_unp_keeps_address_out_of_name():
    """Без УНП в счёте название не должно проглатывать адрес."""
    party = parse_party_block(
        "ООО Разумова группы, Республика Беларусь, г. Минск, тел.: +375291112121"
    )
    assert party["name"] == "ООО Разумова группы"
    assert party["address"] == "Республика Беларусь, г. Минск"
    assert party["phone"] == "+375291112121"
    assert party["unp"] is None


def test_parse_party_block_keeps_comma_inside_quotes():
    """Запятая внутри кавычек названия — не разделитель."""
    party = parse_party_block('ООО "Разумова, групп", Республика Беларусь')
    assert party["name"] == 'ООО "Разумова, групп"'


def test_parse_party_block_keeps_guillemets_quotes():
    """«Ёлочки» — тоже кавычки: запятая после названия отделяет адрес.

    Раньше закрывающая «ёлочка» не закрывала кавычку, и все запятые после
    названия считались «внутри кавычек»: имя проглатывало адрес, а адрес
    терялся.
    """
    party = parse_party_block(
        "Общество с ограниченной ответственностью «Свет в доме», "
        "220140, г. Минск, ул. Матусевича, 35"
    )
    assert party["name"] == "Общество с ограниченной ответственностью «Свет в доме»"
    assert party["address"] == "220140, г. Минск, ул. Матусевича, 35"


def test_pdf_party_block_takes_buyer_name_above_label():
    """Название покупателя стоит строкой выше подписи «Покупатель:».

    В печатной форме 1С подпись прижата к последней строке блока: название
    и УНП стоят строкой выше, а строка с подписью начинается с хвоста
    адреса («Молотковичский сельсовет»). Разбор брал блок от подписи — и
    получал клиента «сельсовет» вместо «Фермерское хозяйство "Важное"».
    """
    text = (
        "Счет на оплату № 1892 от 29 декабря 2026 г.\n"
        "\n"
        "Поставщик:     ООО \"Свет в доме\", УНП 692141848, 220140, г. Минск, "
        "тел.: +375292222476, р/с\n"
        "               BY36PJCB30120775981000000933 в банке ОАО \"Приорбанк\" "
        "ЦБУ 117 БИК PJCBBY2X\n"
        "\n"
        "                Фермерское хозяйство \"Важное\", УНП 291463797, "
        "Республика Беларусь, Брестская область, Пинский район, Молотковичский\n"
        "Покупатель:    сельсовет, д. Домашицы, ул. Садовая, дом 9, "
        "тел.: +375296364238\n"
        "\n"
        "Счет на оплату является протоколом согласования цен.\n"
    )
    regions = _pdf_party_regions(text)
    buyer = parse_party_block(regions["Покупатель:"])
    assert buyer["name"] == 'Фермерское хозяйство "Важное"'
    assert buyer["unp"] == "291463797"
    assert buyer["phone"] == "+375296364238"
    assert "Молотковичский сельсовет" in buyer["address"]
    # Поставщик не должен вобрать блок покупателя.
    supplier = parse_party_block(regions["Поставщик:"])
    assert supplier["name"] == 'ООО "Свет в доме"'
    assert supplier["unp"] == "692141848"


def test_pdf_party_block_keeps_label_line_as_is():
    """Обычная раскладка: подпись на первой строке блока — ничего не меняется."""
    text = (
        "Счет на оплату № 1881 от 28 декабря 2026 г.\n"
        "\n"
        "Поставщик:     ООО \"Свет в доме\", УНП 692141848, 220140, г. Минск, "
        "тел.: +375292222476, р/с\n"
        "               BY34BAPB30126901700100000000 в банке ОАО "
        "\"Белагропромбанк\" БИК BAPBBY2X\n"
        "\n"
        "\n"
        "Покупатель:    ООО \"Модульная мебель\", УНП 193583169, 220065, Минск, "
        "пр-т Мира, д.1, пом.1083, тел.: +375336164620, р/с\n"
        "               BY49MTBK30120001093300103852 в банке ЗАО \"МТБанк\" "
        "БИК MTBKBY22\n"
    )
    regions = _pdf_party_regions(text)
    buyer = parse_party_block(regions["Покупатель:"])
    assert buyer["name"] == 'ООО "Модульная мебель"'
    assert buyer["unp"] == "193583169"
    assert buyer["phone"] == "+375336164620"
    assert buyer["address"] == "220065, Минск, пр-т Мира, д.1, пом.1083"


def test_pdf_party_block_keeps_previous_party_data():
    """Строки сверху — данные ДРУГОЙ стороны: их не присоединяем.

    В форме «ТехЛинк» данные поставщика стоят в той же колонке, что и текст
    покупателя, и подпись «Покупатель:» — сразу под ними. Колонка сама по
    себе не отличает «название строки выше» от «хвоста чужого блока»:
    разбор берёт название из блока как есть, и если оно не похоже на
    организацию — пробует строку сверху.
    """
    text = (
        "                     Поставщик:     ООО \"ТехЛинк\"\n"
        "                                                                           "
        "220015, г.Минск, ул.Я.Мавра, дом № 41, каб.506\n"
        "                                                                           "
        "УНП: 193959957, р/с №: BY19PJCB30120901411000000933\n"
        "                                                                           "
        "в «Приорбанк» ОАО\n"
        "                                                                           "
        "БИК: PJCBBY2X\n"
        "                                                                           "
        "Адрес банка: 220140, Республика Беларусь\n"
        "                     Покупатель:     ООО \"Свет в доме\"\n"
        "\n"
        "     №      Описание товара                 Сумма НДС\n"
    )
    regions = _pdf_party_regions(text)
    buyer = parse_party_block(regions["Покупатель:"])
    assert buyer["name"] == 'ООО "Свет в доме"'
    supplier = parse_party_block(regions["Поставщик:"])
    assert supplier["name"] == 'ООО "ТехЛинк" 220015'
    assert supplier["unp"] == "193959957"


def test_pdf_party_block_takes_buyer_name_when_label_starts_with_address():
    """Строка с подписью начинается с хвоста адреса — название строкой выше.

    Боевой счёт № 1898 от 29.12.2026: подпись «Покупатель:» прижата к
    последней строке блока, и строка подписи начинается с адреса
    («Тарасово пр-д Тарасовский 2А (многофункциональный комплекс»).
    Разбор отдавал этот обрывок адреса клиентом вместо «ООО "ВинГлав"».
    """
    text = (
        "Счет на оплату № 1898 от 29 декабря 2026 г.\n"
        "\n"
        "Поставщик:     ООО \"Свет в доме\", УНП 692141848, 220140, г. Минск, "
        "ул. Матусевича, 35, корп.1, кабинет 18., тел.: +375292222476, р/с\n"
        "               BY36PJCB30120775981000000933 в банке ОАО \"Приорбанк\" "
        "ЦБУ 117 БИК PJCBBY2X\n"
        "\n"
        "               ООО \"ВинГлав\", УНП 193590493, 223018, Республика "
        "Беларусь, Минская область, Минский район, Ждановичский сельсовет, д.\n"
        "Покупатель:    Тарасово пр-д Тарасовский 2А (многофункциональный "
        "комплекс, этаж 3, (часть кабинета №5)), тел.: +375337614321, р/с\n"
        "               BY82MTBK30120001093300129933 в банке ЗАО 'МТБАНК' "
        "БИК MTBKBY22\n"
        "\n"
        "Счет на оплату является протоколом согласования цен.\n"
    )
    regions = _pdf_party_regions(text)
    buyer = parse_party_block(regions["Покупатель:"])
    assert buyer["name"] == 'ООО "ВинГлав"'
    assert buyer["unp"] == "193590493"
    assert buyer["phone"] == "+375337614321"
    assert "Ждановичский сельсовет" in buyer["address"]
    assert "Тарасово пр-д Тарасовский 2А" in buyer["address"]
    # Поставщик не должен вобрать строку покупателя.
    supplier = parse_party_block(regions["Поставщик:"])
    assert supplier["name"] == 'ООО "Свет в доме"'
    assert supplier["unp"] == "692141848"
    assert "ВинГлав" not in (supplier["address"] or "")


def test_looks_like_address_fragment():
    """Обрывок адреса не должен приниматься за название организации."""
    assert _looks_like_address_fragment(
        "Тарасово пр-д Тарасовский 2А (многофункциональный комплекс"
    )
    assert _looks_like_address_fragment("сельсовет")
    assert _looks_like_address_fragment("Минск, ул. Ленина, 5")
    assert not _looks_like_address_fragment('ООО "ВинГлав"')
    assert not _looks_like_address_fragment('Фермерское хозяйство "Важное"')
    assert not _looks_like_address_fragment('ООО "Модульная мебель"')
    assert not _looks_like_address_fragment("Радиевский Александр Викторович")


def test_looks_like_place_name():
    """Название поселения вместо организации — это тревожный признак."""
    assert looks_like_place_name("сельсовет")
    assert looks_like_place_name("Молотковичский сельсовет")
    assert not looks_like_place_name('Фермерское хозяйство "Важное"')
    assert not looks_like_place_name('ООО "Разумова групп"')
    assert not looks_like_place_name("Радиевский Александр Викторович")


def test_normalize_name_drops_legal_form():
    """«ООО "Разумова групп"» и «Разумова групп» — один клиент."""
    assert normalize_name('ООО "Разумова групп"') == normalize_name("Разумова групп")


def test_normalize_name_drops_more_legal_forms():
    """ОПФ снимаются и у форм, которые 1С пишет в счете поставщика."""
    assert normalize_name('Частное предприятие "Электромаркетплюс"') == normalize_name(
        "Электромаркетплюс"
    )
    assert normalize_name('ЧП "Электромаркетплюс"') == normalize_name("Электромаркетплюс")
    assert normalize_name(
        'Индивидуальный предприниматель "Иванов"'
    ) == normalize_name("Иванов")


def test_parse_party_block():
    """Блок покупателя: имя, УНП, адрес, телефон."""
    block = ('ООО "Разумова групп", УНП 193835633, Республика Беларусь, '
             'Центральный район, г. Минск, ул. Тимирязева, дом 67, '
             'тел.: +375291112121, р/с BY86MTBK30120001093300135875')
    party = parse_party_block(block)
    assert party["name"] == 'ООО "Разумова групп"'
    assert party["unp"] == "193835633"
    assert party["phone"] == "+375291112121"
    assert "ул. Тимирязева" in party["address"]
    assert "р/с" not in party["address"]


# --- разбор позиций ---------------------------------------------------------

def test_parse_item_lines_matches_invoice_total():
    """Сумма позиций PDF сходится с итогом счёта."""
    items = parse_item_lines(LAYOUT_LINES)
    assert len(items) == 2
    first = items[0]
    assert first["qty"] == 1.15
    assert first["unit"] == "км"
    assert first["price"] == 2350.21
    assert first["amount"] == 2702.74
    assert first["vat_rate"] == 20.0
    assert first["vat"] == 540.55
    assert first["total"] == 3243.29
    # Наименование склеено из трёх строк и без номера позиции.
    assert first["name"].startswith("ВВГ-Пнг(А)-LS 3х1,5 (К)")
    assert "происх.Россия" in first["name"]
    assert not first["name"].startswith("1 ")
    # Перенесённая подпись колонки («чество», «НДС») в наименование не попала.
    assert "чество НДС" not in first["name"]
    assert round(sum(item["total"] for item in items), 2) == 3828.89


# --- разбор Excel ------------------------------------------------------------

def test_parse_xlsx_invoice():
    """Выгрузка 1С в Excel: покупатель, номер, дата, итог, позиции."""
    invoice = parse_invoice_file("счет.xlsx", _xlsx_bytes())
    assert invoice.source_format == "xlsx"
    assert invoice.number == "1002"
    assert invoice.date == date(2026, 7, 28)
    assert invoice.buyer.name == 'ООО "Разумова групп"'
    assert invoice.buyer.unp == "193835633"
    assert invoice.buyer.phone == "+375291112121"
    assert invoice.total == 12697.60
    assert len(invoice.items) == 2
    assert invoice.items[0]["name"] == "Кабель ВВГпнг 2х1,5"
    assert invoice.items[0]["qty"] == 400.0
    assert invoice.items[0]["unit"] == "м"
    assert invoice.items[0]["total"] == 585.60


def test_parse_xlsx_total_not_taken_from_table_header():
    """«Всего с НДС» в шапке таблицы — не итог счёта (итог 12 697,60)."""
    invoice = parse_invoice_file("счет.xlsx", _xlsx_bytes())
    assert invoice.total == 12697.60


def test_parse_invoice_file_rejects_old_xls():
    """Старый .xls не читается — внятное сообщение вместо 500."""
    from services.invoice_parser import InvoiceParseError
    with pytest.raises(InvoiceParseError):
        parse_invoice_file("счет.xls", b"\xd0\xcf\x11\xe0")


# --- API: предпросмотр --------------------------------------------------------

def test_preview_returns_parsed_invoice(client, manager):
    """Предпросмотр отдаёт разобранные поля и ничего не пишет в БД."""
    _, headers = manager
    response = client.post(
        "/invoice-import/preview",
        headers=headers,
        files={"file": ("счет.xlsx", _xlsx_bytes(),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["number"] == "1002"
    assert data["total"] == 12697.60
    assert data["buyer"]["unp"] == "193835633"
    assert data["client_match"] is None
    assert len(data["items"]) == 2
    assert data["default_title"] == "Счёт № 1002 от 28.07.2026"


def _xlsx_bytes_with_place_name():
    """Счёт, у которого название покупателя — название поселения.

    Так выглядит счёт, когда разбор взял хвост адреса вместо названия:
    «Молотковичский сельсовет» вместо «Фермерское хозяйство "Важное"».
    """
    return _xlsx_bytes([
        ["Счет на оплату № 1892 от 29.12.2026"],
        ['Поставщик: ООО "Свет в доме", УНП 692141848, г. Минск, тел.: +375292222476'],
        ['Покупатель: Молотковичский сельсовет, д. Домашицы, ул. Садовая, дом 9, '
         'тел.: +375296364238'],
        [],
        ["Итого с НДС: 2 820,47"],
    ])


def test_preview_flags_place_name_buyer(client, manager):
    """Название покупателя похоже на название поселения — предупреждение."""
    _, headers = manager
    response = client.post(
        "/invoice-import/preview",
        headers=headers,
        files={"file": ("счет.xlsx", _xlsx_bytes_with_place_name(),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["buyer_name_suspicious"] is True
    assert any("поселения" in warning for warning in data["warnings"])


def test_preview_requires_auth(client):
    """Без токена предпросмотр недоступен."""
    response = client.post(
        "/invoice-import/preview",
        files={"file": ("счет.xlsx", _xlsx_bytes())},
    )
    assert response.status_code == 401


def test_preview_rejects_unsupported_extension(client, manager):
    """Текстовый файл — не счёт."""
    _, headers = manager
    response = client.post(
        "/invoice-import/preview",
        headers=headers,
        files={"file": ("счет.txt", "просто текст".encode("utf-8"), "text/plain")},
    )
    assert response.status_code == 400
    assert "pdf" in response.json()["detail"].lower()


def test_preview_rejects_fake_pdf(client, manager):
    """Переименованный .pdf без сигнатуры PDF не принимается."""
    _, headers = manager
    response = client.post(
        "/invoice-import/preview",
        headers=headers,
        files={"file": ("счет.pdf", b"%PDF-1.4 broken", "application/pdf")},
    )
    assert response.status_code in (400, 422)


def test_preview_finds_existing_client_by_unp(client, manager, db):
    """Существующий клиент опознаётся по УНП — создавать второго не надо."""
    _, headers = manager
    db.add(models.Client(
        name='ООО "Разумова групп"',
        unp="193835633",
        phone="+375291112121",
        tenant_id=DEFAULT_TEST_TENANT_ID,
    ))
    db.commit()

    response = client.post(
        "/invoice-import/preview",
        headers=headers,
        files={"file": ("счет.xlsx", _xlsx_bytes())},
    )
    assert response.status_code == 200, response.text
    match = response.json()["client_match"]
    assert match is not None
    assert match["matched_by"] == "unp"


def test_preview_finds_client_by_unp_with_spaces(client, manager, db):
    """УНП в базе с пробелами — клиент всё равно находится (сравнение по цифрам)."""
    _, headers = manager
    db.add(models.Client(
        name='ООО "Разумова групп"',
        unp="193 835 633",
        tenant_id=DEFAULT_TEST_TENANT_ID,
    ))
    db.commit()

    response = client.post(
        "/invoice-import/preview",
        headers=headers,
        files={"file": ("счет.xlsx", _xlsx_bytes())},
    )
    assert response.status_code == 200, response.text
    match = response.json()["client_match"]
    assert match is not None
    assert match["matched_by"] == "unp"


def test_preview_finds_client_by_name_without_legal_form(client, manager, db):
    """Клиент записан без ОПФ и кавычек — совпадение по названию."""
    _, headers = manager
    db.add(models.Client(
        name="Разумова групп",
        unp=None,
        tenant_id=DEFAULT_TEST_TENANT_ID,
    ))
    db.commit()

    response = client.post(
        "/invoice-import/preview",
        headers=headers,
        files={"file": ("счет.xlsx", _xlsx_bytes())},
    )
    assert response.status_code == 200, response.text
    match = response.json()["client_match"]
    assert match is not None
    assert match["matched_by"] == "name"


def test_preview_offers_similar_client_as_candidate(client, manager, db):
    """Название отличается на букву — клиент показывается как кандидат.

    Молча привязывать нельзя: сделка уехала бы к новому клиенту. Но и
    оставлять без внимания нельзя — карточка потеряла бы клиента.
    """
    _, headers = manager
    db.add(models.Client(
        name="ООО Разумова группа",
        unp=None,
        tenant_id=DEFAULT_TEST_TENANT_ID,
    ))
    db.commit()

    response = client.post(
        "/invoice-import/preview",
        headers=headers,
        files={"file": ("счет.xlsx", _xlsx_bytes())},
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["client_match"] is None
    candidates = data["client_candidates"]
    assert len(candidates) == 1
    assert candidates[0]["name"] == "ООО Разумова группа"


# --- API: подтверждение ------------------------------------------------------

def _confirm(client, headers, **overrides):
    payload = {
        "file_name": "счет.xlsx",
        "number": "1002",
        "invoice_date": "2026-07-28",
        "client_name": 'ООО "Разумова групп"',
        "client_unp": "193835633",
        "client_address": "Республика Беларусь, г. Минск",
        "client_phone": "+375291112121",
        "supplier_name": 'ООО "Свет в доме"',
        "total": 12697.60,
        "vat_total": 2116.27,
        "status": "Новый запрос",
        "items": [{"name": "Кабель ВВГпнг 2х1,5", "qty": 400, "unit": "м", "amount": 585.60}],
    }
    payload.update(overrides)
    return client.post("/invoice-import/confirm", headers=headers, json=payload)


def test_confirm_creates_client_and_card(client, manager, db):
    """Подтверждение: клиент (если новый) + карточка с суммой и привязкой."""
    _, headers = manager
    response = _confirm(client, headers)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["client_created"] is True
    assert data["client"]["name"] == 'ООО "Разумова групп"'
    assert data["client"]["unp"] == "193835633"

    card = db.query(models.Card).filter(models.Card.id == data["card"]["id"]).first()
    assert card is not None
    assert card.client_id == data["client"]["id"]
    assert float(card.total_amount) == 12697.60
    assert card.status == "Новый запрос"
    assert card.title == "Счёт № 1002 от 28.07.2026"
    # Позиции по умолчанию в описание не попадают (функция выключена).
    assert "Позиции" not in (card.description or "")


def test_confirm_reuses_existing_client(client, manager, db):
    """Тот же УНП — клиент не создаётся заново, карточка привязывается к нему."""
    _, headers = manager
    existing = models.Client(name='ООО "Разумова групп"', unp="193835633", tenant_id=101)
    db.add(existing)
    db.commit()
    db.refresh(existing)

    response = _confirm(client, headers)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["client_created"] is False
    assert data["client"]["id"] == existing.id
    assert db.query(models.Client).filter(models.Client.unp == "193835633").count() == 1


def test_confirm_keeps_existing_client_data(client, manager, db):
    """Импорт счёта не переписывает адрес и телефон существующего клиента."""
    _, headers = manager
    existing = models.Client(
        name='ООО "Разумова групп"',
        unp="193835633",
        phone="+375290000000",
        address="Другой адрес",
        tenant_id=DEFAULT_TEST_TENANT_ID,
    )
    db.add(existing)
    db.commit()
    db.refresh(existing)

    _confirm(client, headers)
    db.refresh(existing)
    assert existing.phone == "+375290000000"
    assert existing.address == "Другой адрес"


def test_confirm_rejects_zero_total(client, manager):
    """Сумма счёта обязана быть больше нуля."""
    _, headers = manager
    response = _confirm(client, headers, total=0)
    assert response.status_code == 422


def test_confirm_rejects_unknown_client_id(client, manager, db):
    """Чужой (несуществующий) клиент — 404, а не чужая карточка."""
    _, headers = manager
    response = _confirm(client, headers, client_id=999999)
    assert response.status_code == 404


def test_confirm_rejects_foreign_tenant_client(client, manager, db, two_tenant_users):
    """Клиент другого tenant нельзя привязать к своей карточке."""
    _, headers = manager
    foreign_client = models.Client(
        name='ООО "Чужой"',
        unp="999999999",
        tenant_id=two_tenant_users["second_tenant_id"],
    )
    db.add(foreign_client)
    db.commit()
    db.refresh(foreign_client)
    response = _confirm(client, headers, client_id=foreign_client.id)
    assert response.status_code == 404


def test_confirm_requires_auth(client):
    """Без токена подтверждение недоступно."""
    response = client.post("/invoice-import/confirm", json={
        "client_name": "ООО Ромашка",
        "total": 100.0,
    })
    assert response.status_code == 401


def test_items_flag_controls_description(monkeypatch):
    """Флаг CRM_INVOICE_ITEMS включает позиции в описание карточки."""
    from schemas import InvoiceImportConfirm
    payload = InvoiceImportConfirm(
        client_name="ООО Ромашка",
        total=100.0,
        items=[{"name": "Кабель", "qty": 1, "unit": "м", "amount": 100.0}],
    )
    monkeypatch.setattr(invoice_router, "ITEMS_IN_DESCRIPTION_ENABLED", False)
    assert "Позиции" not in invoice_router._build_description(payload)
    monkeypatch.setattr(invoice_router, "ITEMS_IN_DESCRIPTION_ENABLED", True)
    assert "Позиции (1)" in invoice_router._build_description(payload)


# --- прикрепление счёта к существующей сделке --------------------------------
#
# Сценарий владельца: карточка уже есть (например, заведена из письма) —
# счёт из 1С прикрепляется к ней, и всё распознанное попадает в базу:
# сумма и клиент (наш счёт клиенту) либо поставщик и пункт закупки с файлом
# (счёт поставщика).

PURCHASE_ROWS = [
    ["Счет на оплату № 2001 от 28.07.2026"],
    ['Поставщик: ООО "Люстра Опт", УНП 191001122, г. Минск, тел.: +3752970011222'],
    ['Покупатель: ООО "Свет в доме", УНП 692141848, г. Минск, тел.: +375292222476'],
    [],
    ["№", "Товары (работы, услуги)", "Количество", "Ед. изм.", "Цена",
     "Стоимость", "Ставка НДС", "Сумма НДС", "Всего с НДС"],
    [1, "Профиль алюминиевый", 100, "м", 12.00, 1200.00, "20%", 200.00, 1440.00],
    [],
    ["Итого с НДС: 1 440,00"],
]


def _attach(client, headers, card_id, rows=None, mode="auto", update_amount="0",
            file_name="счет.xlsx"):
    """POST /invoice-import/attach — файл + карточка."""
    return client.post(
        "/invoice-import/attach",
        headers=headers,
        data={"card_id": str(card_id), "mode": mode, "update_amount": update_amount},
        files={"file": (file_name, _xlsx_bytes(rows),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )


def _make_card(db, client_id=None, amount=0.0, title="Сделка из письма"):
    card = models.Card(
        title=title,
        status="Новый запрос",
        total_amount=amount,
        client_id=client_id,
        tenant_id=DEFAULT_TEST_TENANT_ID,
    )
    db.add(card)
    db.commit()
    db.refresh(card)
    return card


def test_attach_sale_fills_client_amount_and_file(client, manager, db):
    """Наш счёт клиенту: клиент и сумма уходят в сделку, файл — во вложения."""
    _, headers = manager
    card = _make_card(db)

    response = _attach(client, headers, card.id)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["mode"] == "sale"
    assert data["client_created"] is True
    assert data["client"]["name"] == 'ООО "Разумова групп"'
    assert data["amount_updated"] is True
    assert data["amount_before"] == 0
    assert data["amount_after"] == 12697.60

    db.refresh(card)
    assert card.client_id == data["client"]["id"]
    assert float(card.total_amount) == 12697.60
    assert card.attachments  # файл счёта — во вложениях сделки
    attachment = card.attachments[0]
    assert attachment.file_name == "счет.xlsx"
    assert attachment.file_path and os.path.exists(attachment.file_path)


def test_attach_sale_keeps_existing_client(client, manager, db):
    """У сделки уже есть клиент — счёт его не переписывает."""
    _, headers = manager
    existing = models.Client(
        name='ООО "Другой клиент"', unp="111111111", tenant_id=DEFAULT_TEST_TENANT_ID
    )
    db.add(existing)
    db.commit()
    db.refresh(existing)
    card = _make_card(db, client_id=existing.id)

    response = _attach(client, headers, card.id)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["client"]["id"] == existing.id
    assert data["client_created"] is False
    assert any("уже есть клиент" in w for w in data["warnings"])
    db.refresh(card)
    assert card.client_id == existing.id


def test_attach_sale_keeps_amount_without_flag(client, manager, db):
    """Сумма сделки не совпадает со счётом — без галочки не меняем."""
    _, headers = manager
    card = _make_card(db, amount=5000.0)

    response = _attach(client, headers, card.id)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["amount_updated"] is False
    assert data["amount_after"] == 5000.0
    db.refresh(card)
    assert float(card.total_amount) == 5000.0


def test_attach_sale_updates_amount_with_flag(client, manager, db):
    """С галочкой сумма сделки становится суммой счёта."""
    _, headers = manager
    card = _make_card(db, amount=5000.0)

    response = _attach(client, headers, card.id, update_amount="1")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["amount_updated"] is True
    assert data["amount_before"] == 5000.0
    assert data["amount_after"] == 12697.60
    db.refresh(card)
    assert float(card.total_amount) == 12697.60


def test_attach_purchase_creates_supplier_and_checklist_item(client, manager, db):
    """Счёт поставщика: поставщик — в справочник, сумма и файл — в закупку."""
    _, headers = manager
    card = _make_card(db)

    response = _attach(client, headers, card.id, rows=PURCHASE_ROWS)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["mode"] == "purchase"
    assert data["supplier_created"] is True
    assert data["supplier"]["name"] == 'ООО "Люстра Опт"'
    assert data["checklist_item"] is not None
    assert float(data["checklist_item"]["amount"]) == 1440.00

    db.refresh(card)
    # Сумма сделки не трогается: закупочная сумма — это не сумма сделки.
    assert float(card.total_amount) == 0
    assert len(card.checklists) == 1
    item = card.checklists[0]
    assert item.supplier_id == data["supplier"]["id"]
    assert float(item.amount) == 1440.00
    assert item.invoice_file_name == "счет.xlsx"
    assert item.invoice_file_path and os.path.exists(item.invoice_file_path)


def test_attach_purchase_reuses_existing_supplier(client, manager, db):
    """Поставщик уже есть в справочнике — второй не создаётся."""
    _, headers = manager
    existing = models.Supplier(
        name='ООО "Люстра Опт"', unp="191001122", tenant_id=DEFAULT_TEST_TENANT_ID
    )
    db.add(existing)
    db.commit()
    db.refresh(existing)
    card = _make_card(db)

    response = _attach(client, headers, card.id, rows=PURCHASE_ROWS)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["supplier_created"] is False
    assert data["supplier"]["id"] == existing.id
    assert db.query(models.Supplier).filter(
        models.Supplier.unp == "191001122"
    ).count() == 1


def test_attach_mode_can_be_forced(client, manager, db):
    """Режим задаётся руками — автоопределение можно переопределить."""
    _, headers = manager
    card = _make_card(db)

    response = _attach(client, headers, card.id, rows=PURCHASE_ROWS, mode="sale")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["mode"] == "sale"
    assert data["supplier"] is None


def test_attach_unknown_card_is_404(client, manager):
    """Сделки нет — прикреплять некуда."""
    _, headers = manager
    response = _attach(client, headers, 999999)
    assert response.status_code == 404


def test_attach_requires_auth(client):
    """Без токена прикрепление недоступно."""
    response = client.post(
        "/invoice-import/attach",
        data={"card_id": "1"},
        files={"file": ("счет.xlsx", _xlsx_bytes())},
    )
    assert response.status_code == 401


def test_attach_rejects_unsupported_extension(client, manager, db):
    """Текстовый файл — не счёт."""
    _, headers = manager
    card = _make_card(db)
    response = client.post(
        "/invoice-import/attach",
        headers=headers,
        data={"card_id": str(card.id)},
        files={"file": ("счет.txt", "просто текст".encode("utf-8"), "text/plain")},
    )
    assert response.status_code == 400


def test_is_our_company_recognizes_us():
    """Мы узнаёмся по УНП и по названию (с ОПФ и без)."""
    from services.invoice_parser import ParsedParty

    assert invoice_router._is_our_company(
        ParsedParty(name='ООО "Свет в доме"', unp="692141848")
    )
    assert invoice_router._is_our_company(ParsedParty(name="Свет в доме"))
    assert invoice_router._is_our_company(
        ParsedParty(name="Общество с ограниченной ответственностью Свет в доме")
    )
    assert not invoice_router._is_our_company(
        ParsedParty(name='ООО "Разумова групп"', unp="193835633")
    )


def test_attach_purchase_without_supplier_keeps_file_as_attachment(client, manager, db):
    """Поставщик не распознан — файл не пропадает, а лежит во вложениях."""
    _, headers = manager
    card = _make_card(db)
    rows = [
        ["Счет на оплату № 2002 от 28.07.2026"],
        ["Покупатель: ООО \"Свет в доме\", УНП 692141848"],
        [],
        ["Итого с НДС: 1 440,00"],
    ]

    response = _attach(client, headers, card.id, rows=rows)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["mode"] == "purchase"
    assert data["supplier"] is None
    assert any("Поставщик не распознан" in w for w in data["warnings"])
    db.refresh(card)
    assert len(card.checklists) == 0
    assert len(card.attachments) == 1
    assert card.attachments[0].file_name == "счет.xlsx"


# --- «Счет-фактура» (выгрузка 1С в Excel) ----------------------------------
#
# Разметка боевого файла: продавец без подписи «Поставщик:» — в шапке, в
# одной колонке с адресом и УНП; итог — в колонке «Всего с НДС» строки
# «Итого», а рядом стоят количество и масса; внизу — блок подписей
# «Поставщик»/«Покупатель» без значения.

def _factura_xlsx_bytes():
    """«Счет-фактура» 1С: шапка продавца, широкая таблица, подписи внизу.

    Ячейки ставятся на те же номера колонок, что и в боевом файле: товары
    с 8-й, количество с 37-й, цена с 43-й, сумма с 51-й, НДС с 67-й,
    «Всего с НДС» с 78-й — от этого зависит разбор колонок таблицы.
    """
    from openpyxl import Workbook
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Счет-фактура"

    def put(row, col, value):
        sheet.cell(row=row, column=col + 1, value=value)

    put(2, 0, "ВНИМАНИЕ! Выписка документов и отпуск продукции по адресу")
    put(5, 2, 'Частное предприятие "Электромаркетплюс"')
    put(6, 2, "220125, Минск, пр-т Независимости, д. 177, оф. 24, тел.: +375 (17) 394-44-84")
    put(7, 2, "УНП: 190928874 ")
    put(8, 2, "Банковские реквизиты: р/с BY32PJCB30120297271000000933 в банке ОАО «Приорбанк»")
    put(13, 0, "Счет-фактура № 00ЦБ-35446 от 28 декабря 2026 г.")
    put(14, 0, "Договор поставки № 17/09/19-12 от 17 сентября 2019 г.")
    put(16, 2, 'Покупатель: Общество с ограниченной ответственностью "Свет в доме", '
                "220140, Минск, ул. Матусевича, дом 35, корп.1, каб.18, УНП 692141848")

    header = {1: "№", 4: "Артикул", 8: "Товары (работы, услуги)", 33: "Ед. изм",
              37: "Кол-во", 43: "Цена", 51: "Сумма", 59: "Ставка НДС",
              67: "Сумма НДС", 78: "Всего с НДС"}
    for col, value in header.items():
        put(22, col, value)
    put(24, 1, "1")
    put(24, 4, "ATN001011")
    put(24, 8, "ATN001011 ATLASDESIGN ВЫКЛЮЧАТЕЛЬ")
    put(24, 33, "шт")
    put(24, 37, "3")
    put(24, 43, "8.75")
    put(24, 51, "26.25")
    put(24, 59, "20")
    put(24, 67, "5.25")
    put(24, 78, "31.5")
    put(35, 30, "Итого:")
    put(35, 37, "100")
    put(35, 51, "985.79")
    put(35, 67, "197.16")
    put(35, 78, "1182.95")
    put(36, 2, "К оплате на сумму с НДС:")
    put(36, 21, "Всего наименований 10, на сумму 1 182,95 BYN")
    put(37, 2, "Сумма НДС:")
    put(37, 11, "Сто девяносто семь белорусских рублей 16 копеек")
    put(39, 2, "Ваша задолженность на момент выписки составляет: "
               "Одна тысяча четыреста девяносто три белорусских рубля девяносто пять копеек.")
    # Блок подписей внизу: подписи сторон БЕЗ значения.
    put(52, 2, "Поставщик")
    put(52, 58, "Покупатель")
    put(55, 2, "Начальник отдела сбыта")
    put(55, 58, "_______________________")

    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def test_parse_factura_xlsx():
    """«Счет-фактура»: продавец из шапки, итог и НДС из колонок таблицы."""
    invoice = parse_invoice_file("счет-фактура.xlsx", _factura_xlsx_bytes())
    # Продавец — из шапки (подписи «Поставщик:» в документе нет).
    assert invoice.supplier.name == 'Частное предприятие "Электромаркетплюс"'
    assert invoice.supplier.unp == "190928874"
    # Покупатель — мы.
    assert invoice.buyer.name == 'Общество с ограниченной ответственностью "Свет в доме"'
    assert invoice.buyer.unp == "692141848"
    # Номер буквенный, дата прописана словами.
    assert invoice.number == "00ЦБ-35446"
    assert invoice.date == date(2026, 12, 28)
    # Итог — «Всего с НДС», а не количество товаров (100) и не сумма без НДС.
    assert invoice.total == 1182.95
    assert invoice.vat_total == 197.16
    assert invoice.warnings == []


def test_parse_factura_xlsx_signature_labels_are_not_parties():
    """Подписи «Поставщик»/«Покупатель» внизу — не стороны счёта."""
    invoice = parse_invoice_file("счет-фактура.xlsx", _factura_xlsx_bytes())
    assert invoice.supplier.name != "Покупатель"
    assert "Покупатель" not in (invoice.supplier.name or "")


def test_attach_sale_updates_card_title(client, manager, db):
    """Название сделки становится номером счёта — как при создании карточки."""
    _, headers = manager
    card = _make_card(db, title="Разумова групп")

    response = _attach(client, headers, card.id)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["title_changed"] is True
    assert data["title_after"] == "Счёт № 1002 от 28.07.2026"
    assert data["title_before"] == "Разумова групп"
    db.refresh(card)
    assert card.title == "Счёт № 1002 от 28.07.2026"
    # Прежнее название остаётся в журнале сделки.
    log = db.query(models.ActivityLog).filter(
        models.ActivityLog.card_id == card.id
    ).order_by(models.ActivityLog.id.desc()).first()
    assert "Разумова групп" in (log.details or "")


def test_attach_purchase_factura_recognises_supplier_from_header(client, manager, db):
    """«Счет-фактура»: поставщик из шапки, сумма — из колонки «Всего с НДС»."""
    _, headers = manager
    card = _make_card(db, title="Сделка из письма")

    response = client.post(
        "/invoice-import/attach",
        headers=headers,
        data={"card_id": str(card.id), "mode": "auto", "update_amount": "0"},
        files={"file": ("счет-фактура.xlsx", _factura_xlsx_bytes(),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["mode"] == "purchase"
    assert data["supplier"]["name"] == 'Частное предприятие "Электромаркетплюс"'
    assert data["supplier"]["unp"] == "190928874"
    assert float(data["checklist_item"]["amount"]) == 1182.95
    db.refresh(card)
    # Название сделки счёт поставщика не меняет, сумма сделки — тоже.
    assert card.title == "Сделка из письма"
    assert float(card.total_amount) == 0


def _attach_factura(client, headers, card_id, mode="auto", update_amount="0"):
    """POST /invoice-import/attach с боевым «Счет-фактурой» 1С."""
    return client.post(
        "/invoice-import/attach",
        headers=headers,
        data={"card_id": str(card_id), "mode": mode, "update_amount": update_amount},
        files={"file": ("счет-фактура.xlsx", _factura_xlsx_bytes(),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )


def test_attach_purchase_factura_reuses_supplier_without_legal_form(client, manager, db):
    """Поставщик в CRM «Электромаркетплюс», в счёте — «Частное предприятие …».

    Дубля быть не должно: счёт идёт к существующему поставщику, а его УНП
    (в справочнике пусто) дополняется данными из счёта.
    """
    _, headers = manager
    existing = models.Supplier(
        name="Электромаркетплюс", unp="", tenant_id=DEFAULT_TEST_TENANT_ID
    )
    db.add(existing)
    db.commit()
    db.refresh(existing)
    card = _make_card(db)

    response = _attach_factura(client, headers, card.id)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["supplier_created"] is False
    assert data["supplier"]["id"] == existing.id
    # УНП поставщика взят из счёта — дальше счёт найдётся уже по УНП.
    db.refresh(existing)
    assert existing.unp == "190928874"
    # Дубли в справочнике не появилось.
    assert db.query(models.Supplier).filter(
        models.Supplier.name.like("%Электромаркетплюс%")
    ).count() == 1
    # Сумма и файл — в пункте закупки.
    assert float(data["checklist_item"]["amount"]) == 1182.95
    db.refresh(card)
    item = card.checklists[0]
    assert item.supplier_id == existing.id
    assert item.invoice_file_path and os.path.exists(item.invoice_file_path)


def test_attach_purchase_prefers_shortest_name_with_same_key(client, manager, db):
    """«Электромаркетплюс» и «Частное предприятие "Электромаркетплюс"» — один ключ.

    Из одинаковых ключей побеждает базовое (самое короткое) название — иначе
    счёт ушёл бы к дубликату, заведённому когда-то с ОПФ.
    """
    _, headers = manager
    base = models.Supplier(
        name="Электромаркетплюс", unp="", tenant_id=DEFAULT_TEST_TENANT_ID
    )
    verbose = models.Supplier(
        name='Частное предприятие "Электромаркетплюс"', unp="",
        tenant_id=DEFAULT_TEST_TENANT_ID,
    )
    db.add(base)
    db.add(verbose)
    db.commit()
    db.refresh(base)
    card = _make_card(db)

    response = _attach_factura(client, headers, card.id)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["supplier_created"] is False
    assert data["supplier"]["id"] == base.id


def test_attach_purchase_supplier_matches_by_distinctive_word(client, manager, db):
    """Название поставщика отличается лишним словом — счёт всё равно его находит."""
    _, headers = manager
    existing = models.Supplier(
        name="Электромаркетплюс Груп", unp="", tenant_id=DEFAULT_TEST_TENANT_ID
    )
    db.add(existing)
    db.commit()
    db.refresh(existing)
    card = _make_card(db)

    response = _attach_factura(client, headers, card.id)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["supplier_created"] is False
    assert data["supplier"]["id"] == existing.id


def test_attach_purchase_ambiguous_supplier_is_not_bound_silently(client, manager, db):
    """Два похожих поставщика — молча привязывать счёт к одному из них нельзя."""
    _, headers = manager
    for name in ("Электромаркетплюс Груп", "Электромаркетплюс Плюс"):
        db.add(models.Supplier(name=name, unp="", tenant_id=DEFAULT_TEST_TENANT_ID))
    db.commit()
    card = _make_card(db)

    response = _attach_factura(client, headers, card.id)
    assert response.status_code == 200, response.text
    data = response.json()
    # Поставщик заведён заново — зато не привязан наугад.
    assert data["supplier_created"] is True
    assert data["supplier"]["name"] == 'Частное предприятие "Электромаркетплюс"'
    assert float(data["checklist_item"]["amount"]) == 1182.95


def test_find_supplier_prefers_unp_over_name(client, manager, db):
    """УНП важнее названия: разные названия, один УНП — один поставщик."""
    _, headers = manager
    existing = models.Supplier(
        name="Другое название", unp="190928874", tenant_id=DEFAULT_TEST_TENANT_ID
    )
    db.add(existing)
    db.commit()
    db.refresh(existing)
    card = _make_card(db)

    response = _attach_factura(client, headers, card.id)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["supplier_created"] is False
    assert data["supplier"]["id"] == existing.id
