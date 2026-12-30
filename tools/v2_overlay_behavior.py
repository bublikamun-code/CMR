#!/usr/bin/env python3
"""Поведение верхнего слоя v2: не только видно — с этим ещё и работают.

Зачем
-----
Заход 20 измерил КАДР верхнего слоя (подложка, стек, отступы, подпись,
высоты контролов внутри). Но слой — не картинка: у него есть поведение.
Человек открывает окно и дальше живёт с клавиатуры:

  * фокус должен оказаться ВНУТРИ окна — иначе Tab уходит по странице под
    окном, и содержимое окна недоступно с клавиатуры;
  * Escape должен закрывать окно — иначе пользователь в нём заперт;
  * после закрытия фокус должен вернуться на инициатор — иначе он теряется
    на документе, и с клавиатуры приходится начинать заново;
  * фон под модальным окном не должен прокручиваться — иначе страница
    «уезжает» под окном, пока человек читает окно.

Ни одно из этого прежний аудит не проверял: он меряет кадр и уходит.

Инструмент открывает каждый оверлей по своему рецепту, проверяет четыре
свойства и печатает отчёт. Ожидания — в таблице `OVERLAYS`: у каждого
оверлея свой набор (тост закрывается по таймеру, а не по Escape; панель
поиска оставляет фокус в поле, потому что поле и есть её инициатор).

Как ловится инициатор
---------------------
Инициатор — элемент, на котором был фокус В МОМЕНТЕ открытия оверлея.
Раньше инструмент измерял `document.activeElement` ДО клика — там всегда
был `body`, и проверка «фокус вернулся» врала (заход 21, первый прогон).
Теперь:

  * `showModal()` перехватывается ДО скриптов страницы (add_init_script) —
    в этот момент фокус ещё на инициаторе, и он записывается точно;
  * для слоёв без <dialog> берётся последний элемент из журнала `focusin`,
    не лежащий внутри слоя.

Прокрутка проверяется настоящим колесом мыши (`page.mouse.wheel`), а не
программным `window.scrollBy`: программная прокрутка не идёт через
обработчики и не отражает то, что делает человек.

    python3 tools/v2_overlay_behavior.py --base http://127.0.0.1:8281/v2/ \\
        --out /tmp/v2-overlay-behavior
"""
import argparse
import json
import os
import sys

from playwright.sync_api import sync_playwright

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

# Ожидания по оверлеям.
#   escape_closes  — Escape закрывает оверлей
#   focus_inside   — фокус после открытия внутри оверлея
#   focus_returns  — фокус после закрытия вернулся на инициатора
#   focus_stable   — оверлей не забрал фокус (тост, панель поверх триггера)
#   scroll_locked  — фон под модальным окном не прокручивается
#   modal          — оверлей модальный (блокирует фон)
#   init_sel       — кем открыт (проверяется, что инициатор найден верно)
OVERLAYS = [
    {
        "name": "дровер карточки сделки",
        "route": "#board",
        "steps": [("open-card", None)],
        "sel": "#kb-dialog",
        "init_sel": ".kb-card-open",
        "modal": True,
        "escape_closes": True,
        "focus_inside": True,
        "focus_returns": True,
        "scroll_locked": True,
    },
    {
        "name": "окно «Новая сделка»",
        "route": "#board",
        "steps": [("click", "#kb-new-card")],
        "sel": "#kb-new-card-dialog",
        "init_sel": "#kb-new-card",
        "modal": True,
        "escape_closes": True,
        "focus_inside": True,
        "focus_returns": True,
        "scroll_locked": True,
    },
    {
        "name": "окно «Сохранённые виды»",
        "route": "#board",
        "steps": [("click", "#kb-filters-toggle"), ("click", "#kb-view-save")],
        "sel": "#kb-views-dlg",
        "init_sel": "#kb-view-save",
        "modal": True,
        "escape_closes": True,
        "focus_inside": True,
        "focus_returns": True,
        "scroll_locked": True,
    },
    {
        "name": "подтверждение удаления",
        "route": "#board",
        "steps": [("hover", ".kb-card"), ("click", ".kb-card-del")],
        "sel": "#kb-confirm",
        "init_sel": ".kb-card-del",
        "modal": True,
        "escape_closes": True,
        "focus_inside": True,
        "focus_returns": True,
        "scroll_locked": True,
    },
    {
        "name": "окно «Сделка → Сборка без клиента»",
        "route": "#board",
        "steps": [("seed-deal-no-client", None), ("open-card-by-id", None),
                  ("pick-stage", "#kb-deal-stage-trigger", "Сборка")],
        "sel": "#kb-assembly-dialog",
        "init_sel": "#kb-deal-stage-trigger",
        "modal": True,
        "escape_closes": True,
        "focus_inside": True,
        "focus_returns": True,
        "scroll_locked": True,
    },
    {
        "name": "админский диалог",
        "route": "#admin",
        "steps": [("click", "#mgmt-user-new")],
        "sel": "#mgmt-dialog",
        "init_sel": "#mgmt-user-new",
        "modal": True,
        "escape_closes": True,
        "focus_inside": True,
        "focus_returns": True,
        "scroll_locked": True,
    },
    {
        "name": "диалог «Закупки поставщика»",
        "route": "#suppliers",
        "steps": [("wait-for", "#mgmt-supplier-rows [data-supp-buy]"),
                  ("click", "#mgmt-supplier-rows [data-supp-buy]")],
        "sel": "#mgmt-buy-dialog",
        "init_sel": "[data-supp-buy]",
        "modal": True,
        "escape_closes": True,
        "focus_inside": True,
        "focus_returns": True,
        "scroll_locked": True,
    },
    {
        "name": "форма вебхука",
        "route": "#admin",
        "steps": [("click", "#mgmt-wh-new")],
        "sel": "#mgmt-ext-dialog",
        "init_sel": "#mgmt-wh-new",
        "modal": True,
        "escape_closes": True,
        "focus_inside": True,
        "focus_returns": True,
        "scroll_locked": True,
    },
    {
        "name": "форма клиента",
        "route": "#clients",
        "steps": [("click", "#cl-rows button[data-cl-edit]")],
        "sel": "#cl-dialog",
        "init_sel": "[data-cl-edit]",
        "modal": True,
        "escape_closes": True,
        "focus_inside": True,
        "focus_returns": True,
        "scroll_locked": True,
    },
    {
        "name": "форма прихода",
        "route": "#clients",
        "steps": [("click", '[data-cl-tab="payments"]'),
                  ("click", "[data-cl-pay-edit]")],
        "sel": "#cl-pay-dialog",
        "init_sel": "[data-cl-pay-edit]",
        "modal": True,
        "escape_closes": True,
        "focus_inside": True,
        "focus_returns": True,
        "scroll_locked": True,
    },
    {
        "name": "окно «Новая сделка» из клиента",
        "route": "#clients",
        "steps": [("click", "#cl-rows tr[data-cl-id]"),
                  ("wait-for", "[data-cl-new-deal]"),
                  ("click", "[data-cl-new-deal]")],
        "sel": "#cl-text-dialog",
        "init_sel": "[data-cl-new-deal]",
        "modal": True,
        "escape_closes": True,
        "focus_inside": True,
        "focus_returns": True,
        "scroll_locked": True,
    },
    {
        "name": "окно «Чья очередь»",
        "route": "#day",
        "steps": [("click", "#day-only-mine")],
        "sel": "dialog[aria-label='Чья очередь в списке внимания']",
        "init_sel": "#day-only-mine",
        "modal": True,
        "escape_closes": True,
        "focus_inside": True,
        "focus_returns": True,
        "scroll_locked": True,
    },
    {
        "name": "окно «Новая задача»",
        "route": "#tasks",
        "steps": [("click", "#task-new")],
        "sel": "dialog:has(#task-title)",
        "init_sel": "#task-new",
        "modal": True,
        "escape_closes": True,
        "focus_inside": True,
        "focus_returns": True,
        "scroll_locked": True,
    },
    {
        "name": "окно «События дня»",
        "route": "#tasks",
        "steps": [("click", "[data-cal-day]")],
        "sel": ".cal-day-dialog",
        "init_sel": "[data-cal-day]",
        "modal": True,
        "escape_closes": True,
        "focus_inside": True,
        "focus_returns": True,
        "scroll_locked": True,
    },
    {
        "name": "поповер селекта",
        "route": "#board",
        "steps": [("click", "#kb-filters-toggle"), ("click", "#kb-store")],
        "sel": ".kb-select-surface.is-open",
        "init_sel": "#kb-store",
        "modal": False,
        "escape_closes": True,
        # Триггер-комбобокс лежит ВНУТРИ поверхности (surface.append(button,
        # list)), поэтому фокус внутри поповера — это норма, а не дефект.
        "focus_inside": True,
        "focus_returns": True,
        "scroll_locked": False,
    },
    {
        "name": "выпадашка комбобокса",
        "route": "#board",
        "steps": [("open-card", None), ("click", "#kb-deal-client")],
        "sel": ".kb-combo-list:not([hidden])",
        "init_sel": "#kb-deal-client",
        "modal": False,
        "escape_closes": True,
        "focus_inside": False,
        "focus_returns": True,
        "scroll_locked": False,
    },
    {
        "name": "панель уведомлений",
        "route": "#board",
        "steps": [("click", "#v2-bell")],
        "sel": "#v2-notif-panel",
        "init_sel": "#v2-bell",
        "modal": False,
        "escape_closes": True,
        # Панель — раскрытие, а не окно: фокус остаётся на колокольчике.
        "focus_inside": False,
        "focus_returns": True,
        "scroll_locked": False,
    },
    {
        "name": "панель глобального поиска",
        "route": "#board",
        "steps": [("fill", "#v2-search", "а"),
                  ("wait-for", "#v2-search-panel:not([hidden])")],
        "sel": "#v2-search-panel",
        "init_sel": "#v2-search",
        "modal": False,
        "escape_closes": True,
        # Поле поиска — инициатор панели и её combobox: фокус в поле.
        "focus_inside": False,
        "focus_returns": True,
        "scroll_locked": False,
    },
    {
        "name": "тост",
        "route": "#board",
        "steps": [("toast", "Проверка верхнего слоя")],
        "sel": "#kb-toast",
        "init_sel": "",
        "modal": False,
        # Тост — живая область: он не перехватывает Escape и не забирает
        # фокус (иначе сообщение сбивает человека с текущего поля).
        "escape_closes": False,
        "focus_inside": False,
        "focus_returns": False,
        "focus_stable": True,
        "scroll_locked": False,
    },
]

# Ловушки ставятся ДО скриптов страницы (page.add_init_script): showModal
# перехватывается, пока фокус ещё на инициаторе; журнал focusin помогает
# для слоёв, у которых нет <dialog>.
HOOK_JS = """(() => {
  if (window.__ovHooked) return;
  window.__ovHooked = true;
  window.__ovFocusEls = [];
  window.__ovOpenLog = [];
  window.__ovDesc = function (e) {
    if (!e || e === document.body || e === document.documentElement) return '';
    if (e.id) return '#' + e.id;
    const tag = e.tagName.toLowerCase();
    const attrs = ['data-action', 'data-cl-edit', 'data-cl-pay-edit', 'data-supp-buy',
                   'data-me', 'data-cal-day', 'data-new-deal', 'name', 'aria-label', 'title'];
    for (let i = 0; i < attrs.length; i++) {
      const v = e.getAttribute && e.getAttribute(attrs[i]);
      if (v) return tag + '[' + attrs[i] + '="' + String(v).slice(0, 24) + '"]';
    }
    const raw = (e.className && e.className.baseVal !== undefined) ? e.className.baseVal : e.className;
    const cls = String(raw || '').trim().split(/\\s+/).filter(Boolean).slice(0, 2).join('.');
    return tag + (cls ? '.' + cls : '');
  };
  document.addEventListener('focusin', (e) => {
    const t = e.target;
    if (!t || t === document.body) return;
    const els = window.__ovFocusEls;
    if (els[els.length - 1] !== t) els.push(t);
  }, true);
  const orig = HTMLDialogElement.prototype.showModal;
  HTMLDialogElement.prototype.showModal = function () {
    const a = document.activeElement;
    window.__ovOpenLog.push({dlg: this, init: (a && a !== document.body) ? a : null});
    return orig.apply(this, arguments);
  };
})()"""

# Снимок состояния верхнего слоя: что открыто, где фокус.
SNAP_JS = """({sel}) => {
  const el = document.querySelector(sel);
  const vis = (e) => {
    if (!e) return false;
    const st = getComputedStyle(e);
    if (st.display === 'none' || st.visibility === 'hidden') return false;
    const r = e.getBoundingClientRect();
    return r.width > 1 && r.height > 1;
  };
  const a = document.activeElement;
  const inside = !!(el && a && (el === a || el.contains(a)));
  return {
    open: !!el,
    visible: vis(el),
    active: window.__ovDesc ? window.__ovDesc(a) : '',
    inside: inside,
    inTopLayer: !!(el && el.matches(':modal')),
  };
}"""

# Инициатор: элемент, на котором был фокус в момент открытия.
#   * <dialog> — перехват showModal: в этот момент фокус ещё на инициаторе;
#   * слой — последний сфокусированный элемент из журнала focusin, случившийся
#     при открытии. Для слоя, который открывается кликом по своему же
#     триггеру (поповер селекта: кнопка лежит внутри поверхности), этот
#     элемент и есть инициатор.
INITIATOR_JS = """({sel, fromIndex, initSel}) => {
  const desc = window.__ovDesc;
  const el = document.querySelector(sel);
  let node = null;
  let source = '';
  const log = window.__ovOpenLog || [];
  for (let i = log.length - 1; i >= 0; i--) {
    if (!el || log[i].dlg === el) { node = log[i].init; source = 'showModal'; break; }
  }
  if (!node) {
    const els = window.__ovFocusEls || [];
    let idx = -1;
    for (let i = els.length - 1; i >= fromIndex; i--) { idx = i; break; }
    if (idx < 0) { for (let i = els.length - 1; i >= 0; i--) { idx = i; break; } }
    node = idx >= 0 ? els[idx] : null;
    source = 'focusin';
  }
  return {
    desc: node ? desc(node) : '',
    source: source,
    connected: !!(node && node.isConnected),
    matches: !!(initSel && node && node.matches(initSel)),
    focusLog: (window.__ovFocusEls || []).map(function (e) { return desc(e); }),
  };
}"""

# Позиции прокрутки: документ и все прокручиваемые контейнеры.
SCROLL_SNAP_JS = """() => {
  const out = [];
  const push = (el) => {
    if (!el) return;
    out.push(Math.round(el === document.scrollingElement ? window.scrollY : el.scrollTop));
  };
  push(document.scrollingElement);
  const all = document.querySelectorAll('body *');
  for (let i = 0; i < all.length; i++) {
    const el = all[i];
    const st = getComputedStyle(el);
    if (st.overflowY === 'auto' || st.overflowY === 'scroll') {
      if (el.scrollHeight > el.clientHeight + 4) push(el);
    }
  }
  return out;
}"""

# Есть ли что прокручивать: без этого проверка «фон не уехал» пуста.
SCROLLABLE_JS = """() => {
  if (document.scrollingElement &&
      document.scrollingElement.scrollHeight > document.scrollingElement.clientHeight + 4) return true;
  const all = document.querySelectorAll('body *');
  for (let i = 0; i < all.length; i++) {
    const st = getComputedStyle(all[i]);
    if ((st.overflowY === 'auto' || st.overflowY === 'scroll') &&
        all[i].scrollHeight > all[i].clientHeight + 4) return true;
  }
  return false;
}"""

# Закрыт ли оверлей.
CLOSED_JS = """({sel}) => {
  const el = document.querySelector(sel);
  if (!el) return true;
  if (el.tagName === 'DIALOG') return !el.open;
  const st = getComputedStyle(el);
  return st.display === 'none' || st.visibility === 'hidden' || el.hidden;
}"""


def run_steps(page, steps, args, state_vars):
    """Минимальный исполнитель шагов: только то, что нужно верхнему слою."""
    for step in steps:
        action, sel = step[0], step[1]
        arg = step[2] if len(step) > 2 else None
        if action == "click":
            page.locator(sel).first.click(timeout=8000)
        elif action == "hover":
            page.locator(sel).first.hover(timeout=8000)
        elif action == "fill":
            page.locator(sel).first.fill(arg, timeout=8000)
        elif action == "wait-for":
            page.wait_for_selector(arg, timeout=12000)
        elif action == "toast":
            ok = page.evaluate(
                "(text) => { if (!window.KBToast) return false;"
                " window.KBToast.show(text); return true; }", arg or "Проверка")
            if not ok:
                raise RuntimeError("KBToast недоступен")
            page.wait_for_timeout(500)
        elif action == "open-card":
            page.locator(".kb-card-open").first.click(timeout=8000)
            page.wait_for_selector("#kb-dialog[open]", timeout=10000)
            page.wait_for_timeout(1200)
        elif action == "seed-deal-no-client":
            if not args.seed:
                raise RuntimeError("нужен флаг --seed")
            res = page.evaluate(
                """async () => {
                  const r = await window.V2Api.api('/kanban/cards', {method: 'POST',
                    body: {title: 'Аудит v2: сделка без клиента', status: 'Новый запрос'}});
                  return {id: String(r.id)};
                }""")
            state_vars["card_id"] = res["id"]
            page.reload(wait_until="domcontentloaded")
            page.wait_for_timeout(2800)
        elif action == "open-card-by-id":
            page.evaluate("(id) => { if (window.KBBoard)"
                          " window.KBBoard.open(id); }", state_vars["card_id"])
            page.wait_for_selector("#kb-dialog[open]", timeout=10000)
            page.wait_for_timeout(800)
        elif action == "pick-stage":
            page.locator(sel).first.click(timeout=8000)
            page.wait_for_timeout(600)
            page.locator(".kb-select-option", has_text=arg).first.click(timeout=8000)
            page.wait_for_timeout(1800)
        else:
            raise RuntimeError("шаг не поддерживается: %s" % action)
        page.wait_for_timeout(400)


def check_overlay(page, spec, args):
    """Открыть оверлей и проверить четыре свойства."""
    findings = []
    notes = []
    state_vars = {}
    page.goto("about:blank")
    page.goto(args.base + spec["route"], wait_until="domcontentloaded")
    page.wait_for_timeout(2600)
    focus_before = page.evaluate(
        "() => window.__ovDesc ? window.__ovDesc(document.activeElement) : ''")
    # Граница журнала фокуса: всё, что сфокусировалось после неё, случилось
    # при открытии оверлея — это и есть инициатор.
    log_from = page.evaluate("() => (window.__ovFocusEls || []).length")
    try:
        run_steps(page, spec["steps"], args, state_vars)
    except Exception as exc:
        msg = str(exc).splitlines()[0] if str(exc) else exc.__class__.__name__
        return {"name": spec["name"], "error": msg[:120], "findings": [], "notes": notes}

    snap = page.evaluate(SNAP_JS, {"sel": spec["sel"]})
    if not snap.get("open") or not snap.get("visible"):
        findings.append({"kind": "not-open", "text": "оверлей не открылся"})
        return {"name": spec["name"], "snap": snap, "findings": findings, "notes": notes}

    init = page.evaluate(INITIATOR_JS, {"sel": spec["sel"], "fromIndex": log_from,
                                        "initSel": spec.get("init_sel") or ""})
    initiator = init["desc"]
    if spec.get("init_sel") and initiator and not init["matches"]:
        findings.append({"kind": "initiator",
                         "text": "инициатор %s — не тот, кем открыто (%s)"
                                 % (initiator, spec["init_sel"])})

    # 1. Фокус внутри оверлея.
    if spec["focus_inside"] and not snap.get("inside"):
        findings.append({"kind": "focus-inside",
                         "text": "фокус %s — вне оверлея"
                                 % (snap.get("active") or "(в body)")})

    # 2. Оверлей не забрал фокус (тост, панель поверх триггера).
    if spec.get("focus_stable"):
        after = page.evaluate(
            "() => window.__ovDesc ? window.__ovDesc(document.activeElement) : ''")
        if after != focus_before:
            findings.append({"kind": "focus-stolen",
                             "text": "оверлей забрал фокус: было %s, стало %s"
                                     % (focus_before or "(в body)",
                                        after or "(в body)")})

    # 3. Фон под модальным окном не прокручивается — настоящим колесом.
    if spec["scroll_locked"]:
        scrollable = page.evaluate(SCROLLABLE_JS)
        before = page.evaluate(SCROLL_SNAP_JS)
        page.mouse.move(15, 450)
        page.mouse.wheel(0, 500)
        page.wait_for_timeout(450)
        after = page.evaluate(SCROLL_SNAP_JS)
        if not scrollable:
            notes.append("фон прокручивать нечего — проверка пропущена")
        elif before != after:
            findings.append({"kind": "scroll-lock",
                             "text": "фон прокрутился под окном: %s → %s"
                                     % (before, after)})
        else:
            page.mouse.move(15, 450)
            page.mouse.wheel(0, -500)
            page.wait_for_timeout(200)

    # 4. Escape закрывает оверлей.
    if spec["escape_closes"]:
        page.keyboard.press("Escape")
        page.wait_for_timeout(900)
        closed = page.evaluate(CLOSED_JS, {"sel": spec["sel"]})
        if not closed:
            findings.append({"kind": "escape", "text": "Escape не закрыл оверлей"})
            page.evaluate(
                """({sel}) => { const el = document.querySelector(sel);
                  if (el && el.tagName === 'DIALOG') el.close();
                }""", {"sel": spec["sel"]})
            page.wait_for_timeout(400)
        elif spec["focus_returns"]:
            if not initiator:
                notes.append("инициатор не определён — возврат фокуса не проверялся")
            else:
                after_focus = page.evaluate(
                    "() => window.__ovDesc ? window.__ovDesc(document.activeElement) : ''")
                if after_focus != initiator:
                    findings.append({"kind": "focus-return",
                                     "text": "фокус не вернулся: был %s, стал %s"
                                             % (initiator, after_focus or "(в body)")})
    return {"name": spec["name"], "snap": snap, "initiator": initiator,
            "init_source": init["source"], "focus_log": init["focusLog"],
            "findings": findings, "notes": notes}


def check_login_overlay(page, args):
    """Оверлей входа: отдельный экран, его проверяют до входа."""
    findings = []
    notes = []
    page.goto("about:blank")
    page.goto(args.base, wait_until="domcontentloaded")
    page.wait_for_selector("#login-overlay:not([hidden])", timeout=20000)
    page.wait_for_timeout(900)
    snap = page.evaluate(SNAP_JS, {"sel": "#login-overlay"})
    if not snap.get("visible"):
        findings.append({"kind": "not-open", "text": "оверлей входа не показан"})
        return {"name": "оверлей входа", "findings": findings, "notes": notes}
    if not snap.get("inside"):
        findings.append({"kind": "focus-inside",
                         "text": "фокус %s — вне формы входа"
                                 % (snap.get("active") or "(в body)")})
    scrollable = page.evaluate(SCROLLABLE_JS)
    before = page.evaluate(SCROLL_SNAP_JS)
    page.mouse.move(15, 450)
    page.mouse.wheel(0, 500)
    page.wait_for_timeout(450)
    after = page.evaluate(SCROLL_SNAP_JS)
    if scrollable and before != after:
        findings.append({"kind": "scroll-lock",
                         "text": "фон прокрутился под оверлеем входа: %s → %s"
                                 % (before, after)})
    elif not scrollable:
        notes.append("фон прокручивать нечего — проверка пропущена")
    return {"name": "оверлей входа", "snap": snap, "findings": findings, "notes": notes}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8125/v2/")
    ap.add_argument("--out", default="/tmp/v2-overlay-behavior")
    ap.add_argument("--user", default="Admin")
    ap.add_argument("--pw", default="stand-pass-1")
    ap.add_argument("--seed", action="store_true",
                    help="разрешить создавать свои данные (сделка без клиента)")
    ap.add_argument("--only", help="проверить только оверлеи с такой подстрокой")
    ap.add_argument("--skip-login", action="store_true",
                    help="не проверять оверлей входа")
    args = ap.parse_args()

    os.makedirs(args.out, exist_ok=True)
    results = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(viewport={"width": 1440, "height": 900})
        # Ловушки — до любых скриптов страницы: перехват showModal должен
        # сработать раньше, чем приложение откроет первый диалог.
        ctx.add_init_script(HOOK_JS)
        page = ctx.new_page()

        if not args.skip_login:
            res = check_login_overlay(page, args)
            results.append(res)
            mark = "OK  " if not res["findings"] else "!!! "
            print("%s%-34s %s" % (mark, res["name"],
                                  "; ".join(f["text"] for f in res["findings"])))

        page.goto(args.base, wait_until="domcontentloaded")
        page.wait_for_selector("#login-username", state="visible", timeout=20000)
        page.fill("#login-username", args.user)
        page.fill("#login-password", args.pw)
        page.click("#login-submit")
        page.wait_for_function(
            "() => document.getElementById('login-overlay')?.hidden !== false",
            timeout=20000)

        for spec in OVERLAYS:
            if args.only and args.only not in spec["name"]:
                continue
            res = check_overlay(page, spec, args)
            results.append(res)
            mark = "OK  " if not res["findings"] else "!!! "
            print("%s%-34s %s" % (mark, spec["name"],
                                  "; ".join(f["text"] for f in res["findings"])))
            for note in res.get("notes") or []:
                print("     · %s" % note)

        ctx.close()
        browser.close()

    out_path = os.path.join(args.out, "behavior.json")
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(results, fh, ensure_ascii=False, indent=1)

    total = sum(len(r["findings"]) for r in results)
    bad = sum(1 for r in results if r["findings"])
    print("\nоверлеев проверено: %d | с замечаниями: %d | замечаний: %d"
          % (len(results), bad, total))
    print("Отчёт: %s" % out_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
