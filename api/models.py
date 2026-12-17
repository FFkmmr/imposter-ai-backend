import uuid
from datetime import datetime, timezone
from datetime import date
from decimal import Decimal
from sqlalchemy import (
    String, Boolean, Integer, DateTime, Date, Numeric, Text, ForeignKey, JSON, Enum as SAEnum
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship
from database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    device_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), unique=True, nullable=False, index=True)
    tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    is_premium: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    premium_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class Category(Base):
    __tablename__ = "categories"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    slug: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    name: Mapped[dict] = mapped_column(JSON, nullable=False)
    description: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    is_premium: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    cover_image_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    word_packs: Mapped[list["WordPack"]] = relationship("WordPack", back_populates="category", cascade="all, delete-orphan")


class WordPack(Base):
    __tablename__ = "word_packs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    category_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("categories.id", ondelete="CASCADE"), nullable=False, index=True)
    locale: Mapped[str] = mapped_column(String(8), nullable=False, index=True)
    civilian_word: Mapped[str] = mapped_column(String(255), nullable=False)
    impostor_word: Mapped[str | None] = mapped_column(String(255), nullable=True)
    difficulty: Mapped[str] = mapped_column(SAEnum("easy", "medium", "hard", name="difficulty_enum"), nullable=False)
    tags: Mapped[list] = mapped_column(JSON, default=list, nullable=False)

    category: Mapped["Category"] = relationship("Category", back_populates="word_packs")


class FeatureConfig(Base):
    __tablename__ = "feature_configs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(String(128), unique=True, nullable=False, index=True)
    value: Mapped[dict] = mapped_column(JSON, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class ProcessedWebhookEvent(Base):
    """Ledger обработанных webhook-событий Adapty — гарантирует идемпотентность
    начисления токенов. event_id — PK (произвольная строка из payload Adapty,
    НЕ UUID). Запись создаётся в той же транзакции, что и обновление User."""

    __tablename__ = "processed_webhook_events"

    event_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    customer_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    tokens_granted: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    # NULL у строк до миграции 0003 = «не измерено» (не ноль).
    user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True, index=True)
    vendor_product_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    price_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    price_local: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)
    currency: Mapped[str | None] = mapped_column(String(8), nullable=True)


class AITopicRequestLog(Base):
    __tablename__ = "ai_topic_request_logs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    device_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, index=True)
    locale: Mapped[str] = mapped_column(String(8), nullable=False)
    sanitized_prompt: Mapped[str] = mapped_column(String(128), nullable=False)
    mode: Mapped[str] = mapped_column(String(16), nullable=False)
    was_rejected: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    fallback_used: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    fallback_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False, index=True)
    # NULL у строк до миграции 0003 = «не измерено» (не ноль).
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tokens_spent: Mapped[int | None] = mapped_column(Integer, nullable=True)
    provider_cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(18, 8), nullable=True)


class ProviderUsage(Base):
    """Один вызов платного апстрима. cost_usd/total_tokens NULL = «не измерено».
    operation='historic' — маркер дня с вызовами до начала учёта (миграция 0003)."""

    __tablename__ = "provider_usage"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    usage_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    operation: Mapped[str] = mapped_column(String(64), nullable=False)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="ok")
    token_metered: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cached_input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(18, 8), nullable=True)
    request_log_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True, index=True)
    user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True, index=True)


class Product(Base):
    """Продукт каталога, заведённый/изменённый через CRM. Строка с product_id из env
    (SUBSCRIPTION_PRODUCT_*) — переопределение его гранта."""

    __tablename__ = "crm_products"

    product_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    purchase_kind: Mapped[str] = mapped_column(String(32), nullable=False, default="subscription")
    tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class CrmOverride(Base):
    """Переопределения настроек и тарифов из CRM поверх .env (resource: setting | tariff)."""

    __tablename__ = "crm_overrides"

    resource: Mapped[str] = mapped_column(String(16), primary_key=True)
    item_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON, nullable=False)
    actor: Mapped[str | None] = mapped_column(String(255), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class CrmCredential(Base):
    """Секрет, записанный из CRM: Fernet-шифротекст поверх значения .env."""

    __tablename__ = "crm_credentials"

    credential_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    value_enc: Mapped[str] = mapped_column(Text, nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class AdminGrant(Base):
    """Ledger ручных выдач подписки из CRM; grant_id — ключ идемпотентности."""

    __tablename__ = "admin_subscription_grants"

    grant_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, index=True)
    product_id: Mapped[str] = mapped_column(String(255), nullable=False)
    expires_in_days: Mapped[int] = mapped_column(Integer, nullable=False)
    tokens_granted: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class CloudPaymentsCheckout(Base):
    """Выданная агрегатором BroadApps ссылка на оплату. provider_payment_id — платёж агрегатора,
    к которому опрос статуса привязал ссылку (id ссылки и id платежа могут различаться).
    Сами оплаты журналируются в processed_webhook_events (event_id ``cp-txn:{payment_id}``)."""

    __tablename__ = "cloudpayments_checkouts"

    payment_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, index=True)
    product_id: Mapped[str] = mapped_column(String(128), nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    provider_payment_id: Mapped[str | None] = mapped_column(String(128), nullable=True, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
