"""durable purchase execution ownership

Revision ID: 0016_execution_ownership
Revises: 0015_reconciliation_retries
Create Date: 2026-12-06
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0016_execution_ownership"
down_revision: str | Sequence[str] | None = "0015_reconciliation_retries"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "execution_ownership",
        sa.Column("tenant_id", sa.String(64), primary_key=True, nullable=False),
        sa.Column("key", sa.String(255), primary_key=True, nullable=False),
        sa.Column("owner_token", sa.String(64), nullable=False),
        sa.Column("operation_type", sa.String(64), nullable=False),
        sa.Column("request_fingerprint", sa.String(64), nullable=False),
        sa.Column("phase", sa.String(32), nullable=False),
        sa.Column("cart_id", sa.String(64), nullable=True),
        sa.Column("payment_attempt_id", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "phase IN ('CLAIMED','EFFECTS_STARTED','DISPATCH_STARTED','FINISHED','CANCELLED')",
            name="ck_execution_ownership_phase",
        ),
    )
    op.create_index("ix_execution_ownership_stale", "execution_ownership", ["phase", "updated_at"])


def downgrade() -> None:
    op.drop_index("ix_execution_ownership_stale", table_name="execution_ownership")
    op.drop_table("execution_ownership")
