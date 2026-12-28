#!/usr/bin/env python3
"""Анализ конфликтов CSS v2: дубли и противоречия между файлами.

Зачем. «CSS написан поколениями»: один и тот же селектор объявляется в
разных файлах, и в какой-то момент две копии разъезжаются — так появились
разные высоты кнопок и две версии `.kb-icon`. Проверка по вёрстке это не
ловит: внешне всё выглядит нормально, пока правила не применятся к одному
ряду.

Что считается дефектом, а что нормой:
- ОДИН И ТОТ ЖЕ селектор + одно свойство + разные значения В ОДНОМ И ТОМ ЖЕ
  контексте (@media) — прямое противоречие: побеждает каскад, и какая копия
  выживет, определяется порядком загрузки, а не замыслом.
- Те же селекторы в РАЗНЫХ контекстах — обычная адаптивная правка, дефектом
  не считается (именно она даёт ложные срабатывания, если контекст не
  учитывать).
- Один и тот же селектор дважды в одном файле и в одном контексте — вторая
  копия перебивает первую, первая остаётся мёртвым грузом.

Запуск:
    python3 tools/v2_css_conflicts.py            # сводка
    python3 tools/v2_css_conflicts.py --detail   # с построчным выводом
    python3 tools/v2_css_conflicts.py --json     # машинный вывод
"""
import argparse
import json
import re
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CSS_DIR = ROOT / "server_snapshot" / "site-v2" / "css"

COMMENT_RE = re.compile(r"/\*[\s\S]*?\*/")
BLOCK_AT_RULES = ("@media", "@supports", "@container")
# Пометка намеренного переопределения: правило с таким комментарием над
# собой не считается дефектом (см. tools/v2_css_conflicts.py в README).
OVERRIDE_MARKER = "v2-css: override"


def strip_comments(text):
    """Убрать комментарии, сохранив переводы строк.

    Пробелы вместо текста комментария — чтобы номера строк в отчёте
    совпадали с исходником (иначе ссылки вида «file:line» уезжают).
    """
    return COMMENT_RE.sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), text)


def normalize(selector):
    sel = re.sub(r"\s*([>+~,])\s*", r"\1", selector.strip())
    return re.sub(r"\s+", " ", sel)


def split_selectors(text):
    """Разбить список селекторов по запятым ВНЕ скобок.

    `:is(input, textarea)` — одна запятая внутри :is() делить нельзя:
    иначе получаются два несуществующих селектора и ложные противоречия.
    """
    parts = []
    depth = 0
    buf = ""
    for ch in text:
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(buf)
            buf = ""
        else:
            buf += ch
    parts.append(buf)
    return [p for p in (s.strip() for s in parts) if p]


def parse_block(text, context, fname, rules, line_offset=0, char_offset=0):
    """Разобрать блок CSS; вложенные at-rule разбираются рекурсивно.

    line_offset — число переводов строк в файле ДО начала text: без него
    номера строк внутри @media считали бы от тела блока, а не от файла.
    char_offset — то же самое в символах: нужен, чтобы понять, какой
    комментарий прилежит к правилу (пометка «v2-css: override»).
    """
    i = 0
    buf = ""
    buf_start = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "{":
            sel_raw = buf.strip()
            rule_start = buf_start
            buf = ""
            depth = 1
            j = i + 1
            while j < n and depth > 0:
                if text[j] == "{":
                    depth += 1
                elif text[j] == "}":
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            body = text[i + 1:j]
            body_line = line_offset + text[: i + 1].count("\n") + 1
            if sel_raw.startswith("@"):
                name = sel_raw.split()[0]
                if name in BLOCK_AT_RULES:
                    ctx = context + [normalize(sel_raw)]
                    body_offset = line_offset + text[: i + 1].count("\n")
                    body_char = char_offset + i + 1
                    parse_block(body, ctx, fname, rules, body_offset, body_char)
                # @keyframes и прочее пропускаем
            else:
                props = {}
                for decl in body.split(";"):
                    if ":" not in decl:
                        continue
                    name, _, value = decl.partition(":")
                    props[name.strip().lower()] = value.strip()
                for sel in split_selectors(sel_raw):
                    rules.append((normalize(sel), " | ".join(context), props, fname,
                                  body_line, char_offset + rule_start))
            i = j + 1
            continue
        if ch == "}":
            buf = ""
            i += 1
            continue
        if not buf.strip():
            buf_start = i
        buf += ch
        i += 1


def parse_file(path):
    raw = path.read_text(encoding="utf-8")
    text = strip_comments(raw)
    rules = []
    parse_block(text, [], path.name, rules)
    # Пометки «v2-css: override» — намеренные переопределения. Комментарий
    # считается прилегающим к правилу, если между его концом и началом
    # правила только пробелы.
    markers = []
    for m in COMMENT_RE.finditer(raw):
        if OVERRIDE_MARKER in m.group(0):
            markers.append((m.start(), m.end()))
    for rule in rules:
        sel, ctx, props, fname, line, start = rule
        marked = False
        for c_start, c_end in markers:
            if c_end <= start and not raw[c_end:start].strip():
                marked = True
                break
        rules[rules.index(rule)] = (sel, ctx, props, fname, line, start, marked)
    return rules


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--detail", action="store_true", help="построчный вывод")
    ap.add_argument("--json", action="store_true", help="машинный вывод")
    args = ap.parse_args()

    files = sorted(CSS_DIR.glob("*.css"))
    rules = []
    for path in files:
        rules.extend(parse_file(path))

    by_key = defaultdict(list)
    for sel, ctx, props, fname, line, start, marked in rules:
        by_key[(sel, ctx)].append((props, fname, line, marked))

    contradictions = []
    duplicates = []
    for (sel, ctx), entries in by_key.items():
        seen = {}
        for props, fname, line, marked in entries:
            for prop, value in props.items():
                if prop in seen and seen[prop][0] != value:
                    old_marked = seen[prop][3]
                    item = {
                        "selector": sel, "context": ctx, "property": prop,
                        "old": {"value": seen[prop][0], "file": seen[prop][1], "line": seen[prop][2]},
                        "new": {"value": value, "file": fname, "line": line},
                        "intentional": bool(old_marked or marked),
                    }
                    if not item["intentional"]:
                        contradictions.append(item)
                seen[prop] = (value, fname, line, marked)
        if len(entries) > 1:
            duplicates.append({
                "selector": sel, "context": ctx,
                "places": [{"file": f, "line": l} for _, f, l, _ in entries],
            })

    by_sel = defaultdict(set)
    for sel, ctx, props, fname, line, start, marked in rules:
        by_sel[sel].add(fname)
    cross_file = {s: sorted(f) for s, f in by_sel.items() if len(f) > 1}

    dead_copies = []
    for d in duplicates:
        entries = by_key[(d["selector"], d["context"])]
        first, second = entries[0][0], entries[1][0]
        # Копия мертва, только если следующее правило перекрывает ВСЕ её
        # свойства теми же значениями. Иначе в первой копии есть свойства,
        # которых нет во второй, и удаление изменит картинку.
        if first and all(k in second and second[k] == v for k, v in first.items()):
            dead_copies.append({
                "selector": d["selector"], "context": d["context"],
                "dead": d["places"][0], "winner": d["places"][1],
                "same_props": sorted(first.keys()),
            })

    summary = {
        "files": len(files),
        "rules": len(rules),
        "selectors": len({s for s, _, _, _, _, _, _ in rules}),
        "contradictions": len(contradictions),
        "duplicates_same_context": len(duplicates),
        "dead_copies": len(dead_copies),
        "cross_file_selectors": len(cross_file),
    }
    if args.json:
        print(json.dumps({
            "summary": summary,
            "contradictions": contradictions,
            "dead_copies": dead_copies,
            "cross_file": cross_file,
        }, ensure_ascii=False, indent=2))
        raise SystemExit(1 if contradictions else 0)

    print(f"Файлов: {summary['files']}, правил: {summary['rules']}, "
          f"уникальных селекторов: {summary['selectors']}")
    print(f"Противоречий в одном контексте: {summary['contradictions']}")
    print(f"Повторов селектора в одном контексте: {summary['duplicates_same_context']}")
    print(f"Из них мёртвых копий (полностью перебиты): {summary['dead_copies']}")
    print(f"Селекторов, объявленных в нескольких файлах: {summary['cross_file_selectors']}")

    if args.detail:
        print("\n=== ПРОТИВОРЕЧИЯ (один контекст) ===")
        for c in contradictions:
            print(f"  {c['selector']}   [{c['context'] or 'без @media'}]")
            print(f"    {c['property']}: {c['old']['value']}  ({c['old']['file']}:{c['old']['line']})")
            print(f"    → {c['new']['value']}  ({c['new']['file']}:{c['new']['line']})")
        print("\n=== МЁРТВЫЕ КОПИИ ===")
        for d in dead_copies:
            print(f"  {d['selector']}  [{d['context'] or 'без @media'}]")
            print(f"    мёртвая: {d['dead']['file']}:{d['dead']['line']}   "
                  f"победила: {d['winner']['file']}:{d['winner']['line']}   "
                  f"свойства: {', '.join(d['same_props'])}")

    # Гейт: непомеченное противоречие — дефект, сборка не проходит.
    raise SystemExit(1 if contradictions else 0)


if __name__ == "__main__":
    main()
