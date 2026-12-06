"""Execution ownership is additive and reversible without changing payment history."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text


def test_execution_ownership_migration_round_trip(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[4]
    url = f"sqlite:///{tmp_path / 'migration.db'}"
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", url)
    config.set_main_option("script_location", str(root / "infrastructure/database/migrations"))
    engine = create_engine(url)
    try:
        command.upgrade(config, "0015_reconciliation_retries")
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO payment_attempts (tenant_id, attempt_id, intent_id, amount_minor, "
                    "amount_currency, status, idempotency_key, provider, created_at, updated_at) VALUES "
                    "('tenant','attempt','intent',1000,'USD','UNKNOWN','key','test',"
                    "'2026-12-06 00:00:00','2026-12-06 00:00:00')"
                )
            )
        command.upgrade(config, "0016_execution_ownership")
        assert "execution_ownership" in inspect(engine).get_table_names()
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT status FROM payment_attempts")) == "UNKNOWN"
        command.downgrade(config, "0015_reconciliation_retries")
        assert "execution_ownership" not in inspect(engine).get_table_names()
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT amount_minor FROM payment_attempts")) == 1000
    finally:
        engine.dispose()
