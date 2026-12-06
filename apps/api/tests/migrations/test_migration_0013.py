"""Migration 0013: durable approval decision and execution expiry (F-50, ADR-0022)."""

from __future__ import annotations

import contextlib
import tempfile
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

REPO_ROOT = Path(__file__).resolve().parents[4]
MIGRATIONS_DIR = REPO_ROOT / "infrastructure" / "database" / "migrations"


def test_migration_0013_preserves_existing_approvals_and_round_trips() -> None:
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp_db:
        db_path = tmp_db.name

    engine = create_engine(f"sqlite:///{db_path}")
    config = Config(str(REPO_ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    config.set_main_option("script_location", str(MIGRATIONS_DIR))

    try:
        command.upgrade(config, "0012_emergency_pause_scope")
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO tenants (tenant_id, name, status, created_at) VALUES "
                    "('tenant_approval', 'Approval Tenant', 'ACTIVE', '2026-11-30 00:00:00')"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO approvals (approval_id, tenant_id, action_id, amount_minor, "
                    "currency, merchant_id, resource_id, action_version, status, requested_at, "
                    "principal_id, agent_id) VALUES "
                    "('appr_existing', 'tenant_approval', 'act_existing', 1000, 'USD', "
                    "'merchant_1', 'resource_1', 1, 'PENDING', '2026-11-30 00:00:00', "
                    "'user_1', 'agent_1')"
                )
            )

        command.upgrade(config, "0013_approval_expiry")
        upgraded_columns = {
            column["name"]: column for column in inspect(engine).get_columns("approvals")
        }
        assert upgraded_columns["expires_at"]["nullable"] is True
        assert upgraded_columns["execution_expires_at"]["nullable"] is True

        with engine.begin() as connection:
            assert connection.scalar(text("SELECT count(*) FROM approvals")) == 1
            connection.execute(
                text(
                    "UPDATE approvals SET expires_at = '2026-12-01 00:00:00', "
                    "execution_expires_at = '2026-11-30 01:00:00' "
                    "WHERE approval_id = 'appr_existing'"
                )
            )

        command.downgrade(config, "0012_emergency_pause_scope")
        columns = {column["name"] for column in inspect(engine).get_columns("approvals")}
        assert "expires_at" not in columns
        assert "execution_expires_at" not in columns
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT status FROM approvals")) == "PENDING"
    finally:
        engine.dispose()
        with contextlib.suppress(OSError):
            Path(db_path).unlink(missing_ok=True)


def test_migration_0013_postgresql_offline_sql_adds_deadlines(
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = Config(str(REPO_ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", "postgresql://offline/offline")
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    command.upgrade(config, "0013_approval_expiry", sql=True)
    sql = capsys.readouterr().out
    assert "ADD COLUMN expires_at TIMESTAMP WITH TIME ZONE" in sql
    assert "ADD COLUMN execution_expires_at TIMESTAMP WITH TIME ZONE" in sql
