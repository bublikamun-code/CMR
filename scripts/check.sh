#!/bin/bash
# Локальный gate без установки зависимостей и запуска служб.
# Запуск: bash scripts/check.sh
# Python можно переопределить: PYTHON=/absolute/path/to/venv/bin/python bash scripts/check.sh
# Обязательны bash, node, зависимости requirements.txt, pytest и httpx в
# выбранном Python.
set -euo pipefail
# nullglob: в glob'ах вроде tools/*.sh каталог может оказаться пустым (легаси-
# инструменты удалены, .sh там больше нет). Без nullglob bash отдал бы
# несуществующий путь с литералом «*» и этап упал бы с кодом 127.
shopt -s nullglob

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${PYTHON-$ROOT/server_snapshot/.venv/bin/python}"
fail() {
    printf 'Предпосылка не выполнена: %s\n' "$*" >&2
    exit 2
}

# Проверяем всё до запуска проверок; системный Python автоматически не выбираем.
[[ $# -eq 0 ]] || fail 'аргументы не поддерживаются; для выбора Python используйте PYTHON'
for cmd in bash node; do
    command -v "$cmd" >/dev/null 2>&1 || fail "не найден $cmd в PATH"
done
command -v "$PYTHON" >/dev/null 2>&1 || fail "Python недоступен: $PYTHON"
# Относительный override разрешаем до смены рабочей папки.
PYTHON="$("$PYTHON" -c 'import sys; print(sys.executable)')" || fail 'Python не запускается'
[[ -x "$PYTHON" ]] || fail "Python не исполняемый: $PYTHON"
node --version >/dev/null || fail 'node не запускается'
for file in server_snapshot/tests/conftest.py \
            server_snapshot/tools/build_site_v2.py \
            server_snapshot/tools/check_site_v2_fresh.py \
            server_snapshot/tools/check_secret_permissions.py; do
    [[ -f "$ROOT/$file" ]] || fail "нет $file"
done
"$PYTHON" - <<'PY' || fail 'в выбранном Python отсутствуют зависимости (автоустановка отключена)'
import importlib.util
# Список держим вровень с requirements.txt. alembic убран 27.09 (эволюцию схемы
# ведёт migrate.py): требование осталось здесь и роняло preflight на любом venv,
# собранном по requirements.txt, — гейт не проходил ни разу после того коммита.
modules = ('pytest', 'httpx', 'fastapi', 'uvicorn', 'multipart', 'sqlalchemy',
           'jwt', 'passlib', 'bcrypt', 'slowapi', 'cryptography', 'pydantic')
missing = [name for name in modules if importlib.util.find_spec(name) is None]
if missing:
    raise SystemExit('Не найдены модули: ' + ', '.join(missing))
PY

cd "$ROOT"
printf 'Python: %s\n' "$PYTHON"
status=0
# После preflight собираем результаты всех этапов, сохраняя первый код ошибки.
run() {
    local label="$1" code
    shift
    printf '\n== %s ==\n' "$label"
    if "$@"; then
        printf 'OK: %s\n' "$label"
    else
        code=$?
        printf 'FAIL: %s (exit %s)\n' "$label" "$code" >&2
        if [[ $status -eq 0 ]]; then status=$code; fi
    fi
}

# Только обслуживаемые каталоги; скрипты не исполняются, prototype не обходится.
for file in "$ROOT"/scripts/*.sh "$ROOT"/tools/*.sh "$ROOT"/server_snapshot/scripts/*.sh; do
    run "shell syntax: ${file#"$ROOT"/}" bash -n "$file"
done
# site-v2 — генерируемый артефакт (tools/mockups + шаблоны api/boot). В git он
# лежит обычными файлами, поэтому правка источника без пересборки расходится
# молча: deploy.sh v2 пересобирает на месте, а docker-образ и ручная выкладка
# берут устаревший каталог. Гейт собирает эталон во временный каталог и сверяет
# его с артефактом — рабочее дерево не меняется.
run 'Свежесть site-v2 (mockups ↔ артефакт)' \
    "$PYTHON" "$ROOT/server_snapshot/tools/check_site_v2_fresh.py"
run 'Права файлов с секретами (только метаданные)' \
    "$PYTHON" "$ROOT/server_snapshot/tools/check_secret_permissions.py"

# conftest изолирует БД/uploads до импорта main. Дополнительно изолируем cwd,
# временные файлы и ключи: main создаёт относительные каталоги, auth иначе
# читает/создаёт ключи рядом с исходниками. Отдельного импорта приложения нет.
run 'Полный pytest server_snapshot/tests' "$PYTHON" - "$ROOT" <<'PY'
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile

root = Path(sys.argv[1])
with tempfile.TemporaryDirectory(prefix='.check-', dir=root) as work:
    # Приложение монтирует статику по относительному пути (main.py: site-v2),
    # поэтому CWD тестов должен видеть этот каталог. Ссылка ведёт на реальный
    # артефакт репозитория.
    back = root / 'server_snapshot'
    Path(work, 'site-v2').symlink_to(back / 'site-v2')
    env = os.environ.copy()
    env.update(
        PYTHONPATH=str(root / 'server_snapshot'),
        PYTHONDONTWRITEBYTECODE='1',
        PYTEST_DISABLE_PLUGIN_AUTOLOAD='1',
        PYTEST_ADDOPTS='',
        PYTEST_PLUGINS='',
        TMPDIR=work,
        CRM_SECRET_KEY=secrets.token_hex(32),
        CRM_CRON_TOKEN=secrets.token_hex(32),
    )
    result = subprocess.run(
        [sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider',
         str(root / 'server_snapshot' / 'tests')], cwd=work, env=env,
    )
    # Сигнал дочернего процесса тоже означает неуспех gate.
    code = result.returncode if result.returncode >= 0 else 128 - result.returncode
raise SystemExit(code)
PY

printf '\nЛокальный gate завершён: exit %s\n' "$status"
exit "$status"
