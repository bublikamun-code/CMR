#!/usr/bin/env python3
"""Снимок вычисленных стилей v2 — чтобы доказать, что чистка CSS ничего не сломала.

Зачем. Когда правила одного селектора разбросаны по файлам, «убрать
дубли» — значит угадать, какая копия побеждает по каскаду. Угадывать не
надо: снимок снимает ВЫЧИСЛЕННЫЕ стили всех элементов каждого раздела, а
сравнение двух снимков показывает, что изменилось. Если изменения только
те, что задуманы, — рефакторинг поведение не меняет.

Запуск:
    python3 tools/v2_css_snapshot.py --out /tmp/before.json
    python3 tools/v2_css_snapshot.py --out /tmp/after.json
    python3 tools/v2_css_snapshot.py --diff /tmp/before.json /tmp/after.json
"""
import argparse
import json
import sys

from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:8125/v2/"
USER = "Admin"
PW = "stand-pass-1"

VIEWS = ["#board", "#fin", "#clients", "#suppliers", "#tasks", "#day", "#admin"]
WIDTHS = [1440, 375]

PROPS = [
    "display", "position", "width", "height", "min-height", "max-height",
    "margin-top", "margin-bottom", "margin-left", "margin-right",
    "padding-top", "padding-bottom", "padding-left", "padding-right",
    "flex-direction", "flex-wrap", "flex-grow", "flex-shrink", "flex-basis",
    "align-items", "align-self", "justify-content", "gap", "row-gap", "column-gap",
    "grid-template-columns", "grid-template-rows", "grid-auto-flow",
    "grid-auto-columns", "grid-column-gap", "grid-row-gap",
    "border-top-width", "border-bottom-width", "border-left-width",
    "border-right-width", "border-top-style", "border-top-color",
    "border-radius", "background-color", "color", "font-size", "font-weight",
    "line-height", "font-family", "white-space", "text-align", "overflow-x",
    "overflow-y", "box-shadow", "opacity", "transform", "z-index", "visibility",
]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", help="куда сохранить снимок")
    ap.add_argument("--diff", nargs=2, help="два снимка для сравнения")
    ap.add_argument("--base", default=BASE)
    args = ap.parse_args()

    if args.diff:
        a = json.load(open(args.diff[0]))
        b = json.load(open(args.diff[1]))
        changed = 0
        for view in sorted(set(a) | set(b)):
            va, vb = a.get(view, {}), b.get(view, {})
            for key in sorted(set(va) | set(vb)):
                pa, pb = va.get(key), vb.get(key)
                if pa is None or pb is None:
                    print(f"  {view} :: {key} — появ��ился/исчез")
                    changed += 1
                    continue
                diff = {k: (pa.get(k), pb.get(k)) for k in set(pa) | set(pb)
                        if pa.get(k) != pb.get(k)}
                if diff:
                    changed += 1
                    print(f"  {view} :: {key}")
                    for prop, (x, y) in sorted(diff.items()):
                        print(f"      {prop}: {x}  →  {y}")
        print(f"\nВсего различий: {changed}")
        return 0

    snapshot = {}
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(viewport={"width": 1440, "height": 900})
        page = ctx.new_page()
        page.goto(args.base, wait_until="domcontentloaded")
        page.wait_for_selector("#login-username", state="visible", timeout=20000)
        page.fill("#login-username", USER)
        page.fill("#login-password", PW)
        page.click("#login-submit")
        page.wait_for_function(
            "() => document.getElementById('login-overlay')?.hidden !== false", timeout=20000
        )

        for width in WIDTHS:
            page.set_viewport_size({"width": width, "height": 900})
            for theme in ("light", "dark"):
                page.evaluate("t => localStorage.setItem('kb-theme', t)", theme)
                page.reload(wait_until="domcontentloaded")
                page.wait_for_timeout(1800)
                for view in VIEWS:
                    page.goto(args.base + view, wait_until="domcontentloaded")
                    page.wait_for_timeout(2200)
                    data = page.evaluate(
                        """(props) => {
                          const out = {};
                          const nodes = document.querySelectorAll(
                            '.topbar *, .rail *, .view.active *');
                          nodes.forEach((el, i) => {
                            const cs = getComputedStyle(el);
                            const o = {};
                            for (const p of props) o[p] = cs[p];
                            const key = el.tagName.toLowerCase()
                              + (el.id ? '#' + el.id : '')
                              + (el.className && typeof el.className === 'string'
                                 && el.className.trim()
                                 ? '.' + el.className.trim().split(/\\s+/).join('.') : '')
                              + '[' + i + ']';
                            out[key] = o;
                          });
                          return out;
                        }""",
                        PROPS,
                    )
                    snapshot[f"{width}/{theme}/{view}"] = data

        ctx.close()
        browser.close()

    out = args.out or "/tmp/css-snapshot.json"
    with open(out, "w") as f:
        json.dump(snapshot, f, ensure_ascii=False, indent=1)
    total = sum(len(v) for v in snapshot.values())
    print(f"снимок: {out}  (состояний {len(snapshot)}, элементов {total})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
