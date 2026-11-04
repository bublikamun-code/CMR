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

Событие change не несёт деталей (какая сущность поменялась): клиент
перечитывает видимое целиком. Для команды из нескольких человек это дёшево;
адресные инвалидации можно добавить поверх, когда появится реальная нагрузка.
"""
import asyncio
import logging
import time

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse

import auth
import database
import models

logger = logging.getLogger(__name__)

router = APIRouter(tags=["События"])

POLL_INTERVAL_SECONDS = 1.0
HEARTBEAT_SECONDS = 15.0
# Поток конечен: EventSource на клиенте сам пере-подключится. Лимит защищает
# от накопления ресурсов (соединения пула, таймеры) при забытых вкладках.
MAX_STREAM_SECONDS = 600.0


def read_data_version(connection) -> int:
    """PRAGMA data_version — меняется при записи из любого ДРУГОГО соединения.

    Счётчик корректно сравнивать только в рамках одного соединения: собственные
    записи соединение в своём счётчике не видит, а новое соединение
    инициализируется уже текущим значением и разницы не покажет. Поэтому
    поток держит одно выделенное соединение на всю жизнь.
    """
    return int(connection.exec_driver_sql("PRAGMA data_version").scalar())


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
        # Отдельное соединение на всю жизнь потока (см. read_data_version):
        # любые записи из других соединений/воркеров двигают его счётчик.
        # Соединение занято из пула на MAX_STREAM_SECONDS — пул 10+10,
        # открытых вкладок у команды сильно меньше.
        with engine.connect() as conn:
            version = read_data_version(conn)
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
                    current = read_data_version(conn)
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
                if current != version:
                    version = current
                    last_activity = now
                    yield f'event: change\ndata: {{"version": {current}}}\n\n'
                    continue
                if now - last_activity >= HEARTBEAT_SECONDS:
                    last_activity = now
                    # Комментарий SSE: прокси и клиенты его игнорируют, но соединение
                    # остаётся живым (proxy_read_timeout не сработает).
                    yield ": heartbeat\n\n"

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            # Подстраховка для прокси: nginx гасит буферизацию по этому заголовку.
            "X-Accel-Buffering": "no",
        },
    )
