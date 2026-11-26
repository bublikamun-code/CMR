#!/bin/bash
# Проверка синтаксиса всех JS-файлов проекта.
# Сборки в проекте нет, поэтому опечатка в скрипте обнаруживается только
# в браузере у пользователя. Этот скрипт ловит её до выкладки.
#
# Изначально использовался JavaScriptCore из macOS — Node.js на машине не был
# установлен. Теперь:
#   1) путь к JSC можно переопределить переменной CRM_JSC (как в scripts/check.sh);
#   2) если JSC недоступен, но есть node — проверка идёт через `node --check`.
# Это нужно, чтобы `tools/deploy.sh front` (который зовёт этот скрипт) работал
# и на Linux-хосте, где macOS-JavaScriptCore нет.

set -u

JSC="${CRM_JSC:-/System/Library/Frameworks/JavaScriptCore.framework/Versions/Current/Helpers/jsc}"
SITE="$(cd "$(dirname "$0")/../site" && pwd)"

if [ ! -x "$JSC" ]; then
    if command -v node >/dev/null 2>&1; then
        JSC=""
    else
        echo "Не найден JavaScriptCore: $JSC" >&2
        exit 2
    fi
fi

failed=0
for f in "$SITE"/js/*.js; do
    name="js/$(basename "$f")"
    if [ -n "$JSC" ]; then
        result=$("$JSC" -e "try{new Function(readFile('$f'));print('OK')}catch(e){print('FAIL: '+e.message)}" 2>&1)
    else
        if result=$(node --check "$f" 2>&1); then
            result="OK"
        else
            result="FAIL: $(echo "$result" | head -3 | tr '\n' ' ')"
        fi
    fi
    case "$result" in
        OK) ;;
        *) echo "$name -> $result"; failed=1 ;;
    esac
done

if [ "$failed" -eq 0 ]; then
    echo "Синтаксис: все файлы в порядке"
else
    echo "Обнаружены синтаксические ошибки" >&2
fi
exit "$failed"
