#!/usr/bin/env python3
"""Инвентаризация верхнего слоя v2: что лежит ПОВЕРХ экрана.

Зачем
-----
Заходы 14–19 закрыли «экран и его состояния»: достижимость, роли, два кадра
(с данными и пустой), пустая линия. Но весь этот охват смотрит на CONTENT
документа. А интерфейс v2 — двухслойный: под контентом есть верхний слой —
нативные `<dialog>`, панель уведомлений, поповер селекта, выпадающий список
комбобокса, тост, оверлей входа. Этот слой:

  * перекрывает контент (свой стек, своя подложка);
  * имеет собственные правила (крестик 44px, отступы от краёв, подпись);
  * живёт по своим правилам (Escape, клик по подложке, возврат фокуса).

Ни один из этих свойств прежний аудит не мерил: `AUDIT_JS` смотрит в
`<dialog> *` только как в «ещё один контент» — про затемнение, стек и
возврат фокуса там ничего нет. А позиционированные контролы
(`position: absolute|fixed`) вообще выпадали из проверок высоты и тач-таргета
(см. `v2_screen_audit.py`, отсев `overlay`), а именно в них живут крестики
закрытия.

Инструмент перечисляет ВЕРХНИЙ СЛОЙ в рантайме — по каждому виду
приложения, внутри открытой карточки сделки и карточки клиента — и для
каждого оверлея снимает свойства: затемнение, стек, отступы от краёв,
подпись, высоты и тач-таргеты внутренних контролов (включая
позиционированные).

Отчёт: что лежит поверх экрана, какими свойствами, и какие оверлеи не
встретились ни в одном измеренном состоянии (сверка с отчётами аудита:
`--audit <путь к audit.json>`, можно указать несколько).

    python3 tools/v2_overlay_inventory.py --base http://127.0.0.1:8281/v2/ \\
        --out /tmp/v2-overlay-inv-20
"""
import argparse
import json
import os
import sys

from playwright.sync_api import sync_playwright

HERE = os.path.dirname(os.path.abspath(__file__))
MOCKUPS = os.path.join(os.path.dirname(HERE), "server_snapshot", "tools", "mockups")

# Виды приложения: те же маршруты, что и у состояний аудита.
ROUTES = [
    ("пульт-дня", "#day"),
    ("доска", "#board"),
    ("клиенты", "#clients"),
    ("финансы", "#fin"),
    ("поставщики", "#suppliers"),
    ("задачи", "#tasks"),
    ("админка", "#admin"),
]

# Канон высот (как в v2_screen_audit.py): 24 — метки и чекбоксы, 32 — ряд,
# 38 — поле формы и кнопка вне ряда, 44 — навигация и крестик закрытия.
SCALE = (24, 32, 34, 38, 44)
SCALE_MAX = 48
TAP_MIN = 24

# Собирает верхний слой. Кандидаты:
#   * нативные <dialog> — модальные окна (top layer, вне z-index);
#   * элементы с popover — поповер селекта;
#   * позиционированные (fixed) элементы — панели, тосты, оверлей входа;
#   * известные классы верхнего слоя, которые не fixed (выпадающий список
#     комбобокса).
COLLECT_JS = r"""({scale, tap, scaleMax}) => {
  const SCALE = scale || [24, 32, 34, 38, 44];
  const TAP_MIN = tap || 24;
  const SCALE_MAX = scaleMax || 48;
  const out = [];
  const seen = new Set();
  const label = (el) => {
    const id = el.id ? '#' + el.id : el.tagName.toLowerCase() +
      (typeof el.className === 'string' && el.className.trim()
        ? '.' + el.className.trim().split(/\s+/).slice(0, 2).join('.') : '');
    return id;
  };
  const alphaOf = (color) => {
    const m = String(color || '').match(/rgba?\(([^)]+)\)/);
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
  // Элемент за пределами экрана (skip-link, спрятанный за верхнюю кромку) —
  // не оверлей: он появляется только при фокусе.
  const offscreen = (el) => {
    const r = el.getBoundingClientRect();
    const vw = window.innerWidth, vh = window.innerHeight;
    return r.bottom < 0 || r.top > vh || r.right < 0 || r.left > vw;
  };
  const lineCount = (el) => {
    const r = el.getBoundingClientRect();
    const lh = parseFloat(getComputedStyle(el).lineHeight) || 16;
    return Math.max(1, Math.round(r.height / lh));
  };
  const controlsOf = (el) => {
    const list = [];
    const sel = 'button, a[href], input, select, textarea, [role="button"], ' +
                '[tabindex]:not([tabindex="-1"])';
    el.querySelectorAll(sel).forEach((c) => {
      const st = getComputedStyle(c);
      if (st.display === 'none' || st.visibility === 'hidden') return;
      if (c.closest('[hidden]')) return;
      const r = c.getBoundingClientRect();
      if (r.width < 1 || r.height < 1) return;
      const type = (c.type || '').toLowerCase();
      const item = {
        sel: label(c), tag: c.tagName.toLowerCase(),
        w: Math.round(r.width), h: Math.round(r.height),
        position: st.position,
        text: (c.getAttribute('aria-label') || c.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 30),
        check: type === 'checkbox' || type === 'radio',
        wrapped: lineCount(c) > 1,
        textarea: c.tagName === 'TEXTAREA',
      };
      item.tapSmall = item.w < TAP_MIN || item.h < TAP_MIN;
      item.offScale = false;
      if (!item.wrapped && !item.textarea && item.h <= SCALE_MAX) {
        item.offScale = SCALE.indexOf(Math.round(item.h)) < 0;
      }
      list.push(item);
    });
    return list;
  };
  const push = (el, kind) => {
    if (!el || seen.has(el)) return;
    seen.add(el);
    const st = getComputedStyle(el);
    const r = el.getBoundingClientRect();
    const item = {
      sel: label(el),
      kind: kind,
      tag: el.tagName.toLowerCase(),
      classes: Array.from(el.classList || []),
      position: st.position,
      z: st.zIndex,
      rect: {l: Math.round(r.left), t: Math.round(r.top),
             w: Math.round(r.width), h: Math.round(r.height)},
      pointerEvents: st.pointerEvents,
      visible: visible(el),
      label_attr: el.getAttribute('aria-label') || '',
      labelledby: el.getAttribute('aria-labelledby') || '',
      controls: controlsOf(el),
    };
    // Затемнение: у нативного <dialog> — ::backdrop, у поповера — свой.
    if (kind === 'dialog') {
      const bd = getComputedStyle(el, '::backdrop');
      item.backdrop = bd ? bd.backgroundColor : '';
      item.backdropAlpha = alphaOf(item.backdrop);
    } else {
      item.backdrop = '';
      item.backdropAlpha = null;
    }
    // Открыт ли: у каждого вида своё правило.
    if (kind === 'dialog') item.open = el.hasAttribute('open');
    else if (kind === 'popover') item.open = el.matches(':popover-open');
    else if (el.classList.contains('kb-select-surface')) {
      // Поверхность селекта в покое — это сам триггер в потоке; открытая
      // (is-open) — выпадашка поверх.
      item.open = el.classList.contains('is-open');
    }
    else item.open = visible(el) && !el.hidden;
    // Подпись: aria-label или aria-labelledby (и такой элемент есть).
    // Проверять имеет смысл только у ОТКРЫТОГО оверлея: у закрытого диалога
    // подпись-заголовок ещё не создана (создаётся при открытии), и её
    // отсутствие — не дефект.
    let named = null;
    if (item.open) {
      named = !!item.label_attr;
      if (!named && item.labelledby) {
        const ref = document.getElementById(item.labelledby.split(/\s+/)[0]);
        named = !!ref;
        item.labelledbyExists = !!ref;
      }
    }
    item.named = named;
    item.offscreen = offscreen(el);
    out.push(item);
  };
  document.querySelectorAll('dialog').forEach((el) => push(el, 'dialog'));
  document.querySelectorAll('[popover]').forEach((el) => push(el, 'popover'));
  document.querySelectorAll('.kb-select-surface, .kb-combo-list, #v2-notif-panel, ' +
                            '#v2-search-panel, #kb-toast').forEach((el) => {
    push(el, 'layer');
  });
  document.querySelectorAll('body *').forEach((el) => {
    const st = getComputedStyle(el);
    if (st.position !== 'fixed') return;
    const r = el.getBoundingClientRect();
    if (r.width < 40 || r.height < 40) return;
    push(el, 'fixed');
  });
  return out;
}"""


def merge(items):
    """Свести повторы: один и тот же оверлей, встреченный в разных видах, —
    одна строка.

    Свойства берём из того появления, где оверлей был ОТКРЫТ: у закрытого
    диалога размеры нулевые, у открытого — настоящие. Поле `seen` считает,
    сколько раз оверлей встретился.
    """
    merged = {}
    for it in items:
        key = it["sel"]
        prev = merged.get(key)
        if prev is None:
            merged[key] = dict(it)
            merged[key]["seen"] = 1
            continue
        prev["seen"] += 1
        if it.get("open") and not prev.get("open"):
            fresh = dict(it)
            fresh["seen"] = prev["seen"]
            merged[key] = fresh
    return list(merged.values())


def seen_in_audits(paths):
    """Оверлеи, встретившиеся в измеренных состояниях.

    Аудит пишет в отчёт список открытых оверлеев (`overlays`). Сверка идёт
    по подписи (`sel`), потому что id у диалогов есть не у всех.
    """
    seen = {}
    for path in paths:
        if not os.path.exists(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as fh:
                report = json.load(fh)
        except Exception as exc:
            print("  ! не прочитан %s: %s" % (path, exc))
            continue
        for state, data in report.items():
            for ov in (data.get("overlays") or []):
                key = ov.get("sel") or ov.get("kind")
                seen.setdefault(key, set()).add(state)
    return seen


def scan_code(mockups):
    """Оверлеи, объявленные в КОДЕ — полный список.

    Рантайм-перечисление видит не всё: диалоги создаются лениво
    (`createElement('dialog')` при первом открытии), поэтому до первого
    клика их в DOM нет. Полный список берём из исходников: `createElement`
    с присвоением id/класса и подписи, `<dialog>` в разметке, и известные
    классы верхнего слоя (панели, поповеры, тост, оверлей входа).
    """
    import pathlib
    import re
    out = []
    mockups = pathlib.Path(mockups)
    for path in sorted(mockups.glob("*.js")) + sorted(mockups.glob("*.html")):
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines()
        for i, line in enumerate(lines, 1):
            m = re.search(r"createElement\(['\"]dialog['\"]\)", line)
            if m:
                out.append({"file": path.name, "line": i, "kind": "dialog",
                            "id": "", "classes": "", "named": False})
                # Следующие строки задают id, класс и подпись.
                for j in range(i, min(i + 8, len(lines))):
                    mm = re.search(r"\.id\s*=\s*'([^']+)'", lines[j])
                    if mm and not out[-1]["id"]:
                        out[-1]["id"] = mm.group(1)
                        out[-1]["line"] = j + 1
                    mc = re.search(r"\.className\s*=\s*'([^']+)'", lines[j])
                    if mc and not out[-1]["classes"]:
                        out[-1]["classes"] = mc.group(1)
                    ml = re.search(r"setAttribute\(['\"]aria-(label|labelledby)['\"]",
                                   lines[j])
                    if ml:
                        out[-1]["named"] = True
                continue
            m = re.search(r"<dialog\s([^>]*)>", line)
            if m:
                attrs = m.group(1)
                mid = re.search(r'id="([^"]+)"', attrs)
                mcl = re.search(r'class="([^"]+)"', attrs)
                out.append({
                    "file": path.name, "line": i, "kind": "dialog",
                    "id": mid.group(1) if mid else "",
                    "classes": mcl.group(1) if mcl else "",
                    "named": bool(re.search(r"aria-(label|labelledby)", attrs)),
                })
    return out


# Классы верхнего слоя, которых нет в разметке как <dialog>: панели,
# поповеры, тост, оверлей входа. Их нет в DOM, пока не открыты.
LAYER_SELECTORS = [
    (".kb-select-surface", "поповер селекта"),
    (".kb-combo-list", "выпадающий список комбобокса"),
    ("#v2-notif-panel", "панель уведомлений"),
    ("#v2-search-panel", "панель глобального поиска"),
    ("#kb-toast", "тост"),
    ("#login-overlay", "оверлей входа"),
    (".palette", "палитра команд"),
]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8125/v2/")
    ap.add_argument("--out", default="/tmp/v2-overlay-inventory")
    ap.add_argument("--user", default="Admin")
    ap.add_argument("--pw", default="stand-pass-1")
    ap.add_argument("--audit", action="append",
                    help="отчёт аудита (audit.json) для сверки: какие оверлеи "
                         "встретились в измеренных состояниях. Можно несколько.")
    args = ap.parse_args()

    os.makedirs(args.out, exist_ok=True)
    all_items = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(viewport={"width": 1440, "height": 900})
        page = ctx.new_page()
        page.goto(args.base, wait_until="domcontentloaded")
        page.wait_for_selector("#login-username", state="visible", timeout=20000)

        def collect(where):
            try:
                items = page.evaluate(COLLECT_JS, {"scale": list(SCALE),
                                                   "tap": TAP_MIN,
                                                   "scaleMax": SCALE_MAX})
            except Exception as exc:
                print("  ! %s: %s" % (where, exc))
                return
            for it in items:
                it["where"] = where
            all_items.extend(items)
            print("  %-28s оверлеев: %d" % (where, len(items)))

        # Оверлей входа виден ДО входа — снимаем его первым, иначе он не
        # попадёт ни в один прогон: аудит логинится до замера.
        collect("оверлей входа")

        page.fill("#login-username", args.user)
        page.fill("#login-password", args.pw)
        page.click("#login-submit")
        page.wait_for_function(
            "() => document.getElementById('login-overlay')?.hidden !== false",
            timeout=20000)

        for name, route in ROUTES:
            page.goto("about:blank")
            page.goto(args.base + route, wait_until="domcontentloaded")
            page.wait_for_timeout(2600)
            collect(name)

        # Открытая карточка сделки — дровер со своим набором оверлеев.
        page.goto("about:blank")
        page.goto(args.base + "#board", wait_until="domcontentloaded")
        page.wait_for_timeout(2600)
        try:
            page.locator(".kb-card-open").first.click(timeout=8000)
            page.wait_for_selector("#kb-dialog[open]", timeout=10000)
            page.wait_for_timeout(900)
            collect("карточка сделки")
        except Exception as exc:
            print("  ! карточка сделки: %s" % str(exc).splitlines()[0])

        # Карточка клиента — своя форма поверх.
        page.goto("about:blank")
        page.goto(args.base + "#clients", wait_until="domcontentloaded")
        page.wait_for_timeout(2600)
        try:
            page.locator("#cl-rows tr[data-cl-id]").first.click(timeout=8000)
            page.wait_for_timeout(1200)
            collect("карточка клиента")
        except Exception as exc:
            print("  ! карточка клиента: %s" % str(exc).splitlines()[0])

        ctx.close()
        browser.close()

    items = merge(all_items)
    code = scan_code(MOCKUPS)
    report = {
        "base": args.base,
        "items": items,
        "code": code,
        "layers": [{"sel": s, "what": w} for s, w in LAYER_SELECTORS],
        "raw_count": len(all_items),
    }
    out_path = os.path.join(args.out, "overlays.json")
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=1)

    print("\n=== ОВЕРЛЕИ В КОДЕ (полный список) ===")
    runtime_sels = set(it["sel"] for it in items)
    for c in code:
        sel = ("#" + c["id"]) if c["id"] else ("." + (c["classes"].split()[0]
                                                     if c["classes"] else "?"))
        where = "в рантайме" if sel in runtime_sels else "ленивое создание"
        print("  %-26s %-8s %-28s подпись=%-3s %s"
              % (sel, c["kind"], c["file"] + ":" + str(c["line"]),
                 "да" if c["named"] else "НЕТ", where))
    for sel, what in LAYER_SELECTORS:
        print("  %-26s %-8s %-28s подпись=—   %s"
              % (sel, "слой", what,
                 "в рантайме" if sel in runtime_sels else "ленивое создание"))

    print("\n=== ВЕРХНИЙ СЛОЙ В РАНТАЙМЕ ===")
    for it in sorted(items, key=lambda x: (not x.get("open"), x["sel"])):
        ctrls = it["controls"] if it.get("open") else []
        bad_tap = [c for c in ctrls if c["tapSmall"]]
        bad_scale = [c for c in ctrls if c["offScale"]]
        print("  %-28s %-8s открыт=%-5s z=%-6s %sx%s  затемнение=%s  подпись=%s"
              % (it["sel"], it["kind"], it.get("open"), it["z"],
                 it["rect"]["w"], it["rect"]["h"],
                 it.get("backdropAlpha") if it["kind"] == "dialog" else "—",
                 ("да" if it.get("named") else "НЕТ") if it.get("open")
                 else ("—" if it.get("named") is None else
                       ("да" if it.get("named") else "НЕТ"))))
        if it["kind"] == "dialog" and it.get("open") and it.get("backdropAlpha") == 0:
            print("      ! подложка прозрачная — диалог висит без затемнения")
        for c in bad_tap:
            print("      ! мелкий тач-таргет %dx%d  %s  %s"
                  % (c["w"], c["h"], c["sel"], c["text"]))
        for c in bad_scale:
            print("      ! высота вне шкалы %dpx  %s  %s"
                  % (c["h"], c["sel"], c["text"]))
        if it.get("open") and not it.get("named") and it["kind"] in ("dialog", "popover"):
            print("      ! нет подписи (aria-label / aria-labelledby)")

    if args.audit:
        seen = seen_in_audits(args.audit)
        print("\n=== СВЕРКА С ИЗМЕРЕННЫМИ СОСТОЯНИЯМИ ===")
        print("  измеренных состояний с оверлеем: %d" % len(seen))
        missing = []
        for it in items:
            if not it.get("open"):
                continue
            if it["sel"] not in seen:
                missing.append(it)
        if missing:
            print("  НЕ ВСТРЕТИЛИСЬ В ИЗМЕРЕННЫХ СОСТОЯНИЯХ:")
            for it in missing:
                print("    %-28s (%s)" % (it["sel"], it["kind"]))
        else:
            print("  все открытые оверлеи встретились в измеренных состояниях")

    print("\nОтчёт: %s" % out_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
