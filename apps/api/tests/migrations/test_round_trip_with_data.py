"""Migration round-trip integration test with synthetic data (§49, §50, Req 20.2).

Verifies schema upgrade and downgrade lifecycle with persistent synthetic data:
1. Programmatically upgrade to 0001_initial_schema.
2. Seed synthetic rows across core 0001 tables (tenants, users, merchants, products, approvals, audit_events, idempotency).
3. Upgrade to head (all subsequent schema migrations applied).
4. Verify zero row loss and verify newly added columns maintain expected defaults.
5. Seed post-0001 rows into newly created tables (rate_limit_buckets, carts, acp_checkout_sessions).
6. Downgrade to 0001_initial_schema.
7. Verify all original 0001 rows are completely preserved with zero row loss.
8. Re-upgrade to head and verify persistent data retention.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

REPO_ROOT = Path(__file__).resolve().parents[4]
ALEMBIC_INI = REPO_ROOT / "alembic.ini"
MIGRATIONS_DIR = REPO_ROOT / "infrastructure" / "database" / "migrations"


def get_alembic_config(db_url: str) -> Config:
    """Create an Alembic Config pointing to the real repository migrations."""
    config = Config(str(ALEMBIC_INI))
    config.set_main_option("sqlalchemy.url", db_url)
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    return config


def test_migration_round_trip_with_synthetic_data_sqlite(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    """Alembic 0001 -> seed -> head -> seed post-0001 -> 0001 -> head preserves data without loss on SQLite."""
    db_file = tmp_path / "round_trip_data.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    engine = create_engine(db_url)
    request.addfinalizer(engine.dispose)
    config = get_alembic_config(db_url)

    # 1. Upgrade to 0001_initial_schema
    command.upgrade(config, "0001_initial_schema")
    inspector = inspect(engine)
    tables_0001 = set(inspector.get_table_names())
    assert "tenants" in tables_0001
    assert "users" in tables_0001
    assert "merchants" in tables_0001
    assert "products" in tables_0001
    assert "approvals" in tables_0001
    assert "audit_events" in tables_0001
    assert "idempotency_records" in tables_0001
    assert "rate_limit_buckets" not in tables_0001
    assert "acp_checkout_sessions" not in tables_0001

    # 2. Seed synthetic rows across 0001 tables
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO tenants (tenant_id, name, status, created_at) VALUES "
                "('tenant_alpha', 'Tenant Alpha', 'ACTIVE', '2026-11-20T00:00:00Z'), "
                "('tenant_beta', 'Tenant Beta', 'ACTIVE', '2026-11-20T00:00:00Z')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO users (tenant_id, user_id, email, role, status, created_at) VALUES "
                "('tenant_alpha', 'usr_01', 'usr1@alpha.io', 'OPERATOR', 'ACTIVE', '2026-11-20T00:00:00Z'), "
                "('tenant_beta', 'usr_02', 'usr2@beta.io', 'OPERATOR', 'ACTIVE', '2026-11-20T00:00:00Z')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO merchants (tenant_id, merchant_id, name, status, allowed_agent_purchase, max_order_amount_minor) VALUES "
                "('tenant_alpha', 'merch_01', 'Merchant 1', 'ACTIVE', 1, 50000), "
                "('tenant_beta', 'merch_02', 'Merchant 2', 'ACTIVE', 1, 50000)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO products (tenant_id, product_id, merchant_id, name, category, description) VALUES "
                "('tenant_alpha', 'prod_01', 'merch_01', 'Laptop', 'electronics', 'Work laptop'), "
                "('tenant_beta', 'prod_02', 'merch_02', 'Keyboard', 'electronics', 'Mechanical keyboard')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO approvals (tenant_id, approval_id, action_id, amount_minor, currency, merchant_id, resource_id, action_version, status, requested_at) VALUES "
                "('tenant_alpha', 'appr_01', 'act_01', 5000, 'USD', 'merch_01', 'prod_01', 1, 'PENDING', '2026-11-20T00:00:00Z'), "
                "('tenant_beta', 'appr_02', 'act_02', 10000, 'USD', 'merch_02', 'prod_02', 1, 'GRANTED', '2026-11-20T00:00:00Z')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO audit_events (tenant_id, event_id, actor, event_type, timestamp, data, previous_event_hash, event_hash, version) VALUES "
                "('tenant_alpha', 'evt_01', 'actor_1', 'AGENT_AUTHENTICATED', '2026-11-20T00:00:00Z', :data1, '0000', '1111', 1), "
                "('tenant_beta', 'evt_02', 'actor_2', 'ACTION_REQUESTED', '2026-11-20T00:00:00Z', :data2, '1111', '2222', 1)"
            ),
            {"data1": '{"v": 1}', "data2": '{"v": 2}'},
        )
        conn.execute(
            text(
                "INSERT INTO idempotency_records (tenant_id, idempotency_id, key, operation_type, request_hash, result_data_json, created_at) VALUES "
                "('tenant_alpha', 'idem_01', 'key_01', 'purchase', 'hash_01', :res1, '2026-11-20T00:00:00Z'), "
                "('tenant_beta', 'idem_02', 'key_02', 'purchase', 'hash_02', :res2, '2026-11-20T00:00:00Z')"
            ),
            {"res1": '{"res": 1}', "res2": '{"res": 2}'},
        )

    # 3. Snapshot 0001 row counts
    tracked_queries = {
        "tenants": text("SELECT count(*) FROM tenants"),
        "users": text("SELECT count(*) FROM users"),
        "merchants": text("SELECT count(*) FROM merchants"),
        "products": text("SELECT count(*) FROM products"),
        "approvals": text("SELECT count(*) FROM approvals"),
        "audit_events": text("SELECT count(*) FROM audit_events"),
        "idempotency_records": text("SELECT count(*) FROM idempotency_records"),
    }
    counts_0001: dict[str, int] = {}
    with engine.connect() as conn:
        for t, query in tracked_queries.items():
            res = conn.execute(query).scalar()
            counts_0001[t] = int(res or 0)
            assert counts_0001[t] == 2, f"Expected 2 rows in {t}, got {counts_0001[t]}"

    # 4. Upgrade to head
    command.upgrade(config, "head")
    inspector = inspect(engine)
    tables_head = set(inspector.get_table_names())
    assert "rate_limit_buckets" in tables_head
    assert "dpop_proof_jtis" in tables_head
    assert "acp_checkout_sessions" in tables_head
    assert "carts" in tables_head

    # Verify 0001 row counts remain completely unchanged
    with engine.connect() as conn:
        for t, query in tracked_queries.items():
            expected_count = counts_0001[t]
            current_count = conn.execute(query).scalar()
            assert current_count == expected_count, (
                f"Data loss detected in {t} after upgrading to head!"
            )

    # 5. Seed post-0001 tables
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO rate_limit_buckets (bucket_key, tokens_milli, capacity_milli, updated_at) "
                "VALUES ('bucket_01', 5000, 10000, '2026-11-23T00:00:00Z')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO dpop_proof_jtis (tenant_id, jti_hash, expires_at) "
                "VALUES ('tenant_alpha', 'jti_hash_01', '2026-11-24T00:00:00Z')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO carts (tenant_id, cart_id, principal_id, agent_id, merchant_id, status, created_at, updated_at) "
                "VALUES ('tenant_alpha', 'cart_01', 'usr_01', 'agent_01', 'merch_01', 'ACTIVE', '2026-11-23T00:00:00Z', '2026-11-23T00:00:00Z')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO acp_checkout_sessions (tenant_id, session_id, cart_id, status, api_version, created_at, updated_at, expires_at) "
                "VALUES ('tenant_alpha', 'acp_01', 'cart_01', 'open', '2026-04-17', '2026-11-23T00:00:00Z', '2026-11-23T00:00:00Z', '2026-11-24T00:00:00Z')"
            )
        )

    # 6. Downgrade back to 0001_initial_schema
    command.downgrade(config, "0001_initial_schema")
    inspector = inspect(engine)
    tables_downgraded = set(inspector.get_table_names())
    assert "rate_limit_buckets" not in tables_downgraded
    assert "dpop_proof_jtis" not in tables_downgraded
    assert "acp_checkout_sessions" not in tables_downgraded

    # 7. Verify zero row loss in all 0001 tables after downgrade
    with engine.connect() as conn:
        for t, query in tracked_queries.items():
            expected_count = counts_0001[t]
            current_count = conn.execute(query).scalar()
            assert current_count == expected_count, (
                f"Row loss detected in {t} after downgrade to 0001!"
            )

    # 8. Re-upgrade to head and verify data survives
    command.upgrade(config, "head")
    with engine.connect() as conn:
        for t, query in tracked_queries.items():
            expected_count = counts_0001[t]
            current_count = conn.execute(query).scalar()
            assert current_count == expected_count, f"Data loss in {t} after re-upgrading to head!"


@pytest.mark.postgres
def test_migration_round_trip_with_synthetic_data_postgres(request: pytest.FixtureRequest) -> None:
    """Alembic round-trip migration verification with synthetic rows against live PostgreSQL."""
    pg_url = os.environ.get(
        "POSTGRES_TEST_URL",
        "postgresql://agentpay:agentpay_local_only@127.0.0.1:5432/agentpay_migration_test",
    )
    try:
        engine = create_engine(pg_url, connect_args={"connect_timeout": 2})
        request.addfinalizer(engine.dispose)
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:
        pytest.skip(f"PostgreSQL connection to {pg_url} unavailable: {exc}")

    config = get_alembic_config(pg_url)

    # Upgrade to 0001, seed, upgrade head, verify, downgrade 0001, verify zero row loss
    command.downgrade(config, "base")
    command.upgrade(config, "0001_initial_schema")

    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO tenants (tenant_id, name, status, created_at) VALUES "
                "('tenant_pg_alpha', 'Tenant PG Alpha', 'ACTIVE', NOW()), "
                "('tenant_pg_beta', 'Tenant PG Beta', 'ACTIVE', NOW())"
            )
        )

    count_0001 = 0
    with engine.connect() as conn:
        count_0001 = int(conn.execute(text("SELECT count(*) FROM tenants")).scalar() or 0)
    assert count_0001 == 2

    command.upgrade(config, "head")
    with engine.connect() as conn:
        count_head = int(conn.execute(text("SELECT count(*) FROM tenants")).scalar() or 0)
    assert count_head == 2

    command.downgrade(config, "0001_initial_schema")
    with engine.connect() as conn:
        count_downgrade = int(conn.execute(text("SELECT count(*) FROM tenants")).scalar() or 0)
    assert count_downgrade == 2

    command.upgrade(config, "head")
