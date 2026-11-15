"""SSE-поток изменений данных: push вместо F5.

Жалоба 04.11: «изменения появляются только после обновления страницы у
других пользователей». Приложение было чисто запрос-ответным: ни поллинга
данных, ни пуша. Механика перезагрузки без F5 на клиенте уже есть
(KBData.reload() → kb:reloaded → доска перерисовывается, открытый дровер
не ломается) — не хватало только серверного триггера.

GET /events — Server-Sent Events для вошедшего пользователя. Пока соединение
открыто, раз в POLL_INTERVAL_SECONDS читаем PRAGMA data_version tenant-БД:
счётчик меняется при любой записи ЛЮБЫМ соединением, включая второй
uvicorn-воркер прода и прямые записи из скриптов обслуживания. Изменился —
шлём событие change, клиент debounce-ом перечитывает данные.

Почему PRAGMA data_version, а не таблица-счётчик: не нужно трогать десятки
роутеров и схему; значение живёт в файле БД и видно всем процессам, которые
его открыли. Пустой тик почти бесплатен — чтение заголовка файла.

Соединение с БД — ВНЕ пула приложения (P2-2, FIX-PLAN-2026-11-15.md).
Счётчик data_version имеет смысл только в рамках одного соединения: новое
соединение стартует с текущего значения и разницы не покажет, поэтому
соединение должно жить весь поток. Но брать его из пула SQLAlchemy нельзя:
пул приложения — 10+10 соединений на воркер, а engine.connect() из
async-генератора блокирует event loop воркера на все pool_timeout=120 секунд,
когда пул исчерпан (21 вкладка на воркер — и все запросы к нему встают).
Поэтому поток открывает отдельное raw-соединение sqlite3 прямо к файлу БД
(путь берётся из database.engine.url.database) — ни одного соединения пула
приложения поток не занимает, сколько бы вкладок ни висело. Прагма читается
в отдельном потоке (asyncio.to_thread), чтобы даже ожидание busy не держало
event loop.

Событие change не несёт деталей (какая сущность поменялась): клиент
перечитывает видимое целиком. Для команды из нескольких человек это дёшево;
адресные инвалидации можно добавить поверх, когда появится реальная нагрузка.
"""
import asyncio
import logging
import os
import sqlite3
import time

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

import auth
import database
import models

logger = logging.getLogger(__name__)

router = APIRouter(tags=["События"])

POLL_INTERVAL_SECONDS = 1.0
HEARTBEAT_SECONDS = 15.0
# Поток конечен: EventSource на клиенте сам пере-подключится. Лимит защищает
# от накопления ресурсов (соединения, таймеры) при забытых вкладках.
MAX_STREAM_SECONDS = 600.0


def read_data_version(connection) -> int:
    """PRAGMA data_version — меняется при записи из любого ДРУГОГО соединения.

    Счётчик корректно сравнивать только в рамках одного соединения: собственные
    записи соединение в своём счётчике не видит, а новое соединение
    инициализируется уже текущим значением и разницы не покажет. Поэтому
    поток держит одно выделенное соединение на всю жизнь.

    Соединение бывает двух видов, поэтому функция работает с обоими: у
    SQLAlchemy-соединения есть exec_driver_sql, у raw sqlite3 — execute.
    """
    if hasattr(connection, "exec_driver_sql"):
        return int(connection.exec_driver_sql("PRAGMA data_version").scalar())
    return int(connection.execute("PRAGMA data_version").fetchone()[0])


def _db_file_path(engine) -> str | None:
    """Путь к файлу БД, если движок — файловая SQLite."""
    try:
        url = engine.url
        if not url.drivername.startswith("sqlite"):
            return None
        path = url.database
    except Exception:
        logger.exception("events: не удалось определить путь к БД")
        return None
    if not path or path == ":memory:":
        return None
    return path


def _open_reader(engine):
    """Соединение для чтения data_version — ВНЕ пула приложения.

    Основной путь — raw sqlite3 прямо к файлу БД: пул SQLAlchemy приложения
    не расходуется вообще, поэтому потоки не могут его исчерпать.

    Запасной путь (файл БД не найден или не открылся) — отдельный engine с
    NullPool: соединение тоже не из пула приложения, pool_size приложения
    при этом не затрагивается.

    Возвращает пару (connection, close): close обязательно вызывается при
    закрытии потока.
    """
    path = _db_file_path(engine)
    if path and os.path.exists(path):
        conn = None
        try:
            conn = sqlite3.connect(path, check_same_thread=False)
            # В WAL читатель не ждёт писателя; небольшой busy_timeout — страховка
            # на случай, если файл окажется в rollback-journal режиме.
            conn.execute("PRAGMA busy_timeout=1000").close()
            return conn, conn.close
        except Exception:
            logger.exception("events: не удалось открыть соединение с %s", path)
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    fallback = create_engine(engine.url, poolclass=NullPool)
    conn = fallback.connect()

    def _close():
        conn.close()
        fallback.dispose()

    return conn, _close


def _engine_for(current_user: models.User):
    # Следим за ОСНОВНОЙ БД: весь рабочий домен (карточки, клиенты, платежи…)
    # живёт в crm_app.db и пишется роутерами через get_db (kanban_router и
    # прочие — Depends(get_db)). Per-tenant файлы tenants/crm_N.db — отдельная
    # механика, интерфейсные правки в них не идут, их data_version молчал бы.
    return database.engine


@router.get("/events")
async def events(request: Request, current_user: models.User = Depends(auth.get_current_user)):
    """Живой поток событий изменения данных текущего tenant."""
    engine = _engine_for(current_user)

    async def stream():
        # Приветствие: клиент понимает, что соединение установлено и прокси
        # не буферизует поток.
        yield "event: hello\ndata: ok\n\n"
        # Выделенное соединение на всю жизнь потока (см. read_data_version):
        # любые записи из других соединений/воркеров двигают его счётчик.
        # Соединение открыто ВНЕ пула приложения, поэтому открытые потоки
        # не расходуют пул и не блокируют обычные запросы.
        try:
            reader, close_reader = await asyncio.to_thread(_open_reader, engine)
        except Exception:
            logger.exception("events: не удалось открыть соединение с БД")
            return
        try:
            version = await asyncio.to_thread(read_data_version, reader)
            logger.info("events: поток открыт, версия %s", version)
            started = time.monotonic()
            last_activity = started
            while True:
                if await request.is_disconnected():
                    return
                await asyncio.sleep(POLL_INTERVAL_SECONDS)
                now = time.monotonic()
                if now - started > MAX_STREAM_SECONDS:
                    # Вежливое завершение: браузер сразу откроет соединение заново.
                    yield "event: bye\ndata: reconnect\n\n"
                    return
                try:
                    current = await asyncio.to_thread(read_data_version, reader)
                except Exception:
                    # Переходящий сбой (busy, диск) не должен рвать поток: пропускаем
                    # тик, следующая итерация повторит чтение.
                    logger.exception("events: не удалось прочитать data_version")
                    continue
                if current != version:
                    version = current
                    last_activity = now
                    logger.info("events: изменение данных -> событие change (v%s)", current)
                    yield f'event: change\ndata: {{"version": {current}}}\n\n'
                    continue
                if now - last_activity >= HEARTBEAT_SECONDS:
                    last_activity = now
                    # Комментарий SSE: прокси и клиенты его игнорируют, но соединение
                    # остаётся живым (proxy_read_timeout не сработает).
                    yield ": heartbeat\n\n"
        finally:
            close_reader()

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            # Подстраховка для прокси: nginx гасит буферизацию по этому заголовку.
            "X-Accel-Buffering": "no",
        },
    )
