"""Watchdog: почта синхронизируется, пока приложение живо.

Прод-баг 24.11.2026: `pm2 jlist` печатает служебный баннер в stdout перед
JSON, из-за чего разбор в watchdog падал, CRM считалась упавшей, а условие
«pm2 говорит online» глушило вызов POST /email-parser/sync-all. С 19.11 письма
в канбан не приходили четыре дня.

Проверяем здесь три вещи:
  * разбор `pm2 jlist` переживает баннер (и печатает статус процесса);
  * синк почты НЕ зависит от статуса pm2 — он запускается по health/live и
    health/ready, то есть по живости приложения;
  * конфиг PM2 лежит под именем ecosystem.config.cjs: CommonJS по определению,
    независимо от package.json рядом (на проде там "type": "module", и
    ecosystem.config.js переставал грузиться — pm2 не мог поднять приложение).
"""
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WATCHDOG = ROOT / "server_snapshot" / "scripts" / "watchdog_crm.sh"

# Баннер pm2 «In-memory PM2 is out-of-date» + валидный JSON.
PM2_OUTPUT = """>>>> In-memory PM2 is out-of-date, do:
>>>> $ pm2 update
In memory PM2 version: 7.0.1
Local PM2 version: 7.0.3

[{"name": "crm", "pm2_env": {"status": "online"}}]
"""


def _pm2_status_snippet(watchdog: str) -> str:
    """Код разбора pm2 jlist из watchdog (между function pm2_status и '}')."""
    start = watchdog.index("pm2_status() {")
    end = watchdog.index("\n}", start)
    body = watchdog[start:end]
    match = re.search(r"python3 -c \"(.*?)\"", body, re.S)
    assert match, "в watchdog не найден разбор pm2 jlist"
    return match.group(1)


def test_pm2_status_parser_survives_pm2_banner():
    """Баннер pm2 перед JSON не должен превращать статус в «stopped»."""
    snippet = _pm2_status_snippet(WATCHDOG.read_text(encoding="utf-8"))
    result = subprocess.run(
        ["python3", "-c", snippet],
        input=PM2_OUTPUT, text=True, capture_output=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "online", (
        f"статус процесса разобран как {result.stdout.strip()!r}"
    )


def test_pm2_status_parser_reports_stopped_when_process_absent():
    """Процесса нет — честный «stopped», а не падение разбора."""
    snippet = _pm2_status_snippet(WATCHDOG.read_text(encoding="utf-8"))
    result = subprocess.run(
        ["python3", "-c", snippet],
        input='[{"name": "other", "pm2_env": {"status": "online"}}]\n',
        text=True, capture_output=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "stopped"


def test_email_sync_does_not_depend_on_pm2_status():
    """Условие синка почты — живость приложения, а не мнение pm2."""
    watchdog = WATCHDOG.read_text(encoding="utf-8")
    sync_at = watchdog.index("/email-parser/sync-all")
    # Ближайшее условие перед вызовом синка не должно требовать PM2_STATUS.
    before = watchdog[:sync_at]
    condition = before[before.rindex("\nif "):]
    assert "PM2_STATUS" not in condition, (
        "синк почты снова привязан к статусу pm2: " + condition.strip()
    )
    assert '"$LIVE_CODE" = "200"' in condition and '"$READY_CODE" = "200"' in condition


def test_pm2_config_is_commonjs_regardless_of_package_json():
    """Конфиг PM2 — .cjs: CommonJS независимо от package.json рядом."""
    app_dir = ROOT / "server_snapshot"
    assert (app_dir / "ecosystem.config.cjs").exists(), "нет ecosystem.config.cjs"
    assert not (app_dir / "ecosystem.config.js").exists(), (
        "ecosystem.config.js не должен оставаться: рядом лежит package.json "
        "с type=module, и pm2 грузил конфиг как ES-модуль"
    )
    config = (app_dir / "ecosystem.config.cjs").read_text(encoding="utf-8")
    assert "module.exports" in config


def test_watchdog_starts_pm2_with_cjs_config():
    """Watchdog поднимает приложение тем конфигом, который не ломается об ESM."""
    watchdog = WATCHDOG.read_text(encoding="utf-8")
    assert "pm2 start ecosystem.config.cjs" in watchdog
    assert "pm2 start ecosystem.config.js" not in watchdog
