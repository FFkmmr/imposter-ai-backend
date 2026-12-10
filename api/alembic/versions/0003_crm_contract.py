"""CRM Admin API contract: provider usage, catalog, overrides, credentials, grants

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-11

"""
from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from alembic import op

revision: str = "0003"
down_revision: Union[str, None] = "0002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "provider_usage",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("usage_date", sa.Date(), nullable=False),
        sa.Column("provider", sa.String(64), nullable=False),
        sa.Column("operation", sa.String(64), nullable=False),
        sa.Column("model", sa.String(128), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="ok"),
        sa.Column("token_metered", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("cached_input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("total_tokens", sa.Integer(), nullable=True),
        sa.Column("cost_usd", sa.Numeric(18, 8), nullable=True),
        sa.Column("request_log_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_index("ix_provider_usage_usage_date", "provider_usage", ["usage_date"])
    op.create_index("ix_provider_usage_request_log_id", "provider_usage", ["request_log_id"])
    op.create_index("ix_provider_usage_user_id", "provider_usage", ["user_id"])

    op.add_column("ai_topic_request_logs", sa.Column("duration_ms", sa.Integer(), nullable=True))
    op.add_column("ai_topic_request_logs", sa.Column("tokens_spent", sa.Integer(), nullable=True))
    op.add_column("ai_topic_request_logs", sa.Column("provider_cost_usd", sa.Numeric(18, 8), nullable=True))

    # Вызовы OpenAI до этой миграции не учитывались: дни, где они могли быть,
    # помечаются маркером «не измерено», иначе отсутствие строки читалось бы как ноль.
    op.execute(
        """
        INSERT INTO provider_usage (id, created_at, usage_date, provider, operation, status, token_metered)
        SELECT gen_random_uuid(), min(created_at), (created_at AT TIME ZONE 'UTC')::date,
               'openai', 'historic', 'unknown', true
        FROM ai_topic_request_logs
        WHERE fallback_used = false OR fallback_reason IN ('ai_unavailable', 'moderation_rejected')
        GROUP BY (created_at AT TIME ZONE 'UTC')::date
        """
    )

    op.add_column("processed_webhook_events", sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("processed_webhook_events", sa.Column("vendor_product_id", sa.String(255), nullable=True))
    op.add_column("processed_webhook_events", sa.Column("price_usd", sa.Numeric(12, 4), nullable=True))
    op.add_column("processed_webhook_events", sa.Column("price_local", sa.Numeric(14, 4), nullable=True))
    op.add_column("processed_webhook_events", sa.Column("currency", sa.String(8), nullable=True))
    op.create_index("ix_processed_webhook_events_user_id", "processed_webhook_events", ["user_id"])
    op.execute(
        """
        UPDATE processed_webhook_events AS e SET user_id = u.id
        FROM users AS u WHERE lower(e.customer_user_id) = u.device_id::text
        """
    )

    op.create_table(
        "crm_products",
        sa.Column("product_id", sa.String(128), primary_key=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("purchase_kind", sa.String(32), nullable=False, server_default="subscription"),
        sa.Column("tokens", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_table(
        "crm_overrides",
        sa.Column("resource", sa.String(16), primary_key=True),
        sa.Column("item_id", sa.String(100), primary_key=True),
        sa.Column("value", postgresql.JSON(), nullable=False),
        sa.Column("actor", sa.String(255), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_table(
        "crm_credentials",
        sa.Column("credential_id", sa.String(100), primary_key=True),
        sa.Column("value_enc", sa.Text(), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_table(
        "admin_subscription_grants",
        sa.Column("grant_id", sa.String(255), primary_key=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("product_id", sa.String(255), nullable=False),
        sa.Column("expires_in_days", sa.Integer(), nullable=False),
        sa.Column("tokens_granted", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_index("ix_admin_subscription_grants_user_id", "admin_subscription_grants", ["user_id"])


def downgrade() -> None:
    # Необратимо теряются: учёт расходов, продукты/настройки/секреты из CRM, ledger ручных выдач.
    op.drop_table("admin_subscription_grants")
    op.drop_table("crm_credentials")
    op.drop_table("crm_overrides")
    op.drop_table("crm_products")
    op.drop_index("ix_processed_webhook_events_user_id", table_name="processed_webhook_events")
    for column in ("currency", "price_local", "price_usd", "vendor_product_id", "user_id"):
        op.drop_column("processed_webhook_events", column)
    for column in ("provider_cost_usd", "tokens_spent", "duration_ms"):
        op.drop_column("ai_topic_request_logs", column)
    op.drop_table("provider_usage")
