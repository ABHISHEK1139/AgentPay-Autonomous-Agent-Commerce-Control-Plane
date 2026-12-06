"""widen emergency pause scopes for maximum-length tenant IDs

Revision ID: 0012_emergency_pause_scope
Revises: 0011_audit_chain_unique
Create Date: 2026-11-30 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012_emergency_pause_scope"
down_revision: str | Sequence[str] | None = "0011_audit_chain_unique"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    if op.get_bind().dialect.name == "sqlite":
        return
    op.alter_column(
        "emergency_pause_records",
        "scope",
        existing_type=sa.String(length=64),
        type_=sa.String(length=71),
        existing_nullable=False,
    )


def downgrade() -> None:
    if op.get_bind().dialect.name == "sqlite":
        return
    op.alter_column(
        "emergency_pause_records",
        "scope",
        existing_type=sa.String(length=71),
        type_=sa.String(length=64),
        existing_nullable=False,
    )
