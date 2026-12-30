#!/usr/bin/env python3
"""Поэкранный аудит v2: каждый экран и каждое его состояние.

Зачем. Дизайн-матрица (tools/v2_design_matrix.py) снимает основные разделы
на четырёх ширинах, но не заходит внутрь экрана: вкладки «Финансов» и
«Клиентов», режимы доски, дровер карточки, диалоги, панель уведомлений.
Именно там разнобой и живёт: каждый раздел нарисован в своё время.

Что проверяется в каждом состоянии:
- горизонтальное переполнение страницы и вылезающие за экран элементы;
- обрезанный текст БЕЗ подсказки (title) — обрезанный текст с подсказкой
  это осознанное решение, без подсказки — дефект;
- контраст текста к фону (WCAG AA: 4.5:1 для текста, 3:1 для крупного);
- мелкие контролы (< 24px) — канон владельца: тач-таргет 24×24;
- РАЗНОБОЙ ВЫСОТ В СТРОКЕ: элементы одной полосы (по вертикальному
  центру) с разницей больше 2px — главная проверка этого инструмента;
- ВЫСОТА ВНЕ ШКАЛЫ: высота интерактивного элемента не из канона
  (24 метки и чекбоксы, 32 ряд, 38 поле формы, 44 навигация);
- кольцо фокуса у первых интерактивных элементов состояния;
- сигнатуры одноимённых компонентов (.kb-icon, .btn-sm, .tab, .pill,
  .empty-state …) — сравниваются МЕЖДУ экранами: один компонент должен
  выглядеть одинаково везде.

Запуск:
    python3 tools/v2_screen_audit.py --out /tmp/audit
    python3 tools/v2_screen_audit.py --out /tmp/audit --only доска
"""
import argparse
import json
import pathlib
import re

from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:8125/v2/"
USER = "Admin"
PW = "stand-pass-1"

# Предусловие для состояний вложенной таблицы полей кастомного объекта:
# кнопка «Поля» есть только у строки типа объекта, а своих типов объектов
# в боевой копии БД нет (таблица custom_object_types пуста) — клик ждал бы
# кнопку до таймаута, а состояние молча меряло бы обычный экран админки.
# Тип и одно поле создаются через API от сеанса аудита: по имени
# идемпотентно, поэтому следующие прогоны (и другие стенды) переиспользуют
# их. Включается флагом --seed: на бою такие данные лишние.
SEED_CUSTOM_TYPE_JS = """
async ([name, label, fieldName, fieldLabel]) => {
  const list = await (await fetch('/custom/objects')).json();
  const arr = Array.isArray(list) ? list : [];
  let obj = arr.filter(t => t && t.name === name)[0];
  if (!obj) {
    const r = await fetch('/custom/objects', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({name: name, label: label})
    });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error('POST /custom/objects → ' + r.status + ' ' + JSON.stringify(j));
    obj = j;
  }
  const fields = await (await fetch('/custom/objects/' + obj.id + '/fields')).json();
  if (!(Array.isArray(fields) ? fields : []).length) {
    const r = await fetch('/custom/objects/' + obj.id + '/fields', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({name: fieldName, label: fieldLabel, field_type: 'text'})
    });
    if (!r.ok) throw new Error('POST /custom/objects/' + obj.id + '/fields → ' + r.status);
  }
  return {id: obj.id, name: obj.name};
}
"""

# Предусловие для диалога правки вебхука: кнопка «Изменить» есть только у
# строки вебхука, а вебхуков в боевой копии БД нет (таблица webhooks пуста) —
# клик ждал бы кнопку до таймаута. Создаём вебхук через API сеанса аудита
# (window.V2Api несёт токен), по URL — идемпотентно.
SEED_WEBHOOK_JS = """
async ([url]) => {
  const list = await window.V2Api.api('/webhooks/');
  const arr = Array.isArray(list) ? list : [];
  const hit = arr.filter(w => w && w.url === url)[0];
  if (hit) return {id: hit.id, created: false};
  const events = await window.V2Api.api('/webhooks/events').catch(() => []);
  const ev = (Array.isArray(events) && events.length) ? [events[0]] : ['deal.created'];
  const created = await window.V2Api.api('/webhooks/',
    {method: 'POST', body: {url: url, events: ev}});
  return {id: created.id, created: true};
}
"""

# Предусловие состояния: комментарий у карточки сделки.
#
# Кнопка «Изменить» у комментария появляется только у комментария (в боевой
# копии БД их 7, и ни у одной из карточек текущей выборки доски), без
# засева это состояние недостижимо: клик ждал бы кнопку до таймаута.
# Засев идёт через API сеанса аудита (window.V2Api несёт токен) по карточке,
# которая ВИДНА на доске прямо сейчас: берём её из DOM (.kb-card-open), а не
# из всех данных (KBData.cards) — на выборке доски 478 карточек из 2592,
# засев в невидимую карточку даст состояние, которое потом не открыть.
#
# Выписанная ТН засевать НЕ нужно: карточки с накладными доступны через
# очередь «На списание» (#kb-q-pending) — там у сделки есть и накладная, и
# кнопка «Изменить» у документа.
SEED_COMMENT_JS = """
async () => {
  const ids = Array.from(document.querySelectorAll('.kb-card-open'))
    .map(e => e.getAttribute('data-card-open'));
  for (const id of ids.slice(0, 40)) {
    try {
      const r = await window.V2Api.api('/activity/',
        {method: 'POST', body: {
          card_id: Number(id),
          details: 'Аудит v2: комментарий для проверки правки'
        }});
      return {card_id: id, entry_id: r.id};
    } catch (e) { /* следующая карточка */ }
  }
  return {error: 'не удалось создать комментарий'};
}
"""
# Сделка БЕЗ клиента — предусловие диалога «Сделка → Сборка без клиента»
# (он появляется, когда сделку без клиента переводят в «Сборку»). Свою сделку
# создаём: чужая меняла бы этап в боевой копии, а своей распоряжаемся мы.
SEED_DEAL_NO_CLIENT_JS = """
async () => {
  const title = 'Аудит v2: сделка без клиента';
  try {
    const r = await window.V2Api.api('/kanban/cards', {method: 'POST', body: {
      title: title, status: 'Новый запрос', total_amount: 0
    }});
    return {card_id: String(r.id)};
  } catch (e) {
    return {error: 'не удалось создать сделку: ' + (e && e.message || e)};
  }
}
"""
# Клиент без сделок — предусловие пустых вкладок карточки клиента («Сделки»,
# «Оплаты», «Накладные», «Задачи»). В боевой копии БД таких клиентов 15 из
# 156: у них карточка клиента показывает пустые состояния, а у клиента с
# сделками — нет. Первый клиент списка сделками может быть, а может и нет
# (порядок данных меняется), поэтому клиента ищем по данным, а не по месту.
OPEN_CLIENT_EMPTY_JS = """
() => {
  const D = window.KBData;
  if (!D || !D.cards || !D.clients) return {error: 'нет данных в KBData'};
  const withDeals = new Set(D.cards.map(function (c) { return String(c.clientId); }));
  const empty = D.clients.find(function (c) { return c && c.id && !withDeals.has(String(c.id)); });
  if (!empty) return {error: 'в данных нет клиента без сделок'};
  return {client_id: String(empty.id), name: empty.name || ''};
}
"""
# Предусловие состояния «Вложений нет.»: нужна сделка БЕЗ вложений. На
# боевой копии их большинство (666 из 955), но измеряемая сделка выбирается по
# доске, а там первая попавшаяся может быть с файлом. Ищем по данным, среди
# тех карточек, что видны на экране прямо сейчас.
OPEN_CARD_EMPTY_ATT_JS = """
() => {
  const D = window.KBData;
  if (!D || !D.cards) return {error: 'нет данных в KBData'};
  const byId = {};
  D.cards.forEach(function (c) { byId[String(c.id)] = c; });
  const ids = Array.from(document.querySelectorAll('.kb-card-open'))
    .map(function (e) { return e.getAttribute('data-card-open'); })
    .filter(Boolean);
  for (const id of ids) {
    const c = byId[id];
    if (c && !(c.attachments || []).length) return {card_id: String(id)};
  }
  return {error: 'нет видимой сделки без вложений'};
}
"""
# Предусловие состояния «Журнал пуст.»: нужна сделка, у которой журнал
# (активность) пуст. На боевой копии у всех видимых сделок журнал есть, поэтому
# если не нашлось — создаём сделку: у только что созданной активности тоже
# нет, а карточка её — тем более без вложений.
OPEN_CARD_EMPTY_HIST_JS = """
async () => {
  const D = window.KBData;
  if (!D || !D.cards || !D.loadCardActivity) return {error: 'нет loadCardActivity'};
  // Ищем среди ВСЕХ загруженных сделок, а не только видимых на доске: сделок
  // без журнала на боевой копии 160, и в выборку доски они попадают не все.
  // Сделки без журнала — старые (id до 450), поэтому сортируем по id и берём
  // начало списка; проверяем пачками, чтобы не делать тысячу запросов подряд.
  const ids = D.cards.map(function (c) { return String(c.id); })
    .sort(function (a, b) { return Number(a) - Number(b); })
    .slice(0, 500);
  for (let i = 0; i < ids.length; i += 25) {
    const batch = ids.slice(i, i + 25);
    const found = await Promise.all(batch.map(async function (id) {
      try {
        const items = await window.KBData.loadCardActivity(Number(id));
        return (!items || !items.length) ? id : '';
      } catch (e) { return ''; }
    }));
    const hit = found.find(function (x) { return x; });
    if (hit) return {card_id: String(hit), seeded: false};
  }
  // Ни у кого журнала нет, а засев тут не помогает: при создании сделки
  // пишется запись «Создание карточки», то есть журнал не пуст.
  return {error: 'нет сделки без журнала'};
}
"""
# Предусловие состояния «Закупок с этим поставщиком пока нет»: нужен
# поставщик, которого ни разу не выбрали в чек-листе сделки. Проверяем той же
# ручкой, что и кнопка «Закупки» в справочнике (/suppliers/{id}/purchases).
# На боевой копии закупки есть у всех поставщиков, поэтому если не нашлось —
# создаём поставщика: его никто не выбирал, закупок у него нет.
OPEN_SUPPLIER_EMPTY_BUY_JS = """
async () => {
  if (!window.V2Api || !window.V2Api.api) return {error: 'нет API'};
  // id берём из DOM справочника: он точно совпадает с data-supp-buy, по
  // которому и кликаем (в данных справочника id другого вида).
  const btns = Array.from(document.querySelectorAll(
    '#mgmt-supplier-rows [data-supp-buy]'));
  if (!btns.length) return {error: 'справочник поставщиков не загружен'};
  for (const b of btns.slice(0, 60)) {
    const id = String(b.getAttribute('data-supp-buy') || '');
    const m = /-(\\d+)$/.exec(id);
    const n = m ? Number(m[1]) : Number(id);
    if (!n) continue;
    try {
      const p = await window.V2Api.api('/suppliers/' + n + '/purchases');
      if (!p || !p.count) return {supplier_id: id, seeded: false};
    } catch (e) { /* ручка не ответила — ищем дальше */ }
  }
  const res = await window.V2Api.api('/suppliers', {method: 'POST', body: {
    name: 'Аудит: поставщик без закупок', unp: '000000000'}});
  if (!res || !res.id) return {error: 'поставщик не создан'};
  return {supplier_id: 'sup-' + res.id, seeded: true};
}
"""
# Предусловие состояния «Накладная на группу»: в очереди «На списание» должно
# быть НЕ МЕНЬШЕ ДВУХ сделок с остатком — кнопка активна только при двух и
# более выбранных, а на боевой копии БД в очереди одна сделка (2334).
# Переводим две сделки с доски в «На списание» выпиской ТН на ЧАСТЬ суммы:
# выписка на всю сумму закрывает сделку («Закрыто»), и она уходит с доски
# совсем, а выписка на часть оставляет остаток и переносит сделку в
# очередь списания.
SEED_INVOICE_JS = """
async ([count]) => {
  const ids = Array.from(document.querySelectorAll('.kb-card-open'))
    .map(e => e.getAttribute('data-card-open'));
  const cards = (window.KBData && window.KBData.cards) || [];
  const byId = {};
  cards.forEach(c => { byId[String(c.id)] = c; });
  const stores = (window.KBData && window.KBData.stores) || [];
  const done = [];
  for (const id of ids.slice(0, 60)) {
    if (done.length >= count) break;
    const c = byId[id];
    if (!c || c.groupId) continue;              // групповое списание — иная ветка
    if ((c.docs || []).length) continue;        // накладные уже есть — состояние не то
    const store = c.storeRaw
      || ((stores.filter(s => s.id === c.store)[0] || {}).name || '');
    if (!store) continue;                       // без магазина списание не выписывается
    try {
      const st = await window.V2Api.api('/payments/cards/' + id + '/writeoff-status');
      if (Number(st.invoices_amount || 0) > 0) continue;   // уже есть выписанные ТН
      const total = Number(st.card_amount || 0);
      if (!(total > 0)) continue;               // нет суммы сделки — выписывать нечего
      const amount = Math.max(0.01, Math.round(total / 10 * 100) / 100);
      await window.V2Api.api('/payments/cards/' + id + '/issue-invoice',
        {method: 'POST', body: {
          invoice_number: 'AUD16-' + Date.now() + '-' + id,
          amount: amount,
          store_location: store
        }});
      done.push({card_id: id, amount: amount});
    } catch (e) { /* следующая карточка */ }
  }
  return {cards: done, error: done.length ? null : 'не удалось выписать ТН'};
}
"""

# Каталог мокапов: из него берутся имена классов, которые считаются
# компонентами. Класс, описанный в CSS, — компонент; класс, который в CSS
# не встречается, — служебная метка конкретной строки, и сравнивать его
# между экранами бессмысленно.
MOCKUPS = pathlib.Path(__file__).resolve().parent.parent / "server_snapshot" / "tools" / "mockups"


def component_classes():
    """Имена классов, описанных в CSS мокапов."""
    names = set()
    for path in sorted(MOCKUPS.glob("*.css")):
        text = path.read_text(encoding="utf-8")
        for m in re.finditer(r"\.([A-Za-z_][\w-]*)", text):
            names.add(m.group(1))
    return names

# Компоненты, чей вид сравнивается между экранами.
COMPONENTS = [
    ".kb-icon", ".btn-sm", ".btn", ".pill", ".empty-state", ".tab",
    ".kb-modes button", ".v2-bell", ".btn-quiet", ".search-pill",
    ".kb-card", ".tbl td", ".tbl th", ".chip", ".fin-note", ".card-head",
    ".kb-q-row", ".mgmt-field input",
    # Контролы, которые обязаны выглядеть одинаково везде: размер задаёт
    # класс, а не содержимое.
    ".icon-action", ".btn-primary", ".btn-ghost", ".avatar", ".avatar.sm",
    ".card-title", ".kb-detail-badge", ".num", ".num-strong",
]

# Компоненты, у которых высота задаётся СОДЕРЖИМЫМ, а не классом: текстовая
# строка может перенестись, ячейка — содержать два блока, карточка — любое
# число строк. Их высота плавает на любом экране, и сравнивать её нельзя:
# сравнение превратилось бы в шум. Остальное (шрифт, рамка, заливка, отступы)
# у них как раз и должно совпадать.
COMPONENTS_NO_HEIGHT = {
    ".num", ".num-strong", ".card-title", ".fin-note", ".card-head",
    ".tbl td", ".kb-card",
}

# Классы, которые не компоненты: `.num` — моноширинный шрифт (а не блок),
# `.is-pointer-focus` — состояние фокуса. В сравнении видов они только шумят.
CLASS_IGNORE = {"num", "num-strong", "is-pointer-focus"}

# Канон высот (см. tools/mockups/README.md, «одна высота в ряду»):
# 24 — неинтерактивные метки и чекбоксы; 32 — ряд (кнопки, иконки, поиск,
# триггеры селектов); 38 — поле формы и кнопка вне ряда (диалоги, дровер);
# 44 — навигация (рельс) и одиночный крестик закрытия. Всё, что крупнее
# 48px, — блок (карточка целиком, строка очереди, многострочное поле):
# другое семейство, к шкале не относится.
SCALE = (24, 32, 38, 44)
SCALE_MAX = 48

# Исключения из шкалы, утверждённые владельцем. Не дефекты, а осознанные
# решения: «Крестик сброса в поиске „Финансов“ | 44px | 28px (поле 38px)» —
# крестик живёт ВНУТРИ поля 38px, и 44px вылезали бы из него на 3px вверх и
# вниз (канон, «одна высота в ряду»). Ключ — первый класс контрола.
SCALE_EXCEPTIONS = {
    "fin-search-clear": 28,
}

# Тач-таргет: канон владельца, минимальный размер контрола.
TAP_MIN = 24

# Подмены ответов API: живут только внутри своего состояния. Маршрут,
# поставленный в прошлом состоянии, иначе ломал бы следующий экран
# (пустые уведомления оставались бы подменёнными до конца темы).
STUB_PATTERNS = []

# Шаги, которым нужны данные стенда (сделка, клиент, комментарий, выписка):
# без них состояние не откроется. На пустом стенде (CRM без данных) их
# срабатывание невозможно — и это ожидаемо, а не дефект инструмента.
# Состояния без таких шагов обязаны отработать везде: неожиданная нота
# шага — дефект.
DATA_STEPS = {"open-card", "open-client-empty", "seed-comment", "seed-invoice",
              "open-card-empty-att", "open-card-empty-history",
              "open-supplier-empty-buy", "seed-deal-no-client",
              "open-card-by-id"}

AUDIT_JS = """({components, noHeight, significant, ignore, skipScale}) => {
  const noHeightSet = new Set(noHeight || []);
  const significantSet = new Set(significant || []);
  // Печатный лист — документ, а не экран приложения: тач-таргет, высота
  // контрола и разнобой в строке к нему не относятся (в документе строки
  // разной высоты — норма). Контраст, обрезка и переполнение — относятся.
  const skipInteractive = !!skipScale;
  const out = {pageOverflow: 0, overflow: [], truncated: [], cut: [], contrast: [],
               small: [], rows: [], scale: [], focus: [], components: {},
               componentForms: {}, componentFormVariants: {}, classForms: {},
               failure: []};
  const de = document.documentElement;
  out.pageOverflow = de.scrollWidth - de.clientWidth;

  // Мёртвый стенд: приложение упало (segfault в SQLite), страница пришла
  // пустой. Такой замер даёт ноль дефектов и выглядит как успех — поэтому
  // пустая страница помечается сбоем замера, а не результатом.
  // textContent, а не innerText: в печатной среде innerText пустеет.
  out.dead = false;
  try {
    const txt = (document.body && document.body.textContent || '').trim();
    out.dead = txt.length < 20;
  } catch (e) { out.dead = false; }

  // 0. Видимые пустые состояния: какие «нет данных» на экране показаны.
  //     Это инвентаризация пустых кадров — по ней видно, какие панели
  //     измерены с данными, но никогда не измерены пустыми.
  //     Классы — только те, что означают «данных нет»: .empty-state (общий
  //     компонент), .kb-no-results (доска: заголовок + пояснение + сброс
  //     фильтров) и .kb-empty (микро-табличка пустой колонки доски).
  //     .fin-note сюда НЕ входит: это пояснительная подпись, а не «нет
  //     данных» (заход 15 перевёл «нет данных» на .empty-state), а в
  //     инвентаризацию она попадала шумом.
  out.empties = [];
  document.querySelectorAll('.empty-state, .kb-no-results, .kb-empty').forEach((el) => {
    const st = getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden') return;
    const r = el.getBoundingClientRect();
    if (r.width < 1 || r.height < 1) return;
    const t = (el.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 60);
    if (!t) return;
    if (out.empties.indexOf(t) < 0) out.empties.push(t);
  });

  const label = (el) => {
    const id = el.id ? '#' + el.id : el.tagName.toLowerCase() +
      (typeof el.className === 'string' && el.className.trim()
        ? '.' + el.className.trim().split(/\\s+/).slice(0, 2).join('.') : '');
    return id;
  };

  // 1. Элементы, вылезающие за правый край окна.
  //    В горизонтально прокручиваемом контейнере (доска, широкие таблицы)
  //    содержимое намеренно шире экрана: до него доходят прокруткой. Такое
  //    дефектом не считаем — иначе на телефоне каждый экран давал по 16
  //    ложных срабатываний. Проверка страницы целиком остаётся в
  //    pageOverflow: документ сам прокручиваться по горизонтали не должен.
  const cw = de.clientWidth;
  const inScroller = (el) => {
    let n = el.parentElement;
    while (n && n !== document.body) {
      const cs = getComputedStyle(n);
      if ((cs.overflowX === 'auto' || cs.overflowX === 'scroll') &&
          n.scrollWidth > n.clientWidth + 2) return true;
      n = n.parentElement;
    }
    return false;
  };
  for (const el of document.querySelectorAll('#shell-content *, #kb-board *, dialog *, [role="dialog"] *, .drawer *')) {
    const r = el.getBoundingClientRect();
    if (r.width < 1 || r.height < 1) continue;
    if (r.right > cw + 2) {
      if (inScroller(el)) continue;
      out.overflow.push({sel: label(el), overshoot: Math.round(r.right - cw),
                         w: Math.round(r.width)});
      if (out.overflow.length > 15) break;
    }
  }

  // 2. Обрезанный текст без подсказки
  for (const el of document.querySelectorAll('#shell-content *, #kb-board *, dialog *, [role="dialog"] *, .drawer *')) {
    if (el.children.length > 2) continue;
    const cs = getComputedStyle(el);
    const clipped = cs.overflowX === 'hidden' || cs.textOverflow === 'ellipsis';
    if (!clipped) continue;
    if (el.scrollWidth <= el.clientWidth + 2) continue;
    const text = (el.textContent || '').trim();
    if (!text) continue;
    const hasHint = el.hasAttribute('title') || el.getAttribute('aria-label') ||
                    el.closest('[title]') || el.querySelector('[title]');
    out.truncated.push({sel: label(el), text: text.slice(0, 60),
                        lost: el.scrollWidth - el.clientWidth,
                        hint: !!hasHint});
    if (out.truncated.length > 25) break;
  }

  // 2b. Обрезано БЕЗ многоточия (13-я погрешность инструмента).
  //     Канон: у обрезанного текста многоточие стоит на самом обрезе, иначе
  //     он читается как обрывок слова («Белорусский государственный ко»).
  //     Проверка №2 такую обрезку пропускает: она смотрит на scrollWidth
  //     самого элемента, а у ячейки с названием клиента текст лежит во
  //     вложенном <b> — ячейка режет его сама, а её scrollWidth равен
  //     clientWidth (обрезано не её содержимое, а содержимое потомка).
  //     Границы текста меряются Range'ом: он даёт настоящие края строки,
  //     тогда как прямоугольник flex-элемента может быть уже текста.
  //     Многоточие рисуется только там, где текст — прямой узел
  //     обрезающего элемента; вложенный текст обрезается без него.
  out.cut = [];
  const clipAncestor = (el) => {
    let a = el;
    while (a && a !== document.body) {
      const cs = getComputedStyle(a);
      if (cs.overflowX === 'hidden' || cs.overflowX === 'clip') return a;
      if (cs.overflowX === 'auto' || cs.overflowX === 'scroll') return null; // прокрутка, не обрезка
      a = a.parentElement;
    }
    return null;
  };
  for (const el of document.querySelectorAll('#shell-content *, #kb-board *, dialog *, [role="dialog"] *, .drawer *')) {
    let node = null;
    for (const n of el.childNodes) {
      if (n.nodeType === 3 && n.textContent.trim()) { node = n; break; }
    }
    if (!node) continue;
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden') continue;
    const r = el.getBoundingClientRect();
    if (r.width < 1 || r.height < 1) continue;
    const clip = clipAncestor(el);
    if (!clip) continue;
    const range = document.createRange();
    range.selectNodeContents(node);
    const tr = range.getBoundingClientRect();
    if (tr.width < 1) continue;
    const cr = clip.getBoundingClientRect();
    if (tr.right <= cr.right + 1) continue;
    const ccs = getComputedStyle(clip);
    const ellipsisShown = (clip === el) && ccs.textOverflow === 'ellipsis';
    if (ellipsisShown) continue;
    out.cut.push({sel: label(el), text: node.textContent.trim().slice(0, 60),
                  lost: Math.round(tr.right - cr.right),
                  by: (clip === el) ? 'self' : 'ancestor',
                  clipper: label(clip)});
    if (out.cut.length > 25) break;
  }

  // 3. Контраст текста
  const lum = (c) => {
    const v = c.map((x) => { x /= 255; return x <= 0.03928 ? x / 12.92 : Math.pow((x + 0.055) / 1.055, 2.4); });
    return 0.2126 * v[0] + 0.7152 * v[1] + 0.0722 * v[2];
  };
  const parse = (s) => {
    const m = (s || '').match(/rgba?\\(([^)]+)\\)/);
    if (!m) return null;
    const p = m[1].split(',').map((x) => parseFloat(x));
    if (p.length < 3) return null;
    return {rgb: p.slice(0, 3), a: p.length > 3 ? p[3] : 1};
  };
  const bgOf = (el) => {
    let n = el;
    while (n && n !== document.documentElement) {
      const c = parse(getComputedStyle(n).backgroundColor);
      if (c && c.a > 0.5) return c.rgb;
      n = n.parentElement;
    }
    const c = parse(getComputedStyle(document.body).backgroundColor);
    return c ? c.rgb : [255, 255, 255];
  };
  for (const el of document.querySelectorAll('#shell-content *, #kb-board *, dialog *, [role="dialog"] *, .drawer *')) {
    if (!el.childNodes.length) continue;
    let text = '';
    for (const n of el.childNodes) if (n.nodeType === 3) text += n.textContent;
    text = text.trim();
    if (!text) continue;
    const cs = getComputedStyle(el);
    const fg = parse(cs.color);
    if (!fg || fg.a < 0.5) continue;
    const bg = bgOf(el);
    const l1 = lum(fg.rgb), l2 = lum(bg);
    const ratio = (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
    const size = parseFloat(cs.fontSize);
    const bold = parseInt(cs.fontWeight, 10) >= 700;
    const required = (size >= 24 || (size >= 18.66 && bold)) ? 3 : 4.5;
    if (ratio < required) {
      out.contrast.push({sel: label(el), fg: cs.color, bg: 'rgb(' + bg.join(',') + ')',
                         ratio: Math.round(ratio * 100) / 100, required: required,
                         text: text.slice(0, 40)});
      if (out.contrast.length > 25) break;
    }
  }

  // 4. Интерактивные элементы: тач-таргет, шкала высот, разнобой в ряду
  const SEL = 'button, a[href], input:not([type="hidden"]), select, textarea, [role="button"], [role="tab"]';
  // Сколько строк текста в элементе. Если текст переносится, высота элемента
  // задана не размером контрола, а длиной текста: это текстовый блок
  // (например, кнопка-сделка в таблице списка на телефоне — 48px в две
  // строки), а не контрол с фиксированной высотой. К шкале высот такой
  // элемент не относится, как и карточка целиком.
  const lineCount = (el) => {
    const range = document.createRange();
    let lines = 0;
    // Считаем строки по ВСЕМУ содержимому элемента, включая вложенные
    // теги: заголовок секции в дровере («Закупка у поставщиков» + пояснение
    // в <span>) переносится на две строки, а текст лежит внутри span — по
    // прямым текстовым узлам перенос был не виден, и элемент считался
    // однострочным.
    range.selectNodeContents(el);
    const rects = range.getClientRects();
    const seen = new Set();
    for (const rc of rects) {
      if (rc.height <= 1) continue;
      const key = Math.round(rc.top) + ':' + Math.round(rc.left);
      if (seen.has(key)) continue;
      seen.add(key);
      lines++;
    }
    return lines;
  };
  const controls = [];
  for (const el of document.querySelectorAll(SEL)) {
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden') continue;
    if (el.closest('[hidden]')) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 1 || r.height < 1) continue;
    const type = (el.type || '').toLowerCase();
    controls.push({
      el, h: r.height, w: r.width, top: r.top, bottom: r.bottom,
      cy: r.top + r.height / 2,
      overlay: cs.position === 'absolute' || cs.position === 'fixed',
      check: type === 'checkbox' || type === 'radio',
      wrapped: lineCount(el) > 1,
      tag: el.tagName.toLowerCase(),
      sel: label(el),
      text: (el.getAttribute('aria-label') || el.textContent || '').trim().slice(0, 26),
    });
  }

  // 4a. Мелкие контролы: тач-таргет 24×24 (канон владельца).
  for (const c of (skipInteractive ? [] : controls)) {
    if (c.overlay) continue;
    if (c.w < 24 || c.h < 24) {
      out.small.push({sel: c.sel, w: Math.round(c.w), h: Math.round(c.h), text: c.text});
      if (out.small.length > 25) break;
    }
  }

  // 4b. Высота вне шкалы (24/32/34/38/44). Блоки крупнее 48px — другое
  //     семейство (карточка целиком, строка очереди), они не в счёт.
  //     Элементы с переносом текста — тоже не в счёт: их высоту задаёт
  //     длина текста, а не размер контрола.
  for (const c of (skipInteractive ? [] : controls)) {
    if (c.overlay) continue;
    if (c.wrapped) continue;
    const h = Math.round(c.h);
    if (h > 48) continue;
    if (c.sel === '.shell-skip') continue;
    if (c.tag === 'textarea') continue;         // многострочное поле — своё семейство
    if ([24, 32, 34, 38, 44].indexOf(h) >= 0) continue;
    out.scale.push({sel: c.sel, h: h, w: Math.round(c.w), text: c.text});
    if (out.scale.length > 25) break;
  }

  // 4c. РАЗНОБОЙ В СТРОКЕ. Строка = полоса элементов с общим вертикальным
  //     центром (±4px). Прежняя группировка «по пересечению прямоугольников»
  //     смешивала разные потоки (рельс с содержимым, карточка с чипом
  //     внутри неё) — отсюда были ложные срабатывания.
  const rowish = (el) => {
    const cs = getComputedStyle(el);
    const d = cs.display;
    if (d === 'flex' || d === 'inline-flex')
      return cs.flexDirection === 'row' || cs.flexDirection === 'row-reverse';
    return d === 'grid' || d === 'inline-grid' || d === 'table-row';
  };
  const nca = (a, b) => {
    const set = new Set();
    for (let n = a; n; n = n.parentElement) set.add(n);
    for (let n = b; n; n = n.parentElement) if (set.has(n)) return n;
    return null;
  };
  // Элемент внутри высокого столбца (рельс, колонка контента) — не часть
  // ряда: у него своя вертикальная ось, и соседи по «полосе» к нему
  // отношения не имеют.
  const childUnder = (el, anc) => {
    let n = el;
    while (n && n.parentElement && n.parentElement !== anc) n = n.parentElement;
    return n;
  };
  const columnHeight = (el, anc) => {
    const item = childUnder(el, anc);
    if (!item || item === el) return 0;
    return item.getBoundingClientRect().height;
  };
  const cands = skipInteractive ? [] : controls.filter((c) => !c.overlay && !c.wrapped && c.h <= 48);
  cands.sort((a, b) => a.cy - b.cy);
  const bands = [];
  for (const c of cands) {
    const band = bands.find((b) => Math.abs(c.cy - b.cy) <= 4);
    if (band) band.items.push(c);
    else bands.push({cy: c.cy, items: [c]});
  }
  for (const band of bands) {
    const items = band.items;
    for (let i = 0; i < items.length; i++) {
      for (let j = i + 1; j < items.length; j++) {
        const a = items[i], b = items[j];
        if (a.check !== b.check) continue;              // чекбокс и кнопка — разные семейства
        if (a.el.contains(b.el) || b.el.contains(a.el)) continue;  // предок и потомок
        const common = nca(a.el, b.el);
        if (!common || !rowish(common)) continue;       // не ряд: общий предок — не строчный контейнер
        if (columnHeight(a.el, common) > 3 * a.h) continue;
        if (columnHeight(b.el, common) > 3 * b.h) continue;
        if (Math.abs(a.h - b.h) <= 2) continue;
        out.rows.push({top: Math.round(band.cy), heights: [Math.round(a.h), Math.round(b.h)],
                       items: [{sel: a.sel, h: Math.round(a.h), text: a.text},
                               {sel: b.sel, h: Math.round(b.h), text: b.text}]});
      }
    }
  }

  // 5. Кольцо фокуса — считается отдельно, вкладом с клавиатуры.
  out.focus = [];

  // 6. Сигнатуры одноимённых компонентов.
  //    Берётся ТИПИЧНЫЙ вид компонента на экране, а не первый попавшийся:
  //    активная вкладка или подсвеченная строка — исключение, а не правило,
  //    и по ней два экрана выглядели бы «разными» без причины.
  for (const sel of components) {
    const counts = new Map();
    const forms = new Map();
    for (const el of document.querySelectorAll(sel)) {
      const r = el.getBoundingClientRect();
      if (r.width < 1 || r.height < 1) continue;
      const cs = getComputedStyle(el);
      const shape = {
        h: noHeightSet.has(sel) ? 0 : Math.round(r.height),
        radius: cs.borderRadius, font: cs.fontSize + '/' + cs.fontWeight,
        border: cs.borderTopWidth + ' ' + cs.borderTopStyle + ' ' + cs.borderTopColor,
        bg: cs.backgroundColor, color: cs.color,
        pad: cs.paddingTop + ' ' + cs.paddingRight + ' ' + cs.paddingBottom + ' ' + cs.paddingLeft,
      };
      const sig = JSON.stringify(Object.assign({w: Math.round(r.width)}, shape));
      counts.set(sig, (counts.get(sig) || 0) + 1);
      // ФОРМА — то же самое, но без ширины: ширина зависит от подписи
      // («Открыть» и «Сохранить» — разная ширина, один компонент), и с ней
      // сравнение всегда шумит. Форма — это высота, шрифт, радиус, рамка,
      // заливка и отступы: то, что должно совпадать у одного класса на
      // всех экранах.
      const formSig = JSON.stringify(shape);
      forms.set(formSig, (forms.get(formSig) || 0) + 1);
    }
    let best = null, bestN = -1;
    for (const [sig, n] of counts) {
      if (n > bestN) { best = sig; bestN = n; }
    }
    if (best) out.components[sel] = JSON.parse(best);
    let bestForm = null, bestFormN = -1;
    for (const [sig, n] of forms) {
      if (n > bestFormN) { bestForm = sig; bestFormN = n; }
    }
    if (bestForm) {
      out.componentForms[sel] = JSON.parse(bestForm);
      out.componentFormVariants[sel] = forms.size;
    }
  }

  // 7. ОДИН НАБОР КЛАССОВ — ОДИН ВИД.
  //    Сравнивать элементы по «совпадению с селектором» бессмысленно:
  //    селектор `.btn` ловит и `.btn btn-sm`, и `.btn btn-ghost`, и вкладки
  //    «Финансов» — а это разные по смыслу элементы, и они всегда будут
  //    «разными». Сравнивать надо элементы с ОДИНАКОВЫМ набором классов
  //    (`.btn btn-sm` против `.btn btn-sm` на другом экране) — тогда видно
  //    настоящий разнобой: один и тот же класс выглядит по-разному.
  //    Ключ — отсортированный набор классов, значение — доминирующая форма.
  const keyForms = {};
  const ignoreSet = new Set(ignore || []);
  for (const el of document.querySelectorAll(
        '#shell-content *, #kb-board *, dialog *, [role="dialog"] *, .drawer *')) {
    const raw = (el.className && typeof el.className === 'string') ? el.className.trim() : '';
    if (!raw) continue;
    const classes = raw.split(/\\s+/).filter(Boolean);
    if (!classes.some((c) => significantSet.has(c))) continue;
    if (classes.length > 4) continue;
    // Служебные классы — не компоненты: `.num` означает моноширинный шрифт
    // (а не блок), `.is-pointer-focus` — состояние фокуса.
    if (classes.every((c) => ignoreSet.has(c))) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 1 || r.height < 1) continue;
    const cs = getComputedStyle(el);
    const shape = {
      h: Math.round(r.height),
      radius: cs.borderRadius, font: cs.fontSize + '/' + cs.fontWeight,
        lh: cs.lineHeight,
      border: cs.borderTopWidth + ' ' + cs.borderTopStyle + ' ' + cs.borderTopColor,
      bg: cs.backgroundColor, color: cs.color,
      pad: cs.paddingTop + ' ' + cs.paddingRight + ' ' + cs.paddingBottom + ' ' + cs.paddingLeft,
    };
    // Состояние — не вид компонента: нажатая кнопка-иконка залита акцентом,
    // покойная — прозрачная. Сравнивать их как два разных вида одного класса
    // бессмысленно (это один и тот же контрол в двух состояниях). Поэтому в
    // ключ входит и состояние: покой сравнивается с покоем, нажатое — с
    // нажатым. Без этого «один класс — один вид» всегда ругался на кнопки
    // с aria-pressed (11-я погрешность инструмента).
    const stateAttr = ['aria-pressed', 'aria-selected', 'aria-expanded', 'aria-current']
      .find((a) => el.hasAttribute(a));
    const state = stateAttr ? ' [' + stateAttr + '=' + el.getAttribute(stateAttr) + ']' : '';
    const key = classes.slice().sort().join(' ') + state;
    const sig = JSON.stringify(shape);
    const bucket = keyForms[key] || (keyForms[key] = {});
    if (!bucket[sig]) bucket[sig] = {n: 0, wrapped: false, empty: false};
    bucket[sig].n += 1;
    // Перенос текста: высоту такого элемента задаёт длина текста, а не
    // компонент. Итоговая строка в реестре («Итого видимых: … · Сумма …»)
    // переносится на две строки, а в соседней вкладке та же строка — на
    // одну: это разный объём текста, а не разный вид компонента.
    if (lineCount(el) > 1) bucket[sig].wrapped = true;
    // Пустой элемент (абзац-итог, который заполняется скриптом) — это
    // тоже не вид компонента: у него нет текста, и высота равна одному
    // пустому отступу.
    if (!(el.textContent || '').trim()) bucket[sig].empty = true;
  }
  for (const key of Object.keys(keyForms)) {
    const bucket = keyForms[key];
    let best = null, bestN = -1, bestWrapped = false, bestEmpty = false;
    for (const [sig, info] of Object.entries(bucket)) {
      if (info.n > bestN) {
        best = sig; bestN = info.n; bestWrapped = info.wrapped; bestEmpty = info.empty;
      }
    }
    out.classForms[key] = {form: JSON.parse(best), wrapped: bestWrapped, empty: bestEmpty};
  }

  // 8. СОСТОЯНИЕ СБОЯ — КОМПОНЕНТ.
  //    Отказ («Не удалось…», «Ошибка сети») — это тоже состояние экрана,
  //    и оно должно быть оформлено компонентом: .error-state (весь блок
  //    не загрузился), .kb-detail-msg (микро-сообщение в дровере),
  //    .mgmt-hint-error (строка состояния под таблицей), .kb-toast,
  //    .kb-form-error/.kb-field-error/.kb-asm-error (ошибки полей),
  //    .fin-note-error (мелкая строка). Голый текст без компонента —
  //    дефект: сбой выглядит как обычная приглушённая подпись, и человек
  //    не понимает, что данные не пришли.
  //    Текст берётся из СОБСТВЕННЫХ узлов элемента: иначе в список
  //    попадали бы все родители (у них «свой» текст — весь текст потомка).
  //    Обход — по ВСЕМУ документу, а не по #shell-content: отказ показывают
  //    и в панелях шапки (уведомления, глобальный поиск), которые живут вне
  //    контента, и при обходе только по контенту они не попадали в отчёт.
  out.failure = [];
  const FAIL_RE = /(не удалось|не получилось|ошибка сети|ошибка при |произошла ошибка|сбой при |сбой загрузки)/i;
  const FAIL_OK = ['error-state', 'kb-detail-msg', 'mgmt-hint-error', 'mgmt-mail-error',
                   'kb-form-error', 'kb-field-error', 'kb-asm-error', 'kb-toast',
                   'fin-note-error'];
  const FAIL_SEL = FAIL_OK.map((c) => '.' + c).join(', ');
  for (const el of document.querySelectorAll('body *')) {
    if (el.closest('script, style, head, [hidden]')) continue;
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden') continue;
    let own = '';
    for (const n of el.childNodes) if (n.nodeType === 3) own += n.textContent;
    own = own.trim();
    if (!own || own.length > 240) continue;
    if (!FAIL_RE.test(own)) continue;
    const cls = (el.className && typeof el.className === 'string') ? el.className.trim() : '';
    const own_classes = cls.split(/\\s+/).filter(Boolean);
    const ok = own_classes.some((c) => FAIL_OK.indexOf(c) >= 0) || !!el.closest(FAIL_SEL);
    out.failure.push({sel: label(el), text: own.slice(0, 60),
                      cls: cls || '(без класса)', ok: ok});
    if (out.failure.length > 40) break;
  }
  return out;
}"""

# Недосмотренное содержимое: что в состоянии осталось за нижней границей
# кадра. Аудит меряет кадр, и всё, что ниже линии сгиба, в измерение не
# попадает молча — так недосмотрели блок «Письма отправителя» (top=1028 при
# высоте окна 900) и нижние блоки вкладок карточки сделки.
#
# Отсев: длинные списки (доска с 481 карточкой, таймлайн выписок) в список
# не попадают — их прокрутка это объём данных, а не отдельная поверхность.
# Отсев по двум признакам: контейнер прокручивается более чем вдвое
# (список, а не блок) либо длиннее 1500px.
FOLD_JS = """() => {
  const vh = window.innerHeight;
  const out = [];
  const cands = new Set();
  document.querySelectorAll('*').forEach(el => {
    const st = getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden') return;
    // Прокручиваемое поле ввода — не «недосмотренная поверхность»:
    // у textarea свой скролл, и текст в нём виден по мере прокрутки.
    // Иначе на узком экране (375px) заметка в карточке даёт пробел в 49px
    // при каждом прогоне.
    if (el.tagName === 'TEXTAREA' || el.tagName === 'INPUT') return;
    const r = el.getBoundingClientRect();
    if (r.width < 40 || r.height < 20) return;
    if (st.overflowY === 'visible' && st.overflowX === 'visible') return;
    cands.add(el);
  });
  cands.forEach(el => {
    const hidden = el.scrollHeight - el.clientHeight;
    if (hidden <= 24) return;
    if (el.scrollHeight > 1500) return;
    if (el.scrollHeight > el.clientHeight * 2) return;   // список данных
    // Прокрутка самой страницы и её содержимого — это длинный список
    // (доска «Список»/«Архив»), а не скрытая поверхность. Корневой элемент
    // (html) — тоже: при открытом модальном окне он получает overflow:hidden
    // (фон заперт на прокрутку, заход 21) и выглядит как контейнер с
    // обрезанным содержимым, хотя это ровно то, чего добивались.
    if (el === document.body || el === document.documentElement || el.tagName === 'MAIN') return;
    const cls = (typeof el.className === 'string' ? el.className : '');
    // Списки данных: плитки доски и очередь списания. Их прокрутка —
    // объём данных, а не отдельная поверхность.
    if (cls.indexOf('kb-cards') >= 0 || cls.indexOf('kb-card-title') >= 0) return;
    if (cls.indexOf('kb-queue') >= 0) return;
    const r = el.getBoundingClientRect();
    const atBottom = el.scrollTop + el.clientHeight >= el.scrollHeight - 8;
    const belowViewport = r.bottom > vh + 4 || r.top + el.clientHeight > vh + 4;
    if (!belowViewport && atBottom) return;
    out.push({
      sel: el.tagName.toLowerCase()
        + (el.id ? '#' + el.id : '')
        + (cls ? '.' + cls.trim().split(/\\s+/).slice(0, 2).join('.') : ''),
      hidden_px: hidden,
      client_h: el.clientHeight,
      scroll_h: el.scrollHeight
    });
  });
  return out;
}"""

# ВЕРХНИЙ СЛОЙ: то, что лежит поверх экрана. Прежний аудит смотрел в
# `<dialog> *` только как в «ещё один контент» — про затемнение, стек,
# отступы от краёв и подпись там ничего не было. А позиционированные
# контролы (`position: absolute|fixed`) вообще выпадали из проверок высоты
# и тач-таргета (отсев `overlay` в AUDIT_JS) — а именно в них живут
# крестик закрытия и ссылка «к содержимому».
#
# Проверяем:
#   * затемнение подложки (::backdrop) у нативного <dialog>;
#   * перекрытие: оверлей должен быть СВЕРХУ того, что под ним;
#   * отступ от краёв экрана у центрированных модальных окон;
#   * подпись (aria-label / aria-labelledby) — без неё скринридер скажет
#     «диалог» и всё;
#   * высоты и тач-таргеты контролов ВНУТРИ оверлея. Для <dialog> берём
#     только позиционированные (остальные меряет AUDIT_JS), для остальных
#     слоёв — все: их AUDIT_JS не касается вовсе.
OVERLAY_JS = """({scale, tap, scaleMax, exceptions}) => {
  const SCALE = scale || [24, 32, 34, 38, 44];
  const TAP_MIN = tap || 24;
  const SCALE_MAX = scaleMax || 48;
  const EXC = exceptions || {};
  // Утверждённое владельцем исключение из шкалы (см. SCALE_EXCEPTIONS):
  // такой контроль дефектом не считаем.
  const excused = (el, h) => {
    const cls = (el.className && typeof el.className === 'string')
      ? el.className.trim().split(/\\s+/)[0] : '';
    return !!(cls && EXC[cls] === h);
  };
  const out = {overlays: [], findings: []};
  const vw = window.innerWidth, vh = window.innerHeight;
  const label = (el) => {
    const id = el.id ? '#' + el.id : el.tagName.toLowerCase() +
      (typeof el.className === 'string' && el.className.trim()
        ? '.' + el.className.trim().split(/\\s+/).slice(0, 2).join('.') : '');
    return id;
  };
  const alphaOf = (color) => {
    const s = String(color || '').trim();
    // Современный синтаксис: color(srgb r g b / a) — так считает Chromium
    // для color-mix() в ::backdrop. Без этого затемнение читалось как
    // «неизвестно», и прозрачная подложка проскакивала бы молча.
    const slash = s.match(/^color\\([^)]*\\/\\s*([0-9.]+)\\s*\\)$/);
    if (slash) { const a = parseFloat(slash[1]); return isNaN(a) ? null : a; }
    const m = s.match(/rgba?\\(([^)]+)\\)/);
    if (!m) return null;
    const p = m[1].split(',').map((x) => x.trim());
    if (p.length < 4) return 1;
    const a = parseFloat(p[3]);
    return isNaN(a) ? null : a;
  };
  const visible = (el) => {
    const st = getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden') return false;
    if (el.hasAttribute('hidden')) return false;
    if (parseFloat(st.opacity) < 0.02) return false;
    const r = el.getBoundingClientRect();
    return r.width > 1 && r.height > 1;
  };
  const lineCount = (el) => {
    const r = el.getBoundingClientRect();
    const lh = parseFloat(getComputedStyle(el).lineHeight) || 16;
    return Math.max(1, Math.round(r.height / lh));
  };
  const cands = [];
  document.querySelectorAll('dialog[open]').forEach((el) => cands.push([el, 'dialog']));
  document.querySelectorAll('[popover]:popover-open').forEach((el) => cands.push([el, 'popover']));
  document.querySelectorAll('.kb-select-surface.is-open').forEach((el) => cands.push([el, 'select']));
  document.querySelectorAll('.kb-combo-list').forEach((el) => {
    if (!el.hidden && visible(el)) cands.push([el, 'combo']);
  });
  document.querySelectorAll('#v2-notif-panel, #v2-search-panel, #kb-toast').forEach((el) => {
    if (visible(el)) cands.push([el, 'panel']);
  });
  document.querySelectorAll('#login-overlay').forEach((el) => {
    if (visible(el)) cands.push([el, 'panel']);
  });
  const seen = new Set();
  for (const pair of cands) {
    const el = pair[0], kind = pair[1];
    if (seen.has(el)) continue;
    seen.add(el);
    const cs = getComputedStyle(el);
    const r = el.getBoundingClientRect();
    const info = {
      sel: label(el), kind: kind,
      pos: cs.position, z: cs.zIndex,
      rect: {l: Math.round(r.left), t: Math.round(r.top),
             w: Math.round(r.width), h: Math.round(r.height)},
      backdrop: null, backdropAlpha: null,
      covered: null, named: null, edge: null,
      scale: [], small: [],
    };
    // Затемнение: у нативного <dialog> — ::backdrop.
    if (kind === 'dialog') {
      const bd = getComputedStyle(el, '::backdrop');
      info.backdrop = bd ? bd.backgroundColor : '';
      info.backdropAlpha = alphaOf(info.backdrop);
      if (info.backdropAlpha === 0) {
        out.findings.push({kind: 'no-backdrop', sel: info.sel,
                           text: 'подложка прозрачная — диалог висит без затемнения'});
      }
    }
    // Перекрытие: точка внутри оверлея должна доставать до него самого.
    // Если сверху лежит ДРУГОЙ оверлей (окно поверх окна) — это не дефект:
    // верхний слой перекрывает нижний закономерно. Дефект — когда сверху
    // лежит обычный content страницы: тогда оверлей не поверх своего места.
    if (cs.pointerEvents !== 'none') {
      const x = Math.round(r.left + Math.min(24, r.width / 2));
      const y = Math.round(r.top + Math.min(24, r.height / 2));
      const top = document.elementFromPoint(x, y);
      info.covered = !!top && (top === el || el.contains(top));
      if (!info.covered && top) {
        const other = cands.find((pair) => pair[0] !== el &&
          (pair[0] === top || pair[0].contains(top)));
        info.coveredBy = other ? label(other[0]) : label(top);
        if (!other) {
          out.findings.push({kind: 'covered', sel: info.sel,
                             text: 'поверх оверлея лежит ' + label(top)});
        }
      }
    }
    // Отступ от краёв: центрированное модальное окно не прижимается к краю.
    const centered = cs.marginLeft === 'auto' && cs.marginRight === 'auto';
    if (kind === 'dialog' && centered) {
      const left = Math.round(r.left), right = Math.round(vw - r.right);
      info.edge = {left: left, right: right};
      if (left < 12 || right < 12) {
        out.findings.push({kind: 'edge', sel: info.sel,
                           text: 'отступ от краёв: слева ' + left + ', справа ' + right});
      }
    }
    // Подпись: без неё скринридер объявит «диалог» без имени. Требование
    // относится к окнам (dialog, popover): тост и панели — живые области,
    // их объявляет сам текст. У поповера имя может лежать на вложенном
    // виджете (список селекта — role=listbox), поэтому смотрим и его.
    let named = !!el.getAttribute('aria-label');
    const by = el.getAttribute('aria-labelledby');
    if (!named && by) {
      const ref = document.getElementById(by.split(/\\s+/)[0]);
      named = !!ref;
    }
    if (!named) {
      const inner = el.querySelector('[role="listbox"], [role="menu"], [role="dialog"]');
      if (inner) {
        named = !!inner.getAttribute('aria-label');
        const iby = inner.getAttribute('aria-labelledby');
        if (!named && iby) {
          named = !!document.getElementById(iby.split(/\\s+/)[0]);
        }
        if (named) info.namedBy = label(inner);
      }
    }
    info.named = named;
    if (!named && (kind === 'dialog' || kind === 'popover')) {
      out.findings.push({kind: 'no-label', sel: info.sel,
                         text: 'нет подписи (aria-label / aria-labelledby)'});
    }
    // Контролы внутри: у <dialog> — только позиционированные (остальные
    // меряет AUDIT_JS), у прочих слоёв — все.
    const SEL = 'button, a[href], input, select, textarea, [role="button"], ' +
                '[tabindex]:not([tabindex="-1"])';
    el.querySelectorAll(SEL).forEach((c) => {
      if (!visible(c)) return;
      const cst = getComputedStyle(c);
      const positioned = cst.position === 'absolute' || cst.position === 'fixed';
      if (kind === 'dialog' && !positioned) return;
      const cr = c.getBoundingClientRect();
      const type = (c.type || '').toLowerCase();
      const check = type === 'checkbox' || type === 'radio';
      const wrapped = lineCount(c) > 1;
      const textarea = c.tagName === 'TEXTAREA';
      const text = (c.getAttribute('aria-label') || c.textContent || '')
        .replace(/\\s+/g, ' ').trim().slice(0, 30);
      const item = {sel: label(c), w: Math.round(cr.width), h: Math.round(cr.height),
                    text: text, position: cst.position};
      if (cr.width < TAP_MIN || cr.height < TAP_MIN) {
        info.small.push(item);
        out.findings.push({kind: 'small', sel: label(c),
                           text: 'мелкий тач-таргет ' + item.w + 'x' + item.h +
                                 ' в ' + info.sel});
      }
      if (!wrapped && !textarea && !check && item.h <= SCALE_MAX &&
          SCALE.indexOf(item.h) < 0 && !excused(c, item.h)) {
        info.scale.push(item);
        out.findings.push({kind: 'scale', sel: label(c),
                           text: 'высота вне шкалы ' + item.h + 'px в ' + info.sel});
      }
    });
    out.overlays.push(info);
  }
  // Позиционированные контролы ВНЕ оверлеев: их тоже нельзя пропускать.
  // Отсев `overlay` в AUDIT_JS выкидывал их из проверок высоты и
  // тач-таргета — а в них живут, например, ссылка «к содержимому»
  // (навигация, канон 44px) и крестики поверх страницы.
  const inOverlay = (el) => cands.some((pair) => pair[0] === el || pair[0].contains(el));
  document.querySelectorAll('button, a[href], input, select, textarea, ' +
    '[role="button"], [tabindex]:not([tabindex="-1"])').forEach((c) => {
    const cst = getComputedStyle(c);
    if (cst.position !== 'absolute' && cst.position !== 'fixed') return;
    if (!visible(c)) return;
    if (inOverlay(c)) return;
    const cr = c.getBoundingClientRect();
    const type = (c.type || '').toLowerCase();
    const check = type === 'checkbox' || type === 'radio';
    const text = (c.getAttribute('aria-label') || c.textContent || '')
      .replace(/\\s+/g, ' ').trim().slice(0, 30);
    const h = Math.round(cr.height);
    if (cr.width < TAP_MIN || cr.height < TAP_MIN) {
      out.findings.push({kind: 'small', sel: label(c),
                         text: 'мелкий тач-таргет ' + Math.round(cr.width) + 'x' +
                               h + ' вне оверлея'});
    }
    if (!check && c.tagName !== 'TEXTAREA' && h <= SCALE_MAX &&
        SCALE.indexOf(h) < 0 && !excused(c, h)) {
      out.findings.push({kind: 'scale', sel: label(c),
                         text: 'высота вне шкалы ' + h + 'px вне оверлея'});
    }
  });
  return out;
}"""

# Фокус: база снимается ДО первого Tab, иначе у нативного поля даты
# (внутри одного элемента несколько таб-стопов — дни, месяцы, годы) база
# бралась бы у уже сфокусированного элемента, и кольцо выглядело бы
# «отсутствующим».
BASE_FOCUS_JS = """() => {
  const sig = (el) => {
    const cs = getComputedStyle(el);
    return {outline: cs.outlineStyle + '|' + cs.outlineWidth + '|' + cs.outlineColor,
            shadow: cs.boxShadow};
  };
  // Если что-то уже в фокусе (например, autofocus у крестика дровера),
  // база снялась бы уже подсвеченной.
  if (document.activeElement && document.activeElement !== document.body) {
    document.activeElement.blur();
  }
  const focusables = [...document.querySelectorAll('button, input, select, a[href], [tabindex]:not([tabindex="-1"])')]
    .filter((el) => { const r = el.getBoundingClientRect();
                      return r.width > 1 && r.height > 1 && !el.closest('[hidden]'); })
    .slice(0, 30);
  window.__auditBaseEls = focusables;
  window.__auditBase = focusables.map(sig);
  return focusables.length;
}"""

STEP_FOCUS_JS = """() => {
  const el = document.activeElement;
  if (!el || el === document.body) return null;
  const cs = getComputedStyle(el);
  let fv = false;
  try { fv = el.matches(':focus-visible'); } catch (e) { fv = false; }
  const idx = window.__auditBaseEls ? window.__auditBaseEls.indexOf(el) : -1;
  return {
    sel: el.id ? '#' + el.id : el.tagName.toLowerCase() +
      (typeof el.className === 'string' && el.className.trim()
        ? '.' + el.className.trim().split(/\\s+/).slice(0, 2).join('.') : ''),
    text: (el.getAttribute('aria-label') || el.textContent || '').trim().slice(0, 30),
    outline: cs.outlineStyle + '|' + cs.outlineWidth + '|' + cs.outlineColor,
    shadow: cs.boxShadow, fv: fv,
    base: idx >= 0 ? window.__auditBase[idx] : null,
  };
}"""

STATES = [
    ("пульт-дня", "#day", []),
    ("доска", "#board", []),
    ("доска-на-списание", "#board", [("click", "#kb-q-pending")]),
    ("доска-списано", "#board", [("click", "#kb-q-history")]),
    ("доска-список", "#board", [("click", "#kb-q-list")]),
    ("доска-архив", "#board", [("click", "#kb-q-archive")]),
    ("доска-корзина", "#board", [("click", "#kb-q-trash")]),
    ("доска-фильтры", "#board", [("click", "#kb-filters-toggle")]),
    ("доска-поиск", "#board", [("click", "#kb-search-toggle")]),
    ("финансы-реестр", "#fin", []),
    ("финансы-документы", "#fin", [("click", '[data-fin-tab="documents"]')]),
    ("финансы-входящие", "#fin", [("click", '[data-fin-tab="incoming"]')]),
    ("финансы-контроль", "#fin", [("click", '[data-fin-tab="control"]')]),
    # Журнал выписки — карточка-details на 460 строк: он раскрывается по
    # клику и до этого в охвате был только пустым (поиск без результата).
    # Раскрытый журнал и раскрытые «НДС и файлы» во входящих накладных —
    # два самых больших блока с вложенным текстом в «Финансах».
    ("финансы-журнал", "#fin", [("click", '[data-fin-tab="control"]'),
                                ("click", "#fin-journal > summary")]),
    ("финансы-входящие-детали", "#fin", [("click", '[data-fin-tab="incoming"]'),
                                          ("click", "#fin-incoming-table details > summary")]),
    ("клиенты-сделки", "#clients", []),
    ("клиенты-оплаты", "#clients", [("click", '[data-cl-tab="payments"]')]),
    ("клиенты-накладные", "#clients", [("click", '[data-cl-tab="invoices"]')]),
    ("клиенты-задачи", "#clients", [("click", '[data-cl-tab="tasks"]')]),
    ("поставщики", "#suppliers", []),
    ("задачи", "#tasks", []),
    ("задачи-календарь", "#tasks", [("scroll", "#shell-calendar")]),
    ("админка", "#admin", []),
    ("дровер-обзор", "#board", [("open-card", None), ("click", '[data-card-tab="overview"]')]),
    ("дровер-закупка", "#board", [("open-card", None), ("click", '[data-card-tab="procurement"]')]),
    ("дровер-накладные", "#board", [("open-card", None), ("click", '[data-card-tab="invoices"]')]),
    ("дровер-история", "#board", [("open-card", None), ("click", '[data-card-tab="history"]')]),
    ("уведомления", "#board", [("click", "#v2-bell")]),
    # Панель уведомлений без уведомлений: на боевых данных их есть, а пустое
    # состояние — тоже экран.
    ("уведомления-пусто", "#board", [("stub-notifications", None), ("click", "#v2-bell")]),
    ("глобальный-поиск", "#board", [("click", "#v2-search")]),
    # Нативные диалоги (<dialog>): раньше были вне охвата, хотя это половина
    # интерфейса — и у них своя шкала высот.
    ("диалог-новая-сделка", "#board", [("click", "#kb-new-card")]),
    ("диалог-виды", "#board", [("click", "#kb-filters-toggle"), ("click", "#kb-view-save")]),
    # Верхний слой, которого в охвате не было (заход 20): тост и выпадающий
    # список комбобокса — это слои поверх экрана, а не содержимое страницы.
    ("тост", "#board", [("toast", "Проверка верхнего слоя")]),
    ("выпадашка-комбобокс", "#board", [("open-card", None),
                                      ("click", '[data-card-tab="overview"]'),
                                      ("click", "#kb-deal-client")]),
    # Двойник «-низ»: низ дровера под выпадашкой не измерялся (детектор
    # ниже линии сгиба нашёл 194px недосмотренного содержимого).
    ("выпадашка-комбобокс-низ", "#board", [("open-card", None),
                                           ("click", '[data-card-tab="overview"]'),
                                           ("click", "#kb-deal-client"),
                                           ("scroll-end", ".kb-detail-content")]),
    # Диалог «Сделка → Сборка без клиента»: появляется, когда сделку без
    # клиента переводят в «Сборку». Своя сделка — своей сделкой и переводим.
    ("диалог-сборка-без-клиента", "#board", [("seed-deal-no-client", None),
                                              ("open-card-by-id", None),
                                              ("pick-stage", "#kb-deal-stage-trigger", "Сборка")]),
    ("диалог-подтверждение", "#board", [("hover", ".kb-card"), ("click", ".kb-card-del")]),
    ("диалог-клиент-правка", "#clients", [("click", "#cl-rows button[data-cl-edit]")]),
    ("диалог-приход", "#clients", [("click", '[data-cl-tab="payments"]'),
                                   ("click", "[data-cl-pay-edit]")]),
    ("диалог-задача", "#tasks", [("click", "#task-new")]),
    # Состояние «диалог-событие» (клик по кружку события в календаре) удалено
    # 29.12.2026: имя обещало диалог, а кружок открывает карточку сделки
    # (openCalEvent → KBBoard.open), и на телефоне кружков нет вовсе — там
    # календарь становится повесткой, и клик упирался в таймаут, а состояние
    # молча меряло обычный экран «Задачи». Настоящий диалог «События дня»
    # открывается по кнопке с номером дня и меряется состоянием «диалог-день».
    ("диалог-моя-очередь", "#day", [("click", "#day-only-mine")]),
    ("диалог-пользователь", "#admin", [("click", "#mgmt-user-rows button[data-edit]")]),
    ("диалог-закупки", "#suppliers", [("click", "[data-supp-buy]")]),
    # Экраны, которые остались вне охвата: карточка клиента (Клиент 360)
    # со своими вкладками и форма выписки накладной (она живёт в дровере
    # сделки, которая на списании, — из обычной карточки её не видно).
    ("клиент-карточка", "#clients", [("click", "#cl-rows tr[data-cl-id]")]),
    ("клиент-карточка-оплаты", "#clients", [("click", "#cl-rows tr[data-cl-id]"),
                                             ("click", '#cl-drawer [data-cl-tab="payments"]')]),
    ("клиент-карточка-задачи", "#clients", [("click", "#cl-rows tr[data-cl-id]"),
                                             ("click", '#cl-drawer [data-cl-tab="tasks"]')]),
    ("выписка-накладной", "#board", [("click", "#kb-q-pending"),
                                     ("click", ".kb-q-row[data-card]"),
                                     ("click", "#kb-issue")]),
    ("клиент-карточка-новая-сделка", "#clients", [("click", "#cl-rows tr[data-cl-id]"),
                                                   ("click", "#cl-drawer [data-cl-new-deal]")]),
    ("диалог-поставщик", "#suppliers", [("click", "#mgmt-supplier-new")]),
    ("дровер-оплата", "#board", [("open-card", None), ("click", "#kb-pay")]),
    # Пустые состояния: «ничего не найдено» — тоже экраны, и до сих пор они
    # не были в охвате (искали только по заполненным спискам).
    ("поиск-пусто", "#board", [("click", "#kb-search-toggle"),
                               ("fill", "#kb-search", "несуществующийклиент")]),
    ("финансы-пусто", "#fin", [("click", ".fin-search-toggle"),
                               ("fill", "#fin-payment-search", "несуществующийклиент")]),
    ("клиенты-пусто", "#clients", [("fill", "#cl-search", "несуществующийклиент")]),
    # Остальные поиски интерфейса: у каждого свой пустой экран. Поиск в
    # «Финансах» открывается кнопкой (поле лежит в inert), журнал выписки
    # лежит в свёрнутом <details> — его надо раскрыть.
    ("финансы-документы-пусто", "#fin", [("click", '[data-fin-tab="documents"]'),
                                          ("click", "#fin-document-search-wrap .fin-search-toggle"),
                                          ("fill", "#fin-document-search", "несуществующийклиент")]),
    ("финансы-входящие-пусто", "#fin", [("click", '[data-fin-tab="incoming"]'),
                                         ("click", "#fin-incoming-search-wrap .fin-search-toggle"),
                                         ("fill", "#fin-incoming-search", "несуществующийклиент")]),
    ("финансы-журнал-пусто", "#fin", [("click", '[data-fin-tab="control"]'),
                                      ("click", "#fin-journal > summary"),
                                      ("fill", "#fin-journal-search", "несуществующийклиент")]),
    ("поставщики-пусто", "#suppliers", [("fill", "#mgmt-supplier-search", "несуществующийклиент")]),
    ("глобальный-поиск-пусто", "#board", [("click", "#v2-search"),
                                           ("fill", "#v2-search", "несуществующийклиент")]),
    # ── СБОЙ: экран, который не загрузился, — тоже экран ──
    # Подмена ответа API открывает то, что видит человек, когда сервер не
    # отвечает. До этого такие экраны в охвате не были: на боевых данных
    # сбоя не бывает, а на стенде его никто не вызывали.
    # Важно: бут грузит восемь справочников через allSettled, и отказ ЛЮБОГО
    # из них заменяет весь интерфейс глобальным экраном сбоя (данные
    # частично не применяются намеренно). Поэтому восемь состояний «сбой
    # каждого раздела» меряли один и тот же экран; состояние одно, а
    # покомпонентные сбои живут в лениво загружаемых блоках — их меряем
    # точечной подменой одного эндпоинта.
    ("сбой-загрузка", "#board", [("stub-error", "*")]),
    ("сбой-корзина", "#board", [("stub-error", "/kanban/trash"), ("click", "#kb-q-trash")]),
    # Модуль уведомлений грузится лениво: колокольчик кликается не сразу
    # после входа (вторая волна), иначе панель остаётся скрытой.
    ("сбой-уведомления", "#board", [("stub-error", "/notifications"), ("wait", "3500"),
                                    ("click", "#v2-bell")]),
    # Глобальный поиск: запрос уходит по вводу (задержка 300 мс).
    ("сбой-поиск", "#board", [("stub-error", "/search"), ("click", "#v2-search"),
                              ("fill", "#v2-search", "клиент")]),
    # Журнал карточки грузится при открытии вкладки — подмена ставится
    # после открытия карточки и до клика по вкладке.
    ("сбой-журнал", "#board", [("open-card", None), ("stub-error", "/activity"),
                               ("click", '[data-card-tab="history"]')]),
    # Список пользователей админки грузится самим разделом, а не бутом.
    ("сбой-админка-пользователи", "#board", [("stub-error", "/auth/users"),
                                             ("click", 'a.rail-item[href="#admin"]')]),
    # ── Недостающие экраны (разведка 29.12.2026) ──
    # Диалог «События дня»: клик по кружку события (.cal .ev) уводит в
    # карточку сделки, а сам диалог дня открывается по кнопке с номером
    # дня — до этого он не мерялся вообще. Кнопка с номером есть только у
    # дня с событиями, поэтому шаг cal-day сам листает месяцы до такого
    # дня (на боевой копии событие одно — задача августа).
    ("диалог-день", "#tasks", [("cal-day", None)]),
    # Панель результатов глобального поиска: она открывается только при
    # непустом запросе, а прежнее состояние кликало по пустому полю.
    ("глобальный-поиск-результаты", "#board", [("click", "#v2-search"),
                                                ("fill", "#v2-search", "а")]),
    # Четвёртая вкладка дровера клиента («Накладные») выпала из охвата.
    ("клиент-карточка-накладные", "#clients", [("click", "#cl-rows tr[data-cl-id]"),
                                               ("click", '#cl-drawer [data-cl-tab="invoices"]')]),
    # Самый длинный текст в админских диалогах — подпись статуса.
    ("диалог-статус-новый", "#admin", [("click", "#mgmt-status-new")]),
    ("диалог-вебхук-новый", "#admin", [("click", "#mgmt-wh-new")]),
    # Вложенный <details> в самой узкой колонке реестра оплат.
    ("реестр-оплат-детали", "#fin", [("click", "#fin-payment-rows tr[data-record] details > summary")]),
    # Поповер селекта «Магазин» в панели фильтров доски: открытая
    # выпадашка со своим списком — отдельная поверхность.
    ("выпадашка-магазин", "#board", [("click", "#kb-filters-toggle"), ("click", "#kb-store")]),
    # ── Недостающие поверхности (заход 14) ──
    # Админские диалоги: у каждого свой набор полей, своя высота и свои
    # подписи. Покрыты были только «правка пользователя» и «создание
    # поставщика».
    ("диалог-пользователь-новый", "#admin", [("click", "#mgmt-user-new")]),
    ("диалог-магазин-новый", "#admin", [("click", "#mgmt-store-new")]),
    ("диалог-объект-новый", "#admin", [("click", "#mgmt-co-new")]),
    # Раскрытая вложенная таблица полей кастомного объекта и форма нового
    # поля в ней — самые узкие колонки админки. Предусловие — свой тип
    # объекта с полем (на боевой копии БД типов нет): создаётся шагом
    # seed-custom-type, иначе кнопки «Поля» на экране просто нет.
    ("админка-поля-объекта", "#admin", [("seed-custom-type", None),
                                        ("click", "#mgmt-co-rows button[data-co-select]")]),
    ("диалог-поле-новый", "#admin", [("seed-custom-type", None),
                                     ("click", "#mgmt-co-rows button[data-co-select]"),
                                     ("click", "#mgmt-co-field-new")]),
    ("диалог-поставщик-правка", "#suppliers", [("click", "#mgmt-supplier-rows button[data-edit]")]),
    # Плотная плитка доски — другой набор высот у карточек и колонок.
    ("доска-плотная", "#board", [("click", "#kb-density")]),
    # Вторая выпадашка фильтров: список другой длины (четыре приоритета).
    ("выпадашка-приоритет", "#board", [("click", "#kb-filters-toggle"),
                                       ("click", "#kb-priority-select-trigger")]),
    # Фильтры меняют состав строк и счётчики — это другие экраны.
    ("задачи-просроченные", "#tasks", [("click", '[data-task-filter="overdue"]')]),
    ("финансы-фильтр-долг", "#fin", [("click", '[data-payment-filter="debt"]')]),
    ("финансы-фильтр-не-списано", "#fin", [("click", '[data-payment-filter="unposted"]')]),
    ("документы-фильтр-ждём", "#fin", [("click", '[data-fin-tab="documents"]'),
                                       ("click", '[data-document-filter="waiting"]')]),
    # Подтверждения с длинным текстом: у диалога переполнения на 3–6 строк
    # и предупреждения о выплатах — своя высота.
    ("диалог-убрать-из-списания", "#board", [("click", "#kb-q-pending"),
                                             ("click", "[data-row-unwriteoff]")]),
    ("диалог-удалить-навсегда", "#board", [("click", "#kb-q-trash"),
                                           ("click", "[data-trash-purge]")]),
    # ── Недостающие поверхности (заход 15) ──
    # Диалоги ПРАВКИ: в охвате были только диалоги создания («+ Новый …»).
    # Форма правки — другой набор полей, другие подписи и другое отношение
    # к серверу (правка идёт PATCH, создание — POST), а в списках админки
    # это самая частая операция.
    ("диалог-пользователь-правка", "#admin", [("click", "#mgmt-user-rows button[data-edit]")]),
    ("диалог-магазин-правка", "#admin", [("click", "#mgmt-store-rows button[data-edit]")]),
    ("диалог-статус-правка", "#admin", [("click", "#mgmt-status-rows button[data-edit]")]),
    ("диалог-вебхук-правка", "#admin", [("seed-webhook", None),
                                         ("click", "#mgmt-wh-rows button[data-wh-edit]")]),
    ("диалог-объект-правка", "#admin", [("seed-custom-type", None),
                                         ("click", "#mgmt-co-rows button[data-co-edit]")]),
    ("диалог-поле-правка", "#admin", [("seed-custom-type", None),
                                      ("click", "#mgmt-co-rows button[data-co-select]"),
                                      ("click", "#mgmt-co-field-rows button[data-co-field-edit]")]),
    # Отказ формы смены пароля: строка ошибки под полями — отдельное состояние
    # (неверный текущий пароль; верный пароль здесь означал бы смену учётки).
    ("админка-пароль-ошибка", "#admin", [("fill", "#mgmt-pass-old", "неверный-пароль"),
                                          ("fill", "#mgmt-pass-new", "stand-pass-2"),
                                          ("fill", "#mgmt-pass-new2", "stand-pass-2"),
                                          ("click", "#mgmt-pass-form button[type=submit]"),
                                          ("wait", 1500)]),
    # «Закупки» у поставщика — отдельный диалог, не карточка сделки.
    ("диалог-закупки-поставщика", "#suppliers", [("click", "#mgmt-supplier-rows button[data-supp-buy]")]),
    # Остальные выпадашки фильтров доски: «Тип оплаты» и «Вид». Список
    # сохранённых видов на боевой копии пуст — это тоже поверхность.
    ("выпадашка-тип-оплаты", "#board", [("click", "#kb-filters-toggle"),
                                         ("click", "#kb-pay-select-trigger")]),
    ("выпадашка-вид", "#board", [("click", "#kb-filters-toggle"),
                                  ("click", "#kb-view-select-trigger")]),
    # «Только мои» в пульте дня — фильтр очереди.
    ("пульт-дня-только-мои", "#day", [("click", "#day-only-mine")]),
    # ── Недостающая поверхность (заход 15, продолжение) ──
    # Блок «Письма отправителя» в карточке сделки стоит НИЖЕ линии сгиба
    # диалога (проба: top=1028 при высоте окна 900) — состояние «карточка»
    # меряла верх вкладки «История», а сам блок не видел ни один прогон.
    # Прокрутка к блоку делает его измеримым: у админа и менеджера там
    # «Других писем от … нет.» с кнопкой «Обновить», у роли documents —
    # «Недоступно для вашей роли.» (ветка shell-v2-board.js:2818).
    ("карточка-письма-отправителя", "#board", [("open-card", None),
                                                ("click", '[data-card-tab="history"]'),
                                                ("scroll", "#kb-email-related")]),
    # ── Ниж линии сгиба: содержимое, которое не попадало в кадр ──
    # Инвентаризация пробой (заход 15) показала: вкладки карточки сделки
    # и панель результатов поиска длиннее экрана, и мерялся только верх.
    # Вкладка «История» — половина (469px из 947) не измерялась вовсе,
    # вместе с блоком «Выписки по сделке».
    ("дровер-обзор-низ", "#board", [("open-card", None),
                                    ("click", '[data-card-tab="overview"]'),
                                    ("scroll-end", ".kb-detail-content")]),
    ("дровер-закупка-низ", "#board", [("open-card", None),
                                      ("click", '[data-card-tab="procurement"]'),
                                      ("scroll-end", ".kb-detail-content")]),
    ("дровер-история-низ", "#board", [("open-card", None),
                                      ("click", '[data-card-tab="history"]'),
                                      ("scroll-end", ".kb-detail-content")]),
    ("глобальный-поиск-результаты-низ", "#board", [("click", "#v2-search"),
                                                    ("fill", "#v2-search", "а"),
                                                    ("scroll-end", "#v2-search-panel")]),
    # Три состояния, у которых низ длиннее кадра: диалог календаря,
    # самая длинная админская форма (правка вебхука) и вкладка «История»
    # при отказе загрузки.
    ("диалог-день-низ", "#tasks", [("cal-day", None),
                                    ("scroll-end", "dialog.cal-day-dialog")]),
    ("диалог-вебхук-правка-низ", "#admin", [("seed-webhook", None),
                                             ("click", "#mgmt-wh-rows button[data-wh-edit]"),
                                             ("scroll-end", "dialog#mgmt-ext-dialog")]),
    # Форма СОЗДАНИЯ вебхука — самая длинная форма админки, её низ длиннее
    # кадра (нашлось детектором ниже линии сгиба).
    ("диалог-вебхук-новый-низ", "#admin", [("click", "#mgmt-wh-new"),
                                            ("scroll-end", "dialog#mgmt-ext-dialog")]),
    ("сбой-журнал-низ", "#board", [("open-card", None), ("stub-error", "/activity"),
                                   ("click", '[data-card-tab="history"]'),
                                   ("scroll-end", ".kb-detail-content")]),
    # ── Диалоги и вложенные поверхности, открываемые из уже измеренных ──
    # (заход 16). Инвентаризация: эти открыватели не встречались ни в одном
    # состоянии — то есть поверхности за ними не видел ни один прогон.
    # Правка прихода клиента («Изменение прихода #N») — админская кнопка.
    ("клиент-приход-правка", "#clients", [("click", "#cl-rows tr[data-cl-id]"),
                                           ("click", '#cl-drawer [data-cl-tab="payments"]'),
                                           ("click", "button[data-cl-pay-edit]")]),
    # Приём наличных клиента. Блок «Баланс кассы клиента» с кнопкой
    # «Принять» лежит на вкладке «Оплаты» карточки клиента, а не на
    # первой — без перехода кнопки в DOM нет.
    ("клиент-касса-принять", "#clients", [("click", "#cl-rows tr[data-cl-id]"),
                                           ("click", '#cl-drawer [data-cl-tab="payments"]'),
                                           ("click", "#cl-cash-add")]),
    # Правка комментария в карточке сделки — инлайн-форма с полем ввода.
    # Комментарий заранее засевается у карточки с доски (шаг seed-comment):
    # без комментария кнопки «Изменить» в журнале нет, а комментариев у
    # карточек текущей выборки доски на боевой копии БД нет вовсе.
    ("карточка-комментарий-правка", "#board", [("seed-comment", None),
                                                ("open-card", "seeded"),
                                                ("click", '[data-card-tab="history"]'),
                                                ("click", "button[data-comment-edit]")]),
    # То же состояние с прокруткой карточки вниз: лента журнала длиннее
    # кадра, и без прокрутки её низ не измеряется.
    ("карточка-комментарий-правка-низ", "#board", [("seed-comment", None),
                                                     ("open-card", "seeded"),
                                                     ("click", '[data-card-tab="history"]'),
                                                     ("click", "button[data-comment-edit]"),
                                                     ("scroll-end", ".kb-detail-content")]),
    # Правка документа (накладной) в карточке сделки — форма с датой,
    # номером и суммой. Карточки с выписанной накладной лежат не на доске,
    # а в очереди «На списание» (#kb-q-pending): на выборке доски накладных
    # нет ни у одной сделки.
    ("карточка-документ-правка", "#board", [("click", "#kb-q-pending"),
                                             ("click", ".kb-q-row"),
                                             ("click", '[data-card-tab="invoices"]'),
                                             ("click", "button[data-doc-edit]")]),
    ("карточка-документ-правка-низ", "#board", [("click", "#kb-q-pending"),
                                                 ("click", ".kb-q-row"),
                                                 ("click", '[data-card-tab="invoices"]'),
                                                 ("click", "button[data-doc-edit]"),
                                                 ("scroll-end", ".kb-detail-content")]),
    # Открытие уведомления — переход к его цели.
    ("уведомление-открыть", "#board", [("wait", 3500), ("click", "#v2-bell"),
                                        ("click", "button[data-notif-open]")]),
    # То же состояние с прокруткой открывшейся сделки вниз: карточка длиннее
    # кадра, и без прокрутки её низ не измеряется.
    ("уведомление-открыть-низ", "#board", [("wait", 3500), ("click", "#v2-bell"),
                                            ("click", "button[data-notif-open]"),
                                            ("scroll-end", ".kb-detail-content")]),
    # Отмена ТН: первое нажатие переспрашивает («Точно отменить?»), второе
    # отменяет. Это состояние самой кнопки, а не диалог, — отдельная
    # поверхность (shell-v2-board.js:4094).
    ("карточка-документ-отмена", "#board", [("click", "#kb-q-pending"),
                                            ("click", ".kb-q-row"),
                                            ("click", '[data-card-tab="invoices"]'),
                                            ("click", "button[data-doc-cancel]")]),
    # Выбор сделок в очереди «На списание» меняет панель действий над
    # списком: появляются «Накладная на группу» и «Убрать из списания (N)».
    ("очередь-списание-выбор", "#board", [("click", "#kb-q-pending"),
                                          ("click", "input[data-group-pick]")]),
    # «Накладная на группу» — модалка групповой выписки. Предусловие: две
    # сделки в очереди «На списание» с остатком (кнопка активна только при
    # двух и более выбранных), поэтому сначала засеваем ТН на две сделки.
    ("диалог-накладная-на-группу", "#board", [("seed-invoice", None),
                                               ("click", "#kb-q-pending"),
                                               ("click", "input[data-group-pick]"),
                                               ("click-nth", "input[data-group-pick]", 1),
                                               ("click", "#kb-group-issue")]),
    # ── Поверхности, найденные инвентаризацией захода 17 ──────────────────
    # Инвентаризация открывателей (tools/v2_surface_inventory.py) нашла
    # шесть поверхностей, которых не видел ни один прогон: три диалога
    # подтверждения разрушительных действий, вкладку «Сделки» карточки
    # клиента, печатный лист клиента и отметку задачи выполненной.
    # Кнопку подтверждения НЕ нажимаем: действие необратимо, а меряется
    # сам диалог.
    ("диалог-удалить-клиента", "#clients",
     [("click", "#cl-rows button[data-cl-delete]")]),
    ("админка-пользователь-отключить", "#admin",
     [("click", "#mgmt-user-rows button[data-user-toggle]")]),
    ("админка-пользователь-удалить", "#admin",
     [("click", "#mgmt-user-rows button[data-user-del]")]),
    ("клиент-карточка-сделки", "#clients",
     [("click", "#cl-rows tr[data-cl-id]"),
      ("click", '#cl-drawer [data-cl-tab="deals"]')]),
    # Печатный лист клиента — своя разметка (#v2-print-area → .pr-sheet) со
    # своей таблицей; window.print() в headless ничего не делает, но лист
    # остаётся на экране и меряется как обычный экран.
    ("клиент-карточка-печать", "#clients",
     [("print-sheet", None),
      ("click", "#cl-rows tr[data-cl-id]"),
      ("click", "#cl-drawer [data-cl-print]")]),
    ("задача-отметить", "#tasks",
     [("click", "#tasks-list [data-task-toggle]")]),
    # ── Пустые состояния (заход 18) ──────────────────────────────────────
    # «У каждой панели — два кадра: с данными и пустой» (канон, заход 16).
    # Пустые вкладки карточки клиента: нужен клиент без сделок — в боевой
    # копии БД таких 15 из 156, и первый клиент списка сделками может иметь,
    # а может и не иметь.
    ("клиент-карточка-пусто", "#clients",
     [("open-client-empty", None)]),
    ("клиент-карточка-пусто-оплаты", "#clients",
     [("open-client-empty", None),
      ("click", '#cl-drawer [data-cl-tab="payments"]')]),
    ("клиент-карточка-пусто-накладные", "#clients",
     [("open-client-empty", None),
      ("click", '#cl-drawer [data-cl-tab="invoices"]')]),
    ("клиент-карточка-пусто-задачи", "#clients",
     [("open-client-empty", None),
      ("click", '#cl-drawer [data-cl-tab="tasks"]')]),
    # Календарь без событий: листаем месяцы вперёд до пустого.
    ("задачи-календарь-пусто", "#tasks",
     [("cal-empty", None)]),
    # Пустые кадры карточки сделки и справочника поставщиков: инвентаризация
    # пустых состояний (заход 18) нашла эти тексты в коде, но на боевой
    # копии они не встречались — сделка, открытая по доске, всегда была с
    # вложением, а поставщик — с закупками.
    ("карточка-вложения-пусто", "#board",
     [("open-card-empty-att", None),
      ("click", '[data-card-tab="procurement"]')]),
    ("карточка-журнал-пусто", "#board",
     [("open-card-empty-history", None),
      ("click", '[data-card-tab="history"]')]),
    # Низ этих двух дроверов на узких ширинах не влезает в кадр, а он —
    # отдельная поверхность: без двойника «-низ» гейт считает это открытым
    # пробелом охвата (нашлось на 430px).
    ("карточка-вложения-пусто-низ", "#board",
     [("open-card-empty-att", None),
      ("click", '[data-card-tab="procurement"]'),
      ("scroll-end", ".kb-detail-content")]),
    ("карточка-журнал-пусто-низ", "#board",
     [("open-card-empty-history", None),
      ("click", '[data-card-tab="history"]'),
      ("scroll-end", ".kb-detail-content")]),
    ("поставщики-закупки-пусто", "#suppliers",
     [("open-supplier-empty-buy", None)]),
]

# Поверхности, найденные инвентаризацией захода 16 и НЕ измеряемые:
#   * сценарии автоматизаций (кнопки «Сценарий» и «Изменить» строки
#     сценария) — карточка #mgmt-wf-card помечена hidden (волна D от
#     26.10: исполнителя сценариев в бэке нет), регистрация загрузчика
#     закомментирована. Кнопок в UI нет, состояние недостижимо — значит,
#     и мерять нечего. Код сохранён в tree намеренно (решение владельца),
#     вернуть карточку = снять hidden и раскомментировать регистрацию.
#   * «Принять» наличных клиента (#cl-cash-add) и «Изменение прихода»
#     (data-cl-pay-edit) — измеряются, см. выше.

# ── Ролевые состояния (заход 15) ─────────────────────────────────────────
# Аудит всегда заходил админом, поэтому «взгляд менеджера» не мерялся ни
# разу, а роль меняет интерфейс: в админке менеджеру остаётся плашка роли
# и три карточки только для чтения (профиль, магазины, статусы сделок), у
# таблиц исчезает колонка «Действия», а часть действий в карточке сделки
# скрыта. Это те же экраны в другом состоянии — и они своя поверхность.
#
# Роль — ось наравне с шириной и темой: у каждой роли свой набор состояний.
#   manager   — взгляд операционного сотрудника;
#   documents — те же разделы плюс собственная ветка карточки: блок
#               «Письма отправителя» закрыт гейтом почтового роутера
#               (shell-v2-board.js:2818), вместо списка — «Недоступно для
#               вашей роли.»;
#   subadmin  — администратор без прав владельца: карточку «Пользователи»
#               он видит, но строку владельца править не может — вместо
#               кнопки «Изменить» стоит пояснение (shell-v2-management.js:889).
ROLE_STATES = {
    "manager": [
        ("менеджер-доска", "#board", []),
        ("менеджер-пульт-дня", "#day", []),
        ("менеджер-задачи", "#tasks", []),
        ("менеджер-финансы", "#fin", []),
        ("менеджер-клиенты", "#clients", []),
        ("менеджер-поставщики", "#suppliers", []),
        ("менеджер-админка", "#admin", []),
        ("менеджер-уведомления", "#board", [("wait", 3500), ("click", "#v2-bell")]),
        ("менеджер-диалог-сделки", "#board", [("click", "#kb-new-card")]),
        ("менеджер-карточка-обзор", "#board", [("open-card", None)]),
        # Блок писем отправителя — ниже линии сгиба, нужен отдельный замер.
        ("менеджер-карточка-письма", "#board", [("open-card", None),
                                                ("click", '[data-card-tab="history"]'),
                                                ("scroll", "#kb-email-related")]),
        # Ниж линии сгиба вкладок карточки и панели поиска: содержимое,
        # которое в кадр не попадает (инвентаризация захода 15).
        ("менеджер-карточка-обзор-низ", "#board", [("open-card", None),
                                                 ("click", '[data-card-tab="overview"]'),
                                                 ("scroll-end", ".kb-detail-content")]),
        ("менеджер-карточка-закупка-низ", "#board", [("open-card", None),
                                                   ("click", '[data-card-tab="procurement"]'),
                                                   ("scroll-end", ".kb-detail-content")]),
        ("менеджер-карточка-история-низ", "#board", [("open-card", None),
                                                   ("click", '[data-card-tab="history"]'),
                                                   ("scroll-end", ".kb-detail-content")]),
        ("менеджер-поиск-низ", "#board", [("click", "#v2-search"),
                                          ("fill", "#v2-search", "а"),
                                          ("scroll-end", "#v2-search-panel")]),
    ],
    "documents": [
        ("документы-доска", "#board", []),
        ("документы-пульт-дня", "#day", []),
        ("документы-задачи", "#tasks", []),
        ("документы-финансы", "#fin", []),
        ("документы-клиенты", "#clients", []),
        ("документы-поставщики", "#suppliers", []),
        ("документы-админка", "#admin", []),
        ("документы-уведомления", "#board", [("wait", 3500), ("click", "#v2-bell")]),
        ("документы-диалог-сделки", "#board", [("click", "#kb-new-card")]),
        ("документы-карточка-обзор", "#board", [("open-card", None)]),
        # Вкладка «История» — единственное место, где живёт блок писем
        # отправителя. Под ролью documents он закрыт гейтом роутера, и
        # список писем не грузится вовсе. Блок стоит ниже линии сгиба
        # диалога, поэтому без прокрутки он не попадает в измерение.
        ("документы-карточка-почта", "#board", [("open-card", None),
                                                 ("click", '[data-card-tab="history"]'),
                                                 ("scroll", "#kb-email-related")]),
        ("документы-реестр-документов", "#fin", [("click", '[data-fin-tab="documents"]')]),
        # Ниж линии сгиба вкладок карточки и панели поиска.
        ("документы-карточка-обзор-низ", "#board", [("open-card", None),
                                                  ("click", '[data-card-tab="overview"]'),
                                                  ("scroll-end", ".kb-detail-content")]),
        ("документы-карточка-закупка-низ", "#board", [("open-card", None),
                                                    ("click", '[data-card-tab="procurement"]'),
                                                    ("scroll-end", ".kb-detail-content")]),
        ("документы-карточка-история-низ", "#board", [("open-card", None),
                                                    ("click", '[data-card-tab="history"]'),
                                                    ("scroll-end", ".kb-detail-content")]),
        ("документы-поиск-низ", "#board", [("click", "#v2-search"),
                                           ("fill", "#v2-search", "а"),
                                           ("scroll-end", "#v2-search-panel")]),
    ],
    # Склад — вторая не-админская роль системы. Фронт для неё отдельной
    # ветки не имеет (единственная ролевая развилка — блок писем у
    # documents), поэтому набор экранов тот же, что у менеджера; но
    # «взгляд склада» нельзя считать измеренным, пока он не пройден.
    "warehouse": [
        ("склад-доска", "#board", []),
        ("склад-пульт-дня", "#day", []),
        ("склад-задачи", "#tasks", []),
        ("склад-финансы", "#fin", []),
        ("склад-клиенты", "#clients", []),
        ("склад-поставщики", "#suppliers", []),
        ("склад-админка", "#admin", []),
        ("склад-уведомления", "#board", [("wait", 3500), ("click", "#v2-bell")]),
        ("склад-диалог-сделки", "#board", [("click", "#kb-new-card")]),
        ("склад-карточка-обзор", "#board", [("open-card", None)]),
        # Блок писем отправителя — ниже линии сгиба, нужен отдельный замер.
        ("склад-карточка-письма", "#board", [("open-card", None),
                                              ("click", '[data-card-tab="history"]'),
                                              ("scroll", "#kb-email-related")]),
        # Ниж линии сгиба вкладок карточки и панели поиска.
        ("склад-карточка-обзор-низ", "#board", [("open-card", None),
                                              ("click", '[data-card-tab="overview"]'),
                                              ("scroll-end", ".kb-detail-content")]),
        ("склад-карточка-закупка-низ", "#board", [("open-card", None),
                                                ("click", '[data-card-tab="procurement"]'),
                                                ("scroll-end", ".kb-detail-content")]),
        ("склад-карточка-история-низ", "#board", [("open-card", None),
                                                ("click", '[data-card-tab="history"]'),
                                                ("scroll-end", ".kb-detail-content")]),
        ("склад-поиск-низ", "#board", [("click", "#v2-search"),
                                       ("fill", "#v2-search", "а"),
                                       ("scroll-end", "#v2-search-panel")]),
    ],
    "subadmin": [
        ("админ-владелец-строка", "#admin", []),
        # «Изменить» есть у всех строк, кроме строк владельцев (суперадминов):
        # клик по первой такой кнопке — обычный пользователь, а не владелец.
        ("админ-пользователь-правка", "#admin", [("click-nth", "#mgmt-user-rows button[data-edit]", 0)]),
        ("админ-магазин-правка", "#admin", [("click", "#mgmt-store-rows button[data-edit]")]),
        ("админ-карточка-обзор", "#board", [("open-card", None)]),
        ("админ-доска", "#board", []),
        # Блок писем отправителя — ниже линии сгиба, нужен отдельный замер.
        ("админ-карточка-письма", "#board", [("open-card", None),
                                              ("click", '[data-card-tab="history"]'),
                                              ("scroll", "#kb-email-related")]),
        # Ниж линии сгиба вкладок карточки и панели поиска.
        ("админ-карточка-обзор-низ", "#board", [("open-card", None),
                                              ("click", '[data-card-tab="overview"]'),
                                              ("scroll-end", ".kb-detail-content")]),
        ("админ-карточка-закупка-низ", "#board", [("open-card", None),
                                                ("click", '[data-card-tab="procurement"]'),
                                                ("scroll-end", ".kb-detail-content")]),
        ("админ-карточка-история-низ", "#board", [("open-card", None),
                                                ("click", '[data-card-tab="history"]'),
                                                ("scroll-end", ".kb-detail-content")]),
        ("админ-поиск-низ", "#board", [("click", "#v2-search"),
                                       ("fill", "#v2-search", "а"),
                                       ("scroll-end", "#v2-search-panel")]),
    ],
}

# Учётки по ролям: админ для основного прогона, ролевые — для своей оси.
ROLE_USERS = {
    "admin": ("Admin", "stand-pass-1"),
    "manager": ("AuditManager", "AuditPass15!23"),
    "documents": ("AuditDocs", "AuditDocsPass15!23"),
    "warehouse": ("AuditWarehouse", "AuditWarehousePass15!23"),
    "subadmin": ("AuditAdmin", "AuditAdminPass15!23"),
}


def focus_check(page, limit=12):
    """Кольцо фокуса: идём вкладом и сравниваем стиль в фокусе с базой.

    Программный el.focus() не включает :focus-visible — кольцо проверяется
    только настоящим нажатием Tab. База — стиль элемента ДО фокуса (снимается
    до первого Tab: у поля даты внутри одного элемента несколько таб-стопов).
    """
    findings = []
    page.evaluate(BASE_FOCUS_JS)
    seen = set()
    for _ in range(limit):
        page.keyboard.press("Tab")
        page.wait_for_timeout(140)
        data = page.evaluate(STEP_FOCUS_JS)
        if not data:
            continue
        key = data["sel"] + "|" + data["text"]
        if key in seen:
            continue
        seen.add(key)
        base = data.get("base")
        if base is None:
            continue
        if data["outline"] == base["outline"] and data["shadow"] == base["shadow"]:
            findings.append({"sel": data["sel"], "text": data["text"], "fv": data["fv"]})
    return findings


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/v2-screen-audit")
    ap.add_argument("--base", default=BASE)
    ap.add_argument("--only", help="аудировать только состояния с такой подстрокой")
    ap.add_argument("--empty-line", action="store_true",
                    help="стенд без данных: ноты шага ожидаемы (нет клиентов, "
                         "сделок и справочников — нажимать нечего)")
    ap.add_argument("--states",
                    help="аудировать только перечисленные состояния (через запятую, "
                         "точные имена). Нужен, чтобы длинный прогон делился на "
                         "короткие: стенд падает (segfault в SQLite) через "
                         "15–20 минут работы, а один прогон на 123 состояния "
                         "идёт дольше")
    ap.add_argument("--width", type=int, default=1440, help="ширина окна (по умолчанию 1440)")
    ap.add_argument("--height", type=int, default=900, help="высота окна (по умолчанию 900)")
    ap.add_argument("--touch", action="store_true",
                    help="сенсорный экран: включаются правила @media (pointer: coarse)")
    ap.add_argument("--theme", choices=("light", "dark", "both"), default="both",
                    help="тема: обе (по умолчанию) или по одной. Отдельно полезно "
                         "при долгих прогонах: стенд на SQLite иногда падает "
                         "segfault'ом через 15–20 минут работы, и прогон одной "
                         "темы успевает до этого")
    ap.add_argument("--seed", action="store_true",
                    help="разрешить создавать предусловия в данных (тип "
                         "кастомного объекта с полем для вложенной таблицы "
                         "полей). На бою не нужно: лишние данные в проде.")
    ap.add_argument("--role", choices=("admin", "manager", "warehouse",
                                       "documents", "subadmin"),
                    default="admin",
                    help="роль, под которой меряем: admin — основной набор "
                         "состояний (92), manager и warehouse — взгляд "
                         "операционного сотрудника, documents — тот же набор "
                         "разделов плюс закрытый блок писем отправителя, "
                         "subadmin — администратор без прав владельца")
    ap.add_argument("--user", help="логин (по умолчанию — по роли)")
    ap.add_argument("--pass", dest="pw", help="пароль (по умолчанию — по роли)")
    ap.add_argument("--login", action="store_true",
                    help="дополнительно измерить экран входа: оверлей входа "
                         "виден ДО входа, поэтому обычный прогон его не "
                         "видит (аудит логинится до замера)")
    args = ap.parse_args()

    out_dir = pathlib.Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    report = {}

    themes = ("light", "dark") if args.theme == "both" else (args.theme,)

    # Роль определяет и набор состояний, и учётку. Ролевой прогон меряет
    # «взгляд другой роли»: те же экраны, но с другой видимостью разделов.
    states = STATES if args.role == "admin" else ROLE_STATES[args.role]
    default_user, default_pw = ROLE_USERS[args.role]
    user = args.user or default_user
    pw = args.pw or default_pw

    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(viewport={"width": args.width, "height": args.height},
                                  has_touch=args.touch, is_mobile=args.touch)
        page = ctx.new_page()
        # Экран входа меряется ДО входа: оверлей входа — верхний слой, а
        # обычный прогон логинится до замера и его не видит вовсе.
        if args.login:
            for theme in themes:
                page.goto(args.base, wait_until="domcontentloaded")
                page.wait_for_selector("#login-username", state="visible",
                                       timeout=20000)
                page.evaluate("t => localStorage.setItem('kb-theme', t)", theme)
                page.reload(wait_until="domcontentloaded")
                page.wait_for_selector("#login-username", state="visible",
                                       timeout=20000)
                page.wait_for_timeout(900)
                data = page.evaluate(AUDIT_JS, {"components": COMPONENTS,
                                                 "noHeight": sorted(COMPONENTS_NO_HEIGHT),
                                                 "significant": sorted(component_classes()),
                                                 "ignore": sorted(CLASS_IGNORE),
                                                 "skipScale": False})
                try:
                    ov = page.evaluate(OVERLAY_JS, {"scale": list(SCALE),
                                                     "tap": TAP_MIN,
                                                     "scaleMax": SCALE_MAX,
                                                     "exceptions": SCALE_EXCEPTIONS})
                except Exception as exc:
                    ov = {"overlays": [], "findings": [],
                          "error": str(exc).splitlines()[0][:90]}
                data["overlays"] = ov.get("overlays") or []
                data["overlayFindings"] = ov.get("findings") or []
                data["notes"] = []
                data["needsData"] = False
                data["notesExpected"] = False
                data["belowFold"] = []
                report[f"{theme}/оверлей-входа"] = data
                page.screenshot(path=str(out_dir / (
                    f"{theme}{'' if args.width == 1440 else '-' + str(args.width)}"
                    "-оверлей-входа.png")))
                print(f"{theme + '/оверлей-входа':34} "
                      f"оверлей={len(data['overlayFindings']):>3}  "
                      f"мелкие={len(data['small']):>3} шкала={len(data['scale']):>3}")
        page.goto(args.base, wait_until="domcontentloaded")
        page.wait_for_selector("#login-username", state="visible", timeout=20000)
        page.fill("#login-username", user)
        page.fill("#login-password", pw)
        page.click("#login-submit")
        page.wait_for_function(
            "() => document.getElementById('login-overlay')?.hidden !== false", timeout=20000)

        only_states = None
        if args.states:
            only_states = set(x.strip() for x in args.states.split(",") if x.strip())
        for theme in themes:
            page.evaluate("t => localStorage.setItem('kb-theme', t)", theme)
            page.reload(wait_until="domcontentloaded")
            page.wait_for_timeout(1500)
            for name, route, steps in states:
                if args.only and args.only not in name:
                    continue
                if only_states is not None and name not in only_states:
                    continue
                key = f"{theme}/{name}"
                # Состояние доски (корзина, открытые фильтры, поиск) переживает
                # переход по хэшу: без перезагрузки следующее состояние мерялось
                # бы не тем экраном, а прошлым. Поэтому каждое состояние
                # начинается с чистого документа — через about:blank, иначе
                # goto с другим хэшем документ не перезагружает.
                # Подмены ответов API снимаются здесь: маршрут, поставленный
                # в прошлом состоянии, ломал бы следующий экран.
                for pat in STUB_PATTERNS:
                    try:
                        page.unroute(pat)
                    except Exception:
                        pass
                STUB_PATTERNS.clear()
                page.goto("about:blank")
                page.goto(args.base + route, wait_until="domcontentloaded")
                page.wait_for_timeout(2600)
                notes = []
                # Состояние, которому нужны данные (сделка, клиент, комментарий).
                # На пустом стенде таких данных нет вовсе, и шаг не срабатывает —
                # это ожидаемо, а не дефект инструмента. Состояния без данных
                # должны отработать везде: неожиданная нота шага — дефект.
                needs_data = any(step[0] in DATA_STEPS for step in steps)
                # Печатная среда включается шагом print-sheet и держится до
                # конца состояния: следующее состояние меряется как экран.
                page.emulate_media(media="screen")
                skip_scale = False
                # Значения между шагами одного состояния (id сделки, который
                # вернул засев). Обнуляем на каждое состояние: «seeded» должен
                # ссылаться на засев ЭТОГО состояния, а не прошлого.
                state_vars = {}
                for step in steps:
                    action, sel = step[0], step[1]
                    arg = step[2] if len(step) > 2 else None
                    try:
                        if action == "open-client-empty":
                            # Клиент без сделок — предусловие пустых вкладок
                            # карточки клиента. Ищем по данным: первый клиент
                            # списка может быть и с сделками, и без.
                            res = page.evaluate(OPEN_CLIENT_EMPTY_JS)
                            if not res or not res.get("client_id"):
                                raise RuntimeError(
                                    "клиент без сделок не найден: %s"
                                    % (res or {}).get("error"))
                            page.locator('#cl-rows tr[data-cl-id="%s"]'
                                         % res["client_id"]).first.click(timeout=8000)
                            page.wait_for_timeout(1200)
                            state_vars["client_id"] = res["client_id"]
                        elif action == "open-card-empty-att":
                            # Сделка без вложений — предусловие пустого
                            # состояния «Вложений нет.». Ищем по данным,
                            # среди карточек, видимых на экране сейчас.
                            res = page.evaluate(OPEN_CARD_EMPTY_ATT_JS)
                            if not res or not res.get("card_id"):
                                raise RuntimeError(
                                    "сделка без вложений не найдена: %s"
                                    % (res or {}).get("error"))
                            page.locator('.kb-card-open[data-card-open="%s"]'
                                         % res["card_id"]).first.click(timeout=8000)
                            page.wait_for_timeout(1200)
                        elif action == "open-card-empty-history":
                            # Сделка без журнала — предусловие «Журнал пуст.».
                            res = page.evaluate(OPEN_CARD_EMPTY_HIST_JS)
                            if not res or not res.get("card_id"):
                                raise RuntimeError(
                                    "сделка без журнала не найдена: %s"
                                    % (res or {}).get("error"))
                            if res.get("seeded"):
                                page.reload(wait_until="domcontentloaded")
                                page.wait_for_timeout(2800)
                            # Открываем напрямую (KBBoard.open): такая сделка
                            # может не попасть в выборку доски, но дровер у неё
                            # тот же самый.
                            page.evaluate(
                                "(id) => { if (window.KBBoard)"
                                " window.KBBoard.open(id); }", res["card_id"])
                            page.wait_for_selector("#kb-dialog[open]", timeout=10000)
                            page.wait_for_timeout(600)
                        elif action == "open-supplier-empty-buy":
                            # Поставщик без закупок — предусловие пустого
                            # состояния в диалоге «Закупки». Справочник
                            # поставщиков грузится лениво, поэтому ждём его
                            # строки: без этого поиск идёт по пустому DOM.
                            try:
                                page.wait_for_selector(
                                    '#mgmt-supplier-rows [data-supp-buy]',
                                    timeout=15000)
                            except Exception:
                                pass
                            res = page.evaluate(OPEN_SUPPLIER_EMPTY_BUY_JS)
                            if not res or not res.get("supplier_id"):
                                raise RuntimeError(
                                    "поставщик без закупок не найден: %s"
                                    % (res or {}).get("error"))
                            if res.get("seeded"):
                                # Поставщик создан — справочник обновляется
                                # после перечитывания страницы. Ищем строку по
                                # имени: id в справочнике и в ответе API могут
                                # отличаться по форме, а имя — это то же самое.
                                page.reload(wait_until="domcontentloaded")
                                page.wait_for_timeout(2800)
                                page.wait_for_selector(
                                    '#mgmt-supplier-rows [data-supp-buy]',
                                    timeout=15000)
                                btn = page.locator(
                                    '#mgmt-supplier-rows tr',
                                    has_text='Аудит: поставщик без закупок'
                                ).first.locator('[data-supp-buy]').first
                            else:
                                btn = page.locator('[data-supp-buy="%s"]'
                                              % res["supplier_id"]).first
                            # Справочник поставщиков — внизу длинной страницы
                            # админки, и кнопку перекрывает липкая шапка: клик
                            # обычный не проходит, поэтому прокручиваем к
                            # кнопке и жмём с force (перекрытие не мешает).
                            try:
                                btn.scroll_into_view_if_needed(timeout=6000)
                            except Exception:
                                pass
                            btn.click(timeout=8000, force=True)
                            page.wait_for_timeout(1200)
                        elif action == "cal-empty":
                            # Месяц без событий: листаем календарь вперёд, пока
                            # #cal-note (пустое состояние) не откроется.
                            found = False
                            for _ in range(24):
                                hidden = page.evaluate(
                                    "() => { const n = document.getElementById('cal-note');"
                                    " return !n || n.hidden; }")
                                if not hidden:
                                    found = True
                                    break
                                page.click("#cal-next", timeout=5000)
                                page.wait_for_timeout(350)
                            if not found:
                                raise RuntimeError("месяц без событий не нашёлся")
                            page.wait_for_timeout(500)
                        elif action == "print-sheet":
                            # Печатный лист клиента. window.print() в headless
                            # не показывает диалог, но вызывает afterprint — а
                            # обработчик после печати чистит лист (для живой
                            # печати это правильно). Заглушаем печать и
                            # включаем печатную медиа-среду: лист виден и
                            # меряется тем же, что уйдёт на бумагу.
                            page.evaluate("() => { window.print = function(){}; }")
                            page.emulate_media(media="print")
                            skip_scale = True
                        elif action == "seed-deal-no-client":
                            # Предусловие диалога «Сделка → Сборка без клиента»:
                            # нужна сделка, у которой нет клиента. Свою
                            # создаём — чужим чужие этапы не меняем.
                            if args.empty_line:
                                raise RuntimeError(
                                    "состояние требует данных: на пустой линии "
                                    "не измеряется")
                            if not args.seed:
                                raise RuntimeError(
                                    "нужен флаг --seed: состояние требует своей "
                                    "сделки")
                            res = page.evaluate(SEED_DEAL_NO_CLIENT_JS)
                            if not res or not res.get("card_id"):
                                raise RuntimeError(
                                    "засев сделки не удался: %s"
                                    % (res or {}).get("error"))
                            state_vars["card_id"] = str(res["card_id"])
                            # Свежая сделка ещё не в данных страницы: без
                            # перечитывания KBBoard.open её не найдёт.
                            page.reload(wait_until="domcontentloaded")
                            page.wait_for_timeout(2800)
                        elif action == "open-card-by-id":
                            # Открыть дровер сделки по id, минуя доску: свежая
                            # сделка может не попасть в выборку доски (там
                            # hundreds карточек), а дровер у неё тот же.
                            card_id = state_vars.get("card_id")
                            if not card_id:
                                raise RuntimeError("шаг seed-deal-no-client не вернул id")
                            page.evaluate(
                                "(id) => { if (window.KBBoard)"
                                " window.KBBoard.open(id); }", card_id)
                            page.wait_for_selector("#kb-dialog[open]", timeout=10000)
                            page.wait_for_timeout(800)
                        elif action == "pick-stage":
                            # Селект этапа в дровере — кастомный (KBSelect):
                            # сначала открыть выпадашку, потом выбрать вариант
                            # по подписи («Сборка»).
                            page.locator(sel).first.click(timeout=6000)
                            page.wait_for_timeout(500)
                            page.locator(".kb-select-option",
                                         has_text=arg).first.click(timeout=6000)
                            page.wait_for_timeout(1800)
                        elif action == "click":
                            page.locator(sel).first.click(timeout=6000)
                        elif action == "toast":
                            # Тост — верхний слой поверх экрана. Показываем
                            # ровно тот тост, что показывает приложение
                            # (KBToast), чтобы мерить настоящий, а не
                            # нарисованный отдельно.
                            ok = page.evaluate(
                                "(text) => { if (!window.KBToast) return false;"
                                " window.KBToast.show(text); return true; }",
                                arg or "Проверка верхнего слоя")
                            if not ok:
                                raise RuntimeError("KBToast недоступен")
                            page.wait_for_timeout(400)
                        elif action == "click-nth":
                            # Клик по N-му совпадению: у .first нет выбора,
                            # когда в списке первая строка принадлежит
                            # владельцу (у неё нет кнопки «Изменить»).
                            page.locator(sel).nth(int(arg or 0)).click(timeout=6000)
                        elif action == "fill":
                            # Пустое состояние: ищем несуществующее — экран
                            # «ничего не найдено» тоже нужно мерять.
                            page.locator(sel).first.fill(arg or "")
                            page.wait_for_timeout(900)
                        elif action == "hover":
                            # Крестик удаления на плитке виден только на ховере
                            # (pointer-events: none до наведения) — без hover
                            # клик по нему невозможен.
                            page.locator(sel).first.hover(timeout=6000)
                        elif action == "scroll":
                            page.locator(sel).first.scroll_into_view_if_needed(timeout=6000)
                        elif action == "scroll-end":
                            # Прокрутка контейнера до конца: содержимое ниже
                            # линии сгиба — отдельная поверхность, а без
                            # прокрутки она не измеряется вовсе (так недосмотрели
                            # нижние блоки вкладок карточки сделки и панель
                            # результатов поиска).
                            page.evaluate(
                                "(sel) => { const el = document.querySelector(sel);"
                                " if (el) el.scrollTop = el.scrollHeight; }", sel)
                            page.wait_for_timeout(400)
                        elif action == "open-card":
                            # Клик по самой плитке (.kb-card) не открывает карточку:
                            # обработчик ловит [data-card-open] — кнопку «Открыть».
                            # Аргумент — id сделки («seeded» — id, который вернул
                            # последний шаг засева): открыть нужно именно ту
                            # карточку, которой засеяли предусловие, а не
                            # первую попавшуюся.
                            if arg == "seeded":
                                card_id = state_vars.get("card_id")
                                if not card_id:
                                    raise RuntimeError(
                                        "шаг seed-comment не вернул id карточки")
                                sel = 'button[data-card-open="%s"]' % card_id
                            elif arg:
                                sel = 'button[data-card-open="%s"]' % arg
                            else:
                                sel = ".kb-card-open"
                            page.locator(sel).first.click(timeout=8000)
                            page.wait_for_selector("#kb-dialog[open]", timeout=10000)
                            page.wait_for_timeout(1500)
                        elif action == "seed-comment":
                            # Предусловие состояния: комментарий у сделки с
                            # доски. Без него кнопки «Изменить» в журнале нет.
                            if not args.seed:
                                raise RuntimeError(
                                    "нужен флаг --seed: состояние требует своего "
                                    "комментария")
                            res = page.evaluate(SEED_COMMENT_JS)
                            if not res or not res.get("card_id"):
                                raise RuntimeError(
                                    "засев комментария не удался: %s"
                                    % (res or {}).get("error"))
                            state_vars["card_id"] = str(res["card_id"])
                        elif action == "seed-invoice":
                            # Предусловие групповой накладной: две сделки в
                            # очереди «На списание». Выписка ТН на часть суммы
                            # переносит сделку туда, оставляя остаток.
                            if not args.seed:
                                raise RuntimeError(
                                    "нужен флаг --seed: состояние требует своих "
                                    "накладных")
                            res = page.evaluate(SEED_INVOICE_JS, [int(arg or 2)])
                            if not res or not res.get("cards"):
                                raise RuntimeError(
                                    "засев ТН не удался: %s"
                                    % (res or {}).get("error"))
                            state_vars["seeded_invoices"] = res["cards"]
                        elif action == "stub-notifications":
                            # Пустая панель уведомлений: на боевых данных
                            # уведомления есть, а пустое состояние тоже нужно
                            # мерять. Перехватываем ответ API и отдаём пустой
                            # список — маршрут ставится до клика по колокольчику.
                            def _stub_notifications(route):
                                route.fulfill(status=200, content_type="application/json",
                                              body=json.dumps({"items": [], "unread_count": 0}))
                            page.route("**/notifications", _stub_notifications)
                            STUB_PATTERNS.append("**/notifications")
                            page.wait_for_timeout(200)
                        elif action == "stub-error":
                            # СБОЙ API: экран, который не загрузился, — тоже
                            # экран, и до этого в охвате его не было. Отвечаем
                            # 500 на запросы данных, кроме запросов сессии
                            # (/auth/login, /auth/me, /auth/logout): иначе
                            # рассыпается сеанс, и меряется экран входа вместо
                            # экрана раздела. Статика (css/js) идёт насквозь —
                            # подменяются только xhr/fetch.
                            # Аргумент — путь запроса. «*» — все запросы
                            # данных: экран заменяется целиком, и страница
                            # перезагружается (иначе мерялся бы удачный
                            # экран). Точный путь — лениво загружаемый блок
                            # (корзина, уведомления, поиск, журнал карточки):
                            # подмена ставится ПОСЛЕ загрузки страницы, иначе
                            # отказ уронил бы бут, а весь интерфейс показал бы
                            # глобальный экран сбоя вместо нужного блока.
                            path = sel or "*"
                            # Обработчик маршрута должен принимать РОВНО один
                            # аргумент: если у функции два параметра, Playwright
                            # сам отдаёт (route, request) — и путь подмены
                            # молча превращался в объект Request (ошибка «in
                            # <string> requires string as left operand»).
                            def _make_stub(_path):
                                def _stub_error(route):
                                    req = route.request
                                    if req.resource_type not in ("xhr", "fetch"):
                                        route.continue_()
                                        return
                                    if any(a in req.url for a in ("/auth/login", "/auth/me",
                                                                 "/auth/logout")):
                                        route.continue_()
                                        return
                                    if _path != "*" and _path not in req.url:
                                        route.continue_()
                                        return
                                    route.fulfill(status=500, content_type="application/json",
                                                  body=json.dumps({"detail": "Сбой при аудите"}))
                                return _stub_error
                            page.route("**/*", _make_stub(path))
                            STUB_PATTERNS.append("**/*")
                            if path == "*":
                                page.reload(wait_until="domcontentloaded")
                                page.wait_for_timeout(2800)
                            else:
                                page.wait_for_timeout(200)
                        elif action == "reload":
                            page.reload(wait_until="domcontentloaded")
                            page.wait_for_timeout(2800)
                        elif action == "cal-day":
                            # День с событиями: кнопку с номером дня календарь
                            # рисует только у дня, где есть событие, а в
                            # текущем месяце их может не быть вовсе (на боевой
                            # копии событие одно — задача августа). Без этого
                            # шага состояние молча меряло бы обычный календарь.
                            # Листаем назад до полугода и, если не нашлось, —
                            # вперёд до четырёх месяцев.
                            page.locator("#shell-calendar").first.scroll_into_view_if_needed(timeout=6000)
                            picked = False
                            for direction in ("prev", "prev", "prev", "prev", "prev", "prev",
                                              "prev", "prev", "next", "next", "next", "next"):
                                day = page.locator("#shell-cal-grid .day[data-cal-day] .n").first
                                if day.count() and day.is_visible():
                                    day.click(timeout=6000)
                                    picked = True
                                    break
                                page.locator(f"#cal-{direction}").first.click(timeout=6000)
                                page.wait_for_timeout(700)
                            if not picked:
                                raise RuntimeError("в календаре не нашлось дня с событиями")
                        elif action == "wait":
                            # Пауза перед действием: модуль уведомлений грузится
                            # лениво, и колокольчик без неё не срабатывает.
                            page.wait_for_timeout(int(sel))
                        elif action == "seed-custom-type":
                            # Предусловие состояния: кнопка «Поля» в строке типа
                            # объекта есть только когда тип в базе есть. Создаём
                            # тип с одним полем через API от сеанса аудита и
                            # перезагружаем страницу — список типов перечитывается
                            # ленивым загрузчиком при показе раздела «Управление».
                            if not args.seed:
                                raise RuntimeError(
                                    "нужен флаг --seed: состояние требует своего "
                                    "типа кастомного объекта")
                            page.evaluate(SEED_CUSTOM_TYPE_JS,
                                          [arg or "audit_object", "Объект аудита",
                                           "audit_field", "Поле аудита"])
                            page.reload(wait_until="domcontentloaded")
                            page.wait_for_timeout(2800)
                        elif action == "seed-webhook":
                            # Предусловие состояния: кнопка «Изменить» есть
                            # только у строки вебхука, а вебхуков в боевой
                            # копии БД нет. Создаём вебхук через API сеанса
                            # (window.V2Api несёт токен) и перезагружаем
                            # страницу — список вебхуков перечитывает ленивый
                            # загрузчик при показе раздела «Управление».
                            if not args.seed:
                                raise RuntimeError(
                                    "нужен флаг --seed: состояние требует своего "
                                    "вебхука")
                            page.evaluate(SEED_WEBHOOK_JS,
                                          [arg or "https://example.com/audit-hook"])
                            page.reload(wait_until="domcontentloaded")
                            page.wait_for_timeout(2800)
                        page.wait_for_timeout(1400)
                    except Exception as exc:
                        # Первая строка исключения: у Playwright за ней идёт
                        # call log в несколько строк, а в отчёте нужна суть.
                        msg = str(exc).splitlines()[0] if str(exc) else exc.__class__.__name__
                        notes.append(f"{action} {sel}: {msg[:90]}")
                # Вид компонента не должен зависеть от того, где стоит курсор
                # и что в фокусе (12-я погрешность инструмента): после клика
                # мышь остаётся над кнопкой (:hover меняет заливку на
                # --surface-2), а заполненное поле остаётся в фокусе (рамка
                # становится акцентной). И то и другое — состояние, а не вид
                # компонента, и без снятия их «один класс — один вид» всегда
                # ругался на разные экраны.
                try:
                    page.mouse.move(0, 0)
                    # Открытая выпадашка — часть состояния, а не побочный фокус:
                    # размывать его нельзя. У кастомного селекта focusout
                    # закрывает список (shell-v2-select.js: focusout → close),
                    # и состояние «выпадашка-магазин» молча превращалось в то же
                    # самое, что и до открытия, — список не измерялся вовсе.
                    page.evaluate(
                        "() => { const a = document.activeElement;"
                        " if (a && a !== document.body) {"
                        " const open = document.querySelector('.kb-select-surface.is-open');"
                        " if (open && open.contains(a)) return;"
                        # Открытая выпадашка комбобокса — тоже часть
                        # состояния: blur закрывает её (focusout → close),
                        # и список молча исчезал бы до замера. Поле и список
                        # лежат рядом (в одном .kb-combo), а не внутри
                        # списка, поэтому смотрим общий контейнер.
                        " const combo = document.querySelector('.kb-combo-list:not([hidden])');"
                        " if (combo && combo.parentElement && combo.parentElement.contains(a)) return;"
                        " a.blur(); } }")
                    page.wait_for_timeout(200)
                except Exception:
                    pass
                data = page.evaluate(AUDIT_JS, {"components": COMPONENTS,
                                                 "noHeight": sorted(COMPONENTS_NO_HEIGHT),
                                                 "significant": sorted(component_classes()),
                                                 "ignore": sorted(CLASS_IGNORE),
                                                 "skipScale": skip_scale})
                data["notes"] = notes
                data["needsData"] = needs_data
                # На пустой линии (CRM без данных) не отрабатывает почти
                # ни один шаг по строке данных — и это ожидаемо.
                data["notesExpected"] = bool(needs_data or args.empty_line)
                # Пустая страница — это не результат замера, а упавший стенд.
                # Без этой отметки прогон на мёртвом стенде выглядит как
                # «0 дефектов» и проходит гейт незаметно.
                if data.get("dead"):
                    notes.append("страница пуста — приложение не отдало интерфейс "
                                 "(стенд упал?)")
                    data.setdefault("failure", []).append(
                        {"sel": "body", "text": "пустая страница",
                         "cls": "dead-page", "ok": False})
                # Недосмотренное содержимое: состояние, измеренное не полностью.
                # Это не дефект, а честная метрика полноты охвата.
                try:
                    data["belowFold"] = page.evaluate(FOLD_JS)
                except Exception:
                    data["belowFold"] = []
                # Верхний слой: что лежит поверх экрана и какие у него свойства.
                try:
                    ov = page.evaluate(OVERLAY_JS, {"scale": list(SCALE),
                                                     "tap": TAP_MIN,
                                                     "scaleMax": SCALE_MAX,
                                                     "exceptions": SCALE_EXCEPTIONS})
                except Exception as exc:
                    ov = {"overlays": [], "findings": [],
                          "error": str(exc).splitlines()[0][:90]}
                data["overlays"] = ov.get("overlays") or []
                data["overlayFindings"] = ov.get("findings") or []
                if ov.get("error"):
                    notes.append("верхний слой: %s" % ov["error"])
                # Скриншот снимается СРАЗУ после замера и ДО табуляции:
                # он должен показывать ровно то, что измерено. Раньше перед
                # скриншотом страница возвращалась наверх (scrollTo 0,0), и
                # состояние «задачи-календарь» — единственное, которое
                # прокручивается к нужному месту, — попадало в отчёт снимком
                # верха страницы: календаря на нём не было вовсе, и находки
                # по нему нельзя было ни увидеть, ни перепроверить.
                report[key] = data
                page.screenshot(path=str(out_dir / f"{theme}{'' if args.width == 1440 else '-' + str(args.width)}-{name}.png"))
                data["focus"] = focus_check(page)
                bad_fail = sum(1 for f in data.get("failure", []) if not f.get("ok"))
                print(f"{key:34} overflow={data['pageOverflow']:>4} "
                      f"обрезка={len(data['truncated']):>3} безмноготочия={len(data['cut']):>3} "
                      f"контраст={len(data['contrast']):>3} "
                      f"мелкие={len(data['small']):>3} шкала={len(data['scale']):>3} "
                      f"разнобой={len(data['rows']):>3} фокус={len(data['focus']):>3} "
                      f"сбой={bad_fail:>3} оверлей={len(data.get('overlayFindings') or []):>3}"
                      + (f"  ! {notes[0]}" if notes else ""))

        ctx.close()
        browser.close()

    (out_dir / "audit.json").write_text(json.dumps(report, ensure_ascii=False, indent=1))

    # --- сводка ---
    print("\n=== РАЗНОБОЙ В СТРОКЕ ===")
    for key, data in report.items():
        for row in data["rows"]:
            print(f"  {key}: высоты {row['heights']}  y={row['top']}")
            for it in row["items"]:
                print(f"      {it['h']:>3}px  {it['sel']:<40} {it['text']}")

    print("\n=== ВЫСОТА ВНЕ ШКАЛЫ ===")
    seen = {}
    for key, data in report.items():
        for s in data["scale"]:
            seen.setdefault((s["sel"], s["h"]), set()).add(key)
    for (sel, h), keys in sorted(seen.items(), key=lambda kv: -kv[0][1]):
        print(f"  {h:>3}px  {sel:<40} {len(keys)} экранов: {', '.join(sorted(keys)[:4])}")

    print("\n=== МЕЛКИЕ КОНТРОЛЫ (< 24px) ===")
    seen = {}
    for key, data in report.items():
        for s in data["small"]:
            seen.setdefault((s["sel"], s["w"], s["h"]), set()).add(key)
    for (sel, w, h), keys in sorted(seen.items()):
        print(f"  {w:>3}x{h:<3} {sel:<40} {len(keys)} экранов: {', '.join(sorted(keys)[:4])}")

    print("\n=== ОБРЕЗКА БЕЗ ПОДСКАЗКИ ===")
    for key, data in report.items():
        for t in data["truncated"]:
            if not t["hint"]:
                print(f"  {key}: {t['sel']}  «{t['text']}»  потеряно {t['lost']}px")

    print("\n=== ОБРЕЗКА БЕЗ МНОГОТОЧИЯ ===")
    for key, data in report.items():
        for c in data.get("cut", []):
            print(f"  {key}: {c['sel']}  «{c['text']}»  режет: {c['by']} "
                  f"({c['clipper']})  потеряно {c['lost']}px")

    print("\n=== КОНТРАСТ НИЖЕ НОРМЫ ===")
    for key, data in report.items():
        for c in data["contrast"]:
            print(f"  {key}: {c['sel']}  {c['ratio']} < {c['required']}  «{c['text']}»")

    # --- состояние сбоя: экран, который не загрузился, — тоже экран ---
    print("\n=== СОСТОЯНИЕ СБОЯ БЕЗ КОМПОНЕНТА ===")
    bad = 0
    for key, data in report.items():
        for f in data.get("failure", []):
            if f.get("ok"):
                continue
            bad += 1
            print(f"  {key}: {f['sel']} [{f['cls']}]  «{f['text']}»")
    if not bad:
        print("  нет: каждый отказ оформлен компонентом состояния")

    # --- состояние сбоя: одним способом или разными ---
    print("\n=== СОСТОЯНИЕ СБОЯ: КАК ОФОРМЛЕНО (ПО ЭКРАНАМ) ===")
    seen = {}
    for key, data in report.items():
        for f in data.get("failure", []):
            seen.setdefault(f["cls"], set()).add(key)
    if not seen:
        print("  нет: отказов на экранах не найдено")
    for cls, keys in sorted(seen.items(), key=lambda kv: -len(kv[1])):
        print(f"  [{cls}]: {len(keys)} экранов: {', '.join(sorted(keys)[:8])}")

    print("\n=== БЕЗ КОЛЬЦА ФОКУСА ===")
    seen = {}
    for key, data in report.items():
        for f in data["focus"]:
            seen.setdefault((f["sel"], f["text"]), set()).add(key)
    for (sel, text), keys in sorted(seen.items()):
        print(f"  {sel:<40} «{text}»  {len(keys)} экранов")

    # --- верхний слой: оверлеи и их свойства ---
    print("\n=== ВЕРХНИЙ СЛОЙ (ПОВЕРХ ЭКРАНА) ===")
    seen = {}
    for key, data in report.items():
        for f in data.get("overlayFindings") or []:
            seen.setdefault((f["kind"], f["sel"], f["text"]), set()).add(key)
    if not seen:
        print("  нет: верхний слой без находок")
    for (kind, sel, text), keys in sorted(seen.items()):
        print(f"  {kind:<12} {sel:<38} {text}  ({len(keys)} экранов)")
    print("  --- оверлеи в кадре ---")
    seen = {}
    for key, data in report.items():
        for ov in data.get("overlays") or []:
            seen.setdefault(ov["sel"], set()).add(key)
    for sel, keys in sorted(seen.items()):
        print(f"  {sel:<38} {len(keys)} экранов")

    # --- одноимённые компоненты: должны выглядеть одинаково везде ---
    # Сравнение внутри темы: цвета фона и текста у светлой и тёмной темы
    # разные по определению, это не разнобой.
    print("\n=== КОМПОНЕНТ, КОТОРЫЙ ВЫГЛЯДИТ ПО-РАЗНОМУ НА ЭКРАНАХ ===")
    for theme in ("light", "dark"):
        comps = {}
        for key, data in report.items():
            if not key.startswith(theme + "/"):
                continue
            for sel, sig in data["components"].items():
                comps.setdefault(sel, {}).setdefault(json.dumps(sig, ensure_ascii=False, sort_keys=True), []).append(key)
        for sel, variants in comps.items():
            if len(variants) < 2:
                continue
            print(f"  [{theme}] {sel}: {len(variants)} вариантов")
            for sig, keys in variants.items():
                d = json.loads(sig)
                print(f"      h={d['h']} w={d['w']} {d['font']} radius={d['radius']}  ← {len(keys)} экранов: {', '.join(keys[:6])}")

    # --- одноимённые компоненты: ФОРМА (без ширины) должна совпадать ----
    # Ширина зависит от подписи, а высота, шрифт, радиус, рамка и отступы —
    # нет. Один класс — один вид: если у компонента на двух экранах разная
    # высота или разные отступы, это разнобой, и найти его в общем списке
    # вариантов (где шумит ширина) невозможно.
    print("\n=== ОДИН КЛАСС — РАЗНАЯ ФОРМА (высота/шрифт/отступы) ===")
    found = 0
    for theme in ("light", "dark"):
        forms = {}
        for key, data in report.items():
            if not key.startswith(theme + "/"):
                continue
            for sel, sig in (data.get("componentForms") or {}).items():
                forms.setdefault(sel, {}).setdefault(
                    json.dumps(sig, ensure_ascii=False, sort_keys=True), []).append(key)
        for sel, variants in sorted(forms.items()):
            if len(variants) < 2:
                continue
            found += 1
            print(f"  [{theme}] {sel}: {len(variants)} форм")
            for sig, keys in variants.items():
                d = json.loads(sig)
                print(f"      h={d['h']} {d['font']} radius={d['radius']} "
                      f"pad={d['pad']}  ← {len(keys)} экранов: {', '.join(keys[:8])}")
    if not found:
        print("  нет: у всех одноимённых компонентов форма совпадает")

    # --- ОДИН НАБОР КЛАССОВ — ОДИН ВИД -----------------------------------
    # Сравниваются элементы с одинаковым набором классов (`.btn btn-sm` на
    # одном экране против `.btn btn-sm` на другом). Так видно настоящий
    # разнобой; сравнение по «совпадению с селектором» давало шум: селектор
    # `.btn` ловит и `.btn-sm`, и вкладки «Финансов», и они всегда разные.
    print("\n=== ОДИН НАБОР КЛАССОВ — РАЗНЫЙ ВИД НА ЭКРАНАХ ===")
    found = 0
    for theme in ("light", "dark"):
        by_key = {}
        for key, data in report.items():
            if not key.startswith(theme + "/"):
                continue
            for cls_key, entry in (data.get("classForms") or {}).items():
                by_key.setdefault(cls_key, {})[key] = entry
        for cls_key, screens in sorted(by_key.items()):
            if len(screens) < 2:
                continue
            # Высота элемента, чья высота задаётся содержимым (контейнер,
            # таблица, строка списка), плавает и ничего не говорит о виде
            # компонента. Сравнивать её можно, только если она у всех
            # вариантов в шкале (≤48px) — тогда это контрол или метка, —
            # и ни на одном экране текст не переносится.
            max_h = max(s["form"].get("h", 0) for s in screens.values())
            if max_h > 48 or any(s.get("wrapped") or s.get("empty") for s in screens.values()):
                screens = {k: {"form": dict(s["form"], h=0), "wrapped": s.get("wrapped"),
                               "empty": s.get("empty")} for k, s in screens.items()}
            sigs = {}
            for key, entry in screens.items():
                sigs.setdefault(json.dumps(entry["form"], ensure_ascii=False, sort_keys=True), []).append(key)
            if len(sigs) < 2:
                continue
            found += 1
            print(f"  [{theme}] .{cls_key}")
            for sig, keys in sigs.items():
                d = json.loads(sig)
                print(f"      h={d['h']} {d['font']} lh={d.get('lh', '?')} radius={d['radius']} "
                      f"pad={d['pad']}  ← {len(keys)} экранов: {', '.join(keys[:6])}")
    if not found:
        print("  нет: у всех наборов классов вид совпадает")

    # --- полнота охвата: что осталось за нижней границей кадра ---
    print("\n=== НЕДОСМОТРЕНО НИЖЕ ЛИНИИ СГИБА ===")
    folds = 0
    for key, data in report.items():
        items = data.get("belowFold") or []
        if not items:
            continue
        folds += 1
        for item in items:
            print(f"  {key}: {item['sel']} — скрыто {item['hidden_px']}px "
                  f"(кадр {item['client_h']} / всё {item['scroll_h']})")
    if not folds:
        print("  нет: каждое состояние измерено целиком")
    else:
        print(f"  состояний с недосмотренным содержимым: {folds}")

    print(f"\nотчёт: {out_dir / 'audit.json'}  ({len(report)} состояний)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
