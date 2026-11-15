"""Бизнес-правила реестра оплат (номера накладных, дубли, пары «накладная + копия»).

Вынесено из routers/payments_router.py (Фаза 4). Функции чистые: работают
со списками/сессией tx, модели не меняют, только читают атрибуты.
"""

import logging

import models
from constants import MONEY_EPSILON

logger = logging.getLogger(__name__)


def norm_invoice_number(v):
    """Нормализованный номер накладной — только цифры.

    Номера пишут по-разному: «ТТН4881006», «ТТН 4881006» и «4881006» — это одна
    и та же накладная. В боевых данных оба написания соседствуют (см.
    tests/test_nakladnye_dedup.py), поэтому ЛЮБОЕ сравнение номеров обязано идти
    через эту функцию.

    FIX 2026-09-12 (Фаза 2, дефект 6): вынесена на уровень модуля. Раньше
    правило было продублировано вложенными _norm в _find_invoice_twins и в
    repair-эндпоинте, а третья копия понадобилась бы для проверки дублей.
    """
    return "".join(ch for ch in (v or "") if ch.isdigit())


def find_duplicate_invoice(txs, number):
    """Запись реестра ЭТОЙ ЖЕ сделки с тем же номером — настоящий дубль.

    Штатные сценарии, которые дублями НЕ являются и ломать их нельзя
    (подтверждено данными боевой БД, см. PROGRESS.md):
      - один номер на нескольких сделках — доли одной физической накладной;
      - несколько разных номеров на одной сделке — частичные отгрузки.
    Отсюда область поиска: только записи одной карточки.

    Сравнение по цифрам (norm_invoice_number). Если цифр в номере нет вовсе
    («б/н»), сравниваем строку после strip — иначе две содержательно разные
    записи без номера выглядели бы дублями друг друга.
    """
    key = norm_invoice_number(number)
    raw = (number or "").strip()
    for t in txs:
        if key:
            if norm_invoice_number(t.invoice_number) == key:
                return t
        elif (t.invoice_number or "").strip() == raw:
            return t
    return None


def find_invoice_document(session, tenant_id, number):
    """Копия накладной в «Документах» ПО НОМЕРУ, без привязки к карточке.

    Контракт владельца 04.11: «в документах должна появляться только одна
    строчка, так как накладная только одна». Штатный сценарий «2 карточки —
    1 накладная» (доли одной физической накладной) раньше рисовал строку на
    каждую карточку. Копия теперь одна на номер в пределах tenant; групповые
    документы (card_id IS NULL) сюда не попадают — у них своя ветка.
    Сравнение номеров — по цифрам (см. norm_invoice_number).
    """
    key = norm_invoice_number(number)
    raw = (number or "").strip()
    docs = session.query(models.Transaction).filter(
        models.Transaction.tenant_id == tenant_id,
        models.Transaction.is_document == True,  # noqa: E712
        models.Transaction.card_id.isnot(None),
    ).all()
    for d in docs:
        if key:
            if norm_invoice_number(d.invoice_number) == key:
                return d
        elif (d.invoice_number or "").strip() == raw:
            return d
    return None


def invoice_parts(session, tenant_id, number, exclude_id=None):
    """Записи реестра (не-документы) tenant с этим номером накладной.

    Части одной физической накладной, разложенные по карточкам. Сумма
    документа = Σ частей (сумма именно накладной, а не одной карточки).
    """
    key = norm_invoice_number(number)
    raw = (number or "").strip()
    rows = session.query(models.Transaction).filter(
        models.Transaction.tenant_id == tenant_id,
        models.Transaction.is_document == False,  # noqa: E712
    ).all()
    result = []
    for t in rows:
        if exclude_id is not None and t.id == exclude_id:
            continue
        if key:
            if norm_invoice_number(t.invoice_number) == key:
                result.append(t)
        elif (t.invoice_number or "").strip() == raw:
            result.append(t)
    if result:
        _warn_on_date_mismatch(number, result)
    return result


def _warn_on_date_mismatch(number, parts):
    """Одна физическая накладная, записанная по карточкам с РАЗНЫМИ датами.

    Контракт владельца 04.11: «в документах должна появляться только одна
    строчка, так как накладная только одна» — поэтому копия склеивается ПО
    НОМЕРУ, и дата в ключ не входит. Но если один и тот же номер встречается
    в разные даты (нумерация повторяется по периодам либо доли накладной
    вносили в разные дни), склейка объединит разные физические накладные, а
    удаление одной снесёт все части.

    На боевых данных (проверено 15.11.2026) ни одного номера в разные даты
    нет, поэтому поведение НЕ меняем: предупреждаем в лог, чтобы риск был
    виден до того, как такие данные появятся. Смена ключа на «номер+дата»
    — решение владельца, и оно требует отдельной правки здесь и в
    find_invoice_document.
    """
    dates = sorted({p.invoice_date for p in parts if p.invoice_date})
    if len(dates) > 1:
        logger.warning(
            "Накладная %s: части записаны с разными датами (%s) — документ "
            "склеивается по номеру; проверьте, что это одна физическая накладная",
            number, ", ".join(str(d) for d in dates),
        )


def find_invoice_twins(session, tx):
    """Пара накладной: её копия в «Документах» (или исходник, если правят копию).

    «Накладная + копия» — ОДНА сущность: правки и удаление должны касаться
    обеих сторон. Поиск по номеру без нецифровых символов, затем по сумме —
    но запасной путь по сумме работает только когда номер распознан у обеих
    сторон (см. FIX ниже). Вызывать ДО изменения полей tx: пара ищется по
    текущим (старым) значениям.

    FIX 2026-09-11 (аудит): два исправления потери данных.

    1. Запись-остаток (без номера, не документ, не складское списание) больше
       не попадает в кандидаты. Она не может быть парой накладной по смыслу,
       а раньше удалялась вместе с документом, у которого номер не распознан.
    2. Убран запасной путь «если кандидат ровно один — это пара». Он срабатывал
       при нераспознанном номере и несовпавшей сумме и объявлял парой первую
       попавшуюся запись: при удалении документа так сносилась запись-остаток,
       а при удалении одной из двух накладных сделки — вторая накладная.
       «Кандидат один» не означает «кандидат — пара».
    """
    if tx.card_id is None:
        return []
    number = (tx.invoice_number or "").strip()
    amount = float(tx.amount or 0)
    was_doc = bool(tx.is_document)

    def _norm(v):
        """Номера накладных пишут по-разному: «ТТН4881006» и «4881006» —
        это одна накладная. Сравниваем только цифры."""
        return norm_invoice_number(v)

    def _is_invoice_like(t):
        return bool(t.is_document or t.is_warehouse_writeoff
                    or (t.invoice_number or "").strip())

    candidates = [
        c for c in session.query(models.Transaction).filter(
            models.Transaction.card_id == tx.card_id,
            models.Transaction.id != tx.id,
            models.Transaction.is_document == (not was_doc),
        ).all()
        if _is_invoice_like(c)
    ]

    key = _norm(number)
    twins = []
    if key:
        twins = [c for c in candidates if _norm(c.invoice_number) == key]
    # Запасной путь: номер не совпал — ищем по сумме.
    #
    # FIX 2026-09-26 (аудит денег, ложный «близнец» счёта). Раньше условие
    # было `not key or not _norm(c.invoice_number)`, то есть совпадение суммы
    # засчитывалось даже тогда, когда НИ У ОДНОЙ стороны номера нет. Для
    # документа с пустым/незаданным номером (а это почти всегда запись-остаток
    # с ключом "") любой чужой остаток той же сделки с той же суммой становился
    # «близнецом», и DELETE /payments/transactions/{id} или правка даты
    # накладной сносили/переписывали ЧУЖУЮ запись счёта. Совпадение суммы при
    # отсутствии номера не доказывает ничего: суммы сделок совпадают регулярно.
    #
    # Теперь запасной путь требует РАСПОЗНАННЫЙ номер у обеих сторон: связь
    # «накладная + копия в Документах» устанавливается номером документа,
    # сумма лишь страхует от опечатки в номере. Если номера нет ни у документа,
    # ни у кандидата — пары нет, обе записи остаются на своих местах.
    if not twins and key:
        twins = [c for c in candidates
                 if _norm(c.invoice_number)
                 and abs(float(c.amount or 0) - amount) < MONEY_EPSILON]
    return twins
