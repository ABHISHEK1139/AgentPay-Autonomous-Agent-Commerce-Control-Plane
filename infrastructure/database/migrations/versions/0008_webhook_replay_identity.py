"""webhook_replay_identity

Revision ID: 0008_webhook_replay_identity
Revises: 0007_order_cancellation_reason
Create Date: 2026-11-22 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0008_webhook_replay_identity"
down_revision: str | Sequence[str] | None = "0007_order_cancellation_reason"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    try:
        inspector = sa.inspect(bind)
    except sa.exc.NoInspectionAvailable:
        inspector = None

    if inspector is not None:
        if "provider_transaction_mappings" in inspector.get_table_names():
            result = bind.execute(
                sa.text(
                    "SELECT provider, provider_payment_id, provider_account_id, COUNT(*) as cnt "
                    "FROM provider_transaction_mappings "
                    "GROUP BY provider, provider_payment_id, provider_account_id "
                    "HAVING COUNT(*) > 1"
                )
            ).fetchall()
            if result:
                duplicates = [
                    f"(provider={r[0]}, payment_id={r[1]}, account_id={r[2]}, count={r[3]})"
                    for r in result
                ]
                raise RuntimeError(
                    f"Cannot apply migration 0008: duplicate provider transaction mappings exist: {', '.join(duplicates)}"
                )

            existing_indexes = [
                idx["name"] for idx in inspector.get_indexes("provider_transaction_mappings")
            ]
            if "ix_provider_tx_mappings_prov_pay_acc" not in existing_indexes:
                op.create_index(
                    "ix_provider_tx_mappings_prov_pay_acc",
                    "provider_transaction_mappings",
                    ["provider", "provider_payment_id", "provider_account_id"],
                    unique=True,
                )
    else:
        op.create_index(
            "ix_provider_tx_mappings_prov_pay_acc",
            "provider_transaction_mappings",
            ["provider", "provider_payment_id", "provider_account_id"],
            unique=True,
        )

    with op.batch_alter_table("provider_webhook_events") as batch_op:
        batch_op.add_column(sa.Column("delivery_id", sa.String(length=255), nullable=True))
        batch_op.add_column(
            sa.Column(
                "replay_identity_version",
                sa.SmallInteger(),
                server_default="1",
                nullable=False,
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("provider_webhook_events") as batch_op:
        batch_op.drop_column("replay_identity_version")
        batch_op.drop_column("delivery_id")

    bind = op.get_bind()
    try:
        inspector = sa.inspect(bind)
    except sa.exc.NoInspectionAvailable:
        inspector = None

    if inspector is not None:
        if "provider_transaction_mappings" in inspector.get_table_names():
            existing_indexes = [
                idx["name"] for idx in inspector.get_indexes("provider_transaction_mappings")
            ]
            if "ix_provider_tx_mappings_prov_pay_acc" in existing_indexes:
                op.drop_index(
                    "ix_provider_tx_mappings_prov_pay_acc",
                    table_name="provider_transaction_mappings",
                )
    else:
        op.drop_index(
            "ix_provider_tx_mappings_prov_pay_acc",
            table_name="provider_transaction_mappings",
        )
