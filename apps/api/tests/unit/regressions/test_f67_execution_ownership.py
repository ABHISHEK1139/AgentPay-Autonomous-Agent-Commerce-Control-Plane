"""Durable ownership excludes duplicate execution without financial lease takeover."""

from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from copy import copy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier, Event, Lock, RLock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from agentpay.adapters.in_memory.commerce_repository import InMemoryCartRepository
from agentpay.adapters.in_memory.payment_repository import InMemoryIdempotencyStore
from agentpay.adapters.mock.mock_payment_provider import MockPaymentProvider
from agentpay.api.factory import create_app
from agentpay.application.ports.payment_port import IdempotencyStore
from agentpay.application.services.execution_ownership import ExecutionClaim
from agentpay.application.use_cases.purchase_flow import CartCheckoutResult, PurchaseExecutionResult
from agentpay.domain.action_request import ActionRequest, ActionStatus, Intent, ResourceRef
from agentpay.domain.approval import ApprovalStatus
from agentpay.domain.cart import CartStatus
from agentpay.domain.errors import (
    ApprovalBindingMismatchError,
    DependencyUnavailableError,
    IdempotencyConflictError,
    IdempotencyInProgressError,
)
from agentpay.domain.execution_ownership import ExecutionOwnership, ExecutionPhase
from agentpay.domain.identity import AgentStatus, UserRole
from agentpay.domain.money import Money
from agentpay.domain.payments import (
    IdempotencyRecord,
    Order,
    OrderStatus,
    PaymentAttempt,
    PaymentStatus,
)
from agentpay.domain.policy import PolicyDecision
from agentpay.infrastructure.database.base import Base
from agentpay.infrastructure.database.repositories.cart_repository import SqlAlchemyCartRepository
from agentpay.infrastructure.database.repositories.payment_repository import (
    SqlAlchemyIdempotencyStore,
)
from regressions.test_cached_purchase_request_binding import KEY, TENANT, Scenario, prepare
from regressions.test_pending_settlement_lifecycle import PendingProvider


@pytest.fixture(params=["memory", "sqlite"])
def stores(
    request: pytest.FixtureRequest, tmp_path: Path
) -> Iterator[tuple[IdempotencyStore, IdempotencyStore]]:
    if request.param == "memory":
        store = InMemoryIdempotencyStore()
        yield store, store
        return
    engine = create_engine(f"sqlite:///{tmp_path / 'ownership.db'}", connect_args={"timeout": 15})
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine)
    try:
        yield SqlAlchemyIdempotencyStore(factory), SqlAlchemyIdempotencyStore(sessionmaker(engine))
    finally:
        engine.dispose()


def result_record(*, complete: bool = True, owner: str = "owner") -> IdempotencyRecord:
    return IdempotencyRecord(
        key=KEY,
        tenant_id=TENANT,
        operation_type="purchase",
        request_hash="action",
        result_data={
            "status": "COMPLETED",
            "execution_owner_token": owner,
            "execution_result_complete": complete,
        },
    )


def test_atomic_acquisition_across_store_instances(
    stores: tuple[IdempotencyStore, IdempotencyStore],
) -> None:
    first, second = stores
    barrier = Barrier(8)

    def acquire(index: int) -> bool:
        barrier.wait(timeout=10)
        store = first if index % 2 else second
        return store.acquire_execution(TENANT, KEY, "purchase", "fingerprint", f"owner-{index}")

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(acquire, range(8))) == 1
    with pytest.raises(IdempotencyConflictError):
        second.acquire_execution(TENANT, KEY, "purchase", "changed", "other")
    assert second.acquire_execution("another-tenant", KEY, "purchase", "changed", "other")


def test_fencing_and_no_effect_phase_takeover(
    stores: tuple[IdempotencyStore, IdempotencyStore],
) -> None:
    store, replica = stores
    assert store.acquire_execution(TENANT, KEY, "purchase", "fingerprint", "owner")
    assert not replica.mark_execution_effects(TENANT, KEY, "wrong")
    assert not replica.mark_execution_dispatch(TENANT, KEY, "owner")
    assert store.mark_execution_effects(TENANT, KEY, "owner")
    assert not replica.cancel_execution(TENANT, KEY, "owner")
    assert not replica.finish_execution(TENANT, KEY, "owner")
    assert not replica.acquire_execution(TENANT, KEY, "purchase", "fingerprint", "new")
    assert store.mark_execution_dispatch(TENANT, KEY, "owner")
    assert not replica.cancel_execution(TENANT, KEY, "owner")
    assert store.bind_execution_payment(TENANT, KEY, "owner", "attempt")
    assert not replica.bind_execution_payment(TENANT, KEY, "owner", "different")
    assert not replica.bind_execution_payment("other-tenant", KEY, "owner", "attempt")
    assert not replica.finish_execution(TENANT, KEY, "owner")
    assert not replica.acquire_execution(TENANT, KEY, "purchase", "fingerprint", "new")


def test_cancelled_cart_tombstone_survives_release_crash(
    stores: tuple[IdempotencyStore, IdempotencyStore],
) -> None:
    store, replica = stores
    assert store.acquire_execution(
        TENANT, KEY, "cart_checkout", "fingerprint", "owner", cart_id="cart"
    )
    assert store.cancel_execution(TENANT, KEY, "owner")
    candidates = replica.list_stale_executions(datetime.now(UTC) + timedelta(minutes=1))
    assert len(candidates) == 1
    assert candidates[0].phase is ExecutionPhase.CANCELLED
    assert not replica.acquire_execution(
        TENANT, KEY, "cart_checkout", "fingerprint", "new", cart_id="cart"
    )
    assert not replica.mark_execution_effects(TENANT, KEY, "owner")
    assert not replica.finish_execution(TENANT, KEY, "wrong")
    assert replica.finish_execution(TENANT, KEY, "owner")
    assert not replica.list_stale_executions(datetime.now(UTC) + timedelta(minutes=1))
    assert replica.acquire_execution(
        TENANT, KEY, "cart_checkout", "fingerprint", "new", cart_id="cart"
    )
    assert not store.mark_execution_effects(TENANT, KEY, "owner")


def test_only_complete_owned_result_allows_crash_replay(
    stores: tuple[IdempotencyStore, IdempotencyStore],
) -> None:
    store, replica = stores
    assert store.acquire_execution(TENANT, KEY, "purchase", "fingerprint", "owner")
    assert store.mark_execution_effects(TENANT, KEY, "owner")
    assert store.mark_execution_dispatch(TENANT, KEY, "owner")
    with pytest.raises(IdempotencyInProgressError):
        replica.save(TENANT, result_record())
    store.save(TENANT, result_record(complete=False), owner_token="owner")
    assert not replica.acquire_execution(TENANT, KEY, "purchase", "fingerprint", "new")
    store.save(TENANT, result_record(), owner_token="owner")
    # Simulate interruption between durable result persistence and finish_execution.
    assert replica.acquire_execution(TENANT, KEY, "purchase", "fingerprint", "new")
    execution = replica.get_execution(TENANT, KEY)
    assert execution is not None and execution.owner_token == "owner"
    assert not replica.mark_execution_effects(TENANT, KEY, "new")
    assert store.finish_execution(TENANT, KEY, "owner")
    with pytest.raises(IdempotencyInProgressError):
        store.save(TENANT, result_record(), owner_token="new")


def test_stale_enumeration_is_bounded_and_never_offers_effects(
    stores: tuple[IdempotencyStore, IdempotencyStore],
) -> None:
    store, replica = stores
    for i in range(4):
        assert store.acquire_execution(
            TENANT, f"key-{i}", "cart_checkout", str(i), str(i), cart_id=str(i)
        )
    assert store.mark_execution_effects(TENANT, "key-0", "0")
    assert store.mark_execution_effects(TENANT, "key-1", "1")
    assert store.mark_execution_dispatch(TENANT, "key-1", "1")
    assert store.cancel_execution(TENANT, "key-2", "2")
    candidates = replica.list_stale_executions(datetime.now(UTC) + timedelta(days=365), limit=1)
    assert len(candidates) == 1
    assert candidates[0].phase in (ExecutionPhase.CLAIMED, ExecutionPhase.CANCELLED)
    assert not replica.list_stale_executions(datetime.now(UTC) - timedelta(days=1))
    for invalid in (0, -1, 1001):
        with pytest.raises(ValueError):
            replica.list_stale_executions(datetime.now(UTC), limit=invalid)


class CountingProvider(MockPaymentProvider):
    calls: int = 0
    fail: bool = False

    def create_payment(
        self, tenant_id: str, intent_id: str, amount: Money, idempotency_key: str
    ) -> PaymentAttempt:
        self.calls += 1
        if self.fail:
            raise TimeoutError("Remote response was lost")
        return super().create_payment(tenant_id, intent_id, amount, idempotency_key)


def attach_execution_store(scenario: Scenario, store: IdempotencyStore) -> None:
    orchestrator = scenario.orchestrator
    if scenario.is_cart:
        assert orchestrator._cart_repo is not None
        basket = orchestrator._cart_repo.get(TENANT, scenario.cart_id)
        assert basket is not None
        if isinstance(store, SqlAlchemyIdempotencyStore):
            repository = SqlAlchemyCartRepository(store._session_or_factory)
            repository.save(TENANT, basket)
            orchestrator._cart_repo = repository
        else:
            memory_carts = InMemoryCartRepository()
            memory_carts.save(TENANT, basket)
            orchestrator._cart_repo = memory_carts
    orchestrator._idempotency_store = store


def scenario_for_execution(cart: bool, approved: bool, store: IdempotencyStore) -> Scenario:
    scenario = prepare(cart, False, high_value=approved)
    orchestrator = scenario.orchestrator
    old_store = orchestrator._idempotency_store
    assert old_store is not None
    if approved:
        pending = old_store.get(TENANT, KEY)
        assert pending is not None
        store.save(TENANT, pending)
        assert scenario.first.approval is not None
        approval = orchestrator._approval_service.grant_approval(
            scenario.first.approval.approval_id,
            "manager_f67",
            TENANT,
            approver_role=UserRole.ADMIN,
            caller_principal_id="manager_f67",
        )
        scenario.approval_id = approval.approval_id
    else:
        scenario.action = replace(scenario.action, action_id="act_f67")
        if cart:
            basket = orchestrator.create_cart(TENANT, "agent_01", "user_01")
            orchestrator.add_cart_item(TENANT, basket.cart_id, scenario.variant_id)
            scenario.cart_id = basket.cart_id
            scenario.action = replace(scenario.action, resource=ResourceRef("cart", basket.cart_id))
    attach_execution_store(scenario, store)
    orchestrator._payment_provider = CountingProvider()
    return scenario


@pytest.mark.parametrize("cart", [False, True])
@pytest.mark.parametrize(
    "denial", ["principal", "unregistered", "capability", "revoked", "expired"]
)
def test_unauthorized_fresh_request_cannot_poison_execution_key(
    cart: bool,
    denial: str,
    stores: tuple[IdempotencyStore, IdempotencyStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, replica = stores
    scenario = scenario_for_execution(cart, False, store)
    orchestrator = scenario.orchestrator
    assert orchestrator._agent_repo is not None
    agent = orchestrator._agent_repo.get(TENANT, scenario.action.agent_id)
    assert agent is not None
    bad_action = replace(scenario.action, principal_id="unauthorized-principal")
    if denial != "principal":
        bad_agent = replace(
            agent,
            agent_id="unauthorized-agent",
            principal_id="unauthorized-principal",
            capabilities=("catalog.search",) if denial == "capability" else agent.capabilities,
            status=AgentStatus.REVOKED if denial == "revoked" else AgentStatus.ACTIVE,
            created_at=agent.created_at - timedelta(days=1)
            if denial == "expired"
            else agent.created_at,
            expires_at=datetime.now(UTC) - timedelta(seconds=1)
            if denial == "expired"
            else agent.expires_at,
        )
        if denial != "unregistered":
            orchestrator._agent_repo.save(TENANT, bad_agent)
        bad_action = replace(bad_action, agent_id=bad_agent.agent_id)

    baseline_spend = orchestrator._get_spent_today_minor(TENANT, agent.agent_id)
    assert orchestrator._inventory_repo is not None
    baseline_inventory = orchestrator._inventory_repo.get(TENANT, scenario.variant_id)
    assert orchestrator._cart_repo is not None
    baseline_cart = orchestrator._cart_repo.get(TENANT, scenario.cart_id)
    provider = orchestrator._payment_provider
    assert isinstance(provider, CountingProvider)

    def unexpected_effect(*args: object, **kwargs: object) -> None:
        pytest.fail("Unauthorized request reached ownership acquisition or an execution effect")

    with monkeypatch.context() as guarded:
        guarded.setattr(store, "acquire_execution", unexpected_effect)
        guarded.setattr(orchestrator._daily_spend_ledger, "allocate", unexpected_effect)
        guarded.setattr(orchestrator._cart_repo, "claim_for_checkout", unexpected_effect)
        guarded.setattr(orchestrator._inventory_repo, "reserve", unexpected_effect)
        denied = scenario.execute(bad_action)
    assert denied.status is ActionStatus.FAILED
    assert denied.decision is PolicyDecision.DENY
    assert denied.rejection_reason is not None
    if denial == "unregistered":
        assert denied.rejection_reason == (
            f"Agent '{bad_action.agent_id}' not found in tenant '{TENANT}'"
        )
    else:
        assert denied.rejection_reason.startswith("Authorization rejected: ")
    assert replica.get_execution(TENANT, KEY) is None
    assert replica.get(TENANT, KEY) is None
    assert orchestrator._get_spent_today_minor(TENANT, agent.agent_id) == baseline_spend
    assert orchestrator._get_spent_today_minor(TENANT, bad_action.agent_id) == (
        baseline_spend if bad_action.agent_id == agent.agent_id else 0
    )
    assert orchestrator._inventory_repo.get(TENANT, scenario.variant_id) == baseline_inventory
    assert orchestrator._cart_repo.get(TENANT, scenario.cart_id) == baseline_cart
    assert provider.calls == 0

    completed = scenario.execute()
    assert completed.status is ActionStatus.COMPLETED
    assert completed.payment is not None
    assert provider.calls == 1
    assert scenario.action.amount is not None
    assert orchestrator._get_spent_today_minor(TENANT, agent.agent_id) == (
        baseline_spend + scenario.action.amount.minor_units
    )


@pytest.mark.parametrize("cart", [False, True])
def test_completed_replay_skips_fresh_authorization_policy_and_allocation(
    cart: bool,
    stores: tuple[IdempotencyStore, IdempotencyStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, replica = stores
    scenario = scenario_for_execution(cart, False, store)
    orchestrator = scenario.orchestrator
    completed = scenario.execute()
    assert completed.status is ActionStatus.COMPLETED
    assert orchestrator._agent_repo is not None
    agent = orchestrator._agent_repo.get(TENANT, scenario.action.agent_id)
    assert agent is not None
    orchestrator._agent_repo.save(TENANT, replace(agent, status=AgentStatus.REVOKED))
    original = replica.get_execution(TENANT, KEY)
    cached = replica.get(TENANT, KEY)
    baseline_spend = orchestrator._get_spent_today_minor(TENANT, agent.agent_id)
    assert orchestrator._inventory_repo is not None
    baseline_inventory = orchestrator._inventory_repo.get(TENANT, scenario.variant_id)

    def unexpected_effect(*args: object, **kwargs: object) -> None:
        pytest.fail("Completed replay repeated fresh authorization, policy, or an execution effect")

    monkeypatch.setattr(orchestrator._auth_service, "authorize_action", unexpected_effect)
    monkeypatch.setattr(orchestrator._policy_engine, "evaluate", unexpected_effect)
    monkeypatch.setattr(orchestrator._daily_spend_ledger, "allocate", unexpected_effect)
    monkeypatch.setattr(orchestrator._inventory_repo, "reserve", unexpected_effect)
    replay = scenario.execute()
    assert replay.status is ActionStatus.COMPLETED
    assert replay.payment == completed.payment
    if cart:
        assert isinstance(replay, CartCheckoutResult)
        assert isinstance(completed, CartCheckoutResult)
        assert replay.orders == completed.orders
    else:
        assert isinstance(replay, PurchaseExecutionResult)
        assert isinstance(completed, PurchaseExecutionResult)
        assert replay.order == completed.order
    assert replica.get_execution(TENANT, KEY) == original
    assert replica.get(TENANT, KEY) == cached
    assert orchestrator._get_spent_today_minor(TENANT, agent.agent_id) == baseline_spend
    assert orchestrator._inventory_repo.get(TENANT, scenario.variant_id) == baseline_inventory
    provider = orchestrator._payment_provider
    assert isinstance(provider, CountingProvider) and provider.calls == 1


@pytest.mark.parametrize("cart", [False, True])
@pytest.mark.parametrize("approved", [False, True])
def test_all_entrypoints_contend_before_spend_or_approval(
    cart: bool,
    approved: bool,
    stores: tuple[IdempotencyStore, IdempotencyStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, replica = stores
    scenario = scenario_for_execution(cart, approved, store)
    orchestrator = scenario.orchestrator
    contender = replace(scenario, orchestrator=copy(orchestrator))
    contender.orchestrator._idempotency_store = replica
    contender.orchestrator._approval_lock = Lock()
    contender.orchestrator._cart_checkout_locks = tuple(RLock() for _ in range(64))
    entered, resume = Event(), Event()
    effects = ExecutionClaim.effects

    def pause_effects(claim: ExecutionClaim) -> None:
        if claim.phase is ExecutionPhase.CLAIMED:
            entered.set()
            assert resume.wait(timeout=10)
        effects(claim)

    monkeypatch.setattr(ExecutionClaim, "effects", pause_effects)
    baseline_spend = orchestrator._get_spent_today_minor(TENANT, scenario.action.agent_id)
    assert orchestrator._inventory_repo is not None
    baseline_inventory = orchestrator._inventory_repo.get(TENANT, scenario.variant_id)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(scenario.execute)
        try:
            assert entered.wait(timeout=10)
            with pytest.raises(IdempotencyInProgressError):
                contender.execute()
            assert (
                orchestrator._get_spent_today_minor(TENANT, scenario.action.agent_id)
                == baseline_spend
            )
            assert (
                orchestrator._inventory_repo.get(TENANT, scenario.variant_id) == baseline_inventory
            )
            if approved:
                assert orchestrator._approval_repo is not None
                approval = orchestrator._approval_repo.get(TENANT, scenario.approval_id or "")
                assert approval is not None and approval.status is ApprovalStatus.APPROVED
        finally:
            resume.set()
        first = future.result(timeout=10)
    assert first.status is ActionStatus.COMPLETED
    assert scenario.execute().payment == first.payment
    provider = orchestrator._payment_provider
    assert isinstance(provider, CountingProvider) and provider.calls == 1
    assert (
        orchestrator._get_spent_today_minor(TENANT, scenario.action.agent_id)
        == baseline_spend + (scenario.action.amount or Money(0, "INR")).minor_units
    )


@pytest.mark.parametrize("cart", [False, True])
@pytest.mark.parametrize("approved", [False, True])
@pytest.mark.parametrize("failure", ["provider", "result"])
def test_uncertain_execution_retains_resources_and_blocks_retry(
    cart: bool,
    approved: bool,
    failure: str,
    stores: tuple[IdempotencyStore, IdempotencyStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, replica = stores
    scenario = scenario_for_execution(cart, approved, store)
    orchestrator = scenario.orchestrator
    provider = orchestrator._payment_provider
    assert isinstance(provider, CountingProvider)
    if failure == "provider":
        provider.fail = True
        error: type[Exception] = TimeoutError
    else:

        def fail_save(
            tenant_id: str, record: IdempotencyRecord, *, owner_token: str | None = None
        ) -> None:
            raise OSError("Result persistence unavailable")

        monkeypatch.setattr(store, "save", fail_save)
        error = OSError
    baseline_spend = orchestrator._get_spent_today_minor(TENANT, scenario.action.agent_id)
    with pytest.raises(error):
        scenario.execute()
    execution = replica.get_execution(TENANT, KEY)
    assert execution is not None and execution.phase is ExecutionPhase.DISPATCH_STARTED
    assert (execution.payment_attempt_id is not None) == (failure == "result")
    assert not replica.cancel_execution(TENANT, KEY, execution.owner_token)
    with pytest.raises(IdempotencyInProgressError):
        scenario.execute()
    assert provider.calls == 1
    assert scenario.action.amount is not None
    assert (
        orchestrator._get_spent_today_minor(TENANT, scenario.action.agent_id)
        == baseline_spend + scenario.action.amount.minor_units
    )
    assert orchestrator._inventory_repo is not None
    inventory = orchestrator._inventory_repo.get(TENANT, scenario.variant_id)
    assert inventory is not None and inventory.reserved >= 1
    if cart:
        assert orchestrator._cart_repo is not None
        basket = orchestrator._cart_repo.get(TENANT, scenario.cart_id)
        assert basket is not None
        assert basket.status is (
            CartStatus.PROCESSING if failure == "provider" else CartStatus.CHECKED_OUT
        )
    if approved:
        cached = replica.get(TENANT, KEY)
        assert cached is not None and cached.result_data["status"] == "AWAITING_APPROVAL"


def test_execution_domain_rejects_naive_timestamp() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        ExecutionOwnership(
            TENANT,
            KEY,
            "owner",
            "purchase",
            "fingerprint",
            created_at=datetime.now(UTC).replace(tzinfo=None),
        )


@pytest.mark.parametrize("approved", [False, True])
def test_delayed_validation_rejection_cannot_release_replacement_cart(
    approved: bool,
    stores: tuple[IdempotencyStore, IdempotencyStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, replica = stores
    scenario = scenario_for_execution(True, approved, store)
    orchestrator = scenario.orchestrator
    assert orchestrator._cart_repo is not None
    carts = orchestrator._cart_repo
    entered, resume = Event(), Event()

    def delayed_rejection(tenant_id: str, cart: object) -> tuple[list[object], str]:
        entered.set()
        assert resume.wait(timeout=10)
        return [], "Delayed catalog revalidation rejected"

    monkeypatch.setattr(orchestrator, "_resolve_cart_lines", delayed_rejection)
    baseline_spend = orchestrator._get_spent_today_minor(TENANT, scenario.action.agent_id)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(scenario.execute)
        try:
            assert entered.wait(timeout=10)
            old = replica.get_execution(TENANT, KEY)
            assert old is not None and old.phase is ExecutionPhase.CLAIMED
            basket = carts.get(TENANT, scenario.cart_id)
            assert basket is not None and basket.checkout_claimed_at == old.updated_at
            assert replica.cancel_execution(TENANT, KEY, old.owner_token)
            assert carts.mark_active(TENANT, scenario.cart_id, expected_claim_id=old.owner_token)
            assert replica.finish_execution(TENANT, KEY, old.owner_token)
            assert replica.acquire_execution(
                TENANT,
                KEY,
                old.operation_type,
                old.request_fingerprint,
                "replacement",
                cart_id=scenario.cart_id,
                approval_id=scenario.approval_id,
            )
            replacement = replica.get_execution(TENANT, KEY)
            assert replacement is not None and replacement.owner_token == "replacement"
            assert carts.claim_for_checkout(TENANT, scenario.cart_id, "replacement")
        finally:
            resume.set()
        rejected = future.result(timeout=10)
    assert rejected.rejection_reason == "Delayed catalog revalidation rejected"
    basket = carts.get(TENANT, scenario.cart_id)
    assert basket is not None and basket.status is CartStatus.PROCESSING
    assert basket.checkout_claim_id == "replacement"
    new = replica.get_execution(TENANT, KEY)
    assert (
        new is not None and new.owner_token == "replacement" and new.phase is ExecutionPhase.CLAIMED
    )
    assert orchestrator._get_spent_today_minor(TENANT, scenario.action.agent_id) == baseline_spend
    provider = orchestrator._payment_provider
    assert isinstance(provider, CountingProvider) and provider.calls == 0


@pytest.mark.parametrize("cart", [False, True])
@pytest.mark.parametrize("approved", [False, True])
def test_intermediate_result_is_not_replayable_until_outer_return(
    cart: bool,
    approved: bool,
    stores: tuple[IdempotencyStore, IdempotencyStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, replica = stores
    scenario = scenario_for_execution(cart, approved, store)
    original_save = store.save

    def fail_final_save(
        tenant_id: str, record: IdempotencyRecord, *, owner_token: str | None = None
    ) -> None:
        if record.result_data.get("execution_result_complete") is True:
            raise OSError("Final result persistence interrupted")
        original_save(tenant_id, record, owner_token=owner_token)

    monkeypatch.setattr(store, "save", fail_final_save)
    with pytest.raises(OSError, match="Final result"):
        scenario.execute()
    intermediate = replica.get(TENANT, KEY)
    assert (
        intermediate is not None and intermediate.result_data["execution_result_complete"] is False
    )
    assert intermediate.result_data["payment_id"]
    with pytest.raises(IdempotencyInProgressError):
        scenario.execute()
    provider = scenario.orchestrator._payment_provider
    assert isinstance(provider, CountingProvider) and provider.calls == 1


@pytest.mark.parametrize("cart", [False, True])
@pytest.mark.parametrize("approved", [False, True])
def test_final_persisted_result_replays_after_finish_interruption(
    cart: bool,
    approved: bool,
    stores: tuple[IdempotencyStore, IdempotencyStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, replica = stores
    scenario = scenario_for_execution(cart, approved, store)
    original_finish = store.finish_execution

    def interrupted_finish(tenant_id: str, key: str, owner_token: str) -> bool:
        raise OSError("Interrupted after final persistence")

    monkeypatch.setattr(store, "finish_execution", interrupted_finish)
    with pytest.raises(OSError, match="after final persistence"):
        scenario.execute()
    final = replica.get(TENANT, KEY)
    assert final is not None and final.result_data["execution_result_complete"] is True
    monkeypatch.setattr(store, "finish_execution", original_finish)
    replay = scenario.execute()
    assert replay.status is ActionStatus.COMPLETED
    assert (
        replay.payment is not None and replay.payment.attempt_id == final.result_data["payment_id"]
    )
    provider = scenario.orchestrator._payment_provider
    assert isinstance(provider, CountingProvider) and provider.calls == 1


def test_session_bound_execution_mutations_fail_closed(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'bound-session.db'}")
    Base.metadata.create_all(engine)
    durable = SqlAlchemyIdempotencyStore(sessionmaker(engine))
    try:
        with sessionmaker(engine)() as session:
            bound = SqlAlchemyIdempotencyStore(session)
            with pytest.raises(DependencyUnavailableError, match="session-factory"):
                bound.acquire_execution(TENANT, KEY, "purchase", "fingerprint", "owner")
            assert durable.get_execution(TENANT, KEY) is None
            assert durable.acquire_execution(TENANT, KEY, "purchase", "fingerprint", "owner")
            with pytest.raises(DependencyUnavailableError, match="session-factory"):
                bound.mark_execution_effects(TENANT, KEY, "owner")
            assert durable.mark_execution_effects(TENANT, KEY, "owner")
            with pytest.raises(DependencyUnavailableError, match="session-factory"):
                bound.mark_execution_dispatch(TENANT, KEY, "owner")
            assert durable.mark_execution_dispatch(TENANT, KEY, "owner")
            # Existing settlement-scoped result persistence remains supported.
            bound.save(TENANT, result_record(complete=False), owner_token="owner")
            assert durable.get(TENANT, KEY) is not None
            execution = durable.get_execution(TENANT, KEY)
            assert execution is not None and execution.phase is ExecutionPhase.DISPATCH_STARTED
    finally:
        engine.dispose()


@pytest.mark.parametrize("cart", [False, True])
@pytest.mark.parametrize("approved", [False, True])
def test_contender_is_blocked_while_original_handler_returns_from_intermediate_save(
    cart: bool,
    approved: bool,
    stores: tuple[IdempotencyStore, IdempotencyStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, replica = stores
    scenario = scenario_for_execution(cart, approved, store)
    original_save = store.save
    entered, resume = Event(), Event()

    def pause_after_save(
        tenant_id: str, record: IdempotencyRecord, *, owner_token: str | None = None
    ) -> None:
        original_save(tenant_id, record, owner_token=owner_token)
        if record.result_data.get("execution_result_complete") is False:
            entered.set()
            assert resume.wait(timeout=10)

    monkeypatch.setattr(store, "save", pause_after_save)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(scenario.execute)
        try:
            assert entered.wait(timeout=10)
            execution = replica.get_execution(TENANT, KEY)
            assert execution is not None and execution.phase is ExecutionPhase.DISPATCH_STARTED
            assert not replica.acquire_execution(
                TENANT,
                KEY,
                execution.operation_type,
                execution.request_fingerprint,
                "contender",
                cart_id=execution.cart_id,
            )
            intermediate = replica.get(TENANT, KEY)
            assert (
                intermediate is not None
                and intermediate.result_data["execution_result_complete"] is False
            )
        finally:
            resume.set()
        assert future.result(timeout=10).status is ActionStatus.COMPLETED
    final = replica.get(TENANT, KEY)
    assert final is not None and final.result_data["execution_result_complete"] is True


@pytest.mark.parametrize("database", [False, True])
def test_pending_cart_replay_preserves_owner_and_payment_until_verified_capture(
    database: bool,
    tmp_path: Path,
) -> None:
    provider = PendingProvider()
    url = f"sqlite:///{tmp_path / 'pending-replay.db'}" if database else ""
    app = create_app(database_url=url, seed_demo_data=True, payment_provider=provider)
    orchestrator = app.orchestrator
    basket = orchestrator.create_cart(TENANT, "agent_01", "user_01")
    basket = orchestrator.add_cart_item(TENANT, basket.cart_id, "var_01")
    action = ActionRequest(
        "act_f67_pending_replay",
        TENANT,
        "user_01",
        "agent_01",
        "commerce",
        "purchase",
        ResourceRef("cart", basket.cart_id),
        datetime.now(UTC),
        Intent("Preserve pending settlement ownership"),
        amount=Money(129900, "INR"),
    )
    first = orchestrator.execute_cart_purchase(action, TENANT, basket.cart_id, idempotency_key=KEY)
    assert first.status is ActionStatus.EXECUTING
    assert first.payment is not None and first.payment.status is PaymentStatus.PENDING
    assert orchestrator._idempotency_store is not None
    original = orchestrator._idempotency_store.get_execution(TENANT, KEY)
    assert original is not None and original.phase is ExecutionPhase.FINISHED
    assert original.payment_attempt_id == first.payment.attempt_id
    assert orchestrator._cart_repo is not None
    claimed = orchestrator._cart_repo.get(TENANT, basket.cart_id)
    assert claimed is not None and claimed.checkout_claim_id == original.owner_token
    if database:
        app = create_app(database_url=url, seed_demo_data=False, payment_provider=provider)
        orchestrator = app.orchestrator
    replay = orchestrator.execute_cart_purchase(action, TENANT, basket.cart_id, idempotency_key=KEY)
    assert replay.payment is not None and replay.payment.attempt_id == first.payment.attempt_id
    assert orchestrator._idempotency_store is not None
    assert orchestrator._idempotency_store.get_execution(TENANT, KEY) == original
    assert provider.create_calls == 1

    provider.authoritative = replace(first.payment, status=PaymentStatus.CAPTURED)
    app.reconciler.reconcile_unknown_payment(TENANT, first.payment.attempt_id)
    assert orchestrator._cart_repo is not None
    settled_cart = orchestrator._cart_repo.get(TENANT, basket.cart_id)
    assert settled_cart is not None and settled_cart.status is CartStatus.CHECKED_OUT
    assert orchestrator._order_repo is not None
    orders = orchestrator._order_repo.find_all_by_payment_attempt(TENANT, first.payment.attempt_id)
    assert orders and all(order.status is OrderStatus.CONFIRMED for order in orders)
    settled = orchestrator.execute_cart_purchase(
        action, TENANT, basket.cart_id, idempotency_key=KEY
    )
    assert settled.status is ActionStatus.COMPLETED
    assert provider.create_calls == 1

    # Full-refund compensation after cached PENDING replay must retain the
    # original owner and release only this execution's inventory, once.
    assert orchestrator._inventory_repo is not None
    orchestrator._inventory_repo.reserve(TENANT, "var_01", 2)
    refund = provider.refund(
        TENANT, first.payment.attempt_id, first.payment.amount, "Capture compensation"
    )
    payload = {
        "provider": "mock",
        "attempt_id": first.payment.attempt_id,
        "refund_id": refund.refund_id,
        "amount_minor": refund.amount.minor_units,
        "currency": refund.amount.currency,
    }
    for _ in range(2):
        app.reconciler.reconcile_webhook_event(TENANT, "payment.refunded", payload)
    inventory = orchestrator._inventory_repo.get(TENANT, "var_01")
    assert inventory is not None and inventory.reserved == 2
    refunded_orders = orchestrator._order_repo.find_all_by_payment_attempt(
        TENANT, first.payment.attempt_id
    )
    assert refunded_orders and all(
        order.status is OrderStatus.REFUNDED for order in refunded_orders
    )
    refunded_replay = orchestrator.execute_cart_purchase(
        action, TENANT, basket.cart_id, idempotency_key=KEY
    )
    assert refunded_replay.payment is not None
    assert refunded_replay.payment.attempt_id == first.payment.attempt_id
    assert refunded_replay.payment.status is PaymentStatus.REFUNDED
    assert orchestrator._idempotency_store.get_execution(TENANT, KEY) == original
    assert provider.create_calls == 1 and len(provider._refunds) == 1


@pytest.mark.parametrize("cart", [False, True])
@pytest.mark.parametrize("approved", [False, True])
def test_verified_capture_persistence_failure_compensates_once_and_replays_failure(
    cart: bool,
    approved: bool,
    stores: tuple[IdempotencyStore, IdempotencyStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, replica = stores
    scenario = scenario_for_execution(cart, approved, store)
    orchestrator = scenario.orchestrator
    provider = CountingProvider()
    orchestrator._payment_provider = provider
    baseline = orchestrator._get_spent_today_minor(TENANT, scenario.action.agent_id)
    assert orchestrator._inventory_repo is not None
    inventory_before = orchestrator._inventory_repo.get(TENANT, scenario.variant_id)
    assert inventory_before is not None
    assert orchestrator._order_repo is not None

    def fail_order(tenant_id: str, order: Order) -> None:
        raise OSError("Captured order storage unavailable")

    monkeypatch.setattr(orchestrator._order_repo, "save", fail_order)
    with pytest.raises(OSError, match="Captured order storage unavailable"):
        scenario.execute()
    assert provider.calls == 1
    assert len(provider._refunds) == 1
    assert orchestrator._inventory_repo is not None
    inventory = orchestrator._inventory_repo.get(TENANT, scenario.variant_id)
    assert inventory == inventory_before
    assert orchestrator._get_spent_today_minor(TENANT, scenario.action.agent_id) == baseline
    execution = replica.get_execution(TENANT, KEY)
    assert execution is not None and execution.phase is ExecutionPhase.FINISHED
    result = replica.get(TENANT, KEY)
    assert result is not None and result.result_data["execution_result_complete"] is True
    orchestrator._idempotency_store = replica
    replay = scenario.execute()
    assert replay.status is ActionStatus.FAILED
    assert replay.payment is not None and replay.payment.status is PaymentStatus.REFUNDED
    assert replay.payment.attempt_id == execution.payment_attempt_id
    assert provider.calls == 1 and len(provider._refunds) == 1


@pytest.mark.parametrize("cart", [False, True])
def test_invalid_approved_caller_cannot_poison_fresh_execution_key(
    cart: bool,
    stores: tuple[IdempotencyStore, IdempotencyStore],
) -> None:
    store, _ = stores
    scenario = scenario_for_execution(cart, True, InMemoryIdempotencyStore())
    attach_execution_store(scenario, store)
    provider = CountingProvider()
    scenario.orchestrator._payment_provider = provider
    with pytest.raises(ApprovalBindingMismatchError):
        scenario.execute(replace(scenario.action, principal_id="other-principal"))
    assert store.get_execution(TENANT, KEY) is None
    assert provider.calls == 0
    assert scenario.orchestrator._approval_repo is not None
    assert scenario.approval_id is not None
    approval = scenario.orchestrator._approval_repo.get(TENANT, scenario.approval_id)
    assert approval is not None and approval.status is ApprovalStatus.APPROVED
    first = scenario.execute()
    replay = scenario.execute()
    assert first.payment is not None and replay.payment is not None
    assert first.payment.attempt_id == replay.payment.attempt_id
    assert provider.calls == 1


@pytest.mark.parametrize("cart", [False, True])
@pytest.mark.parametrize("approved", [False, True])
@pytest.mark.parametrize("interruption", ["refund", "inventory", "order", "result"])
def test_capture_compensation_interruption_preserves_primary_error_and_dispatch_fence(
    cart: bool,
    approved: bool,
    interruption: str,
    stores: tuple[IdempotencyStore, IdempotencyStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, replica = stores
    scenario = scenario_for_execution(cart, approved, store)
    orchestrator = scenario.orchestrator
    provider = CountingProvider()
    orchestrator._payment_provider = provider
    assert orchestrator._order_repo is not None
    original_save = orchestrator._order_repo.save

    def fail_order(tenant_id: str, order: Order) -> None:
        if order.status is OrderStatus.CANCELLED:
            raise RuntimeError("Secondary cancellation failure")
        if interruption == "order":
            original_save(tenant_id, order)
        raise OSError("Primary captured order failure")

    monkeypatch.setattr(orchestrator._order_repo, "save", fail_order)
    original_refund = provider.refund

    def refund_then_fail(tenant_id: str, attempt_id: str, amount: Money, reason: str) -> None:
        original_refund(tenant_id, attempt_id, amount, reason)
        raise RuntimeError("Secondary lost refund response")

    def secondary_failure(*args: object, **kwargs: object) -> None:
        raise RuntimeError("Secondary compensation failure")

    if interruption == "refund":
        monkeypatch.setattr(provider, "refund", refund_then_fail)
    elif interruption == "inventory":
        assert orchestrator._inventory_repo is not None
        monkeypatch.setattr(orchestrator._inventory_repo, "release_once", secondary_failure)
    elif interruption == "result":
        monkeypatch.setattr(store, "save", secondary_failure)
    with pytest.raises(OSError, match="Primary captured order failure"):
        scenario.execute()
    assert provider.calls == 1 and len(provider._refunds) == 1
    execution = replica.get_execution(TENANT, KEY)
    assert execution is not None and execution.phase is ExecutionPhase.DISPATCH_STARTED
    assert execution.payment_attempt_id is not None
    with pytest.raises(IdempotencyInProgressError):
        scenario.execute()
    assert provider.calls == 1 and len(provider._refunds) == 1
    assert replica.get_execution(TENANT, KEY) == execution


@pytest.mark.parametrize("custom_session", [False, True])
def test_connection_bound_factory_rejected_before_dispatch_and_outer_rollback(
    custom_session: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'external-transaction.db'}")
    Base.metadata.create_all(engine)
    provider = CountingProvider()
    scenario = scenario_for_execution(False, False, InMemoryIdempotencyStore())
    scenario.orchestrator._payment_provider = provider
    with engine.connect() as connection:
        transaction = connection.begin()
        if custom_session:

            class CallerSession(Session):
                pass

            monkeypatch.setattr(CallerSession, "get_bind", lambda *args, **kwargs: connection)
            custom_factory: sessionmaker[Session] = sessionmaker(engine, class_=CallerSession)
            rejected_store = SqlAlchemyIdempotencyStore(custom_factory)
        else:
            connection_factory = sessionmaker(connection)
            rejected_store = SqlAlchemyIdempotencyStore(connection_factory)
        scenario.orchestrator._idempotency_store = rejected_store
        with pytest.raises(DependencyUnavailableError, match=r"[Ee]xecution ownership"):
            scenario.execute()
        assert provider.calls == 0
        transaction.rollback()
    restarted = SqlAlchemyIdempotencyStore(sessionmaker(engine))
    assert restarted.get_execution(TENANT, KEY) is None
    scenario.orchestrator._idempotency_store = restarted
    first = scenario.execute()
    scenario.orchestrator._idempotency_store = SqlAlchemyIdempotencyStore(sessionmaker(engine))
    replay = scenario.execute()
    assert first.payment is not None and replay.payment is not None
    assert first.payment.attempt_id == replay.payment.attempt_id
    assert provider.calls == 1
    engine.dispose()


def test_retired_untouched_owner_cannot_publish_result(
    stores: tuple[IdempotencyStore, IdempotencyStore],
) -> None:
    store, replica = stores
    assert store.acquire_execution(
        TENANT, KEY, "cart_checkout", "fingerprint", "owner", cart_id="cart"
    )
    assert store.cancel_execution(TENANT, KEY, "owner")
    with pytest.raises(IdempotencyInProgressError):
        replica.save(TENANT, result_record(), owner_token="owner")
    assert store.get(TENANT, KEY) is None
    assert store.finish_execution(TENANT, KEY, "owner")
    with pytest.raises(IdempotencyInProgressError):
        replica.save(TENANT, result_record(), owner_token="owner")
    assert store.get(TENANT, KEY) is None
