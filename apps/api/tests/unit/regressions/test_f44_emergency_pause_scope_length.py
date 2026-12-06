"""Regression for F-44 emergency-pause scope length."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import String, Table
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

from agentpay.api.factory import create_app
from agentpay.infrastructure.database.models.emergency_pause import EmergencyPauseRecordModel
from agentpay.infrastructure.database.models.tenant import TenantModel

MAX_TENANT_ID = "t" * 64


def _string_length(table: object, column: str) -> int:
    assert isinstance(table, Table)
    column_type = table.c[column].type
    assert isinstance(column_type, String)
    assert column_type.length is not None
    return column_type.length


def test_emergency_pause_scope_fits_maximum_tenant_id() -> None:
    scope_length = _string_length(EmergencyPauseRecordModel.__table__, "scope")
    assert scope_length >= len("tenant:") + 64


def test_pause_scope_length_tracks_tenant_id_length() -> None:
    """The pause key must hold the prefix plus the longest tenant ID the tenants table accepts."""
    tenant_length = _string_length(TenantModel.__table__, "tenant_id")
    scope_length = _string_length(EmergencyPauseRecordModel.__table__, "scope")
    assert scope_length >= len("tenant:") + tenant_length


def test_postgres_ddl_declares_wide_enough_scope_column() -> None:
    """PostgreSQL enforces VARCHAR length, unlike SQLite; check the emitted DDL."""
    table = EmergencyPauseRecordModel.__table__
    assert isinstance(table, Table)
    ddl = str(CreateTable(table).compile(dialect=postgresql.dialect()))  # type: ignore[no-untyped-call]
    assert "scope VARCHAR(71)" in ddl


def test_sql_store_pauses_and_blocks_maximum_length_tenant(tmp_path: Path) -> None:
    db_url = f"sqlite:///{tmp_path / 'f44_pause.db'}"
    app = create_app(database_url=db_url, seed_demo_data=False)
    app.pause_emergency(operator_id="admin_01", reason="F-44 probe", scope=MAX_TENANT_ID)
    assert app.is_emergency_paused_for(MAX_TENANT_ID)
    assert not app.is_emergency_paused_for("tenant_other")

    restarted = create_app(database_url=db_url, seed_demo_data=False)
    assert restarted.is_emergency_paused_for(MAX_TENANT_ID)
    restarted.resume_emergency(operator_id="admin_01", scope=MAX_TENANT_ID)
    assert not restarted.is_emergency_paused_for(MAX_TENANT_ID)
