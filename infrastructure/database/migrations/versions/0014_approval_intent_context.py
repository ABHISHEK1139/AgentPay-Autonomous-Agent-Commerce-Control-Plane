"""Persist original intent context for approved action execution.

Revision ID: 0014_approval_intent_context
Revises: 0013_approval_expiry
Create Date: 2026-12-05 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014_approval_intent_context"
down_revision: str | Sequence[str] | None = "0013_approval_expiry"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("approvals", sa.Column("intent_purpose", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("approvals", "intent_purpose")
