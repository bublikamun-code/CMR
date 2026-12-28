from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    event,
    text,
)
from sqlalchemy.orm import backref, relationship

from database import Base


class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True, index=True)
    username = Column(String, unique=True, index=True)
    hashed_password = Column(String)
    role = Column(String, default="manager")
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    # Пункт 15 плана v2: отключение вместо удаления. NOT NULL и дефолт 1 —
    # «отключён» должно быть явным действием администратора (миграция 0014).
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))
    cards = relationship("Card", back_populates="owner")


class RevokedAuthToken(Base):
    """Серверный список отозванных JWT-ключей.

    В таблицу попадает только ключ токена, а не сам JWT. Это позволяет всем
    процессам Uvicorn видеть один и тот же отзыв, не сохраняя bearer-секреты.
    """
    __tablename__ = "revoked_auth_tokens"
    __table_args__ = (
        Index("ux_revoked_auth_tokens_token_key", "token_key", unique=True),
        Index("ix_revoked_auth_tokens_expires_at", "expires_at"),
    )

    id = Column(Integer, primary_key=True)
    token_key = Column(String(512), nullable=False)
    expires_at = Column(DateTime, nullable=True)
    revoked_at = Column(DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))


# Совместимое короткое имя для кода, которому удобнее говорить о токенах.
RevokedToken = RevokedAuthToken

class Client(Base):
    __tablename__ = "clients"
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, index=True)
    phone = Column(String, nullable=True)
    email = Column(String, nullable=True)
    unp = Column(String, nullable=True, index=True)
    address = Column(String, nullable=True)
    contact_person = Column(String, nullable=True)
    note = Column(String, nullable=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))
    cards = relationship("Card", back_populates="client")

class ClientPayment(Base):
    # Фидбек 18.09: приход денег от клиента (баланс клиента). Аванс без
    # сделки — card_id NULL; оплата по сделке — card_id заполнен.
    # Баланс клиента = Σ amount приходов − Σ total_amount его карточек.
    # Волна C (24.10): касса клиента — журнал, а не строки для правки:
    #   kind   — deposit (взнос) | refund (сторно-возврат); сумма всегда
    #            положительная, знак определяется kind;
    #   paid_at — дата платежа (можно задним числом: когда ДЕНЬГИ, а не когда
    #            строка; касса дня считается по ней);
    #   method — способ: наличные | карта | рс (справочно).
    __tablename__ = "client_payments"
    id = Column(Integer, primary_key=True, index=True)
    client_id = Column(Integer, ForeignKey("clients.id", ondelete="CASCADE"), nullable=False, index=True)
    card_id = Column(Integer, ForeignKey("cards.id", ondelete="SET NULL"), nullable=True, index=True)
    amount = Column(Numeric(12, 2), nullable=False)
    kind = Column(String(10), default="deposit", nullable=False, index=True)
    method = Column(String(20), nullable=True)
    paid_at = Column(DateTime, nullable=True)
    note = Column(String(500), nullable=True)
    created_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)


class ClientPaymentAllocation(Base):
    # Привязка средств клиента к карточке (волна C, 24.10). Деньги живут в
    # кассе клиента (client_payments), покрытие счёта — в card.paid_amount;
    # привязка — явная операция между ними.
    # Инварианты (поддерживаются роутерами, см. card_details_router):
    #   card.paid_amount == Σ активных привязок этой карточки;
    #   Σ активных привязок клиента (без переноса истории) ≤ касса
    #   (Σ deposit − Σ refund). Перенос истории (source='migration') денег
    #   кассы не касается: он объясняет оплату списанных сделок, но не
    #   вычитается из свободного остатка клиента (решение владельца
    #   28.12.2026 — «шлейф старых операций не должен тянуться»).
    # source: payment — оплата деньгами по этой карточке;
    #         balance — закрытие счёта из свободного остатка клиента;
    #         migration — перенос paid_amount, существовавшего до механики;
    #         amount — привязка, созданная подгонкой оплаты под сумму сделки.
    # status: active | annulled (отмена покрытия; кассу не двигает).
    __tablename__ = "client_payment_allocations"
    id = Column(Integer, primary_key=True, index=True)
    client_id = Column(Integer, ForeignKey("clients.id", ondelete="CASCADE"), nullable=True, index=True)
    card_id = Column(Integer, ForeignKey("cards.id", ondelete="SET NULL"), nullable=False, index=True)
    payment_id = Column(Integer, ForeignKey("client_payments.id", ondelete="SET NULL"), nullable=True)
    amount = Column(Numeric(12, 2), nullable=False)
    source = Column(String(12), default="payment", nullable=False)
    status = Column(String(10), default="active", nullable=False, index=True)
    note = Column(String(500), nullable=True)
    created_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)

class Supplier(Base):
    __tablename__ = "suppliers"
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, index=True)
    phone = Column(String, nullable=True)
    email = Column(String, nullable=True)
    unp = Column(String, nullable=True, index=True)
    address = Column(String, nullable=True)
    contact_person = Column(String, nullable=True)
    note = Column(String, nullable=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))
    # Пункты чек-листов, закреплённые за поставщиком —
    # так же, как карточки закреплены за клиентом.
    checklist_items = relationship("CardChecklist", back_populates="supplier")

class Tag(Base):
    __tablename__ = "tags"
    # FIX 2026-11-24 (аудит справочников): уникальность имени тега жила
    # ТОЛЬКО в боевой БД — её создавала миграция 0018 (ix_tags_name по
    # (tenant_id, name)). В models.py стоял index=True, то есть обычный
    # индекс, а на create_all-схеме (свежая установка, Docker, восстановление
    # из бэкапа без migrate.py) не было НИКАКОГО ограничения: тег с тем же
    # именем создавался дважды, и фильтр по тегу отдавал лишние строки.
    # Имя индекса — как в боевой БД, чтобы health_checks.REQUIRED_INDEXES и
    # фактический DDL совпадали.
    __table_args__ = (
        Index("ix_tags_name", "tenant_id", "name", unique=True),
    )
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String)
    color = Column(String, default="#4f7cf5")
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)

class CardTag(Base):
    __tablename__ = "card_tags"
    card_id = Column(Integer, ForeignKey("cards.id", ondelete="CASCADE"), primary_key=True)
    tag_id = Column(Integer, ForeignKey("tags.id", ondelete="CASCADE"), primary_key=True)

class WriteoffGroup(Base):
    __tablename__ = "writeoff_groups"
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)
    client_id = Column(Integer, ForeignKey("clients.id", ondelete="SET NULL"), nullable=True, index=True)
    store_location = Column(String, nullable=True)
    total_amount = Column(Numeric(12, 2), default=0.0)
    invoice_number = Column(String, nullable=True)
    invoice_date = Column(String, nullable=True)
    written_off = Column(Boolean, default=False)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    cards = relationship("Card", back_populates="writeoff_group")
    transactions = relationship("Transaction", back_populates="writeoff_group")

class Card(Base):
    __tablename__ = "cards"
    id = Column(Integer, primary_key=True, index=True)
    title = Column(String, index=True)
    description = Column(Text, nullable=True)
    status = Column(String, default="Новый запрос", index=True)
    total_amount = Column(Numeric(12, 2), default=0.0)
    paid_amount = Column(Numeric(12, 2), default=0.0)
    payment_status = Column(String, default="Не оплачен")
    # Индексы на дату оплаты/срока — А-3 (аудит 2026-10-05): это фильтры
    # sync_overdue и списков; без индекса скан деградирует линейно с ростом.
    payment_due_date = Column(Date, nullable=True, index=True)
    # Условие оплаты (не факт оплаты): deferred/full/partial_deferred. NULL — не выбраны.
    payment_terms = Column(String(30), nullable=True)
    store_location = Column(String, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))
    owner_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    client_id = Column(Integer, ForeignKey("clients.id", ondelete="SET NULL"), nullable=True, index=True)
    sender_email = Column(String(255), nullable=True)
    is_deleted = Column(Boolean, default=False, index=True)
    due_date = Column(Date, nullable=True, index=True)
    priority = Column(Integer, default=0)
    position = Column(Integer, default=0, index=True)
    writeoff_group_id = Column(Integer, ForeignKey("writeoff_groups.id", ondelete="SET NULL"), nullable=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)

    owner = relationship("User", back_populates="cards")
    client = relationship("Client", back_populates="cards")
    writeoff_group = relationship("WriteoffGroup", back_populates="cards")
    attachments = relationship("CardAttachment", back_populates="card", cascade="all, delete-orphan")
    checklists = relationship("CardChecklist", back_populates="card", cascade="all, delete-orphan")
    transactions = relationship("Transaction", back_populates="card")
    tags = relationship("Tag", secondary="card_tags", backref="cards")

class CardAttachment(Base):
    __tablename__ = "card_attachments"
    id = Column(Integer, primary_key=True, index=True)
    file_name = Column(String)
    file_path = Column(String)
    uploaded_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))
    card_id = Column(Integer, ForeignKey("cards.id", ondelete="CASCADE"))
    card = relationship("Card", back_populates="attachments")

class CardChecklist(Base):
    __tablename__ = "card_checklists"
    id = Column(Integer, primary_key=True, index=True)
    company_name = Column(String, index=True)
    amount = Column(Numeric(12, 2), default=0.0)
    is_paid = Column(Boolean, default=False)
    is_secondary_check = Column(Boolean, default=False)
    note = Column(String, nullable=True)
    # Фидбек 18.09: процесс закупки v2 — «Заказано»/«Получено».
    ordered = Column(Boolean, default=False)
    received = Column(Boolean, default=False)
    invoice_file_name = Column(String, nullable=True)
    invoice_file_path = Column(String, nullable=True)
    # Поставщик выбирается из справочника. company_name остаётся как
    # текстовый снимок названия — для старых записей и на случай,
    # если поставщика удалят из справочника.
    supplier_id = Column(Integer, ForeignKey("suppliers.id", ondelete="SET NULL"), nullable=True, index=True)
    card_id = Column(Integer, ForeignKey("cards.id", ondelete="CASCADE"))
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))
    card = relationship("Card", back_populates="checklists")
    # ChecklistResponse включает supplier, а FastAPI сериализует ответ уже
    # после того, как роутер закрыл сессию в finally. При ленивой загрузке
    # это давало DetachedInstanceError и 500 на ровном месте.
    # joined — связь подтягивается тем же запросом, объект остаётся полным.
    supplier = relationship("Supplier", back_populates="checklist_items", lazy="joined")

class Transaction(Base):
    __tablename__ = "transactions"
    # FIX 2026-09-30 (аудит денег): uq_remainder_per_card жил ТОЛЬКО как побочный
    # продукт миграции 0004 — в models.py его не было, поэтому ни одна схема,
    # построенная create_all, защиты не получала: свежая установка, том Docker,
    # восстановление из бэкапа без прогона migrate.py и любая tenant-БД.
    # На такой схеме два параллельных вызова trigger_from_card проходили оба
    # (там чистый check-then-insert, writer slot не резервируется) и оставляли
    # ДВЕ записи-остатка по полной сумме сделки: реестр отдавал parts_count: 2,
    # а удаление возвращало деньги только в rest_rows[0], то есть вторая сумма
    # висела до ручного repair-writeoffs.
    #
    # Условие взято из самой миграции 0004 — важно, чтобы оно совпадало с боевой
    # БД, иначе приложение и схема разойдутся на существующих данных.
    __table_args__ = (
        Index(
            "uq_remainder_per_card",
            "card_id",
            unique=True,
            sqlite_where=text(
                "card_id IS NOT NULL AND is_document = 0 "
                "AND (invoice_number IS NULL OR invoice_number = '') "
                "AND is_warehouse_writeoff = 0"
            ),
        ),
        # FIX 2026-11-24 (аудит накладных): индекса по номеру накладной не
        # было НИГДЕ — ни в models.py, ни в боевой БД (проверено по DDL
        # transactions). Из-за этого services/invoices.py (find_invoice_document,
        # invoice_parts, live_invoice_parts) при каждой операции с накладной
        # вычитывал ВСЕ не-документные транзакции tenant'а и фильтровал их по
        # номеру уже в Python. Индекс (tenant_id, invoice_number) — ровно тот
        # префикс, по которому идёт такой поиск; имя ix_transactions_tenant_invoice_number
        # совпадает с тем, что создаёт миграция 0026, поэтому create_all-схема
        # и боевая БД не расходятся.
        Index(
            "ix_transactions_tenant_invoice_number",
            "tenant_id",
            "invoice_number",
        ),
    )
    id = Column(Integer, primary_key=True, index=True)
    date = Column(DateTime, default=lambda: datetime.now(timezone.utc), index=True)
    company_name = Column(String, index=True)
    amount = Column(Numeric(12, 2))
    store_location = Column(String)
    invoice_number = Column(String, nullable=True)
    invoice_date = Column(String, nullable=True)
    is_calculated = Column(Boolean, default=False)
    is_invoice_issued = Column(Boolean, default=False)
    is_written_off = Column(Boolean, default=False)
    is_secondary_check = Column(Boolean, default=False)
    print_status = Column(String, default="Печать")
    note = Column(String, nullable=True)
    is_document = Column(Boolean, default=False, index=True)
    is_invoice_doc = Column(Boolean, default=False)
    is_bill_doc = Column(Boolean, default=False)
    is_warehouse_writeoff = Column(Boolean, default=False)
    card_id = Column(Integer, ForeignKey("cards.id", ondelete="SET NULL"), nullable=True, index=True)
    writeoff_group_id = Column(Integer, ForeignKey("writeoff_groups.id", ondelete="SET NULL"), nullable=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))
    card = relationship("Card", back_populates="transactions")
    writeoff_group = relationship("WriteoffGroup", back_populates="transactions")

class ActivityLog(Base):
    __tablename__ = "activity_log"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    # А-3 (аудит 2026-10-05): самая растущая таблица проекта, лента карточки
    # фильтрует по card_id — без индекса каждый Open карточки сканирует всё.
    card_id = Column(Integer, ForeignKey("cards.id", ondelete="SET NULL"), index=True)
    action = Column(String, nullable=False)
    details = Column(Text, nullable=True)
    # Ключ идемпотентности импорта почты, миграция 0019. До него Message-ID
    # искался подстрокой в details, а туда пишется ТЕЛО письма — и любой ответ
    # с процитированными заголовками оригинала считался дублем и помечался
    # \Seen, то есть терялся навсегда (аудит 2026-09-30, К-1). Заполняется
    # только записями «Импорт почты», у всего остального журнала NULL.
    email_message_id = Column(String(255), nullable=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), index=True)


# ============================================================
# v2.2 — Версионирование записей
# ============================================================

class RecordVersion(Base):
    __tablename__ = "record_versions"
    # FIX 2026-09-03: уникальность (table_name, record_id, version) — в проде
    # индекс добавлен миграцией, тут для новых БД (create_all тенант-движков).
    __table_args__ = (
        Index(
            "ux_record_versions_t_r_v",
            "table_name",
            "record_id",
            "version",
            unique=True,
        ),
    )
    id = Column(Integer, primary_key=True, index=True)
    table_name = Column(String(50), nullable=False, index=True)
    record_id = Column(Integer, nullable=False, index=True)
    version = Column(Integer, nullable=False)
    data_snapshot = Column(Text, nullable=False)  # JSON снимка
    changed_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    change_type = Column(String(20), nullable=False)  # 'create', 'update', 'delete'
    changed_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)


# ============================================================
# v2.2 — Кастомные объекты (динамическая модель данных)
# ============================================================

class CustomObjectType(Base):
    __tablename__ = "custom_object_types"
    # FIX 2026-11-24 (аудит справочников): уникальность имени — в пределах
    # tenant, как в боевой БД (миграция 0018: ix_custom_object_types_name по
    # (tenant_id, name)). Раньше в модели стояло unique=True, то есть
    # ГЛОБАЛЬНАЯ уникальность: на схеме, собранной create_all, второй tenant
    # не мог завести объект с тем же системным именем — 500 вместо 400.
    __table_args__ = (
        Index("ix_custom_object_types_name", "tenant_id", "name", unique=True),
    )
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100))
    label = Column(String(200), nullable=False)
    icon = Column(String(50), nullable=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

class CustomFieldDef(Base):
    __tablename__ = "custom_field_defs"
    id = Column(Integer, primary_key=True, index=True)
    object_type_id = Column(Integer, ForeignKey("custom_object_types.id", ondelete="CASCADE"))
    name = Column(String(100), nullable=False)
    label = Column(String(200), nullable=False)
    field_type = Column(String(50), nullable=False)  # text, number, select, date, relation, currency, boolean, file
    is_required = Column(Boolean, default=False)
    options = Column(Text, nullable=True)  # JSON: [{"label":"...","value":"..."}]
    relation_target = Column(String(100), nullable=True)  # имя связанного объекта
    position = Column(Integer, default=0)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)

class CustomRecord(Base):
    __tablename__ = "custom_records"
    id = Column(Integer, primary_key=True, index=True)
    object_type_id = Column(Integer, ForeignKey("custom_object_types.id"))
    created_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

class CustomFieldValue(Base):
    __tablename__ = "custom_field_values"
    id = Column(Integer, primary_key=True, index=True)
    record_id = Column(Integer, ForeignKey("custom_records.id", ondelete="CASCADE"))
    field_def_id = Column(Integer, ForeignKey("custom_field_defs.id"))
    value_text = Column(Text, nullable=True)
    value_number = Column(Numeric, nullable=True)
    value_boolean = Column(Boolean, nullable=True)
    value_date = Column(DateTime, nullable=True)
    value_json = Column(Text, nullable=True)
    value_relation = Column(Integer, ForeignKey("custom_records.id"), nullable=True)


# ============================================================
# v2.2 — Справочники
# ============================================================

class StoreLocation(Base):
    __tablename__ = "store_locations"
    # FIX 2026-11-24 (аудит справочников): магазин с тем же названием в
    # пределах tenant запрещён unique-индексом — ровно как в боевой БД
    # (миграция 0018: ix_store_locations_name по (tenant_id, name)).
    # В models.py индекса не было вовсе, поэтому на схеме, собранной
    # create_all, дубли магазинов создавались свободно, и фильтр по магазину
    # отдавал лишние строки.
    __table_args__ = (
        Index("ix_store_locations_name", "tenant_id", "name", unique=True),
    )
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False)
    address = Column(Text, nullable=True)
    phone = Column(String(50), nullable=True)
    is_active = Column(Boolean, default=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)

class DealStatus(Base):
    __tablename__ = "deal_statuses"
    # FIX 2026-11-24 (аудит справочников): см. StoreLocation — уникальность
    # имени статуса в пределах tenant (миграция 0018).
    __table_args__ = (
        Index("ix_deal_statuses_name", "tenant_id", "name", unique=True),
    )
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False)
    position = Column(Integer, default=0)
    color = Column(String(20), nullable=True)
    is_active = Column(Boolean, default=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)


# ============================================================
# v2.2 — Воркфлоу
# ============================================================

class Workflow(Base):
    __tablename__ = "workflows"
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(200), nullable=False)
    description = Column(Text, nullable=True)
    is_active = Column(Boolean, default=False)
    created_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

class WorkflowTrigger(Base):
    __tablename__ = "workflow_triggers"
    id = Column(Integer, primary_key=True, index=True)
    workflow_id = Column(Integer, ForeignKey("workflows.id", ondelete="CASCADE"))
    trigger_type = Column(String(50), nullable=False)  # record_event, manual, schedule, webhook
    config = Column(Text, nullable=False)  # JSON
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

class WorkflowStep(Base):
    __tablename__ = "workflow_steps"
    id = Column(Integer, primary_key=True, index=True)
    workflow_id = Column(Integer, ForeignKey("workflows.id", ondelete="CASCADE"))
    parent_step_id = Column(Integer, ForeignKey("workflow_steps.id"), nullable=True)
    step_type = Column(String(50), nullable=False)  # action, condition, delay
    action_type = Column(String(50), nullable=True)  # create_record, update_record, send_email, http_request
    config = Column(Text, nullable=False)  # JSON
    position = Column(Integer, default=0)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)

class WorkflowRun(Base):
    __tablename__ = "workflow_runs"
    id = Column(Integer, primary_key=True, index=True)
    workflow_id = Column(Integer, ForeignKey("workflows.id", ondelete="SET NULL"))
    trigger_id = Column(Integer, ForeignKey("workflow_triggers.id", ondelete="SET NULL"), nullable=True)
    status = Column(String(20), default="running")  # running, completed, failed
    input_data = Column(Text, nullable=True)  # JSON
    output_data = Column(Text, nullable=True)  # JSON
    error = Column(Text, nullable=True)
    started_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    completed_at = Column(DateTime, nullable=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)


# ============================================================
# v2.2 — Webhooks
# ============================================================

class Webhook(Base):
    __tablename__ = "webhooks"
    id = Column(Integer, primary_key=True, index=True)
    url = Column(String(500), nullable=False)
    # Fernet-токен имеет большую длину, чем прежний legacy VARCHAR(200).
    # В БД хранится только ciphertext; plaintext в ORM/API не возвращается.
    secret = Column(Text, nullable=True)
    events = Column(Text, nullable=False)  # JSON: ["card.created", "card.updated"]
    is_active = Column(Boolean, default=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class WebhookDelivery(Base):
    """Аудит одной доставки: без URL и секрета, но с payload для рестарта.

    Payload (волна D, миграция 0024) хранится, чтобы процесс, переживший
    рестарт, мог доставить незавершённые события: до этого body существовал
    только в памяти воркера, и строка 'queued' после рестарта висела вечно.
    URL и секрет по-прежнему не хранятся — их доставка читает из webhooks.
    """

    __tablename__ = "webhook_deliveries"
    id = Column(Integer, primary_key=True, index=True)
    correlation_id = Column(String(36), nullable=False, unique=True, index=True)
    webhook_id = Column(
        Integer,
        ForeignKey("webhooks.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    event = Column(String(100), nullable=False, index=True)
    status = Column(String(32), nullable=False, default="queued", index=True)
    attempt_count = Column(Integer, nullable=False, default=0)
    next_attempt_at = Column(DateTime, nullable=True, index=True)
    last_error_code = Column(String(64), nullable=True)
    response_status = Column(Integer, nullable=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), index=True)
    completed_at = Column(DateTime, nullable=True)
    payload = Column(Text, nullable=True)


class WebhookAttempt(Base):
    """Одна попытка доставки; диагностика хранит только стабильный код."""

    __tablename__ = "webhook_attempts"
    id = Column(Integer, primary_key=True, index=True)
    delivery_id = Column(
        Integer,
        ForeignKey("webhook_deliveries.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    attempt_number = Column(Integer, nullable=False)
    status = Column(String(32), nullable=False)
    error_code = Column(String(64), nullable=True)
    response_status = Column(Integer, nullable=True)
    started_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    completed_at = Column(DateTime, nullable=True)
    __table_args__ = (
        Index(
            "ux_webhook_attempts_delivery_number",
            "delivery_id",
            "attempt_number",
            unique=True,
        ),
    )


# ============================================================
# v2.2 — Сохранённые представления
# ============================================================

class SavedView(Base):
    __tablename__ = "saved_views"
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(200), nullable=False)
    view_type = Column(String(20), default="table")  # table, kanban, calendar
    target_page = Column(String(50), nullable=False)  # kanban, payments, documents
    filters = Column(Text, nullable=True)  # JSON
    sort_by = Column(String(100), nullable=True)
    sort_direction = Column(String(10), default="asc")
    group_by = Column(String(100), nullable=True)
    is_default = Column(Boolean, default=False)
    created_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


# ============================================================
# Задачи (отдельные поручения, не привязанные жёстко к сделкам)
# ============================================================

class Task(Base):
    __tablename__ = "tasks"
    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(255), nullable=False, index=True)
    description = Column(Text, nullable=True)
    # todo | in_work | done
    status = Column(String(20), default="todo", index=True)
    due_date = Column(DateTime, nullable=True, index=True)
    priority = Column(Integer, default=0)
    assignee_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    creator_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    # Опциональная связь со сделкой/клиентом — для контекста в списке
    card_id = Column(Integer, ForeignKey("cards.id", ondelete="SET NULL"), nullable=True, index=True)
    client_id = Column(Integer, ForeignKey("clients.id", ondelete="SET NULL"), nullable=True, index=True)
    # Снимки названий: карточка может жить в tenant-базе, недоступной
    # читающему задачи (паттерн CardChecklist.company_name)
    card_title_snapshot = Column(String(255), nullable=True)
    client_name_snapshot = Column(String(255), nullable=True)
    completed_at = Column(DateTime, nullable=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    # joined — сериализация ответа идёт после закрытия сессии (см. CardChecklist)
    assignee = relationship("User", foreign_keys=[assignee_id], lazy="joined")


class TaskChecklistItem(Base):
    """Подзадача-пункт чек-листа внутри задачи."""
    __tablename__ = "task_checklist_items"
    id = Column(Integer, primary_key=True, index=True)
    task_id = Column(Integer, ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False, index=True)
    title = Column(String(255), nullable=False)
    is_done = Column(Boolean, default=False, index=True)
    position = Column(Integer, default=0)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    # FIX 2026-09-11 (Фаза 2): passive_deletes=True — удаление подзадач отдаём
    # базе, в DDL есть FOREIGN KEY(task_id) ... ON DELETE CASCADE. Без этого ORM
    # сначала выполнял UPDATE task_checklist_items SET task_id=NULL, а колонка
    # NOT NULL, поэтому удаление задачи с подзадачами падало в IntegrityError (500).
    task = relationship("Task", backref=backref("checklist_items", passive_deletes=True))


# ============================================================
# Лента уведомлений
# ============================================================

# ============================================================
# Накладные (ТН / ТТН / УПД) — приём от магазинов через бот
# ============================================================

def nakladnaya_doc_key(doc_series, doc_number):
    """Нормализованный ключ документа: (серия strip+upper, номер только цифры).

    FIX 2026-09-12 (Фаза 2, дефект 7): по этому ключу накладные сравниваются
    на дубль. Сырые строки не годятся — в боевых данных соседствуют
    «ТТН 4881030» и «ТТН4881030», а telegram-бот присылает серию в другом
    регистре и с пробелами (tests/test_nakladnye_dedup.py::
    test_bot_check_duplicate_normalizes). Правило совпадает с тем, что уже
    применял bot_check_duplicate, но теперь оно выражено в колонках и
    защищено уникальным индексом, а не только проверкой в коде.

    Возвращает (series, number):
      - series — ВСЕГДА строка, пустая при отсутствии серии. В уникальном
        индексе SQLite NULL не равен NULL, поэтому две записи без серии
        с одним номером дублями бы не считались;
      - number — None, если цифр в номере нет вовсе. Такие записи (ботский
        fallback «Не распознано», документы без номера) под индекс не попадают
        и могут повторяться: блокировать их означало бы терять приём документа.
    """
    series = (doc_series or "").strip().upper()
    number = "".join(ch for ch in (doc_number or "") if ch.isdigit())
    return series, (number or None)


class Nakladnaya(Base):
    __tablename__ = "nakladnye"
    # FIX 2026-09-12 (Фаза 2, дефект 7): уникальность накладной на уровне БД.
    #
    # Приём шёл через check-then-insert двумя отдельными запросами
    # (бот: GET /nakladnye/bot/check-duplicate, затем POST /nakladnye/bot/create),
    # а CRM-создание не проверяло дубли вовсе. Между проверкой и вставкой
    # любая параллельная отправка того же документа плодила вторую запись.
    # Код эту гонку закрыть не может в принципе — нужен индекс.
    #
    # Индекс частичный: строки без номера (doc_number_norm IS NULL) исключены,
    # иначе ботский fallback «Не распознано» можно было бы принять ровно один раз.
    # На боевой БД нарушений нет (14 записей, дублей по номеру ноль — см.
    # PROGRESS.md), поэтому миграция 0005 безопасна; она всё равно проверяет
    # дубли перед созданием индекса и отказывается их чистить молча.
    __table_args__ = (
        Index(
            "uq_nakladnye_doc_key",
            "tenant_id", "doc_series_norm", "doc_number_norm",
            unique=True,
            sqlite_where=text("doc_number_norm IS NOT NULL AND doc_number_norm <> ''"),
        ),
    )
    id = Column(Integer, primary_key=True, index=True)
    supplier_id = Column(Integer, ForeignKey("suppliers.id", ondelete="SET NULL"), nullable=True, index=True)
    supplier_name = Column(String, index=True)
    doc_type = Column(String(20), nullable=True)  # ТН, ТТН, УПД
    doc_series = Column(String(50), nullable=True)
    doc_number = Column(String(50), nullable=True, index=True)
    # Производные ключи для уникального индекса (см. nakladnaya_doc_key).
    # Заполняются слушателем _nakladnaya_sync_doc_key при каждой вставке и
    # правке, поэтому отдельного внимания в роутерах не требуют. Клиенту они
    # не отдаются и не принимаются от него (SERVER_MANAGED в метатестах паритета).
    doc_series_norm = Column(String(50), nullable=True)
    doc_number_norm = Column(String(50), nullable=True)
    doc_date = Column(String(20), nullable=True)
    amount = Column(Numeric(12, 2), nullable=True)  # с НДС
    vat_amount = Column(Numeric(12, 2), nullable=True)  # сумма НДС
    # FIX 2026-09-12 (Фаза 2, дефект 14): колонка есть в боевом DDL (добавлена
    # migrate_add_nakladnye.py), но в модели отсутствовала — клиент не мог её
    # ни прочитать, ни заполнить. Сумма без НДС нужна для сверки с поставщиком
    # и для Excel-выгрузки, где товары идут в ценах без НДС (price_no_vat).
    amount_no_vat = Column(Numeric(12, 2), nullable=True)  # без НДС
    unload_address = Column(String(255), nullable=True)
    store = Column(String(100), nullable=True, index=True)
    is_verified = Column(Boolean, default=False)
    is_arrived = Column(Boolean, default=False)
    is_paid = Column(Boolean, default=False)
    status = Column(String(20), default="new", index=True)  # new, verified, arrived, paid
    photo_paths = Column(Text, nullable=True)  # JSON array of file paths
    products_json = Column(Text, nullable=True)  # JSON array of product line items
    excel_path = Column(String(255), nullable=True)  # generated Excel filename
    created_by_bot = Column(Boolean, default=False)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    supplier = relationship("Supplier", lazy="joined")


@event.listens_for(Nakladnaya, "before_insert")
@event.listens_for(Nakladnaya, "before_update")
def _nakladnaya_sync_doc_key(mapper, connection, target):
    """Держит производные ключи документа в синхроне с сырыми полями.

    Слушатель, а не явный пересчёт в роутерах: накладную пишут четыре
    эндпоинта (CRM/bot × create/update), и ещё могут писать напрямую через ORM
    (миграции данных, скрипты, тесты). Одна точка, которую нельзя забыть.

    Ограничения, о которых надо помнить (проверены на копии боевой схемы):
      - пакетные UPDATE вида session.query(Nakladnaya).update({...}) события
        ORM НЕ вызывают. Сейчас так меняется только supplier_name
        (suppliers_router), поэтому ключи не затрагиваются; при добавлении
        пакетной правки doc_series/doc_number колонки *_norm придётся
        пересчитать в том же запросе;
      - вставка сырым SQL мимо ORM оставит ключи пустыми, и такая строка под
        частичный индекс не попадёт. В приложении nakladnye создаются только
        через ORM (create_nakladnaya и bot_create_nakladnaya), других мест нет.
    """
    target.doc_series_norm, target.doc_number_norm = nakladnaya_doc_key(
        target.doc_series, target.doc_number)


class Notification(Base):
    __tablename__ = "notifications"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    # task_assigned | task_due | task_done | task_overdue |
    # card_created | card_updated | card_overdue | card_payment | client_created
    type = Column(String(30), nullable=False, index=True)
    title = Column(String(255), nullable=False)
    details = Column(Text, nullable=True)
    entity_type = Column(String(20), nullable=True)   # task | card | client
    entity_id = Column(Integer, nullable=True)
    is_read = Column(Boolean, default=False, index=True)
    # А-3 (аудит 2026-10-05): Retention фильтрует устаревшие уведомления
    # по read_at — без индекса очистка сканирует всю таблицу.
    read_at = Column(DateTime, nullable=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), index=True)
