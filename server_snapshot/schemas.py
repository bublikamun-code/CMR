from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import math
from typing import List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from export_safety import to_number


MONEY_MAX = Decimal("9999999999.99")


def validate_money(value, *, field_name: str = "Сумма", allow_zero: bool = True):
    """Проверить исходное денежное значение без изменения float-контракта.

    Валидаторы вызываются в режиме ``before``, поэтому ``bool`` и строки ещё
    не успели превратиться Pydantic-ом в ``1.0``/``0.0``. Хранилище остаётся
    float, но вход ограничен диапазоном Numeric(12, 2) и точностью до копеек.
    """
    if value is None:
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ValueError(f"{field_name} должна быть числом")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{field_name} должна быть конечным числом")
    if isinstance(value, Decimal) and not value.is_finite():
        raise ValueError(f"{field_name} должна быть конечным числом")
    try:
        decimal_value = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{field_name} должна быть числом") from exc
    if decimal_value.as_tuple().exponent < -2:
        raise ValueError(f"{field_name} не может иметь больше двух знаков после запятой")
    if abs(decimal_value) > MONEY_MAX:
        raise ValueError(f"{field_name} не может превышать 9999999999.99")
    if decimal_value < 0:
        raise ValueError(f"{field_name} не может быть отрицательной")
    if not allow_zero and decimal_value == 0:
        raise ValueError(f"{field_name} должна быть больше нуля")
    return value


# --- СХЕМЫ ПОЛЬЗОВАТЕЛЯ ---

class UserBase(BaseModel):
    username: str

# FIX 2026-09-30 (аудит прав доступа). Раньше роль была свободной строкой, и
# при gate «data.role in ("admin", "superadmin")» в роутере можно было записать
# значение, которое этот gate не пропускает: {"role": "SuperAdmin"},
# {"role": "superadmin "} с хвостовым пробелом, любая опечатка. Такая роль
# проходит в БД, но не проходит НИ require_admin, НИ require_role — то есть
# заведомо залоченный пользователь, который к тому же выглядит в списке
# совершенно обычно. Права доступа тоже сравнивают строки точно, поэтому
# подмена в другую строку прав не даёт, но ломает учётную запись.
#
# Набор ролей не выдуман: он совпадает с теми, что предлагает админский
# select во фронте (tools/mockups/shell-v2-management.js:152), плюс он же
# используется create_users.py и тестами ролевых гейтов.
UserRole = Literal["manager", "warehouse", "documents", "admin", "superadmin"]

class UserCreate(UserBase):
    password: str
    role: UserRole = "manager"

    @field_validator("password")
    @classmethod
    def validate_password(cls, v):
        if len(v) < 8:
            raise ValueError("Пароль должен содержать минимум 8 символов")
        return v

class UserResponse(UserBase):
    id: int
    role: str
    tenant_id: Optional[int] = None
    # Пункт 15 плана v2: админская карточка пользователя показывает, включён
    # он или отключён. Дефолт True — POST /auth/users отвечает словарём без
    # этого поля, а созданный пользователь заведомо активен.
    is_active: bool = True
    model_config = ConfigDict(from_attributes=True)

class UserUpdate(BaseModel):
    # FIX 2026-09-30: см. UserRole выше. Раньше здесь стояла свободная строка,
    # и update_user мог записать роль, которую сам же затем не признавал.
    role: Optional[UserRole] = None
    password: Optional[str] = None
    # None — «не менять»; False/True — явное переключение активности.
    is_active: Optional[bool] = None

    @field_validator("password")
    @classmethod
    def validate_password(cls, v):
        if v and len(v) < 8:
            raise ValueError("Пароль должен содержать минимум 8 символов")
        return v

class PasswordChange(BaseModel):
    """Самостоятельная смена собственного пароля: старый обязателен."""
    old_password: str
    new_password: str

    @field_validator("new_password")
    @classmethod
    def validate_new_password(cls, v):
        if len(v) < 8:
            raise ValueError("Новый пароль должен содержать минимум 8 символов")
        return v


# --- СХЕМЫ ТЕГОВ ---

class TagBase(BaseModel):
    name: str
    color: str = "#4f7cf5"

    @field_validator("name")
    @classmethod
    def validate_name(cls, v):
        if len(v) > 50:
            raise ValueError("Название тега не может превышать 50 символов")
        return v

    @field_validator("color")
    @classmethod
    def validate_color(cls, v):
        import re
        if not re.match(r'^#[0-9a-fA-F]{6}$', v):
            raise ValueError("Цвет должен быть в формате #RRGGBB")
        return v

class TagCreate(TagBase):
    pass

class TagResponse(TagBase):
    id: int
    model_config = ConfigDict(from_attributes=True)


# --- СХЕМЫ ПОСТАВЩИКОВ ---

class SupplierBase(BaseModel):
    name: str
    phone: Optional[str] = None
    email: Optional[str] = None
    unp: Optional[str] = None
    address: Optional[str] = None
    contact_person: Optional[str] = None
    note: Optional[str] = None

class SupplierCreate(SupplierBase):
    pass

class SupplierUpdate(BaseModel):
    name: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    unp: Optional[str] = None
    address: Optional[str] = None
    contact_person: Optional[str] = None
    note: Optional[str] = None

class SupplierResponse(SupplierBase):
    id: int
    created_at: datetime
    model_config = ConfigDict(from_attributes=True)


# --- СХЕМЫ ЧЕК-ЛИСТА ---

class ChecklistBase(BaseModel):
    company_name: str
    amount: float
    is_paid: bool = False
    is_secondary_check: bool = False
    note: Optional[str] = None
    ordered: bool = False
    received: bool = False
    # Поставщик из справочника. company_name остаётся снимком названия,
    # чтобы старые записи и удалённые поставщики не теряли подпись.
    supplier_id: Optional[int] = None

    @field_validator("amount", mode="before")
    @classmethod
    def validate_amount(cls, v):
        return validate_money(v, field_name="Сумма чек-листа")


class ChecklistCreate(ChecklistBase):
    company_name: Optional[str] = None      # подставится из справочника

class ChecklistUpdate(BaseModel):
    company_name: Optional[str] = None
    amount: Optional[float] = None
    is_paid: Optional[bool] = None
    is_secondary_check: Optional[bool] = None
    note: Optional[str] = None
    supplier_id: Optional[int] = None
    ordered: Optional[bool] = None
    received: Optional[bool] = None

    @field_validator("amount", mode="before")
    @classmethod
    def validate_amount(cls, v):
        return validate_money(v, field_name="Сумма чек-листа")


class ChecklistResponse(ChecklistBase):
    id: int
    card_id: int
    invoice_file_name: Optional[str] = None
    invoice_file_path: Optional[str] = None
    supplier: Optional[SupplierResponse] = None
    model_config = ConfigDict(from_attributes=True)


# --- СХЕМЫ ВЛОЖЕНИЙ ---

class AttachmentBase(BaseModel):
    file_name: str
    file_path: str

class AttachmentCreate(AttachmentBase):
    pass

class AttachmentResponse(AttachmentBase):
    id: int
    card_id: int
    uploaded_at: datetime
    model_config = ConfigDict(from_attributes=True)


# --- СХЕМЫ КЛИЕНТОВ ---

class ClientBase(BaseModel):
    name: str
    phone: Optional[str] = None
    email: Optional[str] = None
    unp: Optional[str] = None
    address: Optional[str] = None
    contact_person: Optional[str] = None
    note: Optional[str] = None

class ClientCreate(ClientBase):
    pass

class ClientUpdate(BaseModel):
    name: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    unp: Optional[str] = None
    address: Optional[str] = None
    contact_person: Optional[str] = None
    note: Optional[str] = None

class ClientPaymentCreate(BaseModel):
    amount: float
    note: Optional[str] = None
    card_id: Optional[int] = None
    # Волна C (24.10): касса — журнал. Дата платежа — когда деньги, а не
    # когда строка (задним числом можно, решение владельца); способ — справочно.
    paid_at: Optional[date] = None
    method: Optional[str] = None

    @field_validator("amount", mode="before")
    @classmethod
    def amount_positive(cls, v):
        return validate_money(v, field_name="Сумма прихода", allow_zero=False)

    @field_validator("method")
    @classmethod
    def method_normalized(cls, v):
        if v is None:
            return v
        v = v.strip().lower()
        return v if v in ("наличные", "карта", "рс") else None


class ClientPaymentUpdate(BaseModel):
    """Правка прихода денег клиента (решение владельца 28.12.2026).

    Поле, которого нет в теле запроса, НЕ меняется. Явный null:
      card_id  — отвязать приход от сделки;
      note     — очистить примечание;
      method   — очистить способ оплаты;
      paid_at  — очистить дату платежа (сервер это запрещает: по paid_at
                 считается касса дня, приход без даты из неё выпадает).
    """
    amount: Optional[float] = None
    paid_at: Optional[date] = None
    method: Optional[str] = None
    note: Optional[str] = None
    card_id: Optional[int] = None

    @field_validator("amount", mode="before")
    @classmethod
    def amount_positive(cls, v):
        if v is None:
            return v
        return validate_money(v, field_name="Сумма прихода", allow_zero=False)

    @field_validator("method")
    @classmethod
    def method_normalized(cls, v):
        # В отличие от создания, неизвестный способ оплаты — ошибка, а не
        # молчаливое обнуление: человек правил строку и должен увидеть, что
        # «перевод» в системе не значится.
        if v is None:
            return v
        v = v.strip().lower()
        if not v:
            return None
        if v not in ("наличные", "карта", "рс"):
            raise ValueError("Способ оплаты: наличные, карта или рс")
        return v


class ClientPaymentResponse(BaseModel):
    id: int
    client_id: int
    card_id: Optional[int] = None
    amount: float
    kind: str = "deposit"
    method: Optional[str] = None
    paid_at: Optional[datetime] = None
    note: Optional[str] = None
    created_by: Optional[int] = None
    created_at: Optional[datetime] = None
    model_config = ConfigDict(from_attributes=True)


class ClientPaymentRefundRequest(BaseModel):
    # Сторно-возврат (волна C): возвращаем живые деньги — не больше свободного
    # остатка клиента. amount=None — возврат всей строки прихода.
    amount: Optional[float] = None
    note: Optional[str] = None

    @field_validator("amount", mode="before")
    @classmethod
    def amount_positive(cls, v):
        if v is None:
            return v
        return validate_money(v, field_name="Сумма возврата", allow_zero=False)


class ClientPaymentAllocationResponse(BaseModel):
    id: int
    client_id: Optional[int] = None
    card_id: int
    payment_id: Optional[int] = None
    amount: float
    source: str
    status: str
    note: Optional[str] = None
    created_by: Optional[int] = None
    created_at: Optional[datetime] = None
    model_config = ConfigDict(from_attributes=True)


class ClientBalanceResponse(BaseModel):
    client_id: int
    balance: float                 # позиция клиента: касса − суммы сделок; плюс — аванс, минус — долг
    available: float               # чем можно закрыть сделку из баланса: касса − зачтено (не бывает < 0)
    shortfall: float = 0.0         # нехватка кассы: зачтено больше, чем в кассе (учётный пробел)
    allocated_from_cash: float = 0.0  # зачтено из КАССЫ (оплата по сделкам, но не больше её суммы)
    debt: float = 0.0              # недоплата по сделкам: Σ (сумма сделки − оплачено)
    payments_total: float          # касса: Σ взносов − Σ возвратов (реальные деньги клиента)
    refunds_total: float = 0.0     # Σ сторно-возвратов
    deals_total: float             # Σ total_amount неудалённых карточек
    paid_on_cards: float           # Σ paid_amount (сколько счетов закрыто)
    # Позиция по ПРЕДЪЯВЛЕННЫМ сделкам — по ним выписана накладная либо сделка
    # в «Сборке». Решение владельца 28.12.2026: «в недоплаты должны попадать
    # только выписанные или карточки находящиеся в сборке». Сделки, которые
    # клиенту ещё не предъявлены, в неё не входят.
    presented_balance: float = 0.0     # касса − суммы предъявленных сделок
    presented_deals_total: float = 0.0 # Σ сумм предъявленных сделок
    presented_paid: float = 0.0        # Σ оплаты по предъявленным сделкам
    presented_debt: float = 0.0        # недоплата по предъявленным сделкам
    payments: List[ClientPaymentResponse] = []
    allocations: List[ClientPaymentAllocationResponse] = []
    model_config = ConfigDict(from_attributes=True)


# Переплаты и недоплаты по клиентам (модель оплат владельца 28.12.2026).
# Отдельная сводка, а не колонка в списке клиентов: видно, у кого деньги
# клиента не зачтены (переплата) и у кого сделки не оплачены (недоплата).
class ClientBalanceRow(BaseModel):
    client_id: int
    name: str
    cash: float                    # касса клиента: реальные деньги (взносы − возвраты)
    deals_total: float             # Σ сумм неудалённых сделок
    paid_on_cards: float           # Σ оплат по сделкам
    balance: float                 # переплата (+) / недоплата (−): касса − суммы предъявленных сделок
    available: float               # свободные деньги: чем можно закрыть сделку из баланса (не бывает < 0)
    shortfall: float = 0.0         # нехватка кассы: зачтено больше, чем в кассе (приходы не заведены)
    debt: float                    # недоплата по предъявленным сделкам: Σ (сумма − оплачено)
    presented_deals_total: float = 0.0  # Σ сумм предъявленных сделок (выписанные или «Сборка»)
    presented_paid: float = 0.0         # Σ оплаты по предъявленным сделкам


# Волна C (24.10): атомарная оплата карточки — «деньги в кассу + привязка к
# этой карточке» одним запросом (раньше фронт делал два, и второй мог
# потеряться). source: cash — новые деньги; balance — закрытие из свободного
# остатка клиента без движения кассы.
class CardPayRequest(BaseModel):
    amount: float
    source: str = "cash"
    method: Optional[str] = None
    paid_at: Optional[date] = None
    note: Optional[str] = None

    @field_validator("amount", mode="before")
    @classmethod
    def amount_positive(cls, v):
        return validate_money(v, field_name="Сумма оплаты", allow_zero=False)

    @field_validator("source")
    @classmethod
    def source_valid(cls, v):
        if v not in ("cash", "balance"):
            raise ValueError("Источник оплаты: cash (деньги) или balance (из баланса клиента)")
        return v

    @field_validator("method")
    @classmethod
    def method_normalized(cls, v):
        if v is None:
            return v
        v = v.strip().lower()
        return v if v in ("наличные", "карта", "рс") else None


class ClientResponse(ClientBase):
    id: int
    created_at: datetime
    # A11: сервер считает баланс клиента и просрочки — v2 больше не
    # хардкодит эти значения. Поля опциональны: заполняются в списке
    # клиентов и в GET /{id}, остаются None в ответах, где агрегат
    # не запрашивался (создание, обновление).
    cash_balance: Optional[float] = None      # Σ приходов − Σ total_amount карточек
    overdue_deals: Optional[int] = None       # число карточек с просроченным due_date
    model_config = ConfigDict(from_attributes=True)


# --- СХЕМЫ КАРТОЧКИ ---

# Единственный источник правды по статусам сделки. Колонки канбана
# (js/kanban.js KANBAN_COLUMNS), доска списаний и фильтры «Реестра оплат»
# работают от этого же набора: статус вне списка означает, что карточка
# не попадёт ни на одну доску.
CARD_STATUSES = ("Новый запрос", "В работе", "Ждет оплаты", "Сборка",
                 "На списание", "Закрыто")


class CardBase(BaseModel):
    title: str
    description: Optional[str] = None
    status: str = "Новый запрос"
    total_amount: float = 0.0
    paid_amount: float = 0.0
    payment_status: str = "Не оплачен"
    payment_due_date: Optional[date] = None
    payment_terms: Optional[str] = None  # условие оплаты: deferred/full/partial_deferred; None — не выбраны
    store_location: Optional[str] = None
    due_date: Optional[date] = None
    priority: Optional[int] = 0
    sender_email: Optional[str] = None

    @field_validator("title")
    @classmethod
    def validate_title(cls, v):
        if len(v) > 200:
            raise ValueError("Название не может превышать 200 символов")
        return v

    @field_validator("status")
    @classmethod
    def validate_status(cls, v):
        if v not in CARD_STATUSES:
            raise ValueError(f"Недопустимый статус: {v}")
        return v

    @field_validator("payment_status")
    @classmethod
    def validate_payment_status(cls, v):
        VALID = {"Не оплачен", "Частично", "Оплачен", "Отсрочка"}
        if v not in VALID:
            raise ValueError(f"Недопустимый статус оплаты: {v}")
        return v

    @field_validator("total_amount", mode="before")
    @classmethod
    def validate_total_amount(cls, v):
        # A8: отрицательная сумма сделки → 422 (Pydantic) вместо 500.
        return validate_money(v, field_name="Сумма сделки")

    @field_validator("paid_amount", mode="before")
    @classmethod
    def validate_paid_amount(cls, v):
        return validate_money(v, field_name="Оплаченная сумма")

class CardCreate(CardBase):
    client_id: Optional[int] = None
    owner_id: Optional[int] = None
    tag_ids: Optional[List[int]] = []

class CardReorder(BaseModel):
    status: str
    card_ids: List[int]

    @field_validator("status")
    @classmethod
    def validate_status(cls, v):
        if v not in CARD_STATUSES:
            raise ValueError(f"Недопустимый статус: {v}")
        return v

    @field_validator("card_ids")
    @classmethod
    def validate_card_ids(cls, v):
        if not v:
            raise ValueError("Список карточек пуст")
        if len(v) > 500:
            raise ValueError("Слишком много карточек")
        if len(set(v)) != len(v):
            raise ValueError("Есть дубли")
        return v

class CardStatusUpdate(BaseModel):
    status: str


class CardUpdateStatus(BaseModel):
    """Рабочая схема PATCH /kanban/cards/{id}/status.

    FIX 2026-09-12 (Фаза 2, дефект 10): раньше здесь было голое `status: str`,
    поэтому перенос карточки с доски с опечаткой или левым значением сохранял
    мусор в cards.status. Карточка с неизвестным статусом не попадает ни в одну
    колонку канбана (js/kanban.js KANBAN_COLUMNS) и исчезает из интерфейса,
    а вернуть её можно было только правкой базы. Множество статусов берётся из
    CARD_STATUSES — того же, что проверяют CardBase и CardReorder.
    """
    status: str

    @field_validator("status")
    @classmethod
    def validate_status(cls, v):
        if v not in CARD_STATUSES:
            raise ValueError(f"Недопустимый статус: {v}")
        return v

class CardResponse(CardBase):
    id: int
    owner_id: Optional[int] = None
    client_id: Optional[int] = None
    writeoff_group_id: Optional[int] = None
    created_at: datetime
    is_deleted: bool = False
    attachments: List[AttachmentResponse] = []
    checklists: List[ChecklistResponse] = []
    owner: Optional[UserResponse] = None
    client: Optional[ClientResponse] = None
    tags: List[TagResponse] = []
    # A12: сервер — единственный источник правды по деньгам сделки.
    # Поля вычисляются в services/card_money.py; клиент только отображает.
    remaining: Optional[float] = None         # остаток к выписке, руб.
    remaining_kop: Optional[int] = None       # остаток к выписке, коп.
    writeoff_status: Optional[str] = None     # not_written | partially_written | written
    issued_total: Optional[float] = None      # сумма выписанных документов, руб.
    model_config = ConfigDict(from_attributes=True)


# --- СХЕМЫ ТРАНЗАКЦИЙ ---

class TransactionBase(BaseModel):
    company_name: str
    amount: float
    store_location: str = ""
    is_calculated: Optional[bool] = False
    is_invoice_issued: Optional[bool] = False
    is_written_off: Optional[bool] = False
    is_secondary_check: Optional[bool] = False
    print_status: Optional[str] = "Печать"
    note: Optional[str] = None
    invoice_number: Optional[str] = None
    invoice_date: Optional[str] = None
    is_document: bool = False
    is_invoice_doc: Optional[bool] = False
    is_bill_doc: Optional[bool] = False
    is_warehouse_writeoff: Optional[bool] = False

    @field_validator("amount", mode="before")
    @classmethod
    def validate_amount(cls, v):
        return validate_money(v, field_name="Сумма транзакции")


class TransactionCreate(TransactionBase):
    pass

class TransactionUpdate(BaseModel):
    amount: Optional[float] = None          # раньше отсутствовало — правка суммы молча терялась
    store_location: Optional[str] = None
    is_calculated: Optional[bool] = None
    is_invoice_issued: Optional[bool] = None
    is_written_off: Optional[bool] = None
    print_status: Optional[str] = None
    note: Optional[str] = None
    invoice_number: Optional[str] = None
    invoice_date: Optional[str] = None
    # FIX 2026-10-24 (аудит 2026-10-05, Д-3): is_document убран из схемы.
    # PATCH применял его размытым циклом setattr: строка реестра молча
    # исчезала из реестра и с доски списания (частичный уникальный индекс
    # остатка тоже исключает is_document=False), а trigger_from_card создавал
    # вторую запись на полную сумму — задвоение. Флаг управляется только
    # серверными путями (выписка/возврат ТН); старые клиенты, продолжающие
    # слать поле, игнорируются pydantic молча.
    is_invoice_doc: Optional[bool] = None
    is_bill_doc: Optional[bool] = None
    is_warehouse_writeoff: Optional[bool] = None
    # FIX 2026-09-12 (Фаза 2, дефект 13): три поля были в модели, но не в схеме,
    # поэтому PATCH /payments/transactions/{id} отвечал 200 и НИЧЕГО не менял.
    #
    # date — самое заметное: js/payments.js правит дату оплаты инлайн-редактором
    # и шлёт {"date": "YYYY-MM-DD"}, а в update_transaction_checkboxes уже лежал
    # разбор этой строки, недостижимый из-за отсутствия поля в схеме. Формат
    # строковый (как у invoice_date) именно потому, что роутер соединяет
    # присланный день с сохранённым временем записи.
    #
    # company_name — ОГРАНИЧЕНИЕ: card_details_router.update_card при смене
    # названия сделки перезаписывает company_name ВО ВСЕХ её транзакциях
    # (денормализация так задумана, см. PLAN_MODERNIZATION.md Фаза 2 п.1).
    # То есть ручная правка подписи одной записи держится только до следующего
    # переименования сделки. Поле добавлено, потому что записи без сделки
    # (card_id is None) и исправление опечаток в подписи иначе невозможны;
    # менять саму синхронизацию — продуктовое решение, а не починка пробела.
    #
    # is_secondary_check — добавлено и в TransactionBase, чтобы поле
    # читалось обратно: записываемое, но невидимое значение фронт не смог бы
    # ни показать, ни корректно переключить.
    date: Optional[str] = None
    company_name: Optional[str] = None
    is_secondary_check: Optional[bool] = None

    @field_validator("amount", mode="before")
    @classmethod
    def validate_amount(cls, v):
        return validate_money(v, field_name="Сумма транзакции")


class TransactionResponse(TransactionBase):
    id: int
    date: Optional[datetime] = None
    card_id: Optional[int] = None
    writeoff_group_id: Optional[int] = None
    is_document: bool = False
    # Сводные поля для СГРУППИРОВАННОГО реестра оплат (одна строка = одна сделка).
    # В обычном (несгруппированном) ответе остаются None и ни на что не влияют.
    parts_count: Optional[int] = None      # сколько записей списания скрыто за строкой
    invoices_count: Optional[int] = None   # из них выписанных накладных
    invoiced_amount: Optional[float] = None  # сколько счёта покрыто накладными/складскими списаниями
    part_ids: Optional[List[int]] = None   # id всех частей сделки для массового обновления флагов
    # Поля ниже оставлены ради совместимости и всегда пусты: реестр оплат
    # больше не читает чек-лист карточки — тот про закупку у поставщиков.
    paid_amount: Optional[float] = None
    payment_status: Optional[str] = None
    is_partial_payment: Optional[bool] = None
    # A5: признак аванса. Сервер — источник правды: вычисляется по note
    # записи (содержит «аванс»/«advance») — единственный надёжный сигнал,
    # доступный без миграции. v2-клиент фильтрует авансы по этому полю,
    # а не по собственному payment_kind.
    is_advance: Optional[bool] = None
    model_config = ConfigDict(from_attributes=True)


# --- СХЕМЫ ЛОГА ДЕЙСТВИЙ ---

class ActivityLogResponse(BaseModel):
    id: int
    user_id: Optional[int] = None
    card_id: Optional[int] = None
    action: str
    details: Optional[str] = None
    created_at: datetime
    user_name: Optional[str] = None
    model_config = ConfigDict(from_attributes=True)


# --- ОБНОВЛЕНИЕ КАРТОЧКИ ---

class CardUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    total_amount: Optional[float] = None
    paid_amount: Optional[float] = None
    # Решение владельца 24.10: payment_status — вычисляемое поле (формула в
    # services.card_money.derive_payment_status), ручной выбор убран из
    # контракта. Присланное старым клиентом значение игнорируется молча.
    payment_due_date: Optional[date] = None
    payment_terms: Optional[str] = None
    store_location: Optional[str] = None
    client_id: Optional[int] = None
    due_date: Optional[date] = None
    priority: Optional[int] = None
    sender_email: Optional[str] = None
    tag_ids: Optional[List[int]] = None
    # FIX 2026-09-12 (Фаза 2, дефект 13): владелец сделки назначался только при
    # создании (kanban_router.create_card), переназначить его было нельзя —
    # поле отсутствовало в схеме, и PATCH отвечал 200, ничего не меняя.
    # Отпускание сделки (owner_id=null) тоже проходит через это поле: у FK
    # ondelete="SET NULL", а auth_router.remove_user уже обнуляет owner_id
    # у карточек удаляемого пользователя, так что NULL — штатное значение.
    owner_id: Optional[int] = None
    # A7: явный флаг снятия клиента. Без него client_id=null в полном
    # сохранении (v2) не затирает клиента — защищает от случайного сброса.
    # Старый фронт снимает клиента, посылая ТОЛЬКО {client_id: null};
    # при явном флаге clear_client=true клиент обнуляется и в полном сохранении.
    clear_client: Optional[bool] = None

    @field_validator("total_amount", mode="before")
    @classmethod
    def validate_total_amount(cls, v):
        # A8: отрицательная сумма сделки → 422 вместо 500.
        return validate_money(v, field_name="Сумма сделки")

    @field_validator("paid_amount", mode="before")
    @classmethod
    def validate_paid_amount(cls, v):
        return validate_money(v, field_name="Оплаченная сумма")


class CardPaymentUpdate(BaseModel):
    paid_amount: Optional[float] = None
    # payment_status убран (решение владельца 24.10): статус вычисляется
    # сервером из пары (сумма, покрытие) и даты отсрочки. Старые клиенты,
    # продолжающие слать поле, игнорируются молча — контракт не ломается.
    payment_due_date: Optional[date] = None
    # Фидбек 18.09: True — закрытие ИЗ БАЛАНСА клиента (деньги уже были):
    # приход не создаётся, баланс уменьшается на поднятый paid_amount сам.
    from_balance: Optional[bool] = None

    @field_validator("paid_amount", mode="before")
    @classmethod
    def validate_paid_amount(cls, v):
        return validate_money(v, field_name="Оплаченная сумма")


class WriteoffGroupCard(BaseModel):
    id: int
    title: str
    total_amount: float
    status: str
    model_config = ConfigDict(from_attributes=True)

class WriteoffGroupCreate(BaseModel):
    card_ids: List[int]
    name: Optional[str] = None

class WriteoffGroupPart(BaseModel):
    """Доля карточки в групповой накладной (частичная выписка).

    Сумма в рублях; для карточки, выписанной не полностью, это меньше её
    остатка — карточка выходит из группы и ждёт обычную одиночную накладную.
    """
    card_id: int
    amount: float
    model_config = ConfigDict(from_attributes=True)


class WriteoffGroupResponse(BaseModel):
    id: int
    name: str
    client_id: Optional[int] = None
    store_location: Optional[str] = None
    total_amount: float
    invoice_number: Optional[str] = None
    invoice_date: Optional[str] = None
    written_off: bool
    # P0-хотфикс 23.09 (часть B): id записи-документа групповой накладной
    # (transactions: is_document=True, writeoff_group_id=<группа>). Колонки
    # у writeoff_groups нет и не будет — поле заполняется ad-hoc атрибутом
    # в ответе issue-invoice, чтобы клиент отменял групповую ТН настоящим
    # id документа, а не id группы (дефект 1 реестра V2-WORKPLAN: DELETE
    # /payments/transactions/{id группы} сносил постороннюю запись реестра).
    # В остальных ответах (список/чтение группы) — None.
    invoice_transaction_id: Optional[int] = None
    # Доли выписанной накладной по карточкам — ответ частичной выписки
    # (POST /writeoffs/groups/{id}/issue-invoice с полем parts). Колонки у
    # writeoff_groups нет: поле заполняется ad-hoc атрибутом group.parts в
    # ответе выписки, в остальных ответах (список/чтение группы) — пустой
    # список. Фронт рисует по нему, какая доля какой сделки ушла в накладную.
    parts: List[WriteoffGroupPart] = []
    cards: List[WriteoffGroupCard] = []
    created_at: datetime
    model_config = ConfigDict(from_attributes=True)


# --- Задачи ---

TASK_STATUSES = ("todo", "in_work", "done")

class TaskAssignee(BaseModel):
    id: int
    username: str

class TaskCreate(BaseModel):
    title: str
    description: Optional[str] = None
    status: str = "todo"
    due_date: Optional[datetime] = None
    # FIX 2026-09-12 (Фаза 2, дефект 13): priority есть в модели и ОТДАЁТСЯ
    # клиенту в TaskResponse, но задать его было нельзя — ни при создании,
    # ни правкой. Дефолт модели (0) совпадает с дефолтом здесь.
    priority: Optional[int] = 0
    assignee_id: Optional[int] = None
    card_id: Optional[int] = None
    client_id: Optional[int] = None

class TaskUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    status: Optional[str] = None
    due_date: Optional[datetime] = None
    priority: Optional[int] = None
    assignee_id: Optional[int] = None
    card_id: Optional[int] = None
    client_id: Optional[int] = None

class TaskChecklistItemCreate(BaseModel):
    title: str

class TaskChecklistItemUpdate(BaseModel):
    title: Optional[str] = None
    is_done: Optional[bool] = None

class TaskChecklistItemResponse(BaseModel):
    id: int
    title: str
    is_done: bool
    model_config = ConfigDict(from_attributes=True)

class TaskResponse(BaseModel):
    id: int
    title: str
    description: Optional[str] = None
    status: str
    due_date: Optional[datetime] = None
    priority: int
    assignee_id: Optional[int] = None
    creator_id: Optional[int] = None
    card_id: Optional[int] = None
    client_id: Optional[int] = None
    completed_at: Optional[datetime] = None
    created_at: datetime
    assignee_username: Optional[str] = None
    creator_username: Optional[str] = None
    card_title: Optional[str] = None
    client_name: Optional[str] = None
    checklist: List[TaskChecklistItemResponse] = []
    model_config = ConfigDict(from_attributes=True)


# --- Уведомления ---

class NotificationReadRequest(BaseModel):
    ids: List[int]

class NotificationResponse(BaseModel):
    id: int
    type: str
    title: str
    details: Optional[str] = None
    entity_type: Optional[str] = None
    entity_id: Optional[int] = None
    is_read: bool
    created_at: datetime
    model_config = ConfigDict(from_attributes=True)

class NotificationsListResponse(BaseModel):
    unread_count: int
    items: List[NotificationResponse]


# --- Накладные ---

NAKLADNYE_STATUSES = ("new", "verified", "arrived", "paid")
NAKLADNYE_DOC_TYPES = ("ТН", "ТТН", "УПД")


# Общие проверки накладной. Вынесены в функции, потому что NakladnayaUpdate
# НЕ наследует NakladnayaBase (у Update все поля Optional=None, у Base есть
# значения по умолчанию), а правила должны быть одинаковыми в обоих: иначе
# мусор, который не проходит при создании, проходил бы при правке.

def _check_nakladnaya_status(v):
    """FIX 2026-09-12 (Фаза 2, дефект 12): NAKLADNYE_STATUSES была объявлена,
    но ни одним валидатором не использовалась — в status сохранялась любая строка.

    Статус здесь не украшение: по нему работает фильтр таблицы накладных
    (js/nakladnye.js сравнивает r.status === значение селекта) и переключатели
    «Проверена / Приехала / Оплачена» пишут строго 'verified'/'arrived'/'paid'.
    Запись с левым статусом не находится ни одним фильтром.

    None пропускаем: в NakladnayaUpdate все поля опциональны, а эндпоинты пишут
    только model_dump(exclude_unset=True), то есть None означает «не прислали».
    """
    if v is None:
        return v
    v = v.strip()
    if v not in NAKLADNYE_STATUSES:
        raise ValueError(
            f"Недопустимый статус накладной: {v!r}. "
            f"Допустимые: {', '.join(NAKLADNYE_STATUSES)}"
        )
    return v


def _check_nakladnaya_doc_type(v):
    """FIX 2026-09-12 (Фаза 2, дефект 12): то же для типа документа.

    Пустая строка приводится к None, а не отклоняется. Telegram-бот шлёт
    doc_type="" в тех случаях, когда OCR не распознал тип (payload собирается
    как first.get("doc_type", "")), а в селекте модалки CRM есть пункт «—»
    с пустым значением. Отказ означал бы, что накладная с нераспознанным типом
    не сохраняется вообще — потеря документа ради чистоты справочника.

    Регистр и пробелы нормализуются: значение приходит из OCR, а фронт
    сравнивает строки посимвольно (фильтр таблицы и подстановка в селект),
    поэтому "ттн" не совпало бы с "ТТН" и запись выглядела бы без типа.
    """
    if v is None:
        return v
    v = v.strip().upper()
    if not v:
        return None
    if v not in NAKLADNYE_DOC_TYPES:
        raise ValueError(
            f"Недопустимый тип документа: {v!r}. "
            f"Допустимые: {', '.join(NAKLADNYE_DOC_TYPES)}"
        )
    return v


def _check_nakladnaya_amounts(amount, vat_amount):
    """FIX 2026-09-12 (Фаза 2, дефект 11): amount >= vat_amount.

    amount — «Стоимость с НДС», vat_amount — «Сумма НДС» ВНУТРИ этой стоимости,
    поэтому НДС больше итога документа быть не может физически. Проверка жила
    только в telegram-боте и там не отклоняла, а молча меняла значения местами;
    CRM-эндпоинты принимали что угодно, и в базе оказывалась накладная,
    у которой НДС превышает сумму.

    Отказ мягкий, когда хотя бы одно из полей не задано: оба поля опциональны
    (OCR распознаёт не всё, а в модалке CRM их можно оставить пустыми), и
    сравнивать нечего. Бот к тому же меняет amount и vat_amount местами ДО
    отправки — но только когда оба значения непустые, поэтому согласованность
    присланной пары он уже гарантирует.

    Сравнение по round(x, 2): колонки REAL/Numeric, а сумма и НДС часто
    вычислены независимо, и расхождение в третий знак после запятой
    содержательной ошибкой не является.
    """
    if amount is None or vat_amount is None:
        return
    if round(float(amount), 2) < round(float(vat_amount), 2):
        raise ValueError(
            f"НДС ({round(float(vat_amount), 2):.2f}) не может превышать сумму "
            f"документа с НДС ({round(float(amount), 2):.2f})"
        )


def _check_nakladnaya_products(products):
    """Товары накладной: количество и цена — числа.

    FIX 2026-12-27 (аудит безопасности): в базу попадали позиции с qty="abc",
    и выгрузка товаров (GET /nakladnye/export/products-excel) падала в 500 на
    одной битой позиции — выгрузка не отдавалась вовсе. Теперь такая позиция
    не принимается на входе (422 с внятным текстом), а уже лежащие в базе
    битые данные выгрузка переживает (export_safety.to_number).

    Числовые строки приводятся к float: бот и OCR присылают «2» вместо 2.
    """
    if products is None:
        return products
    normalized = []
    for index, item in enumerate(products, 1):
        if not isinstance(item, dict):
            raise ValueError(f"Позиция товара №{index}: ожидался список полей")
        row = dict(item)
        for field in ("qty", "price_no_vat"):
            value = row.get(field)
            if value is None:
                continue
            number = to_number(value)
            if number is None:
                raise ValueError(
                    f"Позиция товара №{index}: «{field}» должно быть числом "
                    f"(сейчас {value!r})"
                )
            row[field] = number
        normalized.append(row)
    return normalized


class NakladnayaBase(BaseModel):
    supplier_id: Optional[int] = None
    supplier_name: Optional[str] = None
    doc_type: Optional[str] = None
    doc_series: Optional[str] = None
    doc_number: Optional[str] = None
    doc_date: Optional[str] = None
    amount: Optional[float] = None
    vat_amount: Optional[float] = None
    # FIX 2026-09-12 (Фаза 2, дефект 14): колонка есть в боевом DDL, но отсутствовала
    # и в models.py, и здесь — клиент физически не мог её заполнить.
    amount_no_vat: Optional[float] = None
    unload_address: Optional[str] = None
    store: Optional[str] = None
    is_verified: bool = False
    is_arrived: bool = False
    is_paid: bool = False
    status: str = "new"
    products: Optional[List[dict]] = None

    @field_validator("status")
    @classmethod
    def validate_status(cls, v):
        return _check_nakladnaya_status(v)

    @field_validator("doc_type")
    @classmethod
    def validate_doc_type(cls, v):
        return _check_nakladnaya_doc_type(v)

    @field_validator("amount", "vat_amount", "amount_no_vat", mode="before")
    @classmethod
    def validate_money_amounts(cls, v):
        return validate_money(v, field_name="Сумма накладной")

    @field_validator("products")
    @classmethod
    def validate_products(cls, v):
        return _check_nakladnaya_products(v)

    @model_validator(mode="after")
    def validate_amounts(self):
        _check_nakladnaya_amounts(self.amount, self.vat_amount)
        return self

class NakladnayaCreate(NakladnayaBase):
    pass

class NakladnayaUpdate(BaseModel):
    supplier_id: Optional[int] = None
    supplier_name: Optional[str] = None
    doc_type: Optional[str] = None
    doc_series: Optional[str] = None
    doc_number: Optional[str] = None
    doc_date: Optional[str] = None
    amount: Optional[float] = None
    vat_amount: Optional[float] = None
    unload_address: Optional[str] = None
    store: Optional[str] = None
    is_verified: Optional[bool] = None
    is_arrived: Optional[bool] = None
    is_paid: Optional[bool] = None
    status: Optional[str] = None
    products: Optional[List[dict]] = None
    amount_no_vat: Optional[float] = None   # дефект 14: как и в NakladnayaBase

    # Те же правила, что и при создании (дефект 12). Без них мусор, который
    # не прошёл в POST /nakladnye, свободно записывался бы через PATCH —
    # а именно PATCH используют переключатели «Проверена/Приехала/Оплачена».
    @field_validator("status")
    @classmethod
    def validate_status(cls, v):
        return _check_nakladnaya_status(v)

    @field_validator("doc_type")
    @classmethod
    def validate_doc_type(cls, v):
        return _check_nakladnaya_doc_type(v)

    @field_validator("amount", "vat_amount", "amount_no_vat", mode="before")
    @classmethod
    def validate_money_amounts(cls, v):
        return validate_money(v, field_name="Сумма накладной")

    @field_validator("products")
    @classmethod
    def validate_products(cls, v):
        return _check_nakladnaya_products(v)

    @model_validator(mode="after")
    def validate_amounts(self):
        # ОГРАНИЧЕНИЕ (дефект 11): схема видит только присланные поля, поэтому
        # частичная правка одного из пары (например только vat_amount=500 при
        # сохранённом amount=100) здесь непроверяема в принципе — значения
        # живут в разных местах. Такую правку отсекает nakladnye_router
        # (_ensure_amounts_consistent), сравнивая присланное со строкой базы.
        _check_nakladnaya_amounts(self.amount, self.vat_amount)
        return self

class SupplierBrief(BaseModel):
    id: int
    name: str
    model_config = ConfigDict(from_attributes=True)

class NakladnayaResponse(NakladnayaBase):
    # Наследует валидаторы NakladnayaBase. Схема мертва (KNOWN_DEAD_SCHEMAS в
    # tests/test_schema_parity.py): nakladnye_router отдаёт dict из _nak_dict,
    # поэтому легас-строки с мусорным status/doc_type не ломают чтение.
    # Если схему когда-нибудь подключат как response_model — это станет
    # проверкой и на выход, и старые грязные записи придётся сначала почистить.
    id: int
    photo_paths: Optional[List[str]] = None
    created_by_bot: bool = False
    created_at: datetime
    supplier: Optional[SupplierBrief] = None
    model_config = ConfigDict(from_attributes=True)


# --- СПРАВОЧНИКИ: магазины и статусы сделок (Этап 2.3 плана замены фронта).
# Чтение — любому авторизованному; запись — только админам (require_admin).

class StoreLocationBase(BaseModel):
    name: str
    address: Optional[str] = None
    phone: Optional[str] = None


class StoreLocationCreate(StoreLocationBase):
    pass


class StoreLocationUpdate(BaseModel):
    name: Optional[str] = None
    address: Optional[str] = None
    phone: Optional[str] = None
    is_active: Optional[bool] = None


class StoreLocationResponse(StoreLocationBase):
    id: int
    is_active: bool
    model_config = ConfigDict(from_attributes=True)


class DealStatusBase(BaseModel):
    name: str
    position: int = 0
    color: Optional[str] = None


class DealStatusCreate(DealStatusBase):
    pass


class DealStatusUpdate(BaseModel):
    name: Optional[str] = None
    position: Optional[int] = None
    color: Optional[str] = None
    is_active: Optional[bool] = None


class DealStatusResponse(DealStatusBase):
    id: int
    is_active: bool
    model_config = ConfigDict(from_attributes=True)


class SavedViewCreate(BaseModel):
    """Слепок вида доски v2 (shell-v2-board.js): ровно те поля, что применяет
    applySavedView. Волна D: виды переехали с localStorage на сервер — они
    переживают смену браузера/машины, а таблица saved_views перестала быть
    мёртвой."""

    name: str = Field(..., min_length=1, max_length=40)
    q: Optional[str] = ""
    store: Optional[str] = None
    statuses: Optional[List[str]] = Field(default_factory=list)
    assignee: Optional[int] = None
    mode: Optional[str] = "board"
    priority: Optional[str] = None
    pay: Optional[str] = None


# --- ГЛОБАЛЬНЫЙ ПОИСК ---

class SearchClientHit(BaseModel):
    id: int
    name: Optional[str] = None
    phone: Optional[str] = None
    unp: Optional[str] = None


class SearchCardHit(BaseModel):
    id: int
    title: Optional[str] = None
    status: Optional[str] = None
    client_name: Optional[str] = None


class SearchSupplierHit(BaseModel):
    id: int
    name: Optional[str] = None
    phone: Optional[str] = None
    unp: Optional[str] = None


class SearchResponse(BaseModel):
    q: str
    clients: List[SearchClientHit] = Field(default_factory=list)
    cards: List[SearchCardHit] = Field(default_factory=list)
    suppliers: List[SearchSupplierHit] = Field(default_factory=list)


# --- ИМПОРТ СЧЁТА (1С) ---

class InvoiceImportParty(BaseModel):
    """Сторона счёта: покупатель или поставщик."""

    name: Optional[str] = None
    unp: Optional[str] = None
    address: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None


class InvoiceImportItem(BaseModel):
    """Позиция счёта (строка товаров)."""

    name: str
    qty: Optional[float] = None
    unit: Optional[str] = None
    price: Optional[float] = None
    amount: Optional[float] = None


class InvoiceImportClientMatch(BaseModel):
    """Существующий клиент, которого удалось опознать по счёту."""

    id: int
    name: str
    unp: Optional[str] = None
    matched_by: str = ""


class InvoiceImportPreview(BaseModel):
    """Разобранный счёт — предпросмотр, в БД ничего не пишется."""

    file_name: str = ""
    source_format: str = ""
    number: Optional[str] = None
    # Имя поля — invoice_date, а не date: в теле класса аннотация
    # `date: Optional[date]` вычисляется ПОСЛЕ присваивания `date = None`,
    # и тип схемы превращается в NoneType (Pydantic: «Input should be None»).
    invoice_date: Optional[date] = None
    supplier: InvoiceImportParty = Field(default_factory=InvoiceImportParty)
    buyer: InvoiceImportParty = Field(default_factory=InvoiceImportParty)
    total: Optional[float] = None
    vat_total: Optional[float] = None
    currency: str = "BYN"
    items: List[InvoiceImportItem] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
    client_match: Optional[InvoiceImportClientMatch] = None
    # Похожие клиенты, когда точного совпадения не нашлось: название в счёте
    # и в CRM может отличаться одной буквой. Привязывать молча нельзя —
    # их показывают, чтобы сделка не уехала к новому клиенту.
    client_candidates: List[InvoiceImportClientMatch] = Field(default_factory=list)
    default_title: str = ""
    # Название покупателя похоже на название поселения («сельсовет» вместо
    # «Фермерское хозяйство "Важное"»). Клиента с таким именем нельзя
    # заводить молча — интерфейс показывает предупреждение и просит
    # подтвердить имя перед созданием сделки.
    buyer_name_suspicious: bool = False
    # Сохранение позиций счёта в описание карточки — выключенная по умолчанию
    # возможность (решение владельца: товары из счёта в CRM не нужны).
    # Включается переменной окружения CRM_INVOICE_ITEMS=1.
    items_enabled: bool = False


class InvoiceImportConfirm(BaseModel):
    """Данные счёта, подтверждённые пользователем (после правок в форме)."""

    file_name: str = ""
    number: Optional[str] = None
    invoice_date: Optional[date] = None
    client_id: Optional[int] = None
    # Имя клиента обязательно, только если клиент не выбран из списка:
    # тогда CRM создаст его сама (по УНП или названию).
    client_name: Optional[str] = None
    client_unp: Optional[str] = None
    client_address: Optional[str] = None
    client_phone: Optional[str] = None
    client_email: Optional[str] = None
    supplier_name: Optional[str] = None
    total: float
    vat_total: Optional[float] = None
    title: Optional[str] = None
    status: str = "Новый запрос"
    payment_due_date: Optional[date] = None
    items: List[InvoiceImportItem] = Field(default_factory=list)
    description: Optional[str] = None
    # Поля окна «Новая сделка»: при импорте счёта они переносятся в карточку.
    priority: Optional[int] = 0
    store_location: Optional[str] = None
    due_date: Optional[date] = None

    @field_validator("client_name")
    @classmethod
    def validate_client_name(cls, v):
        if v is None:
            return None
        name = v.strip()
        if len(name) > 200:
            raise ValueError("Название клиента не может превышать 200 символов")
        return name or None

    @model_validator(mode="after")
    def validate_client_present(self):
        if self.client_id is None and not (self.client_name or "").strip():
            raise ValueError("Укажите клиента")
        return self

    @field_validator("total", mode="before")
    @classmethod
    def validate_total(cls, v):
        value = validate_money(v, field_name="Сумма счёта", allow_zero=False)
        if value is not None and float(value) <= 0:
            raise ValueError("Сумма счёта должна быть больше нуля")
        return value

    @field_validator("status")
    @classmethod
    def validate_status(cls, v):
        if v not in CARD_STATUSES:
            raise ValueError(f"Недопустимый статус: {v}")
        return v

    @field_validator("title")
    @classmethod
    def validate_title(cls, v):
        if v is None:
            return v
        title = v.strip()
        if len(title) > 200:
            raise ValueError("Название карточки не может превышать 200 символов")
        return title or None


class InvoiceImportResult(BaseModel):
    """Итог импорта: что создано."""

    card: CardResponse
    client: ClientResponse
    client_created: bool
    description: str = ""


class InvoiceImportAttachResult(BaseModel):
    """Итог прикрепления счёта к существующей сделке.

    mode — что оказалось в счёте: «sale» (наш счёт клиенту: покупатель —
    клиент сделки) или «purchase» (счёт поставщика: продавец — наш
    поставщик, он попадает в закупку).
    """

    mode: str = "sale"
    card: CardResponse
    client: Optional[ClientResponse] = None
    client_created: bool = False
    supplier: Optional[SupplierResponse] = None
    supplier_created: bool = False
    checklist_item: Optional[ChecklistResponse] = None
    amount_before: float = 0
    amount_after: float = 0
    amount_updated: bool = False
    title_before: str = ""
    title_after: str = ""
    title_changed: bool = False
    file_name: str = ""
    warnings: List[str] = Field(default_factory=list)
