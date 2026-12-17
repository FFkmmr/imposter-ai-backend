"""CloudPayments (BroadApps aggregator): issued payment links

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-17

Additive: a new table only. Verified payments are journaled in processed_webhook_events
(event_id ``cp-txn:{payment_id}``), whose columns already hold the amount and currency.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from alembic import op

revision: str = "0004"
down_revision: Union[str, None] = "0003"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "cloudpayments_checkouts",
        sa.Column("payment_id", sa.String(128), primary_key=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("product_id", sa.String(128), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("provider_payment_id", sa.String(128), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.UniqueConstraint("provider_payment_id", name="uq_cloudpayments_checkouts_provider_payment_id"),
    )
    op.create_index("ix_cloudpayments_checkouts_user_id", "cloudpayments_checkouts", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_cloudpayments_checkouts_user_id", table_name="cloudpayments_checkouts")
    op.drop_table("cloudpayments_checkouts")
