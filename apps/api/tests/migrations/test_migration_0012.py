"""Migration 0012: full-length tenant emergency-pause scopes (F-44, ADR-0021)."""

from __future__ import annotations

import contextlib
import tempfile
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import String, create_engine, inspect, text

REPO_ROOT = Path(__file__).resolve().parents[4]
MIGRATIONS_DIR = REPO_ROOT / "infrastructure" / "database" / "migrations"


def test_migration_0012_preserves_rows_and_supports_maximum_tenant_scope() -> None:
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp_db:
        db_path = tmp_db.name

    engine = create_engine(f"sqlite:///{db_path}")
    config = Config(str(REPO_ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    config.set_main_option("script_location", str(MIGRATIONS_DIR))

    try:
        command.upgrade(config, "0011_audit_chain_unique")
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO emergency_pause_records "
                    "(scope, is_paused, paused_by, reason, paused_at) VALUES "
                    "('tenant:existing', 1, 'operator', 'existing pause', '2026-11-30 00:00:00')"
                )
            )

        command.upgrade(config, "0012_emergency_pause_scope")
        columns = inspect(engine).get_columns("emergency_pause_records")
        scope_column = next(column for column in columns if column["name"] == "scope")
        assert isinstance(scope_column["type"], String)
        assert scope_column["type"].length in (64, 71)

        with engine.begin() as connection:
            assert connection.scalar(text("SELECT count(*) FROM emergency_pause_records")) == 1
            connection.execute(
                text(
                    "INSERT INTO emergency_pause_records "
                    "(scope, is_paused, paused_by, reason, paused_at) VALUES "
                    "(:scope, 1, 'operator', 'maximum tenant', '2026-11-30 00:00:00')"
                ),
                {"scope": "tenant:" + "t" * 64},
            )

        with engine.begin() as connection:
            connection.execute(
                text("DELETE FROM emergency_pause_records WHERE scope LIKE 'tenant:tt%'")
            )
        command.downgrade(config, "0011_audit_chain_unique")
        columns = inspect(engine).get_columns("emergency_pause_records")
        scope_column = next(column for column in columns if column["name"] == "scope")
        assert isinstance(scope_column["type"], String)
        assert scope_column["type"].length == 64
        with engine.connect() as connection:
            assert (
                connection.scalar(text("SELECT scope FROM emergency_pause_records"))
                == "tenant:existing"
            )
    finally:
        engine.dispose()
        with contextlib.suppress(OSError):
            Path(db_path).unlink(missing_ok=True)


def test_migration_0012_postgresql_offline_sql_widens_scope(
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = Config(str(REPO_ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", "postgresql://offline/offline")
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    command.upgrade(config, "0012_emergency_pause_scope", sql=True)
    sql = capsys.readouterr().out
    assert "ALTER TABLE emergency_pause_records ALTER COLUMN scope TYPE VARCHAR(71)" in sql
