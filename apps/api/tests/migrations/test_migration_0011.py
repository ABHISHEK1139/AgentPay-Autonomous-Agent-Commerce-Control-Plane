"""Migration 0011: prevent cross-process audit chain forks (F-51, ADR-0020)."""

from __future__ import annotations

import contextlib
import tempfile
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

REPO_ROOT = Path(__file__).resolve().parents[4]
MIGRATIONS_DIR = REPO_ROOT / "infrastructure" / "database" / "migrations"
CONSTRAINT = "uq_audit_events_tenant_previous_hash"


def test_migration_0011_adds_and_removes_audit_link_uniqueness() -> None:
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp_db:
        db_path = tmp_db.name

    engine = create_engine(f"sqlite:///{db_path}")
    config = Config(str(REPO_ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    config.set_main_option("script_location", str(MIGRATIONS_DIR))

    try:
        command.upgrade(config, "0010_daily_spend_ledger")
        assert CONSTRAINT not in {
            item["name"] for item in inspect(engine).get_indexes("audit_events")
        }

        command.upgrade(config, "0011_audit_chain_unique")
        assert CONSTRAINT in {item["name"] for item in inspect(engine).get_indexes("audit_events")}

        command.downgrade(config, "0010_daily_spend_ledger")
        assert CONSTRAINT not in {
            item["name"] for item in inspect(engine).get_indexes("audit_events")
        }
    finally:
        engine.dispose()
        with contextlib.suppress(OSError):
            Path(db_path).unlink(missing_ok=True)
