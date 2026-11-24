"""
Лента уведомлений: чтение, отметка прочитанным, синхронизация просрочек.

sync-overdue вызывается внешним cron'ом (заголовок X-Cron-Token, как
/email-parser/sync-all) и создаёт уведомления о просрочках:
- task_overdue  — задачи с прошедшим сроком, не выполненные;
- card_overdue  — сделки с истёкшим due_date, не закрытые;
- card_payment  — сделки с истёкшим payment_due_date и не оплаченные.

Защита от дублей: для пары (получатель, entity) уже есть НЕПРОЧИТАННОЕ
уведомление того же типа — новое не создаётся. Повторная просрочка после
прочтения старого снова уведомит.
"""
import contextlib
import logging
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import or_
from sqlalchemy.orm import Session

import models
import schemas
from auth import get_current_user, require_cron_token
from database import get_db
from notify import notify
from tenant_policy import tenant_query

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/notifications",
    tags=["Уведомления"],
    dependencies=[Depends(get_current_user)],
)

LIST_LIMIT = 30
# FIX 2026-08-29: фактический статус закрытия сделки — «Закрыто»
# (см. payments_router / writeoffs_router). Прежний дефолт («Выполнено»,
# «Закрыта») не совпадал ни с одним реальным статусом, и закрытые сделки
# продолжали получать уведомления о просрочке.
# FIX 2026-09-06 (фидбек): «На списание» — сделка фактически выписана,
# её дата окончания больше не генерирует «Просрочена сделка». Вопросы
# оплат отслеживаются отдельно по payment_due_date (блок 3 в sync_overdue).
DEFAULT_OPEN_STATUSES = ("На списание", "Закрыто")


@router.get("", response_model=schemas.NotificationsListResponse)
def list_notifications(unread_only: bool = False, limit: int = LIST_LIMIT,
                       db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    try:
        base = tenant_query(db, models.Notification, current_user).filter(
            models.Notification.user_id == current_user.id
        )
        unread_count = base.filter(models.Notification.is_read == False).count()
        query = base
        if unread_only:
            query = query.filter(models.Notification.is_read == False)
        items = (query.order_by(models.Notification.created_at.desc(), models.Notification.id.desc())
                 .limit(max(1, min(limit or LIST_LIMIT, 100))).all())
        return {
            "unread_count": unread_count,
            "items": [
                {"id": n.id, "type": n.type, "title": n.title, "details": n.details,
                 "entity_type": n.entity_type, "entity_id": n.entity_id,
                 "is_read": bool(n.is_read), "created_at": n.created_at}
                for n in items
            ],
        }
    finally:
        db.close()


@router.post("/read")
def mark_read(data: schemas.NotificationReadRequest, db: Session = Depends(get_db),
              current_user: models.User = Depends(get_current_user)):
    """Отметить прочитанными конкретные ids или всё (если ids пуст)."""
    try:
        query = (tenant_query(db, models.Notification, current_user)
                 .filter(models.Notification.user_id == current_user.id,
                         models.Notification.is_read == False))
        if data.ids:
            query = query.filter(models.Notification.id.in_(data.ids))
        rows = query.all()
        now = datetime.now(timezone.utc)
        for n in rows:
            n.is_read = True
            n.read_at = now
        db.commit()
        return {"marked": len(rows)}
    finally:
        db.close()


@router.delete("/{notification_id}")
def delete_notification(notification_id: int, db: Session = Depends(get_db),
                        current_user: models.User = Depends(get_current_user)):
    try:
        n = (tenant_query(db, models.Notification, current_user)
             .filter(models.Notification.id == notification_id,
                     models.Notification.user_id == current_user.id).first())
        if not n:
            raise HTTPException(status_code=404, detail="Уведомление не найдено")
        db.delete(n)
        db.commit()
        return {"ok": True}
    finally:
        db.close()


# --- Синхронизация просрочек (внешний cron, без пользовательской авторизации) ---

cron_router = APIRouter(prefix="/notifications", tags=["Уведомления"])


def _done_status_names(session):
    """Статусы сделок, считающиеся закрытыми (без «Просрочена сделка»).

    FIX 2026-08-29: поле DealStatus.is_done не существует в модели — прежняя
    проверка getattr() всегда возвращала пустое множество и подставляла
    неверный дефолт. Справочник статусов не хранит признак «закрыта», поэтому
    закрытым считается только явный статус «Закрыто» (DEFAULT_OPEN_STATUSES).
    FIX 2026-09-06: добавлен «На списание» — сделка фактически выписана;
    по ней могут оставаться только вопросы оплат (отдельный блок ниже).
    """
    return set(DEFAULT_OPEN_STATUSES)


@cron_router.post("/sync-overdue", dependencies=[Depends(require_cron_token)])
def sync_overdue(db: Session = Depends(get_db)):
    """Пробегает по основной базе, создаёт уведомления о просрочках.

    Уведомления адресуются конкретным пользователям, поэтому получатели
    сверяются с таблицей пользователей этой базы.
    """
    created_total = 0
    errors_total = 0
    first_error = None
    notif_purged = 0
    versions_purged = 0
    # Ключ дня берём из UTC-времени, а не из date.today(). Локальная дата
    # сервера (Europe/Minsk, UTC+3) расходится с UTC, и это ломало две вещи:
    # 1) day_key уходит в детали уведомления как ключ дедупликации — сутки
    #    переключались бы в 21:00 UTC и просрочка получила бы повторное
    #    уведомление на три часа раньше;
    # 2) day_key сравнивается строкой с Card.due_date/payment_due_date в
    #    фильтрах ниже — сделки, ещё не просроченные по UTC, попадали бы
    #    в выборку вечером.
    now = datetime.now(timezone.utc)
    day_key = now.date().isoformat()

    def _notify(db, recipients, **kwargs):
        """Вызвать notify и учесть отказ записи в счётчиках ответа.

        FIX 2026-09-26: раньше возвращаемое число молчало об откате commit'а
        внутри notify — рассылка могла целиком не записаться, а cron видел
        обычный 200 с created: 0.
        """
        nonlocal created_total, errors_total, first_error
        result = notify(db, recipients, **kwargs)
        created_total += int(result)
        if result.failed:
            errors_total += 1
            if first_error is None:
                first_error = result.error
        return int(result)

    # 0. Просроченные задачи — задачи живут в ОСНОВНОЙ базе, один проход.
    overdue_tasks = (db.query(models.Task)
                     .filter(models.Task.status != "done",
                             models.Task.due_date != None,
                             models.Task.due_date < now).all())
    for t in overdue_tasks:
        recipients = [r for r in {t.assignee_id, t.creator_id} if r]
        _notify(db, recipients, type="task_overdue",
                title=f"Просрочена задача: {t.title}",
                details=day_key,
                entity_type="task", entity_id=t.id, dedupe=True)

    session = db
    # Пользователи базы — только им пишем.
    base_users = {u.id for u in session.query(models.User).all()}
    try:
        done_statuses = _done_status_names(session)

        # 2. Просроченные сделки (истёк due_date)
        cards_overdue = (session.query(models.Card)
                         .filter(models.Card.is_deleted == False,
                                 models.Card.due_date != None,
                                 models.Card.due_date < day_key)
                         .all())
        cards_overdue = [c for c in cards_overdue if c.status not in done_statuses]
        for c in cards_overdue:
            if c.owner_id not in base_users:
                continue
            _notify(db, [c.owner_id], type="card_overdue",
                    title=f"Просрочена сделка: {c.title}",
                    details=day_key,
                    entity_type="card", entity_id=c.id, dedupe=True)

        # 3. Просроченные оплаты (истёк payment_due_date)
        # FIX (2026-11-24): payment_status IS NULL — это тоже «не оплачено».
        # Раньше условие notin_("Оплачен", "Оплачено") отсекало и NULL, а в
        # прод-схеме колонка payment_status nullable (DEFAULT в ORM есть, но
        # сырой INSERT/ALTER мог оставить NULL) — такая сделка с истёкшим
        # payment_due_date молча не попадала в просроченные оплаты.
        pay_overdue = (session.query(models.Card)
                       .filter(models.Card.is_deleted == False,
                               models.Card.payment_due_date != None,
                               models.Card.payment_due_date < day_key,
                               or_(models.Card.payment_status.is_(None),
                                   models.Card.payment_status.notin_(["Оплачен", "Оплачено"])))
                       .all())
        for c in pay_overdue:
            if c.owner_id not in base_users:
                continue
            _notify(db, [c.owner_id], type="card_payment",
                    title=f"Истёк срок оплаты: {c.title}",
                    details=day_key,
                    entity_type="card", entity_id=c.id, dedupe=True)
    except Exception as exc:
        # FIX 2026-09-26: сбой рассылки больше не проходит молча. Раньше
        # здесь был голый rollback, наружу уходил 200 с created: 0, и
        # оператор не видел, что просрочки не разослались.
        errors_total += 1
        if first_error is None:
            first_error = str(exc) or exc.__class__.__name__
        logger.exception("Синхронизация просрочек прервана на %s", type(exc).__name__)
        with contextlib.suppress(Exception):
            session.rollback()
    finally:
        # Ретенция: чистим прочитанные уведомления старше 30 дней и версии
        # записей старше 180 дней (оставляем по 20 последних на запись).
        cutoff_read = datetime.now(timezone.utc) - timedelta(days=30)
        notif_purged += (session.query(models.Notification)
                         .filter(models.Notification.is_read == True,
                                 models.Notification.read_at < cutoff_read)
                         .delete(synchronize_session=False))
        # FIX 2026-09-30 (аудит, С-10): версии больше не тянутся в память целиком.
        #
        # Раньше здесь стояло .all() по ВСЕМ старым RecordVersion — то есть
        # объём памяти рос вместе с историей изменений, а не с размером ответа.
        # Задание живёт на боевой базе и выполняется по расписанию, поэтому
        # это не разовый запуск, а повторяющийся: в какой-то момент процесс
        # начинает упираться в память, и чистка не проходит — то есть ровно
        # тогда, когда она нужна.
        #
        # Страница — только (table_name, record_id, id): тяжёлые поля записи
        # не читаются вообще, ведь нужно лишь решить, какие id лишние.
        # Ключи идут по индексу (table_name, record_id, version), поэтому
        # страницы идут подряд, и LIMIT/OFFSET не сканируют таблицу заново.
        # OFFSET здесь безопасен именно потому, что выборка и удаление идут
        # в одной сессии и страницы обрабатываются по порядку: удалённые строки
        # выпадают из выборки, и следующая страница продолжает с того же места.
        cutoff_versions = datetime.now(timezone.utc) - timedelta(days=180)
        version_query = (session.query(models.RecordVersion.table_name,
                                       models.RecordVersion.record_id,
                                       models.RecordVersion.id)
                         .filter(models.RecordVersion.changed_at < cutoff_versions)
                         .order_by(models.RecordVersion.table_name,
                                   models.RecordVersion.record_id,
                                   models.RecordVersion.version.desc()))
        per_record = {}
        ids_to_delete = []
        offset = 0
        page_size = 500
        while True:
            page = version_query.offset(offset).limit(page_size).all()
            if not page:
                break
            for table_name, record_id, version_id in page:
                key = (table_name, record_id)
                per_record[key] = per_record.get(key, 0) + 1
                if per_record[key] > 20:
                    ids_to_delete.append(version_id)
            offset += page_size
            # Порция за порцией удаляем: без этого ids_to_delete рос бы так же,
            # как рос список страниц, и правка сняла бы только половину проблемы.
            if ids_to_delete:
                session.query(models.RecordVersion).filter(
                    models.RecordVersion.id.in_(ids_to_delete)).delete(
                        synchronize_session=False)
                versions_purged += len(ids_to_delete)
                ids_to_delete = []
        session.commit()

    return {
        "created": created_total,
        # FIX 2026-09-26: счётчик отказов. created: 0 больше не читается как
        # «просрочек нет» — при errors > 0 рассылка упала, и cron/оператор
        # это видят.
        "errors": errors_total,
        "error": first_error,
        "notifications_purged": notif_purged,
        "versions_purged": versions_purged,
    }
