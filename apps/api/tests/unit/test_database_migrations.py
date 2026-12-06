"""Comprehensive tests for Alembic database migrations and schema lifecycle (§49, §50).

Verifies:
1. Programmatic Alembic upgrade('head') applies all core relational tables.
2. Migrated database matches Base.metadata table specifications.
3. Domain repository round-trip persistence works against migrated tables.
4. Programmatic Alembic downgrade('base') cleanly removes all migrated tables.
5. Offline SQL generation succeeds for SQLite and PostgreSQL dialects.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import sessionmaker

from agentpay.domain.identity import Tenant, TenantStatus
from agentpay.infrastructure.database.models import Base
from agentpay.infrastructure.database.repositories.tenant_repository import (
    SqlAlchemyTenantRepository,
)

# Root directory of the repository
REPO_ROOT = Path(__file__).resolve().parents[4]
ALEMBIC_INI = REPO_ROOT / "alembic.ini"
MIGRATIONS_DIR = REPO_ROOT / "infrastructure" / "database" / "migrations"


def get_alembic_config(db_url: str) -> Config:
    """Create an Alembic Config pointing to the real repository migrations."""
    config = Config(str(ALEMBIC_INI))
    config.set_main_option("sqlalchemy.url", db_url)
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    return config


def test_alembic_upgrade_and_downgrade_lifecycle() -> None:
    """Alembic upgrade applies all core tables, verifies schema, and downgrade cleans up (§49)."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp_db:
        db_path = tmp_db.name

    db_url = f"sqlite:///{db_path}"
    engine = create_engine(db_url)
    config = get_alembic_config(db_url)

    try:
        # 1. Initially no tables exist
        inspector = inspect(engine)
        assert len(inspector.get_table_names()) == 0

        # 2. Run upgrade to head
        command.upgrade(config, "head")

        # 3. Verify all core tables + alembic_version exist
        inspector = inspect(engine)
        tables = set(inspector.get_table_names())
        assert "alembic_version" in tables

        expected_tables = set(Base.metadata.tables.keys())
        missing_tables = expected_tables - tables
        assert not missing_tables, f"Missing tables after migration: {missing_tables}"

        # 4. Verify columns for critical tables
        tenant_cols = {c["name"] for c in inspector.get_columns("tenants")}
        assert {"tenant_id", "name", "status", "created_at"}.issubset(tenant_cols)

        payment_cols = {c["name"] for c in inspector.get_columns("payment_attempts")}
        assert {
            "tenant_id",
            "attempt_id",
            "intent_id",
            "amount_minor",
            "amount_currency",
            "status",
            "idempotency_key",
        }.issubset(payment_cols)

        webhook_cols = {c["name"] for c in inspector.get_columns("provider_webhook_events")}
        assert {
            "id",
            "provider",
            "provider_account_id",
            "event_id",
            "status",
            "received_at",
        }.issubset(webhook_cols)

        approval_cols = {c["name"] for c in inspector.get_columns("approvals")}
        assert "principal_id" in approval_cols

        pause_cols = {c["name"] for c in inspector.get_columns("emergency_pause_records")}
        assert {"scope", "is_paused", "paused_by", "reason", "paused_at"}.issubset(pause_cols)

        # 5. Verify domain repository works against the migrated database
        session_factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
        tenant_repo = SqlAlchemyTenantRepository(session_factory)

        tenant = Tenant(
            tenant_id="tenant_migrated_01",
            name="Migrated Org",
            status=TenantStatus.ACTIVE,
        )
        tenant_repo.save(tenant)

        retrieved = tenant_repo.get("tenant_migrated_01")
        assert retrieved is not None
        assert retrieved.tenant_id == "tenant_migrated_01"
        assert retrieved.name == "Migrated Org"
        assert retrieved.status == TenantStatus.ACTIVE

        from agentpay.infrastructure.database.repositories.emergency_pause_repository import (
            SqlAlchemyEmergencyPauseRepository,
        )

        pause_repo = SqlAlchemyEmergencyPauseRepository(session_factory)
        pause_repo.pause("op_migrated", "Maintenance", "tenant:tenant_migrated_01")
        assert pause_repo.is_paused_for("tenant_migrated_01") is True
        assert pause_repo.is_paused_for("tenant_other") is False
        pause_repo.resume("op_migrated", "tenant:tenant_migrated_01")
        assert pause_repo.is_paused_for("tenant_migrated_01") is False

        # 6. Run downgrade to base
        command.downgrade(config, "base")

        # 7. Verify all application tables are dropped
        inspector = inspect(engine)
        remaining_tables = set(inspector.get_table_names()) - {"alembic_version"}
        assert len(remaining_tables) == 0, f"Tables remaining after downgrade: {remaining_tables}"

    finally:
        engine.dispose()
        Path(db_path).unlink(missing_ok=True)


def test_alembic_offline_sql_generation(capsys: pytest.CaptureFixture[str]) -> None:
    """Alembic generates offline SQL scripts without connecting to a live database (§49)."""
    config = get_alembic_config("sqlite:///:memory:")

    command.upgrade(config, "head", sql=True)

    captured = capsys.readouterr()
    assert "CREATE TABLE" in captured.out
    assert "tenants" in captured.out
    assert "payment_attempts" in captured.out
    assert "provider_webhook_events" in captured.out
    assert "0001_initial_schema" in captured.out


def test_alembic_current_and_heads_inspection() -> None:
    """Alembic heads and script directory inspection reports the migration chain (§49)."""
    config = get_alembic_config("sqlite:///:memory:")
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(config)
    heads = script.get_heads()
    assert heads == ["0016_execution_ownership"]

    rev1 = script.get_revision("0001_initial_schema")
    assert rev1 is not None
    assert rev1.doc == "initial_schema"

    rev2 = script.get_revision("0002_add_provider_webhook_events")
    assert rev2 is not None
    assert rev2.doc == "add_provider_webhook_events"
    assert rev2.down_revision == "0001_initial_schema"

    rev3 = script.get_revision("0003_approval_binding")
    assert rev3 is not None
    assert rev3.doc == "add_approval_binding_principal"
    assert rev3.down_revision == "0002_add_provider_webhook_events"

    rev4 = script.get_revision("0004_add_emergency_pause_records")
    assert rev4 is not None
    assert rev4.doc == "add_emergency_pause_records"
    assert rev4.down_revision == "0003_approval_binding"

    rev5 = script.get_revision("0005_add_cart_tables")
    assert rev5 is not None
    assert rev5.doc == "add_cart_tables"
    assert rev5.down_revision == "0004_add_emergency_pause_records"

    rev6 = script.get_revision("0006_add_approval_agent_id")
    assert rev6 is not None
    assert rev6.doc == "add_approval_binding_agent"
    assert rev6.down_revision == "0005_add_cart_tables"

    rev7 = script.get_revision("0007_order_cancellation_reason")
    assert rev7 is not None
    assert rev7.doc == "add_order_cancellation_reason"
    assert rev7.down_revision == "0006_add_approval_agent_id"

    rev8 = script.get_revision("0008_webhook_replay_identity")
    assert rev8 is not None
    assert rev8.doc == "webhook_replay_identity"
    assert rev8.down_revision == "0007_order_cancellation_reason"

    rev9 = script.get_revision("0009_shared_state_proto_sessions")
    assert rev9 is not None
    assert rev9.doc == "shared_state_and_protocol_sessions"
    assert rev9.down_revision == "0008_webhook_replay_identity"

    rev10 = script.get_revision("0010_daily_spend_ledger")
    assert rev10 is not None
    assert rev10.doc == "durable shared daily spend ledger"
    assert rev10.down_revision == "0009_shared_state_proto_sessions"

    rev11 = script.get_revision("0011_audit_chain_unique")
    assert rev11 is not None
    assert rev11.doc == "prevent audit chain forks across processes"
    assert rev11.down_revision == "0010_daily_spend_ledger"

    rev12 = script.get_revision("0012_emergency_pause_scope")
    assert rev12 is not None
    assert rev12.doc == "widen emergency pause scopes for maximum-length tenant IDs"
    assert rev12.down_revision == "0011_audit_chain_unique"

    rev13 = script.get_revision("0013_approval_expiry")
    assert rev13 is not None
    assert rev13.doc == "bound approval decision and execution windows"
    assert rev13.down_revision == "0012_emergency_pause_scope"

    rev14 = script.get_revision("0014_approval_intent_context")
    assert rev14 is not None
    assert rev14.doc == "Persist original intent context for approved action execution."
    assert rev14.down_revision == "0013_approval_expiry"

    rev15 = script.get_revision("0015_reconciliation_retries")
    assert rev15 is not None
    assert rev15.down_revision == "0014_approval_intent_context"

    rev16 = script.get_revision("0016_execution_ownership")
    assert rev16 is not None
    assert rev16.down_revision == "0015_reconciliation_retries"


def test_revision_ids_fit_postgres_version_column() -> None:
    """Every revision ID must fit alembic_version.version_num VARCHAR(32) on PostgreSQL (§49, §100).

    SQLite does not enforce VARCHAR lengths, so an over-long ID only fails when
    stamping the version table on a real PostgreSQL database.
    """
    config = get_alembic_config("sqlite:///:memory:")
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(config)
    revisions = list(script.walk_revisions())
    assert revisions, "migration chain must not be empty"
    for rev in revisions:
        assert len(rev.revision) <= 32, (
            f"Revision {rev.revision!r} is {len(rev.revision)} chars; PostgreSQL "
            "alembic_version.version_num is VARCHAR(32)"
        )
