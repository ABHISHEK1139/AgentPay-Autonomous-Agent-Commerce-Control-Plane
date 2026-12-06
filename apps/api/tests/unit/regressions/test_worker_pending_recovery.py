"""Regressions for stale payment reconciliation in both worker runtimes."""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from agentpay.adapters.in_memory.payment_repository import InMemoryPaymentRepository
from agentpay.domain.money import Money
from agentpay.domain.payments import PaymentAttempt, PaymentStatus
from agentpay.workers.worker import BackgroundWorker as ApiBackgroundWorker


class _TrackingReconciler:
    def __init__(self, result_status: PaymentStatus | None = None) -> None:
        self.result_status = result_status
        self.calls: list[tuple[str, str]] = []

    def reconcile_timeout(self, attempt: PaymentAttempt) -> PaymentAttempt:
        self.calls.append((attempt.tenant_id, attempt.attempt_id))
        if self.result_status is None:
            return attempt
        return attempt.transition_to(self.result_status)


def _worker_types() -> tuple[type[Any], type[Any]]:
    worker_src = str(Path(__file__).resolve().parents[5] / "apps" / "worker" / "src")
    if worker_src not in sys.path:
        sys.path.insert(0, worker_src)

    from agentpay_worker.worker import BackgroundWorker as PackageBackgroundWorker

    return ApiBackgroundWorker, PackageBackgroundWorker


WORKER_TYPES = _worker_types()


def _attempt(
    *,
    tenant_id: str,
    attempt_id: str,
    status: PaymentStatus,
    created_at: datetime,
) -> PaymentAttempt:
    return PaymentAttempt(
        attempt_id=attempt_id,
        intent_id=f"intent-{tenant_id}-{attempt_id}",
        tenant_id=tenant_id,
        amount=Money(1200, "INR"),
        status=status,
        idempotency_key=f"key-{tenant_id}-{attempt_id}",
        provider="mock",
        created_at=created_at,
        updated_at=created_at,
    )


@pytest.mark.parametrize("worker_type", WORKER_TYPES)
@pytest.mark.parametrize(
    "status",
    (PaymentStatus.CREATED, PaymentStatus.AUTHORIZED, PaymentStatus.PENDING, PaymentStatus.UNKNOWN),
)
def test_stale_unresolved_attempts_reconcile_but_fresh_and_pending_do_not_resolve(
    worker_type: type[Any], status: PaymentStatus
) -> None:
    repository = InMemoryPaymentRepository()
    reconciler = _TrackingReconciler()
    now = datetime.now(UTC)
    stale = _attempt(
        tenant_id="tenant-stale",
        attempt_id=f"stale-{status.value}",
        status=status,
        created_at=now - timedelta(minutes=5),
    )
    fresh = _attempt(
        tenant_id="tenant-fresh",
        attempt_id=f"fresh-{status.value}",
        status=status,
        created_at=now - timedelta(seconds=5),
    )
    repository.save(stale.tenant_id, stale)
    repository.save(fresh.tenant_id, fresh)
    worker = worker_type(
        payment_repo=repository,
        payment_reconciler=reconciler,
        payment_timeout_seconds=60,
        reconciliation_initial_backoff_seconds=2,
        reconciliation_max_backoff_seconds=3,
    )

    stats = worker.run_once()
    key = (stale.tenant_id, stale.attempt_id)

    assert reconciler.calls == [(stale.tenant_id, stale.attempt_id)]
    assert stats["reconciled_payments"] == 0
    state = worker.reconciliation_retry_repo.get(*key)
    assert state is not None and state.attempt_count == 1
    backoff = (state.next_retry_at - datetime.now(UTC)).total_seconds()
    assert 0 < backoff <= 2

    worker.run_once()
    assert reconciler.calls == [(stale.tenant_id, stale.attempt_id)]


@pytest.mark.parametrize("worker_type", WORKER_TYPES)
def test_pending_reconciliation_backoff_is_bounded_and_retry_cap_is_enforced(
    worker_type: type[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = InMemoryPaymentRepository()
    reconciler = _TrackingReconciler()
    now = datetime.now(UTC)
    attempt = _attempt(
        tenant_id="tenant-retry",
        attempt_id="attempt-retry",
        status=PaymentStatus.PENDING,
        created_at=now - timedelta(minutes=5),
    )
    repository.save(attempt.tenant_id, attempt)
    worker = worker_type(
        payment_repo=repository,
        payment_reconciler=reconciler,
        payment_timeout_seconds=60,
        max_reconciliation_retries=3,
        reconciliation_initial_backoff_seconds=2,
        reconciliation_max_backoff_seconds=3,
    )
    key = (attempt.tenant_id, attempt.attempt_id)

    clock = now
    clock_type = Mock(wraps=datetime)
    monkeypatch.setattr(f"{worker_type.__module__}.datetime", clock_type)
    for expected_retry in range(1, 4):
        clock_type.now.return_value = clock
        worker.run_once()
        state = worker.reconciliation_retry_repo.get(*key)
        assert state is not None and state.attempt_count == expected_retry
        backoff = (state.next_retry_at - clock).total_seconds()
        expected_backoff = min(2 * (2 ** (expected_retry - 1)), 3)
        assert 0 < backoff <= expected_backoff
        clock = state.next_retry_at

    clock_type.now.return_value = clock
    worker.run_once()
    assert len(reconciler.calls) == 3
    assert state.attempt_count == 3


@pytest.mark.parametrize("worker_type", WORKER_TYPES)
def test_same_attempt_id_has_independent_retry_state_per_tenant(
    worker_type: type[Any],
) -> None:
    repository = InMemoryPaymentRepository()
    reconciler = _TrackingReconciler()
    now = datetime.now(UTC) - timedelta(minutes=5)
    for tenant_id in ("tenant-a", "tenant-b"):
        attempt = _attempt(
            tenant_id=tenant_id,
            attempt_id="shared-attempt-id",
            status=PaymentStatus.PENDING,
            created_at=now,
        )
        repository.save(tenant_id, attempt)
    worker = worker_type(
        payment_repo=repository,
        payment_reconciler=reconciler,
        payment_timeout_seconds=60,
        max_reconciliation_retries=1,
    )

    worker.run_once()

    keys = {
        ("tenant-a", "shared-attempt-id"),
        ("tenant-b", "shared-attempt-id"),
    }
    assert set(reconciler.calls) == keys
    for key in keys:
        state = worker.reconciliation_retry_repo.get(*key)
        assert state is not None and state.attempt_count == 1

    worker.run_once()
    assert len(reconciler.calls) == 2
