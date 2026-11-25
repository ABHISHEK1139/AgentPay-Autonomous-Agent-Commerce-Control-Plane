"""shared_state_and_protocol_sessions

Revision ID: 0009_shared_state_proto_sessions
Revises: 0008_webhook_replay_identity
Create Date: 2026-11-23 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0009_shared_state_proto_sessions"
down_revision: str | Sequence[str] | None = "0008_webhook_replay_identity"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. rate_limit_buckets
    op.create_table(
        "rate_limit_buckets",
        sa.Column("bucket_key", sa.String(length=255), primary_key=True, nullable=False),
        sa.Column("tokens_milli", sa.BigInteger(), nullable=False),
        sa.Column("capacity_milli", sa.BigInteger(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )

    # 2. dpop_proof_jtis
    op.create_table(
        "dpop_proof_jtis",
        sa.Column("tenant_id", sa.String(length=64), primary_key=True, nullable=False),
        sa.Column("jti_hash", sa.String(length=64), primary_key=True, nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_dpop_proof_jtis_expires_at", "dpop_proof_jtis", ["expires_at"])

    # 3. Add checkout claim columns to carts
    with op.batch_alter_table("carts") as batch_op:
        batch_op.add_column(sa.Column("checkout_claim_id", sa.String(length=64), nullable=True))
        batch_op.add_column(
            sa.Column("checkout_claimed_at", sa.DateTime(timezone=True), nullable=True)
        )

    # 4. acp_checkout_sessions
    op.create_table(
        "acp_checkout_sessions",
        sa.Column(
            "tenant_id",
            sa.String(length=64),
            sa.ForeignKey("tenants.tenant_id", ondelete="CASCADE"),
            primary_key=True,
            nullable=False,
        ),
        sa.Column("session_id", sa.String(length=64), primary_key=True, nullable=False),
        sa.Column(
            "cart_id",
            sa.String(length=64),
            sa.ForeignKey("carts.cart_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("api_version", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_acp_sessions_tenant_cart", "acp_checkout_sessions", ["tenant_id", "cart_id"]
    )
    op.create_index("ix_acp_sessions_expires_at", "acp_checkout_sessions", ["expires_at"])


def downgrade() -> None:
    op.drop_table("acp_checkout_sessions")

    with op.batch_alter_table("carts") as batch_op:
        batch_op.drop_column("checkout_claimed_at")
        batch_op.drop_column("checkout_claim_id")

    op.drop_table("dpop_proof_jtis")
    op.drop_table("rate_limit_buckets")
