"""Migration 0010: durable shared daily spend ledger (F-40, ADR-0019)."""

from __future__ import annotations

import contextlib
import tempfile
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

REPO_ROOT = Path(__file__).resolve().parents[4]
MIGRATIONS_DIR = REPO_ROOT / "infrastructure" / "database" / "migrations"


def test_migration_0010_upgrade_round_trip_and_downgrade() -> None:
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp_db:
        db_path = tmp_db.name

    engine = create_engine(f"sqlite:///{db_path}")
    config = Config(str(REPO_ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    config.set_main_option("script_location", str(MIGRATIONS_DIR))

    try:
        command.upgrade(config, "0009_shared_state_proto_sessions")
        assert "daily_spend_ledger" not in inspect(engine).get_table_names()
        assert "daily_spend_allocations" not in inspect(engine).get_table_names()

        command.upgrade(config, "0010_daily_spend_ledger")
        inspector = inspect(engine)
        assert "daily_spend_ledger" in inspector.get_table_names()
        assert "daily_spend_allocations" in inspector.get_table_names()
        assert set(
            inspector.get_pk_constraint("daily_spend_allocations")["constrained_columns"]
        ) == {"tenant_id", "allocation_id"}
        assert {column["name"] for column in inspector.get_columns("daily_spend_allocations")} == {
            "tenant_id",
            "allocation_id",
            "agent_id",
            "spend_date",
            "amount_minor",
            "payment_attempt_id",
            "cart_id",
            "released",
        }
        assert any(
            set(constraint["column_names"]) == {"tenant_id", "payment_attempt_id"}
            for constraint in inspector.get_unique_constraints("daily_spend_allocations")
        )
        assert set(inspector.get_pk_constraint("daily_spend_ledger")["constrained_columns"]) == {
            "tenant_id",
            "agent_id",
            "spend_date",
        }
        with engine.connect() as conn:
            conn.execute(
                text(
                    "INSERT INTO daily_spend_ledger "
                    "(tenant_id, agent_id, spend_date, spent_minor) "
                    "VALUES ('tenant_01', 'agent_01', '2026-11-30', 12345)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO daily_spend_allocations "
                    "(tenant_id, allocation_id, agent_id, spend_date, amount_minor, payment_attempt_id, cart_id) "
                    "VALUES ('tenant_01', 'act_01', 'agent_01', '2026-11-30', 12345, 'pay_01', 'cart_01')"
                )
            )
            conn.commit()
            allocation = conn.execute(
                text(
                    "SELECT spend_date, amount_minor, payment_attempt_id, cart_id, released "
                    "FROM daily_spend_allocations WHERE tenant_id='tenant_01' AND allocation_id='act_01'"
                )
            ).one()
            assert tuple(allocation) == ("2026-11-30", 12345, "pay_01", "cart_01", 0)
            assert (
                conn.execute(
                    text(
                        "SELECT spent_minor FROM daily_spend_ledger "
                        "WHERE tenant_id='tenant_01' AND agent_id='agent_01' "
                        "AND spend_date='2026-11-30'"
                    )
                ).scalar_one()
                == 12345
            )

        command.downgrade(config, "0009_shared_state_proto_sessions")
        assert "daily_spend_ledger" not in inspect(engine).get_table_names()
        assert "daily_spend_allocations" not in inspect(engine).get_table_names()
    finally:
        engine.dispose()
        with contextlib.suppress(OSError):
            Path(db_path).unlink(missing_ok=True)
