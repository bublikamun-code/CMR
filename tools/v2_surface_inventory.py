#!/usr/bin/env python3
"""Инвентаризация поверхностей v2: что в интерфейсе есть и что не измерено.

Зачем
-----
Аудит меряет состояния, перечисленные в `tools/v2_screen_audit.py`
(STATES и ROLE_STATES). Но интерфейс меняется быстрее, чем список состояний:
кнопка появляется — а состояния на неё нет, и она молча остаётся неизмеренной.
Заход 16 показал ровно это: шесть поверхностей не видел ни один прогон.

Инструмент перечисляет поверхности В РАНТАЙМЕ (по каждому виду приложения
и внутри открытой карточки сделки) и сверяет их с состояниями аудита. Отчёт:
что есть в интерфейсе, но не измерено.

Поверхность — это элемент, который что-то открывает или переключает:
  * элемент с любым атрибутом `data-*` (открыватель, вкладка, действие);
  * `<dialog>` и выдвижные панели (карточка сделки, карточка клиента);
  * верхние разделы приложения.

Как читать отчёт
-----------------
Строка «НЕ ИЗМЕРЕНО» — не дефект, а задача: либо поверхность недостижима
(нет открывателя в UI — тогда она не измеряется и не «чинится»), либо у неё
нет состояния (тогда состояние нужно добавить).

    python3 tools/v2_surface_inventory.py --base http://127.0.0.1:8281/v2/ \\
        --out /tmp/v2-surface-inv-17
"""
import argparse
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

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

# Сбор поверхностей в рантайме. Для каждого элемента с data-* атрибутом
# строится селектор, которым можно кликнуть как шаг аудита.
COLLECT_JS = r"""() => {
  const out = [];
  const seen = new Set();
  const isVisible = (el) => {
    const st = getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const panelOf = (el) => {
    let p = el.closest('dialog, [role="dialog"], .kb-drawer, .v2-drawer, .cl-drawer, section, main');
    return p ? (p.id || p.getAttribute('class') || p.tagName.toLowerCase()) : '';
  };
  const textOf = (el) => {
    const t = (el.getAttribute('aria-label') || el.title || el.textContent || '').replace(/\s+/g, ' ').trim();
    return t.slice(0, 60);
  };
  document.querySelectorAll('*').forEach((el) => {
    const attrs = [];
    for (const a of el.attributes) {
      if (a.name.startsWith('data-')) attrs.push(a.name);
    }
    if (!attrs.length) return;
    // Открыватель без действия: служебные data-* (значения, id сущностей)
    // поверхностью не являются — оставляем только те, что выглядят как
    // действие или вкладка.
    const KEYWORDS = ['tab','open','close','toggle','edit','cancel','save','add','new',
                      'pick','group','comment','doc','notif','pay','cash','print','call',
                      'delete','reset','filter','sort','more','menu','action',
                      'submit','refresh','sync','import','export','copy','link','file',
                      'archive','restore','step','next','prev','back','apply','send','del'];
    const isAction = (a) => {
      if (/-(id|key|idx|num)$/.test(a)) return false;
      if (a === 'data-id' || a === 'data-card') return false;
      return KEYWORDS.some((k) => a.indexOf(k) >= 0);
    };
    const actionish = attrs.filter(isAction);
    if (!actionish.length) return;
    // Селекторы-кандидаты: по id и по каждому «действионному» атрибуту.
    // Аудит мог записать ту же кнопку иначе (например, #kb-tab-overview
    // против [data-card-tab="overview"]) — совпадение ищем по любому из них.
    const sels = [];
    if (el.id) sels.push('#' + el.id);
    for (const a of actionish) {
      const v = el.getAttribute(a);
      if (v !== null && v !== '') sels.push('[' + a + '="' + v + '"]');
      else sels.push(el.tagName.toLowerCase() + '[' + a + ']');
    }
    const key = sels.join('|') + '|' + panelOf(el);
    if (seen.has(key)) return;
    seen.add(key);
    out.push({
      selectors: sels,
      attrs: actionish,
      tag: el.tagName.toLowerCase(),
      text: textOf(el),
      panel: panelOf(el),
      classes: Array.from(el.classList || []),
      visible: isVisible(el),
      inDialog: !!el.closest('dialog[open]'),
    });
  });
  // Панели и диалоги
  document.querySelectorAll('dialog, [role="dialog"], .kb-drawer, .v2-drawer, .cl-drawer').forEach((el) => {
    out.push({
      selectors: [el.id ? '#' + el.id : el.tagName.toLowerCase() + '.' + (String(el.className).split(/\s+/)[0] || '')],
      attrs: ['panel'],
      tag: el.tagName.toLowerCase(),
      text: textOf(el),
      panel: el.id || String(el.className).split(/\s+/)[0] || '',
      classes: Array.from(el.classList || []),
      visible: isVisible(el),
      inDialog: !!el.closest('dialog[open]'),
    });
  });
  return out;
}"""


def collapse_key(it):
    """Ключ свёртки: повторяющиеся по строкам кнопки — одна поверхность.

    `data-edit="sup-38"`, `data-edit="sup-39"`… — это одна и та же кнопка в
    разных строках списка. Свёртка по имени атрибута и префиксу значения
    (до первой цифры) даёт «data-edit=sup-*».
    """
    sel = it["selectors"][0] if it["selectors"] else ""
    m = re.match(r'^\[([a-zA-Z0-9_-]+)=([^\]]+)\]$', sel)
    if m:
        attr, val = m.group(1), m.group(2)
        if val.isdigit():
            return "%s=N*" % attr
        prefix = re.split(r'[-_]?\d', val)[0] or val
        return "%s=%s-*" % (attr, prefix)
    if sel.startswith("#"):
        return sel
    return sel



def measured_selectors():
    """Селекторы, которые уже кликает аудит (все состояния, все роли)."""
    sys.path.insert(0, HERE)
    import v2_screen_audit as A

    sels = set()
    groups = [("STATES", A.STATES)]
    for role, states in getattr(A, "ROLE_STATES", {}).items():
        groups.append(("ROLE_" + role, states))
    for label, states in groups:
        for entry in states:
            name, route, steps = entry[0], entry[1], entry[2]
            sels.add(route)  # маршрут вида — это тоже измеренный экран
            for step in steps:
                # Селектор — только строка: у шага open-card вторым элементом
                # может быть id сделки (число), а у stub-* — None.
                if isinstance(step[1], str) and step[1]:
                    sels.add(step[1])
                # Шаг open-card открывает карточку сделки кнопкой
                # «Открыть сделку» (data-card-open) — значит, этот открыватель
                # измерен, хоть селектор в состоянии и не записан.
                if step[0] == "open-card":
                    sels.add("[data-card-open]")
                # open-card/seed-* не кликают открыватели — их аргументы
                # разбирать нечего.
    return sels


def normalize(sel):
    """Ключ для сравнения: '[data-x="y"]' и '#id' сравниваем как есть,
    но '[data-x=y]' приводим к канону с кавычками."""
    if not sel:
        return ""
    s = sel.strip()
    m = re.match(r'^\[([a-zA-Z0-9_-]+)=([^"\]]+)\]$', s)
    if m:
        return '[%s="%s"]' % (m.group(1), m.group(2))
    return s


def measured_keys(measured):
    """Ключи измеренных селекторов: имена атрибутов со значениями, id, классы.

    Аудит записывает одну и ту же кнопку по-разному: `#cl-rows button[data-cl-edit]`
    против `[data-cl-edit="cl-12"]`, `.kb-card-open` против `[data-card-open="…"]`.
    Поэтому сверяем не строки, а ключи: имя атрибута, id, класс.

    Для атрибута со значением важно и само значение: `[data-cl-tab="payments"]`
    НЕ означает, что вкладка «Сделки» (`[data-cl-tab="deals"]`) измерена.
    Значение None в наборе означает «любое значение» (селектор без значения).
    """
    attrs, ids, classes = {}, set(), set()
    for sel in measured:
        for m in re.finditer(r'\[([a-zA-Z0-9_-]+)(?:=["\'][^"\']*["\'])?\]', sel):
            name = m.group(1)
            raw = m.group(0)
            val = raw[1:-1].split("=", 1)[1] if "=" in raw else None
            if val is not None:
                val = val.strip('"\'')
            attrs.setdefault(name, set()).add(val)
        for m in re.finditer(r'#([A-Za-z0-9_-]+)', sel):
            ids.add(m.group(1))
        for m in re.finditer(r'\.([A-Za-z0-9_-]+)', sel):
            classes.add(m.group(1))
    return attrs, ids, classes


def selector_matches(it, measured, keys):
    """Считается ли поверхность измеренной: совпадение по имени атрибута
    (и значению, если оно задано), по id или по классу."""
    attrs, ids, classes = keys
    for sel in it["selectors"]:
        n = normalize(sel)
        if n in measured:
            return True
        m = re.match(r'^\[([a-zA-Z0-9_-]+)=(.+)\]$', n)
        if m:
            name, val = m.group(1), m.group(2).strip('"\'')
            if name in attrs:
                values = attrs[name]
                if None in values or val in values:
                    return True
            continue
        m = re.match(r'^#([A-Za-z0-9_-]+)$', n)
        if m and m.group(1) in ids:
            return True
        m = re.match(r'^[a-z]+\[([a-zA-Z0-9_-]+)\]$', n)
        if m and m.group(1) in attrs:
            return True
    # Классы элемента (например .kb-card-open у кнопки «Открыть сделку»).
    for cls in it.get("classes", []):
        if cls in classes:
            return True
    return False


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base", default="http://127.0.0.1:8281/v2/")
    ap.add_argument("--out", default="/tmp/v2-surface-inventory")
    ap.add_argument("--user", default="Admin")
    ap.add_argument("--pass", dest="pw", default="stand-pass-1")
    ap.add_argument("--headful", action="store_true")
    args = ap.parse_args()

    from playwright.sync_api import sync_playwright

    base = args.base.rstrip("/")
    os.makedirs(args.out, exist_ok=True)
    measured = measured_selectors()
    keys = measured_keys(measured)
    report = {"base": base, "views": {}, "unmeasured": []}

    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--no-sandbox"],
                                    headless=not args.headful)
        ctx = browser.new_context(viewport={"width": 1440, "height": 900})
        page = ctx.new_page()
        page.goto(base, wait_until="domcontentloaded")
        page.wait_for_selector("#login-username", state="visible", timeout=20000)
        page.fill("#login-username", args.user)
        page.fill("#login-password", args.pw)
        page.click("#login-submit")
        page.wait_for_function(
            "() => document.getElementById('login-overlay')?.hidden !== false",
            timeout=20000)
        page.wait_for_timeout(2000)

        for view_name, route in ROUTES:
            page.goto("about:blank")
            page.goto(base + route, wait_until="domcontentloaded")
            page.wait_for_timeout(2600)
            items = page.evaluate(COLLECT_JS)
            report["views"][view_name] = items

        # Внутри карточки сделки: вкладки и действия (открываются динамически).
        page.goto("about:blank")
        page.goto(base + "#board", wait_until="domcontentloaded")
        page.wait_for_timeout(2600)
        try:
            page.locator(".kb-card-open").first.click(timeout=8000)
            page.wait_for_selector("#kb-dialog[open]", timeout=10000)
            page.wait_for_timeout(1800)
            report["views"]["карточка-сделки"] = page.evaluate(COLLECT_JS)
        except Exception as exc:
            report["views"]["карточка-сделки"] = []
            report["card_error"] = str(exc)[:200]

        browser.close()

    # Сверка с измеренными состояниями.
    collapsed = {}
    for view_name, items in report["views"].items():
        for it in items:
            key = (view_name, collapse_key(it))
            prev = collapsed.get(key)
            if prev is None:
                collapsed[key] = dict(it, view=view_name, count=1,
                                      selectors=it["selectors"])
            else:
                prev["count"] += 1
                # Повтор в другом месте — поверхность одна, но видна в
                # нескольких видах: оставляем «видна», если видна хоть где-то.
                prev["visible"] = prev["visible"] or it["visible"]
                for s in it["selectors"]:
                    if s not in prev["selectors"]:
                        prev["selectors"].append(s)

    for key, it in collapsed.items():
        if it["attrs"] == ["panel"]:
            continue
        if selector_matches(it, measured, keys):
            continue
        # Скрытая в этом виде поверхность — это поверхность другого вида
        # (все разделы приложения отрисованы в DOM сразу). Отдельной
        # записью она не нужна: если она видна хоть где-то, там и попадёт
        # в отчёт.
        if not it["visible"]:
            report.setdefault("hidden_elsewhere", []).append(it)
            continue
        report["unmeasured"].append(it)

    path = os.path.join(args.out, "inventory.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=1)

    print("поверхностей собрано: %d (свёрнуто до %d)"
          % (sum(len(v) for v in report["views"].values()), len(collapsed)))
    print("НЕ ИЗМЕРЕНО (видимые): %d" % len(report["unmeasured"]))
    for it in report["unmeasured"]:
        print("  [%-14s] %-30s %-44s%s" % (
            it["view"], collapse_key(it), it["text"][:44],
            "  ×%d" % it["count"] if it["count"] > 1 else ""))
    print("скрытых в своём виде (видимы в другом): %d"
          % len(report.get("hidden_elsewhere", [])))
    print("\nотчёт: %s" % path)


if __name__ == "__main__":
    main()
