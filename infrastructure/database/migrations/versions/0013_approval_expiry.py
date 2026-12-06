"""bound approval decision and execution windows

Revision ID: 0013_approval_expiry
Revises: 0012_emergency_pause_scope
Create Date: 2026-11-30 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013_approval_expiry"
down_revision: str | Sequence[str] | None = "0012_emergency_pause_scope"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("approvals", sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "approvals",
        sa.Column("execution_expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_approvals_execution_expires_at",
        "approvals",
        ["execution_expires_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_approvals_execution_expires_at", table_name="approvals")
    op.drop_column("approvals", "execution_expires_at")
    op.drop_column("approvals", "expires_at")
