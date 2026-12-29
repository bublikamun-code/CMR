#!/usr/bin/env python3
"""Сброс БД стенда аудита v2 на свежую копию боевой базы.

Зачем
----
Стенды аудита — копии боевой БД, и заходы оставляют на них следы: засеянные
комментарии, выписанные накладные, закрытые сделки, созданные учётки. Гейт
должен идти на одинаковых данных на всех стендах, поэтому перед волной копия
пересоздаётся заново.

Как
---
`VACUUM INTO` пишет новый файл целиком (без WAL) — копия получается
согласованной, даже если исходная база пишется прямо сейчас. Старый файл
подменяется `os.replace` (перезапись без удаления), служебные `-wal` и `-shm`
убираются.

ВАЖНО: после сброса стенд обязательно перезапустить. Подмена файла не видна
уже запущенному процессу — он держит старый inode и продолжит отдавать
прежние данные. Порядок: сброс → старт → `tools/v2_stand_prepare.py` →
`tools/v2_stand_check.py` → прогон.

    python3 tools/v2_stand_reset.py /tmp/stand_r1 [/tmp/stand_for_audit.db]
"""
import os
import sqlite3
import sys

DEST_DIR = sys.argv[1] if len(sys.argv) > 1 else "/tmp/stand_r1"
SRC = sys.argv[2] if len(sys.argv) > 2 else "/tmp/stand_for_audit.db"

if not os.path.exists(SRC):
    raise SystemExit("нет источника: %s" % SRC)

os.makedirs(DEST_DIR, exist_ok=True)
tmp = os.path.join(DEST_DIR, "crm_app.new.db")
if os.path.exists(tmp):
    os.remove(tmp)
con = sqlite3.connect(SRC)
con.execute("VACUUM INTO ?", (tmp,))
con.close()
os.replace(tmp, os.path.join(DEST_DIR, "crm_app.db"))
for suffix in ("-wal", "-shm"):
    p = os.path.join(DEST_DIR, "crm_app.db" + suffix)
    if os.path.exists(p):
        os.remove(p)
print("%s: БД обновлена из %s" % (DEST_DIR, SRC))
