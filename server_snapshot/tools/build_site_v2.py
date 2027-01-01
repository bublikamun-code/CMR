#!/usr/bin/env python3
"""Сборка site-v2 из прототипа tools/mockups (единый источник правды).

Генерирует развёртываемое приложение site-v2/:
- index.html: базовые стили вынесены в css/shell-v2-base.css, вместо демо-модулей
  подключается загрузчик js/v2/boot.js (api.js + boot.js), добавляется оверлей входа;
- js/ и css/ модули копируются из прототипа как есть;
- js/v2/api.js и js/v2/boot.js — адаптер источника данных (DEMO/API) и авторизация.

Запуск: python3 tools/build_site_v2.py
"""
import json
import re
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MOCKUPS = ROOT / "tools" / "mockups"
OUT = ROOT / "site-v2"

API_JS = (ROOT / "tools" / "v2-api-template.js").read_text(encoding="utf-8")

BOOT_JS = (ROOT / "tools" / "v2-boot-template.js").read_text(encoding="utf-8")

HEAD_JS = (ROOT / "tools" / "v2-head-template.js").read_text(encoding="utf-8")

V2_EXTRA_CSS = r"""/* site-v2: вход и статус источника (нет в прототипе) */
.login-overlay {
    position: fixed; inset: 0; background: var(--bg);
    display: flex; align-items: center; justify-content: center; z-index: 200;
}
.login-box {
    width: 360px; max-width: 92vw; background: var(--surface);
    border: 1px solid var(--border); border-radius: var(--r-xl);
    box-shadow: var(--sh-2); padding: var(--s6); display: flex; flex-direction: column; gap: var(--s3);
}
.login-box h1 { font-size: var(--font-h1); letter-spacing: -.3px; }
.login-box .login-sub { color: var(--muted); font-size: var(--font-ui); margin-top: -6px; }
.login-box label { display: flex; flex-direction: column; gap: 4px; font-size: var(--font-ui); font-weight: 600; color: var(--muted); }
.login-box input[type="text"], .login-box input[type="password"] {
    font: inherit; font-size: var(--font-body); color: var(--text);
    background: var(--surface-2); border: 1px solid var(--border-strong);
    border-radius: var(--r-md); padding: 9px 11px; width: 100%;
}
.login-remember { display: flex; align-items: center; gap: 8px; min-height: 24px; font-size: var(--font-ui); color: var(--muted); cursor: pointer; }
.login-remember input { accent-color: var(--accent); }
.login-error { color: var(--danger); font-size: var(--font-ui); font-weight: 600; min-height: 1em; }
/* Фидбек 18.09: системное синее выделение текста — спокойный акцент */
::selection { background: rgba(198, 92, 59, .18); }
[data-theme="dark"] ::selection { background: rgba(217, 107, 69, .32); }
[hidden] { display: none !important; }
"""

HTML_TRANSFORMS = [
    # Демо-модуль данных и остальные скрипты подключает boot.js (см. regex ниже);
    # select.js меняем на пару адаптер+загрузчик.
    # defer обязателен: без него api.js и boot.js (24 КБ gzip вместе) —
    # синхронные скрипты в <head>, и парсер ждёт их перед разбором тела.
    # head.js остаётся синхронным — он ставит тему до первой отрисовки.
    # Порядок исполнения при defer гарантирован документом: api.js раньше boot.js.
    ('<script src="./shell-v2-select.js" defer></script>', '<script src="js/v2/api.js" defer></script>\n<script src="js/v2/boot.js" defer></script>'),
    ('    </header>', '      <div class="topbar-right"><span id="v2-user" class="row"></span><button type="button" class="v2-bell" id="v2-bell" title="Уведомления" aria-label="Уведомления"><svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 8A6 6 0 0 0 6 8c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.73 21a2 2 0 0 1-3.46 0"/></svg><span id="v2-bell-count" class="v2-bell-count" hidden></span></button><div id="v2-notif-panel" class="v2-notif-panel" hidden></div></div>\n    </header>'),
    # Оверлей входа перед закрытием body
    ('</body>', """<div class="login-overlay" id="login-overlay" hidden>
  <form class="login-box" id="login-form">
    <h1>Свет в доме · CRM</h1>
    <p class="login-sub">Новый интерфейс (v2) · вход в существующий аккаунт</p>
    <label for="login-username">Логин<input id="login-username" type="text" autocomplete="username" required></label>
    <label for="login-password">Пароль<input id="login-password" type="password" autocomplete="current-password" required></label>
    <label class="login-remember"><input id="login-remember" type="checkbox"> Запомнить меня (30 дней)</label>
    <p class="login-error" id="login-error" role="alert"></p>
    <button class="btn btn-primary" id="login-submit" type="submit">Войти</button>
  </form>
</div>
</body>"""),
]

def main():
    html = (MOCKUPS / "shell-v2-prototype.html").read_text(encoding="utf-8")

    # 1. Базовые стили прототипа → отдельный файл
    style_match = re.search(r"<style>\n(.*?)\n</style>", html, re.S)
    assert style_match, "не найден <style> блок прототипа"  # noqa: S101
    style_block = style_match.group(0)
    base_css = style_match.group(1)
    # В прототипе @font-face ссылается на ./fonts/, а из css/ сборки нужен ../fonts/.
    base_css = re.sub(r'(url\(\s*)\./fonts/([^)]*?)(\s*\))', r'\1../fonts/\2\3', base_css)

    if OUT.exists():
        shutil.rmtree(OUT)
    (OUT / "css").mkdir(parents=True)
    (OUT / "js" / "v2").mkdir(parents=True)
    (OUT / "fonts").mkdir(parents=True)

    (OUT / "css" / "shell-v2-base.css").write_text(base_css + "\n\n" + V2_EXTRA_CSS, encoding="utf-8")

    # 2. Модульные css/js — как есть
    for css in MOCKUPS.glob("shell-v2-*.css"):
        shutil.copyfile(css, OUT / "css" / css.name)
    for js in MOCKUPS.glob("shell-v2-*.js"):
        shutil.copyfile(js, OUT / "js" / js.name)
    # Шрифты (@font-face в прототипе ссылается на ./fonts/, в собранном
    # базовом CSS — на ../fonts/). Иммутабельный
    # кэш на проде держится по имени файла — при замене файла переименовать.
    for font in sorted(MOCKUPS.glob("fonts/*.woff2")):
        shutil.copyfile(font, OUT / "fonts" / font.name)

    body = html

    # 3. Фин-скрипт прототипа (inline) → модуль js/shell-v2-fin.js
    fin_start = body.find("<script>\n(function () {\n    'use strict';\n    const root = document.getElementById('view-fin');")
    assert fin_start >= 0, "не найден inline-скрипт финансов"  # noqa: S101
    fin_end = body.index("</script>", fin_start) + len("</script>")
    fin_js = body[fin_start + len("<script>"):fin_end - len("</script>")].strip()
    (OUT / "js" / "shell-v2-fin.js").write_text(fin_js + "\n", encoding="utf-8")
    body = body[:fin_start] + body[fin_end:]

    # 3a. index.html: пути, вынос стилей, boot вместо демо-скриптов, оверлей входа
    # Синхронный внешний head.js выполняется до CSS и первой отрисовки: строгий
    # CSP не требует nonce, а тема всё равно восстанавливается без светлого мигания.
    body = body.replace(
        style_block,
        '<script src="js/v2/head.js"></script>\n'
        '<link rel="stylesheet" href="css/shell-v2-base.css">',
    )
    assert style_block not in body, "inline-стили не вынесены из site-v2/index.html"  # noqa: S101
    for src in sorted(MOCKUPS.glob("shell-v2-*.css")):
        body = body.replace(f'<link rel="stylesheet" href="./{src.name}">', f'<link rel="stylesheet" href="css/{src.name}">')
    # Этап 4 (аудит 2026-09-30): подсказок загрузки модулей в разметке больше
    # нет. Раньше здесь стоял гейт «ссылка обязана быть», и сборщик дописывал к
    # ней префикс js/ — то есть пять preload и два prefetch выставлялись прямо в
    # index.html и начинали качать ~106 КБ gzip кода приложения ещё на экране
    # входа. Теперь их ставит загрузчик (hintAssets в v2-boot-template.js) уже
    # после входа: та же расстановка приоритетов, но по счёту вошедшего.
    #
    # Гейт перевернут: раньше он защищал от СИТУАЦИИ «модуль забыли объявить»,
    # и пропуск был бы тихим. Теперь защищать надо от обратного — от возврата
    # подсказок в разметку, где они снова станут платежом экрана входа. Поэтому
    # утверждение отрицательное: любая такая ссылка в собранном index.html —
    # это регресс, и сборка должна на нём остановиться.
    for mod, rel in (("select", "preload"), ("payment", "preload"),
                     ("board", "preload"), ("management", "prefetch"),
                     ("fin", "preload"), ("insights", "prefetch"),
                     ("navigation", "preload")):
        stray = f'<link rel="{rel}" as="script" href="js/shell-v2-{mod}.js">'
        stray_draft = f'<link rel="{rel}" as="script" href="./shell-v2-{mod}.js">'
        assert stray not in body, (  # noqa: S101
            "подсказка загрузки вернулась в разметку — экрану входа снова "
            "достанется ~106 КБ gzip: %s" % mod
        )
        assert stray_draft not in body, (  # noqa: S101
            "в прототипе осталась подсказка загрузки %s — убери её, её ставит "
            "загрузчик" % mod
        )
    for old, new in HTML_TRANSFORMS:
        assert old in body, "не найден фрагмент: " + old[:60]  # noqa: S101
        body = body.replace(old, new)
    body = re.sub(r'<script src="\./shell-v2-[^"]*" defer></script>\n?', '', body)
    body = body.replace('<title>Доска сделок — Свет в доме · Предпросмотр</title>',
                        '<title>Свет в доме · CRM v2</title>')
    body = body.replace('<html lang="ru" data-theme="light">', '<html lang="ru" data-theme="light">\n<!-- Сгенерировано tools/build_site_v2.py из tools/mockups — не править вручную -->')
    (OUT / "index.html").write_text(body, encoding="utf-8")

    # 4. Инициализация темы, адаптер и загрузчик
    (OUT / "js" / "v2" / "head.js").write_text(HEAD_JS, encoding="utf-8")
    (OUT / "js" / "v2" / "api.js").write_text(API_JS, encoding="utf-8")
    (OUT / "js" / "v2" / "boot.js").write_text(BOOT_JS, encoding="utf-8")

    # 4a. Кэш-штампы: без них браузер держал старый boot/fin после деплоя,
    # и правки «не применялись» (жалоба 18.09 «галочки не совпадают»).
    # Один штамп на сборку: подставляется в статику index.html и в
    # динамические загрузки boot.js (APP_SCRIPTS/DEMO_SCRIPTS).
    import hashlib
    # Штамп — это кэш-метка, а не криптография: usedforsecurity=False
    # отключает предупреждение Bandit (B324) о SHA1, digest не меняется.
    ver = hashlib.sha1(usedforsecurity=False)
    for f in sorted((OUT / "js").rglob("*.js")) + sorted((OUT / "css").glob("*.css")):
        ver.update(f.read_bytes())
    stamp = ver.hexdigest()[:10]

    # 4b. Service worker: офлайн-оболочка (слой скорости из CRM Call).
    # Список оболочки собирается по фактическим файлам сборки — иначе
    # офлайн не соберётся (проверяет tools/check_sw_shell.py).
    sw_source = (MOCKUPS / "sw.js").read_text(encoding="utf-8")
    shell = ["./"]
    for css in sorted((OUT / "css").glob("*.css")):
        shell.append("./css/%s?v=%s" % (css.name, stamp))
    for js in sorted((OUT / "js").rglob("*.js")):
        shell.append("./js/%s?v=%s" % (js.relative_to(OUT / "js").as_posix(), stamp))
    for font in sorted((OUT / "fonts").glob("*.woff2")):
        shell.append("./fonts/%s" % font.name)
    sw_text = (
        sw_source
        .replace("__CACHE_NAME__", "crm-v2-shell-" + stamp)
        .replace("__SHELL__", json.dumps(shell, ensure_ascii=False, indent=4))
    )
    assert "__CACHE_NAME__" not in sw_text and "__SHELL__" not in sw_text
    (OUT / "sw.js").write_text(sw_text, encoding="utf-8")

    # Штамп проставляется в index.html и во все динамические загрузки boot.js.
    # head.js берёт его из собственного URL, поэтому в документе нет inline-кода.

    def _stamp(m):
        return f'{m.group(1)}{m.group(2)}?v={stamp}{m.group(4)}'

    body = re.sub(r'((?:href|src)=")((?:css|js)/[^"?]+)(\?v=[a-f0-9]+)?(")', _stamp, body)
    (OUT / "index.html").write_text(body, encoding="utf-8")

    # 5. README для каталога
    (OUT / "README.md").write_text(
        "# site-v2 — новый фронтенд (генерируется)\n\n"
        "Собирается из прототипа `tools/mockups` командой:\n\n"
        "    python3 tools/build_site_v2.py\n\n"
        "Вручную не править: правки делаются в прототипе или в "
        "`tools/build_site_v2.py` (встроенные api.js/boot.js), затем пересборка.\n\n"
        "Режимы: по умолчанию — CRM API (вход по учётке CRM); `?demo=1` — демо-данные.\n",
        encoding="utf-8")

    print(f"site-v2 собран: {OUT}")
    for f in sorted(OUT.rglob('*')):
        if f.is_file():
            print(' ', f.relative_to(OUT))

if __name__ == "__main__":
    main()
