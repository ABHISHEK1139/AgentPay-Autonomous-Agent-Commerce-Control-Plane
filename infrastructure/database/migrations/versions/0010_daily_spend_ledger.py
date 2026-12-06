"""durable shared daily spend ledger

Revision ID: 0010_daily_spend_ledger
Revises: 0009_shared_state_proto_sessions
Create Date: 2026-11-30 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010_daily_spend_ledger"
down_revision: str | Sequence[str] | None = "0009_shared_state_proto_sessions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "daily_spend_ledger",
        sa.Column("tenant_id", sa.String(length=64), primary_key=True, nullable=False),
        sa.Column("agent_id", sa.String(length=64), primary_key=True, nullable=False),
        sa.Column("spend_date", sa.Date(), primary_key=True, nullable=False),
        sa.Column("spent_minor", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("spent_minor >= 0", name="ck_daily_spend_non_negative"),
    )
    op.create_table(
        "daily_spend_allocations",
        sa.Column("tenant_id", sa.String(length=64), primary_key=True, nullable=False),
        sa.Column("allocation_id", sa.String(length=64), primary_key=True, nullable=False),
        sa.Column("agent_id", sa.String(length=64), nullable=False),
        sa.Column("spend_date", sa.Date(), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("payment_attempt_id", sa.String(length=64), nullable=True),
        sa.Column("cart_id", sa.String(length=64), nullable=True),
        sa.Column("released", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.CheckConstraint("amount_minor >= 0", name="ck_daily_allocation_non_negative"),
        sa.UniqueConstraint("tenant_id", "payment_attempt_id", name="uq_daily_allocation_payment"),
    )


def downgrade() -> None:
    op.drop_table("daily_spend_allocations")
    op.drop_table("daily_spend_ledger")
