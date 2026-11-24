"""
Telegram-бот для приёма фото накладных из магазинов.

Запуск:
    export TELEGRAM_BOT_TOKEN="your-bot-token"
    export CRM_API_URL="http://localhost:20008"   # или прод URL
    export OPENAI_API_KEY="sk-..."                  # для OCR через GPT-4o-mini
    python telegram_nakladnye_bot.py

Зависимости:
    pip install python-telegram-bot openai
"""
import asyncio
import json
import logging
import os
import sys
import time
from io import BytesIO

# Загрузка .env если есть (локальная разработка)
_env_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
if os.path.isfile(_env_file):
    with open(_env_file) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())

try:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
    from telegram.error import InvalidToken
    from telegram.ext import (
        Application,
        CallbackQueryHandler,
        CommandHandler,
        ContextTypes,
        ConversationHandler,
        MessageHandler,
        filters,
    )
except ImportError:
    print("Установите: pip install python-telegram-bot")
    sys.exit(1)

try:
    from openai import OpenAI
except ImportError:
    OpenAI = None

logging.basicConfig(
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("nakladnye_bot")

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
CRM_API_URL = os.environ.get("CRM_API_URL", "http://localhost:20008")
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
OPENAI_BASE_URL = os.environ.get("OPENAI_BASE_URL", "https://openrouter.ai/api/v1")
OCR_MODEL = os.environ.get("OCR_MODEL", "~google/gemini-flash-latest")
OCR_SINGLE = "qwen/qwen3.8-flash"
OCR_FALLBACK = "google/gemini-3.5-flash"
# Пауза между попытками polling после транзиентной сетевой ошибки.
POLLING_RESTART_DELAY = 15

STORES = {
    "matushevicha": {"label": "Матусевича, 72", "value": "Матусевича"},
    "bogdanovicha": {"label": "Богдановича, 142", "value": "Богдановича"},
    "dombrovskaya": {"label": "Домбровская, 15", "value": "Домбровская"},
}

CHOOSING_STORE, RECEIVING_PHOTOS = range(2)


async def upload_photos(client, nak_id, photos) -> list[str]:
    """Загрузить фото накладной и ВЕРНУТЬ список неудавшихся.

    FIX 2026-09-30 (аудит, Ф-7). Раньше ответ на POST /photos не проверялся
    вообще: клиент шёл к следующему документу, а пользователю печаталось
    «✅ Сохранено в CRM». Фото тяжелее 25 МБ отбивается сервером с 413
    (nakladnye_router.py:782), но бот об этом не узнавал — первичный документ
    создавался без фото, и потеря замечалась только при ручной сверке. Тот же
    код повторялся в трёх местах, поэтому все три молчали одинаково.

    Ошибка одного фото не отменяет остальные: терять их все из-за одного
    тяжёлого снимка хуже. Неудавшиеся собираются и показываются пользователю
    явно — «сохранено» без единого фото это ровно тот обман, который чинится.
    """
    failed = []
    for photo in photos:
        try:
            resp = await client.post(
                f"{CRM_API_URL}/nakladnye/bot/{nak_id}/photos",
                headers={"X-Bot-Token": BOT_TOKEN},
                files={"file": (photo["filename"], photo["data"], "image/jpeg")},
            )
        except Exception as exc:  # сеть/таймаут — тоже потерянное фото
            logger.error("Фото %s не отправлено: %s: %s",
                         photo.get("filename"), type(exc).__name__, exc)
            failed.append(photo.get("filename") or "без имени")
            continue
        if resp.status_code != 200:
            logger.error("CRM отверг фото %s: %s %s",
                         photo.get("filename"), resp.status_code, resp.text[:200])
            failed.append(photo.get("filename") or "без имени")
    return failed


def get_store_keyboard():
    buttons = [
        [InlineKeyboardButton(s["label"], callback_data=f"store:{key}")]
        for key, s in STORES.items()
    ]
    buttons.append([InlineKeyboardButton("❌ Отмена", callback_data="cancel")])
    return InlineKeyboardMarkup(buttons)


def get_done_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Готово, сохранить", callback_data="done")],
        [InlineKeyboardButton("📸 Ещё фото", callback_data="more")],
        [InlineKeyboardButton("❌ Отмена", callback_data="cancel")],
    ])


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "📦 *Бот приёма накладных*\n\n"
        "Выберите склад, куда пришёл товар:",
        reply_markup=get_store_keyboard(),
        parse_mode="Markdown",
    )
    return CHOOSING_STORE


async def choose_store(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if query.data == "cancel":
        await query.edit_message_text("Отменено. /start — начать заново.")
        return ConversationHandler.END

    store_key = query.data.replace("store:", "")
    store = STORES.get(store_key)
    if not store:
        await query.edit_message_text("Неизвестный склад. /start — начать заново.")
        return ConversationHandler.END

    context.user_data["store"] = store["value"]
    context.user_data["photos"] = []
    context.user_data["store_key"] = store_key

    await query.edit_message_text(
        f"📍 Склад: *{store['label']}*\n\n"
        "Отправьте фото накладных (можно несколько).\n"
        "Когда все фото отправлены — нажмите «Готово».",
        reply_markup=get_done_keyboard(),
        parse_mode="Markdown",
    )
    return RECEIVING_PHOTOS


async def receive_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    photo = update.message.photo[-1]  # наибольшее разрешение
    file = await photo.get_file()
    buf = BytesIO()
    await file.download_to_memory(buf)
    buf.seek(0)

    context.user_data["photos"].append({
        "data": buf.getvalue(),
        "filename": f"photo_{len(context.user_data['photos']) + 1}.jpg",
    })

    return RECEIVING_PHOTOS


async def handle_done(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if query.data == "cancel":
        await query.edit_message_text("Отменено. /start — начать заново.")
        return ConversationHandler.END

    if query.data == "more":
        await query.edit_message_text("Отправьте ещё фото.")
        return RECEIVING_PHOTOS

    if query.data == "done":
        photos = context.user_data.get("photos", [])
        store = context.user_data.get("store", "")

        if not photos:
            await query.edit_message_text("Нет фото. Отправьте хотя бы одно. /start")
            return ConversationHandler.END

        await query.edit_message_text(f"⏳ Обрабатываю {len(photos)} фото...")

        # Batch OCR: все фото одним запросом для точного группирования
        all_ocr = await ocr_photos_batch([p["data"] for p in photos])
        if not all_ocr:
            # Fallback: поштучный OCR
            all_ocr = []
            for photo in photos:
                ocr = await ocr_photo(photo["data"])
                if ocr:
                    all_ocr.append(ocr)

        # Привязываем фото к результатам OCR
        for i, ocr in enumerate(all_ocr):
            ocr["_photo_indices"] = ocr.get("photo_indices", [i] if i < len(photos) else [])

        # Группируем по номеру накладной
        invoices = {}
        warnings = []
        for ocr in all_ocr:
            num = ocr.get("doc_number") or "unknown"
            if num not in invoices:
                invoices[num] = []
            invoices[num].append(ocr)

        # Для каждой группы: данные с первой страницы, суммы с последней
        merged = []
        # FIX 2026-09-30 (Ф-7): список неудачных фото для ветки «ничего не
        # распознано». Инициализируется здесь, иначе при merged без
        # нераспознанных документов сводка упала бы с NameError именно там,
        # где пользователь ждёт ответа.
        unrecognised_photo_errors: list[str] = []
        for num, pages in invoices.items():
            first = pages[0]
            last = pages[-1]
            page_num = first.get("page_number")
            total_pages = first.get("total_pages")

            # Собираем все фото для этой накладной
            inv_photos = []
            for p in pages:
                inv_photos.extend(
                    photos[idx] for idx in p.get("_photo_indices", []) if idx < len(photos)
                )

            if not inv_photos and len(photos) > 0:
                inv_photos = [photos[0]]

            if page_num and total_pages and len(pages) < total_pages:
                warnings.append(
                    f"⚠️ {first.get('doc_type','')} №{num}: "
                    f"ожидалось {total_pages} стр., получено {len(pages)}"
                )
            merged.append({
                "supplier_name": first.get("supplier_name", ""),
                "doc_type": first.get("doc_type", ""),
                "doc_series": first.get("doc_series", ""),
                "doc_number": first.get("doc_number", ""),
                "doc_date": first.get("doc_date", ""),
                "amount": last.get("amount"),
                "vat_amount": last.get("vat_amount"),
                "unload_address": first.get("unload_address", ""),
                "has_second_page": any(p.get("has_second_page") for p in pages),
                "photos": inv_photos,
            })

        import httpx
        async with httpx.AsyncClient() as client:
            for inv in merged:
                payload = {
                    "supplier_name": inv["supplier_name"],
                    "doc_type": inv["doc_type"],
                    "doc_series": inv["doc_series"],
                    "doc_number": inv["doc_number"],
                    "doc_date": inv["doc_date"],
                    "amount": inv["amount"],
                    "vat_amount": inv["vat_amount"],
                    "unload_address": inv["unload_address"],
                    "store": store,
                    "status": "new",
                    "products": inv.get("products"),
                }

                dup_check = await client.get(
                    f"{CRM_API_URL}/nakladnye/bot/check-duplicate",
                    headers={"X-Bot-Token": BOT_TOKEN},
                    params={
                        "doc_series": inv.get("doc_series", ""),
                        "doc_number": inv.get("doc_number", ""),
                    },
                )
                if dup_check.status_code == 200 and dup_check.json().get("duplicate"):
                    nak_id = dup_check.json().get("id")
                    # Обновляем товары и фото у существующей записи
                    if inv.get("products"):
                        await client.patch(
                            f"{CRM_API_URL}/nakladnye/bot/{nak_id}",
                            headers={"X-Bot-Token": BOT_TOKEN},
                            json={"products": inv["products"]},
                        )
                    # FIX 2026-09-30 (Ф-7): раньше и здесь фото грузились без
                    # проверки ответа — четвёртое молчаливое место того же
                    # дефекта (ветка дубля, найденного через check-duplicate,
                    # до create).
                    inv["_photo_errors"] = await upload_photos(
                        client, nak_id, inv["photos"])
                    inv["_duplicate"] = True
                    continue

                resp = await client.post(
                    f"{CRM_API_URL}/nakladnye/bot/create",
                    headers={"X-Bot-Token": BOT_TOKEN},
                    json=payload,
                )
                if resp.status_code == 200:
                    nak = resp.json()
                    nak_id = nak["id"]
                    inv["_photo_errors"] = await upload_photos(
                        client, nak_id, inv["photos"])
                elif resp.status_code == 409:
                    # FIX 2026-09-19 (A4): дубль по уникальному индексу
                    # (гонка между check-duplicate и create). Сервер вернул
                    # existing_id — загружаем фото к существующей записи,
                    # как и при штатном обнаружении дубля через GET check-duplicate.
                    try:
                        dup_body = resp.json()
                        dup_id = (dup_body.get("detail") or {}).get("existing_id")
                    except Exception:
                        dup_id = None
                    if dup_id:
                        inv["_photo_errors"] = await upload_photos(
                            client, dup_id, inv["photos"])
                        inv["_duplicate"] = True
                        logger.info(f"Duplicate (409 race): doc {inv.get('doc_series')} "
                                    f"{inv.get('doc_number')} → existing id={dup_id}")
                    else:
                        logger.error(f"CRM 409 without existing_id: {resp.text}")
                elif resp.status_code == 422:
                    # Неканонический doc_type или status из OCR — логируем и
                    # пропускаем; оператор увидит в сводке, что документ не сохранён.
                    logger.warning(f"CRM validation error (422): {resp.text}")
                else:
                    logger.error(f"CRM error: {resp.status_code} {resp.text}")

            if not merged:
                resp = await client.post(
                    f"{CRM_API_URL}/nakladnye/bot/create",
                    headers={"X-Bot-Token": BOT_TOKEN},
                    json={"supplier_name": "Не распознано", "store": store, "status": "new"},
                )
                if resp.status_code == 200:
                    nak = resp.json()
                    unrecognised_photo_errors = await upload_photos(
                        client, nak["id"], photos)

        # Фильтр «Свет в доме» из supplier_name
        svet_v_dome = {"свет в доме", "ооо свет в доме"}
        for inv in merged:
            if inv.get("supplier_name", "").lower().strip() in svet_v_dome:
                inv["supplier_name"] = ""

        summary_lines = []
        dup_lines = []
        for inv in merged:
            name = inv["supplier_name"] or "?"
            num = inv["doc_number"] or "?"
            amt = inv["amount"] or "—"
            dtype = inv["doc_type"] or ""
            ser = inv["doc_series"] or ""
            pages_count = len(inv["photos"])
            pages_str = f" ({pages_count} стр.)" if pages_count > 1 else ""

            if inv.get("_duplicate"):
                dup_lines.append(f"⚠️ {dtype} {ser} №{num} — уже есть в CRM")
            else:
                summary_lines.append(f"• {dtype} {name} №{num} — {amt} BYN{pages_str}")

        # Предупреждения о пропущенных страницах и расхождениях моделей
        for inv in merged:
            if not inv.get("_duplicate") and inv.get("has_second_page") and len(inv.get("photos", [])) < 2:
                num = inv.get("doc_number", "?")
                ser = inv.get("doc_series", "")
                warnings.append(                    f"⚠️ {inv.get('doc_type','')} {ser} №{num}: "
                    f"документ имеет 2-ю страницу, но она не отправлена"
                )

        # FIX 2026-09-30 (Ф-7): потерянные фото показываются пользователю, а не
        # прячутся за «✅ Сохранено в CRM». Список документов остаётся — запись в
        # CRM создана и с неё работают, — но молчать о недогруженных снимках
        # было прямой причиной расхождений, которые замечали лишь на сверке.
        for inv in merged:
            lost = inv.get("_photo_errors") or []
            if lost:
                num = inv.get("doc_number", "?")
                ser = inv.get("doc_series", "")
                warnings.append(
                    f"❌ {inv.get('doc_type','')} {ser} №{num}: "
                    f"не загружено {len(lost)} фото ({', '.join(map(str, lost[:3]))}"
                    f"{'…' if len(lost) > 3 else ''}) — документ сохранён БЕЗ них"
                )
        if unrecognised_photo_errors:
            warnings.append(
                f"❌ Документ без распознанных данных: не загружено "
                f"{len(unrecognised_photo_errors)} фото"
            )

        if not summary_lines and not dup_lines:
            summary_lines = ["• Фото сохранены, данные не распознаны — проверьте вручную"]

        all_text = ""
        if summary_lines:
            all_text += "\n".join(summary_lines)
        if dup_lines:
            all_text += ("\n\n" if all_text else "") + "\n".join(dup_lines)
        if warnings:
            all_text += ("\n\n" if all_text else "") + "\n".join(warnings)

        saved_count = sum(1 for inv in merged if not inv.get("_duplicate"))
        dup_count = sum(1 for inv in merged if inv.get("_duplicate"))
        lost_photos = sum(len(inv.get("_photo_errors") or []) for inv in merged)

        # Шапка врёт, если фото потеряны: «Сохранено» без снимков — это ровно то
        # расхождение, из-за которого Ф-7 и нашли. Пишем «сохранено частично».
        if saved_count > 0 and not lost_photos:
            header = "✅ *Сохранено в CRM*"
        elif saved_count > 0:
            header = "⚠️ *Сохранено частично*"
        else:
            header = "ℹ️ *Результат*"
        await query.edit_message_text(
            f"{header}\n\n"
            f"Склад: {store}\n"
            f"Новых: {saved_count}" + (f", дублей: {dup_count}" if dup_count else "")
            + (f", фото не загружено: {lost_photos}" if lost_photos else "") + "\n\n"
            + all_text
            + "\n\n/start — принять ещё",
            parse_mode="Markdown",
        )
        return ConversationHandler.END


OCR_PROMPT = (
    "Ты OCR-ассистент для белорусских товарных накладных.\n"
    "На фото может быть несколько накладных (по 1-2 фото на каждую).\n\n"
    "ТИПЫ ДОКУМЕНТОВ:\n"
    "• ТН = ТОВАРНАЯ НАКЛАДНАЯ (заголовок «ТОВАРНАЯ НАКЛАДНАЯ»)\n"
    "• ТТН = ТОВАРНО-ТРАНСПОРТНАЯ НАКЛАДНАЯ (заголовок «ТТН» или «ТРАНСПОРТНАЯ»)\n"
    "• УПД = УНИВЕРСАЛЬНЫЙ ПЕРЕДАТОЧНЫЙ ДОКУМЕНТ\n"
    "ТН и ТТН — РАЗНЫЕ типы!\n\n"
    "ПОСТАВЩИК — КРИТИЧНО:\n"
    "• «Свет в доме», «ООО Свет в доме», «Общество с ограниченной ответственностью Свет в доме» — "
    "это НАША КОМПАНИЯ (грузополучатель). НИКОГДА не указывай её как supplier_name!\n"
    "• supplier_name = ДРУГАЯ компания в документе (грузоотправитель/продавец).\n"
    "• НЕ указывай ФИО людей (комплектовщик, директор, водитель, кладовщик и т.д.)!\n"
    "• supplier_name — это всегда название ОРГАНИЗАЦИИ (ИП, ООО, ОДО, ЧТУП, ЧП и т.д.)\n\n"
    "ПОЛЯ:\n"
    "• Серия — 2 буквы СЛЕВА (ЯЖ, АВ, МК, АС и т.д.)\n"
    "• Номер — под штрихкодом или внизу, только цифры.\n"
    "• unload_address — ТОЛЬКО для ТТН! Для ТН всегда null.\n"
    "• has_second_page — true если:\n"
    "  - таблица товаров обрывается (нет строки «Итого» внизу этой страницы)\n"
    "  - есть текст «продолжение на обороте» / «страница 1 из 2»\n"
    "  - видно что это только первая страница документа\n"
    "  - ВНИМАНИЕ: если на странице есть товары БЕЗ итоговой строки «Итого» — "
    "значит есть 2-я страница! Ставь has_second_page: true.\n"
    "  - Если на странице подписи/печати без товаров — has_second_page: false.\n\n"
    "СУММЫ — КРИТИЧНО:\n"
    "• amount = колонка «Стоимость с НДС, руб. коп.» — КОНЕЧНЫЙ ИТОГ.\n"
    "• vat_amount = колонка «Сумма НДС, руб. коп.» — КОНЕЧНЫЙ ИТОГ.\n"
    "• Если товар на 1 странице, а 2-я — только подписи: Итого на странице 1.\n"
    "• Если товар на 2 страницах: на стр.1 будет ПРОМЕЖУТОЧНЫЙ итог — НЕ бери его! "
    "Конечный Итого — на стр.2.\n"
    "• Правило: бери САМУЮ ПОСЛЕДНЮЮ строку «Итого» по всему документу.\n"
    "• НЕ бери числа из колонок «Масса», «Количество», «Цена».\n"
    "• amount > vat_amount — ВСЕГДА.\n"
    "• Типичный ratio: amount/vat ≈ 6 (для НДС 20%).\n"
    "• Числа с десятичной точкой: 653.09, 108.84. Запятая = точка!\n\n"
    "ТОВАРЫ (из таблицы накладной):\n"
    "• Извлеки ВСЕ строки товаров из таблицы.\n"
    "• Для каждой строки: наименованиевание, количество, единица измерения, цена без НДС.\n"
    "• Если цена указана с НДС — вычти НДС: цена_без_НДС = цена_с_НДС / 1.2\n\n"
    "Верни МАССИВ JSON-объектов:\n"
    "[{\n"
    '  "supplier_name": "ДРУГАЯ компания (НЕ Свет в доме!)",\n'
    '  "doc_type": "ТН" | "ТТН" | "УПД",\n'
    '  "doc_series": "буквы серии",\n'
    '  "doc_number": "цифры номера",\n'
    '  "doc_date": "YYYY-MM-DD",\n'
    '  "amount": число_с_НДС,\n'
    '  "vat_amount": число_НДС,\n'
    '  "unload_address": "адрес (ТОЛЬКО ТТН, иначе null)",\n'
    '  "has_second_page": false,\n'
    '  "photo_indices": [0] или [0, 1],\n'
    '  "products": [{"name": "название товара", "qty": число, "unit": "шт/м/кг", "price_no_vat": число}]\n'
    "}]\n"
    "2 фото одной накладной → один объект с photo_indices: [0, 1].\n"
    "ТОЛЬКО JSON массив."
)


def compress_image(image_bytes: bytes, max_size=1024, quality=70) -> bytes:
    """Сжимает изображение для OCR."""
    try:
        import io

        from PIL import Image
        img = Image.open(io.BytesIO(image_bytes))
        img.thumbnail((max_size, max_size), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality)
        return buf.getvalue()
    except Exception:
        return image_bytes


def _normalize_number(v):
    """Нормализует число: 10884 → 108.84, запятая → точка."""
    if v is None:
        return None
    v = float(v)
    if v == int(v) and v >= 10000:
        v = v / 100
    return round(v, 2)


def _validate_ocr_item(item):
    """Валидация одного OCR результата."""
    if item.get("amount") is not None:
        item["amount"] = _normalize_number(item["amount"])
    if item.get("vat_amount") is not None:
        item["vat_amount"] = _normalize_number(item["vat_amount"])
    # FIX 2026-09-12 (Фаза 2, дефект 11): условие на `is not None`, а не на
    # «значение истинно». Раньше amount=0 не считался заданным, пара не
    # менялась местами, и сервер (теперь проверяющий amount >= vat_amount)
    # отклонял документ, который бот потерял бы вместо того, чтобы починить.
    if (item.get("amount") is not None and item.get("vat_amount") is not None
            and item["amount"] < item["vat_amount"]):
        item["amount"], item["vat_amount"] = item["vat_amount"], item["amount"]
    if item.get("doc_type") != "ТТН":
        item["unload_address"] = None
    sup = (item.get("supplier_name") or "").lower()
    if "свет в доме" in sup:
        item["supplier_name"] = ""
    return item


def _ocr_call(model: str, content: list):
    """Синхронный OCR вызов (для запуска в executor)."""
    if not OPENAI_API_KEY or OpenAI is None:
        return None
    client = OpenAI(api_key=OPENAI_API_KEY, base_url=OPENAI_BASE_URL, timeout=120)
    try:
        response = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": OCR_PROMPT},
                {"role": "user", "content": content},
            ],
            max_tokens=4000,
            temperature=0,
            timeout=90,
        )
        raw = response.choices[0].message.content
        if not raw:
            logger.warning(f"OCR ({model}): empty response content")
            return None
        text = raw.strip()
        # Убираем markdown code blocks
        if "```" in text:
            # Берём содержимое между ``` ... ```
            parts = text.split("```")
            for p in parts:
                p = p.strip()
                if p.startswith("json"):
                    p = p[4:].strip()
                if p.startswith(("[", "{")):
                    text = p
                    break
        # Ищем JSON массив или объект
        bracket_start = text.find("[")
        brace_start = text.find("{")
        if bracket_start >= 0 and (brace_start < 0 or bracket_start < brace_start):
            text = text[bracket_start:]
            # Найти конец массива
            depth = 0
            for i, ch in enumerate(text):
                if ch == "[":
                    depth += 1
                elif ch == "]":
                    depth -= 1
                    if depth == 0:
                        text = text[:i+1]
                        break
        elif brace_start >= 0:
            text = text[brace_start:]
        data = json.loads(text)
        if not isinstance(data, list):
            data = [data]
        for item in data:
            _validate_ocr_item(item)
    except Exception:
        logger.exception(f"OCR error ({model})")
        return None
    else:
        return data



async def ocr_photos_batch(images_bytes: list):
    """OCR всех фото — две модели параллельно, голосование."""
    if not OPENAI_API_KEY or OpenAI is None:
        return None

    import base64

    content = [{"type": "text", "text": f"Распознай все накладные на этих {len(images_bytes)} фото."}]
    for i, img_bytes in enumerate(images_bytes):
        compressed = compress_image(img_bytes)
        b64 = base64.b64encode(compressed).decode()
        content.append({"type": "text", "text": f"--- Фото {i} ---"})
        content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})

    # asyncio импортирован на уровне модуля. get_running_loop вместо
    # get_event_loop: мы внутри coroutine, а get_event_loop в Python 3.12
    # выдаёт DeprecationWarning и в следующих версиях перестанет работать.
    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(None, _ocr_call, OCR_MODEL, content)

    if not result:
        logger.warning(f"Batch OCR ({OCR_MODEL}) failed, trying fallback model ({OCR_FALLBACK})")
        result = await loop.run_in_executor(None, _ocr_call, OCR_FALLBACK, content)

    if not result:
        logger.warning("Both batch models failed, falling back to per-photo OCR (Qwen3.8 Flash)")
        result = []
        for i, img_bytes in enumerate(images_bytes):
            b64 = base64.b64encode(compress_image(img_bytes)).decode()
            single_content = [
                {"type": "text", "text": "Распознай накладную на этом фото. Верни массив из одного элемента."},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
            ]
            # Qwen для одиночных фото (лучшее качество), fallback Gemini
            single_result = await loop.run_in_executor(None, _ocr_call, OCR_SINGLE, single_content)
            if not single_result:
                single_result = await loop.run_in_executor(None, _ocr_call, OCR_FALLBACK, single_content)
            if single_result:
                for item in single_result:
                    item["photo_indices"] = [i]
                    result.append(item)
            else:
                logger.error(f"Per-photo OCR failed for photo {i}")

    logger.info(f"OCR result ({len(result or [])} invoices): {json.dumps(result or [], ensure_ascii=False)}")
    return result


async def ocr_photo(image_bytes: bytes):
    if not OPENAI_API_KEY or OpenAI is None:
        return None

    import base64
    b64 = base64.b64encode(image_bytes).decode()

    client = OpenAI(api_key=OPENAI_API_KEY, base_url=OPENAI_BASE_URL)
    try:
        response = client.chat.completions.create(
            model=OCR_MODEL,
            messages=[
                {"role": "system", "content": OCR_PROMPT},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Распознай накладную на этом фото. Верни массив из одного элемента."},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                    ],
                },
            ],
            max_tokens=1500,
            temperature=0,
        )
        text = response.choices[0].message.content.strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[1].rsplit("```", 1)[0]
        data = json.loads(text)

        # Если пришёл массив — берём первый элемент
        if isinstance(data, list):
            data = data[0] if data else {}

        def fix_decimal(v):
            if v is None:
                return v
            v = float(v)
            if v == int(v) and v >= 10000:
                v = v / 100
            return round(v, 2)

        if data.get("amount") is not None:
            data["amount"] = fix_decimal(data["amount"])
        if data.get("vat_amount") is not None:
            data["vat_amount"] = fix_decimal(data["vat_amount"])

        # amount всегда >= vat_amount
        # FIX 2026-09-12 (дефект 11): `is not None` вместо проверки на истинность —
        # иначе amount=0 не менялся местами с vat_amount и сервер отклонял документ.
        if (data.get("amount") is not None and data.get("vat_amount") is not None
                and data["amount"] < data["vat_amount"]):
            data["amount"], data["vat_amount"] = data["vat_amount"], data["amount"]

        # unload_address только для ТТН
        if data.get("doc_type") != "ТТН":
            data["unload_address"] = None

        # Ratio check
        amt = data.get("amount")
        vat = data.get("vat_amount")
        if amt and vat and vat > 0:
            ratio = amt / vat
            if ratio < 4 or ratio > 8:
                logger.warning(f"OCR suspicious ratio: amount={amt}, vat={vat}, ratio={ratio:.1f}")
    except Exception:
        logger.exception("OCR error")
        return None
    else:
        return data


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Отменено. /start — начать заново.")
    return ConversationHandler.END


def main():
    if not BOT_TOKEN:
        print("TELEGRAM_BOT_TOKEN не задан!")
        return

    app = Application.builder().token(BOT_TOKEN).build()

    conv = ConversationHandler(
        entry_points=[CommandHandler("start", cmd_start)],
        states={
            CHOOSING_STORE: [CallbackQueryHandler(choose_store)],
            RECEIVING_PHOTOS: [
                MessageHandler(filters.PHOTO, receive_photo),
                CallbackQueryHandler(handle_done),
            ],
        },
        fallbacks=[CommandHandler("cancel", cmd_cancel)],
        per_message=False,
    )
    app.add_handler(conv)

    logger.info("Бот запущен. Polling...")
    _run_polling_forever(app)


def _run_polling_forever(app, *, max_attempts: int = 0):
    """Polling, который переживает транзиентные сетевые сбои.

    FIX 2026-11-24 (прод): 19.11 в 22:21 getUpdates упал по сети, исключение
    вышло из run_polling, процесс завершился, а PM2 после исчерпания
    max_restarts оставил бота остановленным. Четыре дня приёма накладных от
    магазинов не было, и никто этого не заметил: в логах — только строки
    httpx.

    Теперь сетевая ошибка не убивает процесс: polling перезапускается через
    паузу. Конфигурационные ошибки (например, неверный токен) повторяться
    не должны — они пробрасываются наружу сразу.
    """
    attempts = 0
    while True:
        try:
            app.run_polling(allowed_updates=Update.ALL_TYPES)
            return
        except InvalidToken:
            # Ошибка конфигурации: повтор не поможет.
            raise
        except Exception:
            attempts += 1
            logger.exception(
                "Ошибка polling (попытка %d) — перезапуск через %d с",
                attempts, POLLING_RESTART_DELAY,
            )
            if max_attempts and attempts >= max_attempts:
                raise
            time.sleep(POLLING_RESTART_DELAY)


if __name__ == "__main__":
    main()
