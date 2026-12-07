"""Concurrency and Stress Challenger Verification Suite (§177, Vectors 2, 10, 11).

Empirically tests concurrency, race conditions, and security invariants:
1. Vector 11: Inventory race conditions under heavy multithreaded contention (50 concurrent threads racing for 5 items, Barrier-synchronized).
2. Vector 10: Multithreaded concurrent approval consumption (50 threads racing to consume the same approval).
3. Vector 2: Idempotency conflict under rapid concurrent replay (identical replays and concurrent mutated payload conflicts).
"""

from __future__ import annotations

import concurrent.futures
import threading
import time
from datetime import UTC, datetime
from typing import Any

import pytest
from test_purchase_flow import setup_orchestrator

from agentpay.application.services.approval_service import ApprovalService
from agentpay.application.use_cases.purchase_flow import PurchaseExecutionResult
from agentpay.domain.action_request import (
    ActionRequest,
    ActionStatus,
    AuthorizationMode,
    Intent,
    ResourceRef,
)
from agentpay.domain.approval import (
    ApprovalAlreadyConsumedError,
    ApprovalStatus,
)
from agentpay.domain.commerce import (
    Inventory,
    ProductVariant,
)
from agentpay.domain.errors import (
    IdempotencyConflictError,
    IdempotencyInProgressError,
)
from agentpay.domain.identity import UserRole
from agentpay.domain.money import Money
from agentpay.domain.payments import PaymentAttempt
from agentpay.domain.policy import PolicyDecision


# ===========================================================================
# Vector 11: Heavy Multithreaded Inventory Contention (50 threads vs 5 items)
# ===========================================================================
def test_vector_11_heavy_multithreaded_inventory_contention_50_threads() -> None:
    """Stress-test: 50 concurrent threads simultaneously race for 5 inventory items using a Barrier."""
    orch, _, _, _, _, _, variant_repo, inv_repo, payment_provider, _, _ = setup_orchestrator()

    # Seed variant and exactly 5 available items
    variant_repo.save(
        "tenant_01",
        ProductVariant(
            variant_id="var_scarce_50",
            product_id="prod_01",
            sku="SKU-SCARCE-50",
            name="Scarce 50 Item",
            price=Money(100000, "INR"),
        ),
    )
    inv_repo.save(
        "tenant_01",
        Inventory(variant_id="var_scarce_50", tenant_id="tenant_01", available=5, reserved=0),
    )

    num_threads = 50
    barrier = threading.Barrier(num_threads)

    def racer(idx: int) -> tuple[int, ActionStatus, str | None]:
        action = ActionRequest(
            action_id=f"act_race50_{idx}",
            tenant_id="tenant_01",
            principal_id="user_01",
            agent_id="agent_01",
            domain="commerce",
            action="purchase",
            resource=ResourceRef(type="product", id="prod_01"),
            requested_at=datetime.now(UTC),
            intent=Intent(purpose="race 50 contention"),
            amount=Money(100000, "INR"),
        )
        # Synchronize all threads so they launch the execute call simultaneously
        barrier.wait()
        res = orch.execute_purchase(
            action=action,
            tenant_id="tenant_01",
            variant_id="var_scarce_50",
        )
        return idx, res.status, res.rejection_reason

    with concurrent.futures.ThreadPoolExecutor(max_workers=num_threads) as executor:
        futures = [executor.submit(racer, i) for i in range(num_threads)]
        results = [f.result() for f in concurrent.futures.as_completed(futures)]

    successes = [r for r in results if r[1] == ActionStatus.COMPLETED]
    failures = [r for r in results if r[1] == ActionStatus.FAILED]

    # Invariants under heavy contention:
    # 1. Exactly 5 purchases must succeed
    assert len(successes) == 5, f"Expected exactly 5 successes, got {len(successes)}"
    # 2. Exactly 45 purchases must fail
    assert len(failures) == 45, f"Expected exactly 45 failures, got {len(failures)}"

    # 3. Exactly 5 payment attempts created
    assert len(payment_provider._attempts) == 5

    # 4. Final inventory invariants
    final_inv = inv_repo.get("tenant_01", "var_scarce_50")
    assert final_inv is not None
    assert final_inv.available == 5
    assert final_inv.reserved == 5
    assert final_inv.effective_available == 0


def test_vector_11_multi_unit_heavy_contention() -> None:
    """Stress-test: 20 concurrent threads requesting 2 units each when only 7 are available."""
    orch, _, _, _, _, _, variant_repo, inv_repo, _, _, _ = setup_orchestrator()

    variant_repo.save(
        "tenant_01",
        ProductVariant(
            variant_id="var_multi_7",
            product_id="prod_01",
            sku="SKU-MULTI-7",
            name="Multi Unit Item",
            price=Money(50000, "INR"),
        ),
    )
    inv_repo.save(
        "tenant_01",
        Inventory(variant_id="var_multi_7", tenant_id="tenant_01", available=7, reserved=0),
    )

    num_threads = 20
    barrier = threading.Barrier(num_threads)

    def racer(idx: int) -> tuple[int, ActionStatus]:
        action = ActionRequest(
            action_id=f"act_multi_{idx}",
            tenant_id="tenant_01",
            principal_id="user_01",
            agent_id="agent_01",
            domain="commerce",
            action="purchase",
            resource=ResourceRef(type="product", id="prod_01"),
            requested_at=datetime.now(UTC),
            intent=Intent(purpose="multi-unit purchase"),
            amount=Money(100000, "INR"),  # 2 * 50000
        )
        barrier.wait()
        res = orch.execute_purchase(
            action=action,
            tenant_id="tenant_01",
            variant_id="var_multi_7",
            quantity=2,
        )
        return idx, res.status

    with concurrent.futures.ThreadPoolExecutor(max_workers=num_threads) as executor:
        futures = [executor.submit(racer, i) for i in range(num_threads)]
        results = [f.result() for f in concurrent.futures.as_completed(futures)]

    successes = [r for r in results if r[1] == ActionStatus.COMPLETED]
    failures = [r for r in results if r[1] == ActionStatus.FAILED]

    # Only 3 orders can be fulfilled (3 * 2 = 6 units). 1 unit remains, cannot fulfill 2 units.
    assert len(successes) == 3
    assert len(failures) == 17

    final_inv = inv_repo.get("tenant_01", "var_multi_7")
    assert final_inv is not None
    assert final_inv.reserved == 6
    assert final_inv.effective_available == 1


# ===========================================================================
# Vector 10: Multithreaded Concurrent Approval Consumption Race Conditions
# ===========================================================================
def test_vector_10_concurrent_multithreaded_approval_consumption_single_winner() -> None:
    """Stress-test: 20 concurrent threads race to consume the same human approval simultaneously.

    Security Invariant (§20, §0.4):
    An approval binds to a single execution.
    Under heavy concurrent race conditions, EXACTLY ONE thread must succeed in consuming
    the approval, and all other threads must fail (e.g. ApprovalAlreadyConsumedError).
    Under NO circumstance may payment be charged twice.
    """
    orch, _, _, _, _, _, variant_repo, inv_repo, payment_provider, _, approval_repo = (
        setup_orchestrator()
    )

    # Variant ₹8,000 requires human approval
    variant_repo.save(
        "tenant_01",
        ProductVariant(
            variant_id="var_appr_concurrent",
            product_id="prod_01",
            sku="SKU-APPR-CONC",
            name="Approval Item Concurrent",
            price=Money(800000, "INR"),
        ),
    )
    inv_repo.save(
        "tenant_01",
        Inventory(
            variant_id="var_appr_concurrent", tenant_id="tenant_01", available=10, reserved=0
        ),
    )

    action = ActionRequest(
        action_id="act_v10_conc",
        tenant_id="tenant_01",
        principal_id="user_01",
        agent_id="agent_01",
        domain="commerce",
        action="purchase",
        resource=ResourceRef(type="product", id="prod_01"),
        requested_at=datetime.now(UTC),
        intent=Intent(purpose="high cost asset race"),
        amount=Money(800000, "INR"),
        authorization_mode=AuthorizationMode.SUPERVISED,
    )

    # Step 1: Initial evaluation requests approval
    r_review = orch.execute_purchase(
        action=action, tenant_id="tenant_01", variant_id="var_appr_concurrent"
    )
    assert r_review.decision == PolicyDecision.REVIEW
    assert r_review.approval is not None
    appr_id = r_review.approval.approval_id

    # Step 2: Human approver grants approval
    approval_svc = ApprovalService(approval_repo=approval_repo)
    approval_svc.grant_approval(
        approval_id=appr_id,
        approver_id="approver_bob",
        tenant_id="tenant_01",
        approver_role=UserRole.ADMIN,
        caller_principal_id="approver_bob",
    )

    # Step 3: Launch 20 concurrent threads racing to execute the same approved action
    num_threads = 20
    barrier = threading.Barrier(num_threads)

    def consume_racer(idx: int) -> tuple[int, str, Any]:
        barrier.wait()
        try:
            res = orch.execute_approved_purchase(
                approval_id=appr_id,
                action=action,
                tenant_id="tenant_01",
                variant_id="var_appr_concurrent",
                idempotency_key=f"idem_conc_appr_{idx}",
            )
            return idx, "COMPLETED" if res.status == ActionStatus.COMPLETED else "FAILED", res
        except ApprovalAlreadyConsumedError as err:
            return idx, "CONSUMED_ERROR", str(err)
        except Exception as exc:
            return idx, "OTHER_ERROR", type(exc).__name__

    with concurrent.futures.ThreadPoolExecutor(max_workers=num_threads) as executor:
        futures = [executor.submit(consume_racer, i) for i in range(num_threads)]
        results = [f.result() for f in concurrent.futures.as_completed(futures)]

    completed_count = sum(1 for r in results if r[1] == "COMPLETED")
    consumed_error_count = sum(1 for r in results if r[1] == "CONSUMED_ERROR")

    # Invariant: EXACTLY 1 winner may execute the approved purchase!
    assert completed_count == 1, (
        f"CRITICAL RACE CONDITION: Expected exactly 1 winner, but {completed_count} completed!"
    )
    assert consumed_error_count == num_threads - 1, (
        f"Expected {num_threads - 1} consumed errors, got {consumed_error_count}"
    )

    # Payment provider attempts MUST BE EXACTLY 1
    assert len(payment_provider._attempts) == 1

    # Approval state in repository MUST be CONSUMED
    final_appr = approval_repo.get("tenant_01", appr_id)
    assert final_appr is not None
    assert final_appr.status == ApprovalStatus.CONSUMED


def test_vector_10_approval_consumption_toctou_race_with_db_latency() -> None:
    """Verify that atomic check-and-consume prevents TOCTOU race even under simulated DB latency."""
    orch, _, _, _, _, _, variant_repo, inv_repo, payment_provider, _, approval_repo = (
        setup_orchestrator()
    )

    variant_repo.save(
        "tenant_01",
        ProductVariant(
            variant_id="var_toctou",
            product_id="prod_01",
            sku="SKU-TOCTOU",
            name="TOCTOU Item",
            price=Money(800000, "INR"),
        ),
    )
    inv_repo.save(
        "tenant_01",
        Inventory(variant_id="var_toctou", tenant_id="tenant_01", available=100, reserved=0),
    )

    action = ActionRequest(
        action_id="act_v10_toctou",
        tenant_id="tenant_01",
        principal_id="user_01",
        agent_id="agent_01",
        domain="commerce",
        action="purchase",
        resource=ResourceRef(type="product", id="prod_01"),
        requested_at=datetime.now(UTC),
        intent=Intent(purpose="toctou race"),
        amount=Money(800000, "INR"),
        authorization_mode=AuthorizationMode.SUPERVISED,
    )

    r_review = orch.execute_purchase(action=action, tenant_id="tenant_01", variant_id="var_toctou")
    assert r_review.approval is not None
    appr_id = r_review.approval.approval_id

    approval_svc = ApprovalService(approval_repo=approval_repo)
    approval_svc.grant_approval(
        approval_id=appr_id,
        approver_id="approver_bob",
        tenant_id="tenant_01",
        approver_role=UserRole.ADMIN,
        caller_principal_id="approver_bob",
    )

    orig_consume = approval_repo.atomic_consume

    def slow_consume(t_id: str, a_id: str) -> Any:
        time.sleep(0.005)  # 5ms simulated latency
        return orig_consume(t_id, a_id)

    approval_repo.atomic_consume = slow_consume  # type: ignore[assignment]

    num_threads = 5
    barrier = threading.Barrier(num_threads)

    def racer(idx: int) -> str:
        barrier.wait()
        try:
            res = orch.execute_approved_purchase(
                approval_id=appr_id,
                action=action,
                tenant_id="tenant_01",
                variant_id="var_toctou",
                idempotency_key=f"idem_toctou_{idx}",
            )
            return "COMPLETED" if res.status == ActionStatus.COMPLETED else "FAILED"
        except ApprovalAlreadyConsumedError:
            return "CONSUMED"
        except Exception:
            return "ERROR"

    with concurrent.futures.ThreadPoolExecutor(max_workers=num_threads) as executor:
        futures = [executor.submit(racer, i) for i in range(num_threads)]
        outcomes = [f.result() for f in concurrent.futures.as_completed(futures)]

    completed = sum(1 for o in outcomes if o == "COMPLETED")
    assert completed == 1, f"Expected 1 winner, but {completed} succeeded!"
    assert len(payment_provider._attempts) == 1


# ===========================================================================
# Vector 2: Rapid Concurrent Idempotency Replay & Mutated Payloads
# ===========================================================================
def test_vector_02_rapid_concurrent_identical_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    """One owner dispatches; 19 retries report in-progress, then all 20 replay its result."""
    orch, _, _, _, _, _, _, inv_repo, payment_provider, _, _ = setup_orchestrator()
    original_inventory = inv_repo.get("tenant_01", "var_01")
    assert original_inventory is not None
    provider_entered = threading.Event()
    release_provider = threading.Event()
    provider_calls: list[str] = []
    original_create = payment_provider.create_payment

    def blocked_create(
        tenant_id: str, intent_id: str, amount: Money, idempotency_key: str
    ) -> PaymentAttempt:
        provider_calls.append(idempotency_key)
        provider_entered.set()
        assert release_provider.wait(timeout=15), "Owner was not released by the test"
        return original_create(tenant_id, intent_id, amount, idempotency_key)

    monkeypatch.setattr(payment_provider, "create_payment", blocked_create)

    action = ActionRequest(
        action_id="act_v02_rapid_replay",
        tenant_id="tenant_01",
        principal_id="user_01",
        agent_id="agent_01",
        domain="commerce",
        action="purchase",
        resource=ResourceRef(type="product", id="prod_01"),
        requested_at=datetime.now(UTC),
        intent=Intent(purpose="rapid replay test"),
        amount=Money(minor_units=129900, currency="INR"),
    )

    num_threads = 20
    barrier = threading.Barrier(num_threads)

    def racer(idx: int) -> tuple[int, PurchaseExecutionResult | None]:
        barrier.wait(timeout=15)
        try:
            res = orch.execute_purchase(
                action=action,
                tenant_id="tenant_01",
                variant_id="var_01",
                idempotency_key="key_burst_identical_01",
            )
        except IdempotencyInProgressError:
            return idx, None
        return idx, res

    with concurrent.futures.ThreadPoolExecutor(max_workers=num_threads) as executor:
        futures = [executor.submit(racer, i) for i in range(num_threads)]
        try:
            assert provider_entered.wait(timeout=15)
            finished = concurrent.futures.as_completed(futures, timeout=15)
            active_retries = [next(finished).result() for _ in range(num_threads - 1)]
            assert all(result is None for _idx, result in active_retries)
        finally:
            release_provider.set()
        results = [future.result(timeout=15) for future in futures]

    completed = [result for _idx, result in results if result is not None]
    assert len(completed) == 1
    winner = completed[0]
    assert winner.status == ActionStatus.COMPLETED
    assert winner.order is not None
    assert winner.payment is not None

    # Once the owner finishes, every caller obtains the same completed identities.
    for _ in range(num_threads):
        replay = orch.execute_purchase(
            action=action,
            tenant_id="tenant_01",
            variant_id="var_01",
            idempotency_key="key_burst_identical_01",
        )
        assert replay.status == ActionStatus.COMPLETED
        assert replay.order is not None
        assert replay.payment is not None
        assert replay.order.order_id == winner.order.order_id
        assert replay.payment.attempt_id == winner.payment.attempt_id

    assert provider_calls == ["key_burst_identical_01"]
    assert len(payment_provider._attempts) == 1
    final_inventory = inv_repo.get("tenant_01", "var_01")
    assert final_inventory is not None
    assert final_inventory.available == original_inventory.available
    assert final_inventory.reserved == original_inventory.reserved + 1
    assert final_inventory.effective_available == original_inventory.effective_available - 1


def test_vector_02_concurrent_mutated_payload_race() -> None:
    """Stress-test: Thread A and Thread B concurrently send MUTATED payloads with the SAME idempotency key."""
    orch, _, _, _, _, _, _, _, payment_provider, _, _ = setup_orchestrator()

    action_orig = ActionRequest(
        action_id="act_v02_orig",
        tenant_id="tenant_01",
        principal_id="user_01",
        agent_id="agent_01",
        domain="commerce",
        action="purchase",
        resource=ResourceRef(type="product", id="prod_01"),
        requested_at=datetime.now(UTC),
        intent=Intent(purpose="legit purchase"),
        amount=Money(minor_units=129900, currency="INR"),
    )

    action_mutated = ActionRequest(
        action_id="act_v02_orig",  # same action_id but mutated amount
        tenant_id="tenant_01",
        principal_id="user_01",
        agent_id="agent_01",
        domain="commerce",
        action="purchase",
        resource=ResourceRef(type="product", id="prod_01"),
        requested_at=datetime.now(UTC),
        intent=Intent(purpose="tampered amount"),
        amount=Money(minor_units=999900, currency="INR"),
    )

    # First, let original request complete and register idempotency record
    r_orig = orch.execute_purchase(
        action=action_orig,
        tenant_id="tenant_01",
        variant_id="var_01",
        idempotency_key="key_race_mutated",
    )
    assert r_orig.status == ActionStatus.COMPLETED

    # Now, rapid concurrent replays with the mutated payload must fail closed with IdempotencyConflictError
    num_threads = 10
    barrier = threading.Barrier(num_threads)

    def racer_mutated(idx: int) -> tuple[int, str]:
        barrier.wait()
        try:
            orch.execute_purchase(
                action=action_mutated,
                tenant_id="tenant_01",
                variant_id="var_01",
                idempotency_key="key_race_mutated",
            )
            return idx, "COMPLETED"
        except IdempotencyConflictError:
            return idx, "CONFLICT"
        except Exception as e:
            return idx, type(e).__name__

    with concurrent.futures.ThreadPoolExecutor(max_workers=num_threads) as executor:
        futures = [executor.submit(racer_mutated, i) for i in range(num_threads)]
        results = [f.result() for f in concurrent.futures.as_completed(futures)]

    # 100% of mutated replays must raise IdempotencyConflictError
    for _idx, outcome in results:
        assert outcome == "CONFLICT"

    # Payment provider attempts must remain exactly 1
    assert len(payment_provider._attempts) == 1
