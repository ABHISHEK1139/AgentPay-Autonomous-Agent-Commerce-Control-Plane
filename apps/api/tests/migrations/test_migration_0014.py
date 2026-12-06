"""Migration 0014: preserve approval intent context without changing the binding."""

from __future__ import annotations

import contextlib
import tempfile
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

REPO_ROOT = Path(__file__).resolve().parents[4]
MIGRATIONS_DIR = REPO_ROOT / "infrastructure" / "database" / "migrations"


def test_migration_0014_preserves_existing_approvals_and_round_trips() -> None:
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp_db:
        db_path = tmp_db.name

    engine = create_engine(f"sqlite:///{db_path}")
    config = Config(str(REPO_ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    config.set_main_option("script_location", str(MIGRATIONS_DIR))

    try:
        command.upgrade(config, "0013_approval_expiry")
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO tenants (tenant_id, name, status, created_at) VALUES "
                    "('tenant_context', 'Context Tenant', 'ACTIVE', '2026-12-05 00:00:00')"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO approvals (approval_id, tenant_id, action_id, amount_minor, "
                    "currency, merchant_id, resource_id, action_version, status, requested_at, "
                    "principal_id, agent_id) VALUES "
                    "('appr_existing', 'tenant_context', 'act_context', 1000, 'USD', "
                    "'merchant_1', 'resource_1', 1, 'PENDING', '2026-12-05 00:00:00', "
                    "'user_1', 'agent_1')"
                )
            )

        command.upgrade(config, "0014_approval_intent_context")
        columns = {column["name"]: column for column in inspect(engine).get_columns("approvals")}
        assert columns["intent_purpose"]["nullable"] is True
        with engine.begin() as connection:
            assert (
                connection.scalar(
                    text("SELECT intent_purpose FROM approvals WHERE approval_id='appr_existing'")
                )
                is None
            )
            connection.execute(
                text(
                    "UPDATE approvals SET intent_purpose='procurement' "
                    "WHERE approval_id='appr_existing'"
                )
            )

        command.downgrade(config, "0013_approval_expiry")
        remaining_columns = {column["name"] for column in inspect(engine).get_columns("approvals")}
        assert "intent_purpose" not in remaining_columns
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT status FROM approvals")) == "PENDING"
    finally:
        engine.dispose()
        with contextlib.suppress(OSError):
            Path(db_path).unlink(missing_ok=True)
