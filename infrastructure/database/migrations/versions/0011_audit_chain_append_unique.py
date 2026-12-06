"""prevent audit chain forks across processes

Revision ID: 0011_audit_chain_unique
Revises: 0010_daily_spend_ledger
Create Date: 2026-11-30 00:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0011_audit_chain_unique"
down_revision: str | Sequence[str] | None = "0010_daily_spend_ledger"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "uq_audit_events_tenant_previous_hash",
        "audit_events",
        ["tenant_id", "previous_event_hash"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("uq_audit_events_tenant_previous_hash", table_name="audit_events")
