#!/usr/bin/env python3
"""Проверка списка офлайн-оболочки service worker'а.

Service worker кэширует оболочку приложения: index.html, css, js и шрифты.
Список оболочки собирает tools/build_site_v2.py по фактическим файлам
сборки, а этот скрипт проверяет, что список не разошёлся с деревом
site-v2: новый css/js без записи в списке не попадёт в офлайн, а запись на
несуществующий файл ломает precache (addAll падает целиком).

Запуск:
    python3 tools/check_sw_shell.py            # проверка собранного site-v2
    python3 tools/check_sw_shell.py --root DIR # проверка другого каталога
"""
import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SITE = ROOT / "server_snapshot" / "site-v2"
SHELL_RE = re.compile(r"const SHELL = (\[.*?\]);", re.S)
CACHE_RE = re.compile(r"const CACHE = '([^']+)';")
# Всё, что обязано быть в офлайне: разметка, стили, скрипты, шрифты.
INCLUDE_SUFFIXES = (".css", ".js", ".woff2", ".html")


def parse_shell(sw_text):
    match = SHELL_RE.search(sw_text)
    if not match:
        raise ValueError("в sw.js не найден список SHELL")
    return json.loads(match.group(1))


def main():
    parser = argparse.ArgumentParser(description="Проверка списка оболочки service worker'а.")
    parser.add_argument("--root", default=str(DEFAULT_SITE), help="каталог собранного site-v2")
    args = parser.parse_args()
    site = Path(args.root)

    sw_path = site / "sw.js"
    if not sw_path.exists():
        print("НЕТ sw.js: %s" % sw_path, file=sys.stderr)
        return 2
    sw_text = sw_path.read_text(encoding="utf-8")
    try:
        shell = parse_shell(sw_text)
    except ValueError as error:
        print("ОШИБКА: %s" % error, file=sys.stderr)
        return 2
    cache_match = CACHE_RE.search(sw_text)
    if not cache_match:
        print("ОШИБКА: в sw.js нет имени кэша", file=sys.stderr)
        return 2
    cache_name = cache_match.group(1)

    # Ожидаемые файлы оболочки — по дереву сборки.
    expected = set()
    for path in site.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(site).as_posix()
        if rel in ("sw.js", "README.md"):
            continue
        if path.suffix in INCLUDE_SUFFIXES:
            expected.add(rel)

    listed = set()
    for entry in shell:
        rel = entry.split("?", 1)[0]
        if rel in ("./", "./index.html"):
            listed.add("index.html")
            continue
        if rel.startswith("./"):
            rel = rel[2:]
        listed.add(rel)

    problems = []
    missing = sorted(expected - listed)
    extra = sorted(listed - expected)
    if missing:
        problems.append("не попали в офлайн-оболочку: %s" % ", ".join(missing))
    if extra:
        problems.append("в списке есть несуществующие файлы: %s" % ", ".join(extra))
    if "./" not in shell:
        problems.append("в списке нет './' (оболочка не откроется офлайн)")
    if not cache_name.strip():
        problems.append("пустое имя кэша")

    if problems:
        print("ГЕЙТ ПРОВАЛЕН:", file=sys.stderr)
        for item in problems:
            print("  - %s" % item, file=sys.stderr)
        return 1
    print("Гейт пройден: оболочка из %d файлов, кэш %s" % (len(listed), cache_name))
    return 0


if __name__ == "__main__":
    sys.exit(main())
