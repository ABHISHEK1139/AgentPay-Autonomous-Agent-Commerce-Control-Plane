"""durable reconciliation retry budgets and scheduling

Revision ID: 0015_reconciliation_retries
Revises: 0014_approval_intent_context
Create Date: 2026-12-06
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0015_reconciliation_retries"
down_revision: str | Sequence[str] | None = "0014_approval_intent_context"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "reconciliation_retries",
        sa.Column("tenant_id", sa.String(64), primary_key=True, nullable=False),
        sa.Column("attempt_id", sa.String(64), primary_key=True, nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed", sa.Boolean(), nullable=False),
        sa.CheckConstraint("attempt_count >= 0", name="ck_reconciliation_retry_non_negative"),
    )


def downgrade() -> None:
    op.drop_table("reconciliation_retries")
