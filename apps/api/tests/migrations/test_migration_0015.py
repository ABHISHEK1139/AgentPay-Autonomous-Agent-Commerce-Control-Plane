"""0015 is additive and leaves existing payment data intact on upgrade/downgrade."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text


def test_retry_migration_preserves_existing_data_and_round_trips(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[4]
    url = f"sqlite:///{tmp_path / 'migration.db'}"
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", url)
    config.set_main_option("script_location", str(root / "infrastructure/database/migrations"))
    engine = create_engine(url)
    try:
        command.upgrade(config, "0014_approval_intent_context")
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO payment_attempts (tenant_id, attempt_id, intent_id, amount_minor, "
                    "amount_currency, status, idempotency_key, provider, created_at, updated_at) VALUES "
                    "('tenant-a','attempt','intent',1000,'USD','UNKNOWN','key','test',"
                    "'2026-12-06 00:00:00','2026-12-06 00:00:00')"
                )
            )
        command.upgrade(config, "0015_reconciliation_retries")
        assert "reconciliation_retries" in inspect(engine).get_table_names()
        with engine.connect() as conn:
            assert conn.scalar(text("SELECT status FROM payment_attempts")) == "UNKNOWN"
        command.downgrade(config, "0014_approval_intent_context")
        assert "reconciliation_retries" not in inspect(engine).get_table_names()
        with engine.connect() as conn:
            assert conn.scalar(text("SELECT amount_minor FROM payment_attempts")) == 1000
    finally:
        engine.dispose()
