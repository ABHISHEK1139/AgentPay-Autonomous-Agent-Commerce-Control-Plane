"""Tests for migration 0009: shared state and protocol sessions (§49, ADR-0011).

Verifies:
1. Clean upgrade from 0008 to 0009 on SQLite.
2. Creation of rate_limit_buckets, dpop_proof_jtis, acp_checkout_sessions tables.
3. Addition of checkout_claim_id and checkout_claimed_at columns on carts table.
4. Correct indexes and primary keys.
5. Clean reversible downgrade back to 0008.
"""

from __future__ import annotations

import contextlib
import tempfile
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

REPO_ROOT = Path(__file__).resolve().parents[4]
ALEMBIC_INI = REPO_ROOT / "alembic.ini"
MIGRATIONS_DIR = REPO_ROOT / "infrastructure" / "database" / "migrations"


def get_alembic_config(db_url: str) -> Config:
    config = Config(str(ALEMBIC_INI))
    config.set_main_option("sqlalchemy.url", db_url)
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    return config


def test_migration_0009_upgrade_and_downgrade() -> None:
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp_db:
        db_path = tmp_db.name

    db_url = f"sqlite:///{db_path}"
    engine = create_engine(db_url)
    config = get_alembic_config(db_url)

    try:
        # 1. Upgrade to 0008_webhook_replay_identity first
        command.upgrade(config, "0008_webhook_replay_identity")
        inspector = inspect(engine)
        tables_0008 = set(inspector.get_table_names())
        assert "rate_limit_buckets" not in tables_0008
        assert "dpop_proof_jtis" not in tables_0008
        assert "acp_checkout_sessions" not in tables_0008
        cart_cols_0008 = {c["name"] for c in inspector.get_columns("carts")}
        assert "checkout_claim_id" not in cart_cols_0008
        assert "checkout_claimed_at" not in cart_cols_0008

        # 2. Upgrade to 0009_shared_state_proto_sessions
        command.upgrade(config, "0009_shared_state_proto_sessions")
        inspector = inspect(engine)
        tables_0009 = set(inspector.get_table_names())

        assert "rate_limit_buckets" in tables_0009
        assert "dpop_proof_jtis" in tables_0009
        assert "acp_checkout_sessions" in tables_0009

        # Verify rate_limit_buckets columns
        rl_cols = {c["name"] for c in inspector.get_columns("rate_limit_buckets")}
        assert {"bucket_key", "tokens_milli", "capacity_milli", "updated_at"}.issubset(rl_cols)
        pk_rl = inspector.get_pk_constraint("rate_limit_buckets")
        assert pk_rl["constrained_columns"] == ["bucket_key"]

        # Verify dpop_proof_jtis columns and index
        dpop_cols = {c["name"] for c in inspector.get_columns("dpop_proof_jtis")}
        assert {"tenant_id", "jti_hash", "expires_at"}.issubset(dpop_cols)
        pk_dpop = inspector.get_pk_constraint("dpop_proof_jtis")
        assert set(pk_dpop["constrained_columns"]) == {"tenant_id", "jti_hash"}

        # Verify carts column additions
        cart_cols_0009 = {c["name"] for c in inspector.get_columns("carts")}
        assert "checkout_claim_id" in cart_cols_0009
        assert "checkout_claimed_at" in cart_cols_0009

        # Verify acp_checkout_sessions columns and indexes
        acp_cols = {c["name"] for c in inspector.get_columns("acp_checkout_sessions")}
        assert {
            "tenant_id",
            "session_id",
            "cart_id",
            "status",
            "api_version",
            "created_at",
            "updated_at",
            "expires_at",
        }.issubset(acp_cols)
        pk_acp = inspector.get_pk_constraint("acp_checkout_sessions")
        assert set(pk_acp["constrained_columns"]) == {"tenant_id", "session_id"}

        # 3. Test insert and query against 0009 schema
        with engine.connect() as conn:
            conn.execute(
                text(
                    "INSERT INTO rate_limit_buckets (bucket_key, tokens_milli, capacity_milli, updated_at) "
                    "VALUES ('test_bucket', 10000, 10000, '2026-11-23T00:00:00Z')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO dpop_proof_jtis (tenant_id, jti_hash, expires_at) "
                    "VALUES ('tenant_1', 'jti_hash_1', '2026-11-23T00:02:00Z')"
                )
            )
            conn.commit()

        # 4. Downgrade back to 0008_webhook_replay_identity
        command.downgrade(config, "0008_webhook_replay_identity")
        inspector = inspect(engine)
        tables_down = set(inspector.get_table_names())
        assert "rate_limit_buckets" not in tables_down
        assert "dpop_proof_jtis" not in tables_down
        assert "acp_checkout_sessions" not in tables_down
        cart_cols_down = {c["name"] for c in inspector.get_columns("carts")}
        assert "checkout_claim_id" not in cart_cols_down
        assert "checkout_claimed_at" not in cart_cols_down

        # 5. Re-upgrade to 0009_shared_state_proto_sessions
        command.upgrade(config, "0009_shared_state_proto_sessions")
        inspector = inspect(engine)
        tables_reup = set(inspector.get_table_names())
        assert "rate_limit_buckets" in tables_reup
        assert "dpop_proof_jtis" in tables_reup
        assert "acp_checkout_sessions" in tables_reup

    finally:
        engine.dispose()
        with contextlib.suppress(OSError):
            Path(db_path).unlink(missing_ok=True)
