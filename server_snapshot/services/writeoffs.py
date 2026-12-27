"""Бизнес-правила списаний и записей-остатков реестра оплат.

Вынесено из routers/payments_router.py и routers/writeoff_groups_router.py
(Фаза 4). Механический перенос без изменения логики.
"""

from fastapi import HTTPException
from sqlalchemy.orm import selectinload

import models
from constants import MONEY_EPSILON
from services.invoices import find_duplicate_invoice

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


def _issued_sum(rows) -> float:
    """«Выписано» по строкам реестра: складской флаг ИЛИ номер накладной.

    Единственная формула «выписанного» в проекте (services/card_money.py
    считает так же) — её переиспользуют и одиночная сумма сделки, и агрегат
    группы. Второй копии формулы здесь быть не должно.
    """
    return round(
        sum(float(t.amount or 0) for t in rows
            if t.is_warehouse_writeoff or (t.invoice_number or "").strip()), 2
    )


def _chunks(ids, size=500):
    """Куски по 500 id: SQLite ограничивает число переменных в одном IN(...)."""
    ordered = list(ids)
    for start in range(0, len(ordered), size):
        yield ordered[start:start + size]


def ledger_rows_by_card(session, card_ids):
    """Не-документные записи реестра карточек ОДНИМ запросом (без N+1).

    Ключ — id карточки, значение — её записи реестра по возрастанию id.
    Карточек без записей в словаре нет.

    FIX 2026-11-24: агрегат группы (writeoff_groups.total_amount) считается
    по остаткам карточек, а остаток — по их записям реестра. Если считать
    по одной карточке, пересчёт группы стоит N SELECT'ов, и инвариант
    «отмена группы не делает SELECT на каждую карточку» (tests/
    test_payments_tenant.py) ломается.
    """
    rows_by_card = {}
    for chunk in _chunks(card_ids):
        rows = session.query(models.Transaction).filter(
            models.Transaction.card_id.in_(chunk),
            models.Transaction.is_document == False,  # noqa: E712
        ).order_by(models.Transaction.id.asc()).all()
        for row in rows:
            rows_by_card.setdefault(row.card_id, []).append(row)
    return rows_by_card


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
    return _issued_sum(rows)


def card_remaining_amount(session, card: models.Card) -> float:
    """Остаток сделки к выписке: сумма сделки минус выписанное, не меньше 0."""
    total = round(float(card.total_amount or 0), 2)
    return max(0.0, round(total - card_issued_total(session, card), 2))


def recompute_group_total(session, group, rows_by_card=None):
    """Итог группы: у открытой — сумма остатков карточек, у выписанной — сумма долей.

    Жалоба 04.11 (кейс ВТФ/АВКО): по карточке выписана часть суммы одной
    накладной, остаток собирается в группу — и групповая накладная тянула
    полную сумму карточки, переоформляя уже выписанное второй раз. Группа
    закрывает только то, что ещё не выписано; карточка с полностью
    выписанной суммой добавляет в группу 0.

    FIX 2026-11-24: записи реестра карточек читаются ОДНИМ запросом
    (ledger_rows_by_card), а не по SELECT'у на карточку. Уже прочитанные
    строки можно передать (rows_by_card) — тогда пересчёт вообще не ходит
    в базу.

    ВЫПИСАННАЯ группа (жалоба владельца 27.12.2026): её итог — сумма
    выписанной накладной (доли накладной), а НЕ сумма остатков карточек.
    Раньше обе ветки считались остатками, и любая правка суммы сделки в
    выписанной группе переписывала итог группы на остатки: накладная на
    2 400,00 превращалась в «500,00» — число, не относящееся ни к
    накладной, ни к группе. Доли выписанной накладной лежат в реестре
    (записи с writeoff_group_id группы), поэтому итог выписанной группы —
    их сумма. Карточки с частичной долей из группы вышли, но их доли в
    накладную входят — считаются по всем записям группы, а не только по
    её нынешним карточкам.
    """
    if group.written_off:
        parts = group_parts_by_group(session, [group.id]).get(group.id, [])
        if parts:
            group.total_amount = round(
                sum(float(part.get("amount") or 0) for part in parts), 2)
            return group.total_amount
        # Выписка «целиком» (legacy-путь без долей): у группы нет записей с
        # writeoff_group_id, поэтому итог не из долей — берём сумму САМОЙ
        # групповой накладной (запись-документ группы, card_id IS NULL).
        # Без этого итог выписанной группы был 0,00 — а накладная на 300,00
        # (аудит 27.12.2026).
        doc = session.query(models.Transaction).filter(
            models.Transaction.tenant_id == group.tenant_id,
            models.Transaction.is_document == True,  # noqa: E712
            models.Transaction.writeoff_group_id == group.id,
        ).first()
        if doc is not None:
            group.total_amount = round(float(doc.amount or 0), 2)
        return group.total_amount
    cards = list(group.cards)
    if rows_by_card is None:
        rows_by_card = ledger_rows_by_card(session, [card.id for card in cards])
    total = 0.0
    for card in cards:
        card_total = round(float(card.total_amount or 0), 2)
        issued = _issued_sum(rows_by_card.get(card.id, []))
        total += max(0.0, round(card_total - issued, 2))
    group.total_amount = round(total, 2)
    return group.total_amount


# ---------------------------------------------------------------------------
# Перенос карточки между группами
# ---------------------------------------------------------------------------

def detach_card_from_group(session, card: models.Card):
    """Выводит карточку из прежней группы.

    Правило владельца (03.12.2026): карточка, которая уже стоит в группе,
    но частично выписана (по ней есть остаток), должна уметь уйти в НОВУЮ
    группу. Иначе её «вторая часть» выписывается отдельной накладной, а не
    той, что уже собрана по прежней группе: карточка оказывалась заперта в
    старой группе — одиночная накладная по ней отвергалась («Карточка
    объединена в групповое списание»), и в новую группу она тоже не
    попадала («Карточка уже в другой группе»). Три выхода закрыты — карточка
    не двигалась никуда.

    Прежняя группа должна быть ОТКРЫТОЙ: по выписанной группе накладная уже
    выдана и покрыла карточку, перенос оттуда — это правка выданной накладной.
    Прежняя группа при этом теряет карточку, её сумма пересчитывается, а
    опустевшая группа распускается (как при выходе карточки из группы).

    Возвращает прежнюю группу (None — карточка была без группы).
    """
    old_id = card.writeoff_group_id
    if old_id is None:
        return None
    old_group = session.query(models.WriteoffGroup).filter(
        models.WriteoffGroup.id == old_id,
        models.WriteoffGroup.tenant_id == card.tenant_id,
    ).options(selectinload(models.WriteoffGroup.cards)).first()
    if old_group is None:
        # Группы нет (удалена в обход API) — карточка свободна.
        card.writeoff_group_id = None
        return None
    if old_group.written_off:
        raise HTTPException(
            status_code=400,
            detail=(f"Карточка #{card.id} уже выписана в группе "
                    f"«{old_group.name}» — сначала отмените накладную группы"),
        )
    # remove() обновляет обе стороны back_populates: карточка выходит из
    # прежней группы. Привязку к новой группе делаем ТОЛЬКО через связь
    # (card.writeoff_group = ...): ORM ставит FK по связи, а ручное
    # присваивание FK после remove() перетирается деассоциацией — FK уезжал
    # в NULL (проверено на стенде).
    old_group.cards.remove(card)
    recompute_group_total(session, old_group)
    if not old_group.cards:
        session.delete(old_group)
    return old_group


def attach_card_to_group(card: models.Card, group: models.WriteoffGroup):
    """Привязывает карточку к группе.

    Только через СВЯЗЬ, а не через FK: после отцепки от прежней группы ORM
    перетирает FK в NULL (деассоциация сильнее ручного присваивания), и
    карточка осталась бы без группы.
    """
    card.writeoff_group = group


# ---------------------------------------------------------------------------
# Частичная выписка групповой накладной (доли по карточкам)
# ---------------------------------------------------------------------------

def _remainder_row(rows):
    """Запись-остаток карточки: без номера накладной.

    Записей-остатков на карточке не больше одной (индекс
    uq_remainder_per_card), но строка без номера может остаться и с
    поднятым складским флагом — тогда берём её как запасной вариант.
    """
    fallback = None
    for row in rows:
        if (row.invoice_number or "").strip():
            continue
        if not row.is_warehouse_writeoff:
            return row
        if fallback is None:
            fallback = row
    return fallback


def group_parts_by_group(session, group_ids):
    """Доли выписанной накладной по карточкам: {group_id: [{card_id, amount}]}.

    Источник — не-документные записи реестра, помеченные writeoff_group_id
    группы: и доли частичной выписки, и записи-остатки, превращённые в
    накладные (полное покрытие). Сумма — в РУБЛЯХ, два знака.

    Один запрос на все группы (чанками по 500 id — SQLite ограничивает число
    переменных в IN(...)). Без этого список групп из 30 штук стоил бы 30
    SELECT'ов — инвариант «≤N запросов» в tests/test_payments_tenant.py.

    Для группы без выписанной накладной записи нет — в ответе пустой список.
    """
    result = {}
    if not group_ids:
        return result
    totals = {}
    for chunk in _chunks(list(group_ids)):
        rows = session.query(
            models.Transaction.writeoff_group_id,
            models.Transaction.card_id,
            models.Transaction.amount,
        ).filter(
            models.Transaction.writeoff_group_id.in_(chunk),
            models.Transaction.is_document == False,  # noqa: E712
            models.Transaction.card_id.isnot(None),
        ).all()
        for group_id, card_id, amount in rows:
            key = (group_id, card_id)
            totals[key] = round(totals.get(key, 0.0) + float(amount or 0), 2)
    for (group_id, card_id), amount in totals.items():
        result.setdefault(group_id, []).append({"card_id": card_id, "amount": amount})
    for parts in result.values():
        parts.sort(key=lambda part: part["card_id"])
    return result


def validate_group_parts(session, group: models.WriteoffGroup, parts, group_total=None):
    """Проверить доли частичной групповой накладной.

    parts — список {card_id, amount} по КАЖДОЙ карточке группы. amount в
    рублях; 0 допустим (карточка выходит из группы, остаток цел), больше
    остатка карточки — нет.

    Возвращает ([(card, remaining, share), ...], total):
      card      — карточка группы;
      remaining — её остаток к выписке на момент выписки;
      share     — доля этой карточки в накладной.

    Ошибки — HTTPException(400) с русским текстом (сообщения видит менеджер).
    """
    cards = sorted(group.cards, key=lambda card: card.id)
    by_id = {card.id: card for card in cards}

    shares = {}
    for part in parts:
        card_id = int(part.card_id)
        if card_id not in by_id:
            raise HTTPException(
                status_code=400,
                detail=f"Карточка #{card_id} не входит в группу",
            )
        if card_id in shares:
            raise HTTPException(
                status_code=400,
                detail=f"Карточка #{card_id} указана в списке дважды",
            )
        shares[card_id] = round(float(part.amount or 0), 2)

    for card in cards:
        if card.id not in shares:
            raise HTTPException(
                status_code=400,
                detail=f"Не указана сумма по карточке #{card.id}",
            )

    result = []
    total = 0.0
    for card in cards:
        remaining = card_remaining_amount(session, card)
        share = shares[card.id]
        if share > remaining:
            raise HTTPException(
                status_code=400,
                detail=(f"Сумма по карточке #{card.id} ({share:.2f}) больше "
                        f"остатка ({remaining:.2f})"),
            )
        total += share
        result.append((card, remaining, share))
    total = round(total, 2)

    if total <= 0:
        raise HTTPException(
            status_code=400,
            detail="Сумма накладной должна быть больше нуля",
        )

    if group_total is None:
        group_total = recompute_group_total(session, group)
    if total - group_total > MONEY_EPSILON:
        raise HTTPException(
            status_code=400,
            detail=(f"Сумма накладной ({total:.2f}) больше остатка группы "
                    f"({group_total:.2f})"),
        )

    return result, total


def issue_group_invoice_parts(session, group: models.WriteoffGroup, validated, *,
                              number, invoice_date, actor_id, actor_tenant_id):
    """Выписать групповую накладную по долям карточек.

    validated — результат validate_group_parts: [(card, remaining, share)].

    Правила применения доли (R — остаток карточки, d — её доля):
      d == 0   — ничего не выписываем, карточка выходит из группы, её
                 остаток не трогаем;
      0 < d < R — доля отдельной записью реестра с номером накладной,
                 запись-остаток уменьшается на d, карточка выходит из группы;
      d == R   — запись-остаток превращается в накладную (номер, дата,
                 флаги), карточка остаётся в группе и закрывается.

    Возвращает документ накладной. Доли для ответа группа отдаёт
    group_parts_by_group — единый источник для всех ответов.
    """
    total = round(sum(share for _card, _rest, share in validated), 2)
    store = group.store_location
    rows_by_card = ledger_rows_by_card(
        session, [card.id for card, _rest, _share in validated]
    )

    # Номер накладной не должен быть уже на карточках группы — по тем же
    # правилам, что и одиночная выписка (services/payments.py::_issue_invoice,
    # FIX 2026-09-12). Иначе на карточке остаются две записи с одним
    # номером: «выписано» считается по СУММЕ записей с номером, сумма
    # закрывается дважды, а последующая одиночная выписка с этим номером
    # отвергается (починить можно только удалением).
    for card, _rest, _share in validated:
        duplicate = find_duplicate_invoice(rows_by_card.get(card.id, []), number)
        if duplicate is not None:
            raise HTTPException(
                status_code=400,
                detail=(f"Накладная {number} уже выписана по этой сделке "
                        f"(запись #{duplicate.id} на "
                        f"{float(duplicate.amount or 0):.2f} BYN). "
                        "Чтобы исправить её, удалите существующую и выпишите заново."),
            )

    # Документ групповой накладной — ровно как при полной выписке, но его
    # сумма равна Σ долей.
    doc = models.Transaction(
        company_name=group.name,
        amount=total,
        store_location=store,
        invoice_number=number,
        invoice_date=invoice_date or None,
        is_document=True,
        is_invoice_issued=True,
        is_warehouse_writeoff=True,
        is_written_off=True,
        writeoff_group_id=group.id,
        tenant_id=actor_tenant_id,
    )
    session.add(doc)

    for card, remaining, share in validated:
        rows = rows_by_card.get(card.id, [])
        card_store = card.store_location or store

        if share <= 0:
            # Доли нет — карточка просто выходит из группы и ждёт обычную
            # одиночную накладную. Запись-остаток не трогаем.
            card.writeoff_group_id = None
            card.status = writeoff_status_for(card, rows)

        elif share < remaining:
            # Частичная доля — отдельная запись-доля с номером накладной
            # (как частичная отгрузка в services/payments.py::_issue_invoice),
            # запись-остаток уменьшается на d.
            share_row = models.Transaction(
                company_name=card.title,
                amount=share,
                store_location=card_store,
                invoice_number=number,
                invoice_date=invoice_date or None,
                is_invoice_issued=True,
                is_warehouse_writeoff=False,
                writeoff_group_id=group.id,
                card_id=card.id,
                tenant_id=card.tenant_id,
            )
            session.add(share_row)
            # flush до UPDATE остатка: индекс uq_remainder_per_card запрещает
            # две записи-остатка на карточку, а INSERT новой записи идёт
            # раньше UPDATE существующей.
            session.flush()

            remainder = _remainder_row(rows)
            if remainder is not None:
                # Сумма записи-остатка — это остаток карточки; уменьшаем
                # его на выписанную долю (R − d).
                remainder.amount = round(remaining - share, 2)
                remainder.store_location = card_store
            else:
                session.add(models.Transaction(
                    company_name=card.title,
                    amount=round(remaining - share, 2),
                    store_location=card_store,
                    card_id=card.id,
                    tenant_id=card.tenant_id,
                ))

            card.writeoff_group_id = None
            card.status = writeoff_status_for(card, rows + [share_row])

        else:
            # Доля равна остатку: запись-остаток становится накладной.
            remainder = _remainder_row(rows)
            if remainder is not None:
                remainder.invoice_number = number
                remainder.invoice_date = invoice_date or None
                remainder.is_invoice_issued = True
                remainder.is_warehouse_writeoff = True
                remainder.writeoff_group_id = group.id
                remainder.store_location = card_store
                # Сумму записи-остатка ПРИВОДИМ к остатку карточки: запись
                # могла разойтись с суммой сделки (правки суммы в обход
                # реестра, опечатки в боевых данных). Иначе накладная была бы
                # на меньшую сумму, чем остаток сделки: сделка получила бы
                # статус «Закрыто», а выписано было бы меньше её суммы —
                # деньги пропадали бы из оборота.
                remainder.amount = round(remaining, 2)
                ledger = rows
            else:
                invoice_row = models.Transaction(
                    company_name=card.title,
                    amount=share,
                    store_location=card_store,
                    invoice_number=number,
                    invoice_date=invoice_date or None,
                    is_invoice_issued=True,
                    is_warehouse_writeoff=True,
                    writeoff_group_id=group.id,
                    card_id=card.id,
                    tenant_id=card.tenant_id,
                )
                session.add(invoice_row)
                ledger = rows + [invoice_row]
            # Статус — ПО ФАКТУ, тем же правилом, что и в ветке частичной
            # доли (writeoff_status_for). Жёсткое «Закрыто» здесь было бы
            # враньём: остаток карточки не обязательно обнуляется (например,
            # запись-остаток помечена складским флагом — тогда «выписано»
            # считает эту же строку, и доли на остаток НЕ хватает, чтобы
            # закрыть сделку).
            card.status = writeoff_status_for(card, ledger)
            if card.status != "Закрыто":
                # Остаток не покрыт — карточка выходит из группы и ждёт
                # обычную одиночную накладную (как при частичной доле).
                card.writeoff_group_id = None

        session.add(models.ActivityLog(
            user_id=actor_id,
            card_id=card.id,
            action="Групповая накладная",
            details=(f"{number} на {share:.2f} BYN (группа #{group.id}), "
                     f"доля {share:.2f} из {remaining:.2f} BYN"),
            tenant_id=actor_tenant_id,
        ))

    group.invoice_number = number
    group.invoice_date = invoice_date or None
    # Итог группы — сумма выписанной накладной (Σ долей).
    group.total_amount = total
    session.flush()

    return doc

