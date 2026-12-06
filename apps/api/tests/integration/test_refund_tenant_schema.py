"""Refund FK and ORM isolation parity on metadata/migrations, SQLite/PostgreSQL."""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, delete, insert, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload, selectinload

from agentpay.infrastructure.database.models import Base
from agentpay.infrastructure.database.models.payment import PaymentAttemptModel
from agentpay.infrastructure.database.models.payments import RefundModel

REPO_ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture(
    params=[
        "sqlite-metadata",
        "sqlite-migrations",
        pytest.param("postgres-metadata", marks=pytest.mark.postgres),
        pytest.param("postgres-migrations", marks=pytest.mark.postgres),
    ],
)
def refund_engine(request: pytest.FixtureRequest) -> Iterator[Engine]:
    """Use fresh local SQLite or a disposable schema in the explicit local test DB."""
    backend, source = str(request.param).split("-")
    if backend == "sqlite":
        engine = create_engine("sqlite:///:memory:")
        try:
            with engine.connect() as connection:
                connection.execute(text("PRAGMA foreign_keys=ON"))
                connection.commit()
            _create_schema(engine, source)
            yield engine
        finally:
            engine.dispose()
        return

    url = os.environ.get("AGENTPAY_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set AGENTPAY_TEST_POSTGRES_URL to enable isolated local PostgreSQL tests")
    parsed = make_url(url)
    assert parsed.get_backend_name() == "postgresql"
    assert parsed.host in {"127.0.0.1", "localhost", "::1"}
    assert parsed.database == "agentpay_migration_test"
    schema = f"refund_fk_{uuid4().hex}"
    admin = create_engine(url, connect_args={"connect_timeout": 2}, isolation_level="AUTOCOMMIT")
    pg_engine: Engine | None = None
    created = False
    try:
        with admin.connect() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        created = True
        pg_engine = create_engine(
            url,
            connect_args={"connect_timeout": 2, "options": f"-csearch_path={schema}"},
        )
        _create_schema(pg_engine, source)
        yield pg_engine
    finally:
        if pg_engine is not None:
            pg_engine.dispose()
        if created:
            with admin.connect() as connection:
                connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def _create_schema(engine: Engine, source: str) -> None:
    if source == "metadata":
        Base.metadata.create_all(engine)
        return
    config = Config()
    config.set_main_option(
        "script_location", str(REPO_ROOT / "infrastructure" / "database" / "migrations")
    )
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "head")


def _payment(tenant_id: str, attempt_id: str = "shared-attempt") -> PaymentAttemptModel:
    return PaymentAttemptModel(
        tenant_id=tenant_id,
        attempt_id=attempt_id,
        intent_id=f"intent-{tenant_id}",
        amount_minor=100,
        amount_currency="USD",
        idempotency_key=f"key-{tenant_id}",
    )


def _refund(tenant_id: str, attempt_id: str = "shared-attempt") -> RefundModel:
    return RefundModel(
        refund_id=f"refund-{tenant_id}",
        tenant_id=tenant_id,
        payment_attempt_id=attempt_id,
        amount_minor=50,
        currency="USD",
    )


def _seed_collision(engine: Engine) -> None:
    with Session(engine) as session:
        session.add_all([_payment("tenant-a"), _payment("tenant-b")])
        session.flush()
        session.add_all([_refund("tenant-a"), _refund("tenant-b")])
        session.commit()


def test_created_schema_has_composite_tenant_bound_refund_fk(refund_engine: Engine) -> None:
    inspector = inspect(refund_engine)
    foreign_keys = inspector.get_foreign_keys("refunds")
    assert len(foreign_keys) == 1
    fk = foreign_keys[0]
    assert fk["constrained_columns"] == ["tenant_id", "payment_attempt_id"]
    assert fk["referred_table"] == "payment_attempts"
    assert fk["referred_columns"] == ["tenant_id", "attempt_id"]
    assert fk["options"]["ondelete"] == "CASCADE"
    assert inspector.get_pk_constraint("payment_attempts")["constrained_columns"] == [
        "tenant_id",
        "attempt_id",
    ]


@pytest.mark.parametrize("loading", ["lazy", "joined", "selectin"])
def test_relationship_resolves_colliding_attempt_ids_within_tenant(
    refund_engine: Engine, loading: str
) -> None:
    _seed_collision(refund_engine)
    with Session(refund_engine) as session:
        statement = select(RefundModel).order_by(RefundModel.tenant_id)
        if loading == "joined":
            statement = statement.options(joinedload(RefundModel.payment_attempt))
        elif loading == "selectin":
            statement = statement.options(selectinload(RefundModel.payment_attempt))
        refunds = session.scalars(statement).all()
        assert len(refunds) == 2
        parents = []
        for refund in refunds:
            parent = refund.payment_attempt
            assert isinstance(parent, PaymentAttemptModel)
            assert parent.tenant_id == refund.tenant_id
            assert parent.attempt_id == refund.payment_attempt_id
            parents.append(parent)
        assert parents[0] is not parents[1]


@pytest.mark.parametrize("attempt_id", ["only-tenant-a", "missing"])
def test_database_rejects_cross_tenant_and_missing_payment_reference(
    refund_engine: Engine, attempt_id: str
) -> None:
    with Session(refund_engine) as session:
        session.add(_payment("tenant-a", "only-tenant-a"))
        session.commit()
    with pytest.raises(IntegrityError), refund_engine.begin() as connection:
        connection.execute(
            insert(RefundModel).values(
                refund_id="invalid-refund",
                tenant_id="tenant-b",
                payment_attempt_id=attempt_id,
                amount_minor=50,
                currency="USD",
                created_at=datetime.now(UTC),
            )
        )
    with Session(refund_engine) as session:
        assert session.get(RefundModel, "invalid-refund") is None
        assert session.get(PaymentAttemptModel, ("tenant-a", "only-tenant-a")) is not None


def test_relationship_assignment_populates_both_local_foreign_keys(refund_engine: Engine) -> None:
    with Session(refund_engine) as session:
        session.add_all([_payment("tenant-a"), _payment("tenant-b")])
        session.commit()
    with Session(refund_engine) as session:
        parent = session.get(PaymentAttemptModel, ("tenant-b", "shared-attempt"))
        assert parent is not None
        refund = RefundModel(
            refund_id="assigned-refund",
            amount_minor=50,
            currency="USD",
            payment_attempt=parent,
        )
        session.add(refund)
        session.commit()
    with Session(refund_engine) as session:
        stored = session.get(RefundModel, "assigned-refund")
        assert stored is not None
        assert (stored.tenant_id, stored.payment_attempt_id) == ("tenant-b", "shared-attempt")
        assert session.get(PaymentAttemptModel, ("tenant-a", "shared-attempt")) is not None
        assert session.get(PaymentAttemptModel, ("tenant-b", "shared-attempt")) is not None


def test_payment_delete_cascades_only_to_its_tenants_refund(refund_engine: Engine) -> None:
    _seed_collision(refund_engine)
    with refund_engine.begin() as connection:
        connection.execute(
            delete(PaymentAttemptModel).where(
                PaymentAttemptModel.tenant_id == "tenant-a",
                PaymentAttemptModel.attempt_id == "shared-attempt",
            )
        )
    with Session(refund_engine) as session:
        assert session.get(RefundModel, "refund-tenant-a") is None
        other_refund = session.get(RefundModel, "refund-tenant-b")
        assert other_refund is not None
        assert other_refund.payment_attempt is not None
        assert other_refund.payment_attempt.tenant_id == "tenant-b"
