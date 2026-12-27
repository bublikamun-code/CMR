"""
Раздел «Задачи»: отдельные поручения с ответственным и сроком.

Хранение: таблица tasks в ОСНОВНОЙ базе. Видимость внутри tenant:
- admin/superadmin видят все задачи tenant (superadmin также сохраняет
  явную глобальную видимость);
- остальные — только назначенные им и созданные ими.

Уведомления пишутся в базу получателя (см. notify.py).
"""
from datetime import datetime, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import or_
from sqlalchemy.orm import Session, selectinload

import models
import schemas
from auth import get_current_user
from database import get_db
from notify import notify
from tenant_policy import assign_tenant, get_tenant_object, tenant_query

router = APIRouter(
    prefix="/tasks",
    tags=["Задачи"],
    dependencies=[Depends(get_current_user)],
)


def _snapshot_title(db: Session, model, obj_id, current_user):
    """Название сделки/клиента: ищем в основной базе.

    Снимок названия хранится в самой задаче (см. migrate_task_snapshots) —
    lookup в основной базе — фолбэк для записей, созданных до миграции.
    """
    if not obj_id:
        return None
    obj = tenant_query(db, model, current_user).filter(model.id == obj_id).first()
    if obj is not None:
        return getattr(obj, "title", None) or getattr(obj, "name", None)
    return None


def _serialize(db: Session, task: models.Task, current_user, usernames: dict | None = None) -> dict:
    def username(uid):
        if not uid:
            return None
        if usernames is not None:
            return usernames.get(uid)
        u = tenant_query(db, models.User, current_user).filter(
            models.User.id == uid
        ).first()
        return u.username if u else None

    # Снимки названий (заполняются при создании/изменении задачи);
    # lookup — фолбэк для записей, созданных до миграции
    card_title = task.card_title_snapshot or _snapshot_title(db, models.Card, task.card_id, current_user)
    client_name = task.client_name_snapshot or _snapshot_title(db, models.Client, task.client_id, current_user)
    checklist = [
        {"id": i.id, "title": i.title, "is_done": bool(i.is_done)}
        for i in sorted(task.checklist_items, key=lambda x: (x.position, x.id))
    ] if task.checklist_items else []
    return {
        "id": task.id,
        "title": task.title,
        "description": task.description,
        "status": task.status,
        "due_date": task.due_date,
        "priority": task.priority or 0,
        "assignee_id": task.assignee_id,
        "creator_id": task.creator_id,
        "card_id": task.card_id,
        "client_id": task.client_id,
        "completed_at": task.completed_at,
        "created_at": task.created_at,
        "assignee_username": username(task.assignee_id),
        "creator_username": username(task.creator_id),
        "card_title": card_title,
        "client_name": client_name,
        "checklist": checklist,
    }


def _get_visible_task_or_404(db: Session, task_id: int, current_user: models.User) -> models.Task:
    query = tenant_query(db, models.Task, current_user).filter(models.Task.id == task_id)
    if current_user.role not in ("admin", "superadmin"):
        query = query.filter(or_(models.Task.assignee_id == current_user.id,
                                 models.Task.creator_id == current_user.id))
    task = query.first()
    if not task:
        raise HTTPException(status_code=404, detail="Задача не найдена")
    return task


@router.get("/assignees", response_model=List[schemas.TaskAssignee])
def list_assignees(db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    """Кому можно поручить задачу — все пользователи системы."""
    return tenant_query(db, models.User, current_user).order_by(
        models.User.username
    ).all()


@router.get("", response_model=List[schemas.TaskResponse])
def list_tasks(my: Optional[int] = None, status: Optional[str] = None,
               q: Optional[str] = None,
               db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    query = tenant_query(db, models.Task, current_user)
    if current_user.role not in ("admin", "superadmin"):
        query = query.filter(or_(models.Task.assignee_id == current_user.id,
                                 models.Task.creator_id == current_user.id))
    if my:
        query = query.filter(models.Task.assignee_id == current_user.id)
    # FIX 2026-12-27 (аудит логики): неизвестный статус молча игнорировался —
    # фильтр «status=закрыта» (опечатка или устаревшее название) возвращал
    # ВСЕ задачи без всякого признака, что фильтр не сработал. Теперь это
    # явный отказ 400 со списком допустимых статусов.
    if status and status not in schemas.TASK_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Неизвестный статус задачи «{status}». Допустимые: "
                + ", ".join(schemas.TASK_STATUSES)
            ),
        )
    if status in schemas.TASK_STATUSES:
        query = query.filter(models.Task.status == status)
    if q:
        like = f"%{q}%"
        query = query.filter(or_(models.Task.title.ilike(like),
                                 models.Task.description.ilike(like)))
    tasks = query.options(
        # FIX 2026-08-30 (N+1): чек-листы грузились лениво на каждую задачу —
        # до 500 отдельных SELECT на один запрос списка.
        selectinload(models.Task.checklist_items)
    ).order_by(models.Task.status.desc(),
               models.Task.due_date.is_(None),
               models.Task.due_date.asc()).limit(500).all()
    # FIX 2026-08-30 (N+1): имена пользователей — одним запросом вместо
    # db.get на каждую задачу.
    usernames = dict(
        tenant_query(db, models.User, current_user)
        .with_entities(models.User.id, models.User.username)
        .all()
    )
    return [_serialize(db, t, current_user, usernames) for t in tasks]


def _validate_link(db: Session, model, obj_id, label: str, current_user):
    """Фикс аудита 10.09: card_id/client_id приходят из формы без проверки.

    Раньше несуществующий id доезжал до FK-констрейнта и превращался в
    глобальный 409 «Дубликат или нарушена связь», а в редком случае
    совпадения чисел с чужой карточкой в снимок названия попадала не та
    сделка. Теперь проверяем существование сразу и честно.
    """
    if not obj_id:
        return
    get_tenant_object(
        db, model, obj_id, current_user, detail=f"{label} не найдена"
    )


def _validate_assignee(db: Session, user_id, current_user):
    """Ответственный обязан существовать — иначе 400, а не 500.

    assignee_id — FK users.id (models.py:410), а PRAGMA foreign_keys=ON
    (database.py:39) превращает несуществующий id в IntegrityError на flush и
    глобальную ошибку вместо внятной причины. Формулировка — как у owner_id в
    card_details_router.update_card: тот же случай (человек выбран в форме, но
    был удалён), тот же код. None не проверяется: он снимает ответственного.
    """
    if not user_id:
        return
    if tenant_query(db, models.User, current_user).filter(
        models.User.id == user_id
    ).first() is None:
        raise HTTPException(status_code=400,
                            detail=f"Пользователь #{user_id} не найден")


@router.post("", response_model=schemas.TaskResponse)
def create_task(data: schemas.TaskCreate, db: Session = Depends(get_db),
                current_user: models.User = Depends(get_current_user)):
    if not data.title or not data.title.strip():
        raise HTTPException(status_code=400, detail="Укажите название задачи")
    if data.status and data.status not in schemas.TASK_STATUSES:
        raise HTTPException(status_code=400, detail="Недопустимый статус")
    _validate_link(db, models.Card, data.card_id, "Сделка", current_user)
    _validate_link(db, models.Client, data.client_id, "Клиент", current_user)
    _validate_assignee(db, data.assignee_id, current_user)

    task = assign_tenant(models.Task(
        title=data.title.strip()[:255],
        description=data.description,
        status=data.status or "todo",
        due_date=data.due_date,
        # дефект 13: priority пришёл в схему; None (явный null в запросе)
        # не должен попадать в колонку — TaskResponse объявляет priority: int
        priority=data.priority if data.priority is not None else 0,
        assignee_id=data.assignee_id,
        creator_id=current_user.id,
        card_id=data.card_id,
        client_id=data.client_id,
        completed_at=datetime.now(timezone.utc) if data.status == "done" else None,
    ), current_user)
    db.add(task)
    # Атомарность (Фаза 4): задача и снимки названий — одна транзакция.
    # flush вместо промежуточного commit: id задачи и server-defaults
    # появляются до снимков, но внешняя видимость — только после единственного
    # commit'а ниже.
    db.flush()
    db.refresh(task)

    # Снимки названий сделки/клиента (живут в основной базе)
    if task.card_id:
        task.card_title_snapshot = _snapshot_title(db, models.Card, task.card_id, current_user)
    if task.client_id:
        task.client_name_snapshot = _snapshot_title(db, models.Client, task.client_id, current_user)
    db.commit()
    db.refresh(task)

    # Уведомление назначенному исполнителю (в его базу)
    if data.assignee_id:
        notify(db, [data.assignee_id], actor_id=current_user.id,
               type="task_assigned", title=f"Вам поручена задача: {task.title}",
               details=(task.due_date.strftime("%d.%m.%Y %H:%M") if task.due_date else None),
               entity_type="task", entity_id=task.id)
    return _serialize(db, task, current_user)


@router.patch("/{task_id}", response_model=schemas.TaskResponse)
def update_task(task_id: int, data: schemas.TaskUpdate, db: Session = Depends(get_db),
                current_user: models.User = Depends(get_current_user)):
    task = _get_visible_task_or_404(db, task_id, current_user)
    old_assignee = task.assignee_id
    old_due = task.due_date
    old_status = task.status

    # 23.09 (пункт 6.1): гейт переведён с `data.X is not None` на
    # `'X' in data.model_fields_set`, по образцу card_details_router.update_card.
    # Пока поле было не-null-гейтировано, null в теле означал «не прислали», и
    # снять срок / ответственного / привязку к сделке или клиенту было нельзя:
    # прежняя форма задач (payload строит клиент) шлёт null
    # именно как «пользователь очистил поле» и получала 200 без изменений —
    # тот же тихий no-op, что оказался у sender_email в карточке. Теперь
    # намерение задаёт присутствие ключа, а значение null — это очистка.
    if 'title' in data.model_fields_set:
        # title — NOT NULL и в модели (models.py:404), и в бою
        # (tests/fixtures/prod_schema.sql:337), поэтому null не очищает, а
        # отвергается: до commit'а колонка осталась бы пустой и SQLite вернул
        # бы IntegrityError -> 500 вместо внятной причины.
        if not (data.title or '').strip():
            raise HTTPException(status_code=400, detail="Укажите название задачи")
        task.title = data.title.strip()[:255]
    if 'description' in data.model_fields_set:
        task.description = data.description
    if 'due_date' in data.model_fields_set:
        task.due_date = data.due_date
    if 'priority' in data.model_fields_set:
        # Приоритет нельзя обнулить как NULL: TaskResponse объявляет
        # priority: int, а 0 — и есть «без приоритета» (тот же приём в
        # create_task). null в теле = сброс на 0.
        task.priority = data.priority if data.priority is not None else 0
    if 'assignee_id' in data.model_fields_set:
        # nullable + FK ondelete="SET NULL" — снять ответственного можно (null).
        # Проверка существования — до присваивания: без неё чужой id доходил до
        # FK на flush и давал 500 вместо 400 (пункт 15 плана v2, 23.09).
        _validate_assignee(db, data.assignee_id, current_user)
        task.assignee_id = data.assignee_id
    if 'card_id' in data.model_fields_set:
        _validate_link(db, models.Card, data.card_id, "Сделка", current_user)
        task.card_id = data.card_id
    if 'client_id' in data.model_fields_set:
        _validate_link(db, models.Client, data.client_id, "Клиент", current_user)
        task.client_id = data.client_id
    if 'status' in data.model_fields_set:
        # Статус — не nullable по смыслу: вне TASK_STATUSES задача выпадает из
        # всех фильтров list_tasks, а NULL ломает TaskResponse (status: str).
        if data.status is None:
            raise HTTPException(status_code=400, detail="Статус задачи не может быть пустым")
        if data.status not in schemas.TASK_STATUSES:
            raise HTTPException(status_code=400, detail="Недопустимый статус")
        task.status = data.status
        task.completed_at = datetime.now(timezone.utc) if data.status == "done" else None

    # Атомарность (Фаза 4): правки и пересчёт снимков — одна транзакция.
    # flush вместо промежуточного commit: снимки ниже читают из этой же
    # сессии и уходят в БД единственным commit'ом.
    db.flush()
    db.refresh(task)

    # Обновить снимки названий при смене привязки. Гейт — те же
    # model_fields_set: раньше он стоял на `is not None` и очистка
    # (card_id=null) до него не доходила, в записи оставался снимок названия
    # уже несуществующей связи.
    if 'card_id' in data.model_fields_set or 'client_id' in data.model_fields_set:
        if task.card_id:
            task.card_title_snapshot = _snapshot_title(db, models.Card, task.card_id, current_user)
        else:
            task.card_title_snapshot = None
        if task.client_id:
            task.client_name_snapshot = _snapshot_title(db, models.Client, task.client_id, current_user)
        else:
            task.client_name_snapshot = None
    db.commit()
    db.refresh(task)

    # Уведомления об изменениях (пишутся в базу получателя). Гейты — по тому же
    # признаку присутствия поля, иначе снятие срока молча не уведомляло бы:
    # ветка с details="срок снят" была написана именно под очистку, но до
    # перевода гейта никогда не срабатывала.
    if 'assignee_id' in data.model_fields_set and task.assignee_id and task.assignee_id != old_assignee:
        notify(db, [task.assignee_id], actor_id=current_user.id,
               type="task_assigned", title=f"Вам поручена задача: {task.title}",
               entity_type="task", entity_id=task.id)
    if 'due_date' in data.model_fields_set and task.due_date != old_due:
        notify(db, list({task.assignee_id, task.creator_id}),
               actor_id=current_user.id,
               type="task_due", title=f"Изменён срок задачи: {task.title}",
               details=task.due_date.strftime("%d.%m.%Y %H:%M") if task.due_date else "срок снят",
               entity_type="task", entity_id=task.id)
    if 'status' in data.model_fields_set and data.status == "done" and old_status != "done":
        # Автору задачи сообщают о выполнении его поручения
        notify(db, [task.creator_id], actor_id=current_user.id,
               type="task_done", title=f"Задача выполнена: {task.title}",
               entity_type="task", entity_id=task.id)

    return _serialize(db, task, current_user)


@router.delete("/{task_id}")
def delete_task(task_id: int, db: Session = Depends(get_db),
                current_user: models.User = Depends(get_current_user)):
    task = _get_visible_task_or_404(db, task_id, current_user)
    # Удалять может автор или администратор
    if task.creator_id != current_user.id and current_user.role not in ("admin", "superadmin"):
        raise HTTPException(status_code=403, detail="Удалять задачу может её автор или администратор")
    db.delete(task)
    db.commit()
    return {"ok": True}


# --- Чек-лист (подзадачи) ---

def _get_item_or_404(db: Session, item_id: int, current_user: models.User) -> models.TaskChecklistItem:
    item = get_tenant_object(
        db,
        models.TaskChecklistItem,
        item_id,
        current_user,
        detail="Пункт не найден",
    )
    if not item:
        raise HTTPException(status_code=404, detail="Пункт не найден")
    # Доступ к пункту = доступ к его задаче
    _get_visible_task_or_404(db, item.task_id, current_user)
    return item


@router.post("/{task_id}/checklist", response_model=schemas.TaskChecklistItemResponse)
def add_checklist_item(task_id: int, data: schemas.TaskChecklistItemCreate,
                       db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    task = _get_visible_task_or_404(db, task_id, current_user)
    title = (data.title or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="Пустой пункт чек-листа")
    last_pos = tenant_query(db, models.TaskChecklistItem, current_user).with_entities(
        models.TaskChecklistItem.position
    ).filter(
        models.TaskChecklistItem.task_id == task.id).order_by(
        models.TaskChecklistItem.position.desc()).first()
    item = assign_tenant(models.TaskChecklistItem(
        task_id=task.id, title=title[:255],
        position=(last_pos[0] + 1) if last_pos and last_pos[0] is not None else 0,
    ), current_user)
    db.add(item)
    db.commit()
    db.refresh(item)
    return item


@router.patch("/checklist/{item_id}", response_model=schemas.TaskChecklistItemResponse)
def update_checklist_item(item_id: int, data: schemas.TaskChecklistItemUpdate,
                          db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    item = _get_item_or_404(db, item_id, current_user)
    # Тот же перевод гейта, что и в update_task (23.09, пункт 6.1): раньше
    # `{"title": ""}` и `{"is_done": null}` молча возвращались 200 без
    # изменений — снять отметку с пункта было нельзя.
    if 'title' in data.model_fields_set:
        # title — NOT NULL (models.py:433, prod_schema.sql:388): пустое значение
        # отвергаем, а не пишем, иначе commit дал бы IntegrityError -> 500.
        if not (data.title or '').strip():
            raise HTTPException(status_code=400, detail="Укажите название пункта")
        item.title = data.title.strip()[:255]
    if 'is_done' in data.model_fields_set:
        # null = «отметки нет», то есть невыполнен: пустого состояния у флага
        # нет, а TaskChecklistItemResponse.is_done объявлен bool.
        item.is_done = bool(data.is_done)
    db.commit()
    db.refresh(item)
    return item


@router.delete("/checklist/{item_id}")
def delete_checklist_item(item_id: int, db: Session = Depends(get_db),
                          current_user: models.User = Depends(get_current_user)):
    item = _get_item_or_404(db, item_id, current_user)
    db.delete(item)
    db.commit()
    return {"ok": True}
