"""Live PostgreSQL ownership/recovery probes using isolated synthetic schemas."""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from copy import copy
from datetime import UTC, datetime, timedelta
from importlib import import_module
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import Mock

import pytest
from sqlalchemy import Engine, create_engine, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from agentpay.adapters.in_memory.payment_repository import InMemoryPaymentRepository
from agentpay.application.services.reconciliation_service import PaymentReconciler
from agentpay.domain.action_request import ActionRequest, ActionStatus, Intent, ResourceRef
from agentpay.domain.cart import Cart, CartStatus
from agentpay.domain.errors import (
    DependencyUnavailableError,
    IdempotencyConflictError,
    IdempotencyInProgressError,
)
from agentpay.domain.execution_ownership import ExecutionPhase
from agentpay.domain.money import Money
from agentpay.infrastructure.database.models import Base
from agentpay.infrastructure.database.models.execution_ownership import ExecutionOwnershipModel
from agentpay.infrastructure.database.models.tenant import TenantModel
from agentpay.infrastructure.database.repositories.cart_repository import SqlAlchemyCartRepository
from agentpay.infrastructure.database.repositories.payment_repository import (
    SqlAlchemyIdempotencyStore,
)
from agentpay.infrastructure.database.repositories.reconciliation_retry_repository import (
    SqlAlchemyReconciliationRetryRepository,
)
from agentpay.workers.worker import BackgroundWorker

pytestmark = pytest.mark.postgres


@pytest.fixture
def pg_engine() -> Iterator[Engine]:
    url = os.environ.get(
        "POSTGRES_TEST_URL",
        "postgresql://agentpay:agentpay_local_only@127.0.0.1:5432/agentpay_migration_test",
    )
    parsed = make_url(url)
    assert parsed.get_backend_name() == "postgresql"
    assert parsed.host in {"127.0.0.1", "localhost", "::1"}
    assert parsed.database == "agentpay_migration_test"
    admin = create_engine(url, connect_args={"connect_timeout": 2}, isolation_level="AUTOCOMMIT")
    schema = f"ownership_{uuid.uuid4().hex}"
    engine: Engine | None = None
    created = False
    try:
        try:
            with admin.connect() as conn:
                conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            created = True
        except Exception as exc:
            if os.environ.get("AGENTPAY_REQUIRE_POSTGRES_TESTS") == "1":
                raise
            pytest.skip(f"Local PostgreSQL unavailable ({type(exc).__name__})")
        engine = create_engine(
            url,
            connect_args={"connect_timeout": 2, "options": f"-csearch_path={schema}"},
        )
        Base.metadata.create_all(engine)
        yield engine
    finally:
        if engine is not None:
            engine.dispose()
        if created:
            with admin.connect() as conn:
                conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def test_postgres_execution_acquisition_has_one_winner_and_survives_restart(
    pg_engine: Engine,
) -> None:
    factory = sessionmaker(pg_engine)
    barrier = Barrier(8)

    def claim(index: int) -> bool:
        store = SqlAlchemyIdempotencyStore(factory)
        barrier.wait(timeout=10)
        return store.acquire_execution("tenant", "key", "purchase", "fingerprint", f"owner-{index}")

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(claim, range(8)))
    assert results.count(True) == 1
    restored = SqlAlchemyIdempotencyStore(sessionmaker(pg_engine))
    assert not restored.acquire_execution("tenant", "key", "purchase", "fingerprint", "restart")
    with pytest.raises(IdempotencyConflictError):
        restored.acquire_execution("tenant", "key", "purchase", "different", "attacker")
    assert restored.acquire_execution("another-tenant", "key", "purchase", "different", "other")


def test_postgres_orchestrators_return_in_progress_then_replay_one_payment(
    pg_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "unit"))
    setup_orchestrator = import_module("test_purchase_flow").setup_orchestrator
    first, *_ = setup_orchestrator()
    second = copy(first)
    first._idempotency_store = SqlAlchemyIdempotencyStore(sessionmaker(pg_engine))
    second._idempotency_store = SqlAlchemyIdempotencyStore(sessionmaker(pg_engine))
    provider = first._payment_provider
    assert provider is not None
    original = provider.create_payment
    entered, release = Event(), Event()

    def blocking_create(*args: object, **kwargs: object) -> object:
        entered.set()
        assert release.wait(timeout=15)
        return original(*args, **kwargs)

    poll = Mock(side_effect=blocking_create)
    monkeypatch.setattr(provider, "create_payment", poll)
    action = ActionRequest(
        action_id="pg-concurrent-action",
        tenant_id="tenant_01",
        principal_id="user_01",
        agent_id="agent_01",
        domain="commerce",
        action="purchase",
        resource=ResourceRef(type="product", id="prod_01"),
        requested_at=datetime.now(UTC),
        intent=Intent(purpose="PostgreSQL concurrent retry"),
        amount=Money(129900, "INR"),
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(first.execute_purchase, action, "tenant_01", "var_01")
        try:
            assert entered.wait(timeout=15)
            with pytest.raises(IdempotencyInProgressError):
                second.execute_purchase(action, "tenant_01", "var_01")
        finally:
            release.set()
        result = pending.result(timeout=15)
    replay = second.execute_purchase(action, "tenant_01", "var_01")
    assert result.status is ActionStatus.COMPLETED
    assert result.payment is not None and replay.payment == result.payment
    assert replay.order == result.order
    assert poll.call_count == 1
    inventory = first._inventory_repo
    assert inventory is not None
    remaining = inventory.get("tenant_01", "var_01")
    assert remaining is not None and remaining.reserved == 1


def test_postgres_worker_recovers_claim_without_polling_and_fences_stale_owner(
    pg_engine: Engine,
) -> None:
    factory = sessionmaker(pg_engine)
    carts = SqlAlchemyCartRepository(factory)
    store = SqlAlchemyIdempotencyStore(factory)
    old = datetime.now(UTC) - timedelta(hours=1)
    with factory.begin() as session:
        session.add(TenantModel(tenant_id="tenant", name="Synthetic checkout tenant"))
    carts.save("tenant", Cart("cart", "tenant", "buyer", "agent", created_at=old, updated_at=old))
    assert store.acquire_execution(
        "tenant", "key", "cart_checkout", "hash", "owner", cart_id="cart"
    )
    assert carts.claim_for_checkout(
        "tenant", "cart", "owner", now=old, execution_key="key", execution_store=store
    )
    with pg_engine.begin() as conn:
        conn.execute(update(ExecutionOwnershipModel).values(created_at=old, updated_at=old))
    provider = Mock()
    reconciler = PaymentReconciler(
        provider, InMemoryPaymentRepository(), cart_repo=carts, idempotency_store=store
    )
    worker = BackgroundWorker(payment_reconciler=reconciler, idempotency_store=store)
    assert worker.run_once()["recovered_checkouts"] == 1
    restored = SqlAlchemyIdempotencyStore(sessionmaker(pg_engine))
    assert not restored.mark_execution_effects("tenant", "key", "owner")
    cart = carts.get("tenant", "cart")
    assert cart is not None and cart.status is CartStatus.ACTIVE
    assert provider.mock_calls == []


@pytest.mark.parametrize("configuration", ["engine", "execution_options"])
def test_postgres_guarded_cart_claim_rejects_autocommit_before_mutation(
    pg_engine: Engine, configuration: str
) -> None:
    factory = sessionmaker(pg_engine)
    old = datetime.now(UTC) - timedelta(hours=1)
    with factory.begin() as session:
        session.add(TenantModel(tenant_id="tenant", name="Synthetic AUTOCOMMIT guard"))
    carts = SqlAlchemyCartRepository(factory)
    store = SqlAlchemyIdempotencyStore(factory)
    carts.save("tenant", Cart("cart", "tenant", "buyer", "agent"))
    assert store.acquire_execution(
        "tenant", "key", "cart_checkout", "hash", "owner", cart_id="cart"
    )
    with pg_engine.begin() as connection:
        connection.execute(update(ExecutionOwnershipModel).values(created_at=old, updated_at=old))
    if configuration == "engine":
        with pg_engine.connect() as connection:
            schema = connection.scalar(text("SELECT current_schema()"))
        assert isinstance(schema, str) and schema.startswith("ownership_")
        autocommit_engine = create_engine(
            pg_engine.url,
            isolation_level="AUTOCOMMIT",
            connect_args={"connect_timeout": 2, "options": f"-csearch_path={schema}"},
        )
    else:
        autocommit_engine = pg_engine.execution_options(isolation_level="AUTOCOMMIT")
    try:
        autocommit_factory = sessionmaker(autocommit_engine)
        guarded_carts = SqlAlchemyCartRepository(autocommit_factory)
        guarded_store = SqlAlchemyIdempotencyStore(autocommit_factory)
        with pytest.raises(DependencyUnavailableError, match="real transaction"):
            guarded_carts.claim_for_checkout(
                "tenant", "cart", "owner", execution_key="key", execution_store=guarded_store
            )
        cart = carts.get("tenant", "cart")
        assert cart is not None and cart.status is CartStatus.ACTIVE
        assert cart.checkout_claim_id is None
        execution = store.get_execution("tenant", "key")
        assert execution is not None and execution.phase is ExecutionPhase.CLAIMED
        provider = Mock()
        reconciler = PaymentReconciler(
            provider, InMemoryPaymentRepository(), cart_repo=carts, idempotency_store=store
        )
        assert not reconciler.reconcile_stale_checkout_claim("tenant", "cart", execution_key="key")
        retired = store.get_execution("tenant", "key")
        assert retired is not None and retired.phase is ExecutionPhase.FINISHED
        assert provider.mock_calls == []
    finally:
        autocommit_engine.dispose()


def test_postgres_reconciliation_generations_fence_expired_completion(pg_engine: Engine) -> None:
    first = SqlAlchemyReconciliationRetryRepository(sessionmaker(pg_engine))
    now = datetime.now(UTC)
    args = {
        "max_attempts": 2,
        "initial_backoff_seconds": 0,
        "max_backoff_seconds": 0,
        "lease_seconds": 5,
    }
    old = first.try_claim("tenant", "attempt", now=now, **args)
    assert old is not None
    restored = SqlAlchemyReconciliationRetryRepository(sessionmaker(pg_engine))
    current = restored.try_claim("tenant", "attempt", now=now + timedelta(seconds=5), **args)
    assert current is not None and current.attempt_count == 2
    assert not first.finish(
        old,
        now=now + timedelta(seconds=6),
        resolved=True,
        initial_backoff_seconds=0,
        max_backoff_seconds=0,
    )
    state = restored.get("tenant", "attempt")
    assert state is not None and not state.completed and state.locked_until == current.locked_until


@pytest.mark.parametrize("index", range(10))
def test_postgres_recovery_and_resource_effects_have_only_one_winner(
    pg_engine: Engine, index: int
) -> None:
    factory = sessionmaker(pg_engine)
    old = datetime.now(UTC) - timedelta(hours=1)
    with factory.begin() as session:
        session.add(TenantModel(tenant_id="tenant", name="Synthetic recovery race"))
    cart_id, key, owner = f"race-cart-{index}", f"race-key-{index}", f"race-owner-{index}"
    carts = SqlAlchemyCartRepository(factory)
    store = SqlAlchemyIdempotencyStore(factory)
    carts.save("tenant", Cart(cart_id, "tenant", "buyer", "agent", created_at=old, updated_at=old))
    assert store.acquire_execution("tenant", key, "cart_checkout", "hash", owner, cart_id=cart_id)
    assert carts.claim_for_checkout(
        "tenant", cart_id, owner, now=old, execution_key=key, execution_store=store
    )
    with pg_engine.begin() as conn:
        conn.execute(
            update(ExecutionOwnershipModel)
            .where(ExecutionOwnershipModel.key == key)
            .values(created_at=old, updated_at=old)
        )
    provider = Mock()
    reconciler = PaymentReconciler(
        provider, InMemoryPaymentRepository(), cart_repo=carts, idempotency_store=store
    )
    barrier = Barrier(2)

    def recover() -> bool:
        barrier.wait(timeout=10)
        return reconciler.reconcile_stale_checkout_claim("tenant", cart_id, execution_key=key)

    def begin_effects() -> bool:
        barrier.wait(timeout=10)
        return SqlAlchemyIdempotencyStore(factory).mark_execution_effects("tenant", key, owner)

    with ThreadPoolExecutor(max_workers=2) as pool:
        recovering = pool.submit(recover)
        starting = pool.submit(begin_effects)
        recovered, effects_started = recovering.result(timeout=15), starting.result(timeout=15)
    assert recovered is not effects_started
    restored = carts.get("tenant", cart_id)
    assert restored is not None
    assert restored.status is (CartStatus.ACTIVE if recovered else CartStatus.PROCESSING)
    assert provider.mock_calls == []


def test_postgres_late_cart_claim_cannot_strand_a_retiring_execution(
    pg_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory = sessionmaker(pg_engine)
    old = datetime.now(UTC) - timedelta(hours=1)
    with factory.begin() as session:
        session.add(TenantModel(tenant_id="tenant", name="Synthetic late cart claim"))
    carts = SqlAlchemyCartRepository(factory)
    store = SqlAlchemyIdempotencyStore(factory)
    carts.save("tenant", Cart("cart", "tenant", "buyer", "agent"))
    assert store.acquire_execution(
        "tenant", "key", "cart_checkout", "hash", "owner", cart_id="cart"
    )
    with pg_engine.begin() as conn:
        conn.execute(update(ExecutionOwnershipModel).values(created_at=old, updated_at=old))
    original_finish = store.finish_execution
    late_claims: list[bool] = []

    def finish_after_late_claim(tenant_id: str, key: str, owner_token: str) -> bool:
        # This is after recovery's final cart read. Simulate the old handler
        # attempting acquisition and crashing before any subsequent bind/check.
        late_claims.append(
            SqlAlchemyCartRepository(sessionmaker(pg_engine)).claim_for_checkout(
                tenant_id,
                "cart",
                owner_token,
                execution_key=key,
                execution_store=SqlAlchemyIdempotencyStore(sessionmaker(pg_engine)),
            )
        )
        return original_finish(tenant_id, key, owner_token)

    monkeypatch.setattr(store, "finish_execution", finish_after_late_claim)
    provider = Mock()
    reconciler = PaymentReconciler(
        provider, InMemoryPaymentRepository(), cart_repo=carts, idempotency_store=store
    )
    assert not reconciler.reconcile_stale_checkout_claim("tenant", "cart", execution_key="key")
    assert late_claims == [False]
    execution = store.get_execution("tenant", "key")
    assert execution is not None and execution.phase is ExecutionPhase.FINISHED
    cart = carts.get("tenant", "cart")
    assert cart is not None and cart.status is CartStatus.ACTIVE and cart.checkout_claim_id is None
    assert not store.mark_execution_effects("tenant", "key", "owner")
    assert not carts.claim_for_checkout(
        "tenant", "cart", "owner", execution_key="key", execution_store=store
    )
    assert provider.mock_calls == []


@pytest.mark.parametrize("index", range(5))
def test_postgres_guarded_cart_claim_serializes_with_owner_cancellation(
    pg_engine: Engine, index: int
) -> None:
    factory = sessionmaker(pg_engine)
    with factory.begin() as session:
        session.add(TenantModel(tenant_id="tenant", name="Synthetic guarded claim race"))
    carts = SqlAlchemyCartRepository(factory)
    store = SqlAlchemyIdempotencyStore(factory)
    cart_id, key, owner = f"cart-{index}", f"key-{index}", f"owner-{index}"
    carts.save("tenant", Cart(cart_id, "tenant", "buyer", "agent"))
    assert store.acquire_execution("tenant", key, "cart_checkout", "hash", owner, cart_id=cart_id)
    barrier = Barrier(2)

    def claim_cart() -> bool:
        barrier.wait(timeout=10)
        return SqlAlchemyCartRepository(factory).claim_for_checkout(
            "tenant", cart_id, owner, execution_key=key, execution_store=store
        )

    def cancel_owner() -> bool:
        barrier.wait(timeout=10)
        return SqlAlchemyIdempotencyStore(factory).cancel_execution("tenant", key, owner)

    with ThreadPoolExecutor(max_workers=2) as pool:
        claiming = pool.submit(claim_cart)
        cancelling = pool.submit(cancel_owner)
        claimed, cancelled = claiming.result(timeout=15), cancelling.result(timeout=15)
    assert cancelled
    assert not store.mark_execution_effects("tenant", key, owner)
    provider = Mock()
    reconciler = PaymentReconciler(
        provider, InMemoryPaymentRepository(), cart_repo=carts, idempotency_store=store
    )
    assert (
        reconciler.reconcile_stale_checkout_claim("tenant", cart_id, execution_key=key) is claimed
    )
    restored = carts.get("tenant", cart_id)
    assert restored is not None and restored.status is CartStatus.ACTIVE
    assert restored.checkout_claim_id is None
    execution = store.get_execution("tenant", key)
    assert execution is not None and execution.phase is ExecutionPhase.FINISHED
    assert provider.mock_calls == []
