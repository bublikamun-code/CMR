#!/usr/bin/env python3
"""Проверка стенда аудита v2: вход стендовой учёткой и НЕПУСТАЯ панель уведомлений.

Зачем
-----
Стенд может быть внешне живым и при этом измерять не то:

  * он держит старый файл БД (подмена файла не видна запущенному процессу —
    он работает со старым inode), и тогда на экране не тот набор данных;
  * панель уведомлений пуста, потому что уведомления фильтруются по текущему
    пользователю (`routers/notifications_router.py:52`), а у стендовой учётки
    их нет;
  * `GET /notifications` отдаёт 500 (запись без `created_at` роняет ответ, а
    `created_at` не имеет DEFAULT на уровне БД) — панель просто не рисуется.

Во всех трёх случаях прогон молча меряет несуществующий экран и даёт «чистый»
отчёт. Поэтому проверка обязательна ПЕРЕД прогоном.

    python3 tools/v2_stand_check.py http://127.0.0.1:8281

Код выхода: 0 — стенд готов, 1 — стенд не годится.
"""
import argparse
import json
import sys
import urllib.error
import urllib.request

DEFAULT_USER = "Admin"
DEFAULT_PASS = "stand-pass-1"


def post_login(base, user, password):
    data = ("username=%s&password=%s" % (user, password)).encode()
    req = urllib.request.Request(
        base + "/auth/login", data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode())


def get_json(base, path, token):
    req = urllib.request.Request(base + path,
                                 headers={"Authorization": "Bearer " + token})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode())


def count_notifications(payload):
    if isinstance(payload, list):
        return len(payload)
    if isinstance(payload, dict):
        for key in ("notifications", "items"):
            if isinstance(payload.get(key), list):
                return len(payload[key])
    return -1


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base", default="http://127.0.0.1:8281",
                    help="база стенда (без /v2)")
    ap.add_argument("--user", default=DEFAULT_USER)
    ap.add_argument("--pass", dest="pw", default=DEFAULT_PASS)
    args = ap.parse_args()
    base = args.base.rstrip("/")

    try:
        auth = post_login(base, args.user, args.pw)
    except Exception as exc:
        print("стенд %s: вход не удался: %s" % (base, exc))
        return 1
    token = auth.get("access_token") or auth.get("token")
    if not token:
        print("стенд %s: нет токена в ответе: %s" % (base, list(auth)))
        return 1

    try:
        payload = get_json(base, "/notifications", token)
    except urllib.error.HTTPError as exc:
        print("стенд %s: /notifications -> HTTP %s" % (base, exc.code))
        return 1
    except Exception as exc:
        print("стенд %s: /notifications не ответил: %s" % (base, exc))
        return 1

    count = count_notifications(payload)
    print("стенд %s: вход ок, уведомлений %d" % (base, count))
    if count <= 0:
        print("стенд %s: панель уведомлений ПУСТА — прогон будет мерить пустое"
              % base)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
