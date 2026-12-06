"""Worker lifecycle and approval expiry regressions."""

from __future__ import annotations

import sys
import threading
from argparse import Namespace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agentpay.adapters.in_memory.approval_repository import InMemoryApprovalRepository
from agentpay.adapters.in_memory.payment_repository import InMemoryPaymentRepository
from agentpay.adapters.in_memory.reconciliation_retry_repository import (
    InMemoryReconciliationRetryRepository,
)
from agentpay.config.config import AppConfig
from agentpay.domain.approval import Approval, ApprovalBinding, ApprovalStatus
from agentpay.domain.money import Money
from agentpay.domain.payments import PaymentAttempt, PaymentStatus
from agentpay.workers.worker import BackgroundWorker


def _approval(approval_id: str, requested_at: datetime, expires_at: datetime) -> Approval:
    binding = ApprovalBinding(
        action_id=f"action_{approval_id}",
        amount=Money(1000, "USD"),
        merchant_id="merchant_01",
        resource_id="product_01",
        currency="USD",
        action_version=1,
        tenant_id="tenant_01",
        agent_id="agent_01",
        principal_id="principal_01",
    )
    return Approval(
        approval_id=approval_id,
        tenant_id="tenant_01",
        binding=binding,
        requested_at=requested_at,
        expires_at=expires_at,
    )


@pytest.mark.parametrize("worker_type", ["api", "standalone"])
def test_worker_uses_persisted_approval_expiry_for_sweep(worker_type: str) -> None:
    worker_cls: Any = BackgroundWorker
    if worker_type == "standalone":
        worker_src = str(Path(__file__).resolve().parents[4] / "apps" / "worker" / "src")
        if worker_src not in sys.path:
            sys.path.insert(0, worker_src)
        from agentpay_worker.worker import BackgroundWorker as StandaloneWorker

        worker_cls = StandaloneWorker

    repo = InMemoryApprovalRepository()
    now = datetime.now(UTC)
    not_yet_expired = _approval(
        "future_deadline",
        requested_at=now - timedelta(hours=3),
        expires_at=now + timedelta(minutes=30),
    )
    past_deadline = _approval(
        "past_deadline",
        requested_at=now - timedelta(minutes=5),
        expires_at=now - timedelta(seconds=1),
    )
    repo.save(not_yet_expired.tenant_id, not_yet_expired)
    repo.save(past_deadline.tenant_id, past_deadline)

    worker = worker_cls(approval_repo=repo, approval_ttl_seconds=3600)
    assert worker._expire_stale_approvals() == 1
    future_result = repo.get("tenant_01", "future_deadline")
    expired_result = repo.get("tenant_01", "past_deadline")
    assert future_result is not None and future_result.status is ApprovalStatus.PENDING
    assert expired_result is not None and expired_result.status is ApprovalStatus.EXPIRED


@pytest.mark.parametrize("worker_type", ["api", "standalone"])
def test_worker_does_not_start_second_loop_while_timed_out_stop_is_still_running(
    worker_type: str,
) -> None:
    worker_cls: Any = BackgroundWorker
    if worker_type == "standalone":
        worker_src = str(Path(__file__).resolve().parents[4] / "apps" / "worker" / "src")
        if worker_src not in sys.path:
            sys.path.insert(0, worker_src)
        from agentpay_worker.worker import BackgroundWorker as StandaloneWorker

        worker_cls = StandaloneWorker

    entered = threading.Event()
    release = threading.Event()
    calls_lock = threading.Lock()
    active_calls = 0
    max_active_calls = 0

    worker = worker_cls()

    def blocked_run_once() -> dict[str, int]:
        nonlocal active_calls, max_active_calls
        with calls_lock:
            active_calls += 1
            max_active_calls = max(max_active_calls, active_calls)
        entered.set()
        release.wait(timeout=5)
        with calls_lock:
            active_calls -= 1
        return {}

    worker.run_once = blocked_run_once
    worker.start(interval_seconds=0.01)
    assert entered.wait(timeout=2)
    worker.stop(timeout_seconds=0.01)
    with pytest.raises(RuntimeError, match="still stopping"):
        worker.start(interval_seconds=0.01)

    release.set()
    previous_thread = worker._thread
    if previous_thread is not None:
        previous_thread.join(timeout=2)
        assert not previous_thread.is_alive()
    worker.start(interval_seconds=0.01)
    worker.stop(timeout_seconds=2)
    assert max_active_calls == 1


def test_cli_worker_uses_configured_approval_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    import agentpay.cli as cli

    config = AppConfig(approval_ttl_seconds=7200, checkout_claim_ttl_seconds=600)
    app = SimpleNamespace(
        session_factory=None,
        orchestrator=SimpleNamespace(
            _approval_repo=object(),
            _payment_repo=object(),
            _idempotency_store=object(),
        ),
        reconciler=object(),
    )
    monkeypatch.setattr(AppConfig, "from_env", classmethod(lambda cls: config))
    monkeypatch.setattr(cli, "create_app", lambda config: app)
    worker = SimpleNamespace(run_once=lambda: {})
    captured_kwargs: dict[str, Any] = {}

    def create_worker(**kwargs: Any) -> Any:
        captured_kwargs.update(kwargs)
        return worker

    monkeypatch.setattr(cli, "BackgroundWorker", create_worker)
    monkeypatch.setattr("agentpay.cli.signal.signal", lambda *args: None)

    def interrupt_sleep(_interval: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr("agentpay.cli.time.sleep", interrupt_sleep)
    with pytest.raises(KeyboardInterrupt):
        cli._handle_worker(Namespace(interval=1, db=None))
    assert captured_kwargs["approval_ttl_seconds"] == 7200
    assert captured_kwargs["checkout_claim_ttl_seconds"] == 600
    assert captured_kwargs["idempotency_store"] is app.orchestrator._idempotency_store


def test_worker_reconciliation_retry_budget_survives_worker_recreation_with_shared_store() -> None:
    class FailingReconciler:
        def __init__(self) -> None:
            self.calls = 0

        def reconcile_timeout(self, _attempt: PaymentAttempt) -> None:
            self.calls += 1
            raise RuntimeError("provider unavailable")

    payment_repo = InMemoryPaymentRepository()
    payment_repo.save(
        "tenant_01",
        PaymentAttempt(
            attempt_id="attempt_restart_retry",
            intent_id="intent_restart_retry",
            tenant_id="tenant_01",
            amount=Money(1000, "USD"),
            status=PaymentStatus.UNKNOWN,
            idempotency_key="idem_restart_retry",
            provider="test",
            created_at=datetime.now(UTC) - timedelta(hours=1),
        ),
    )

    first_reconciler = FailingReconciler()
    retry_repo = InMemoryReconciliationRetryRepository()
    first_worker = BackgroundWorker(
        payment_repo=payment_repo,
        payment_reconciler=first_reconciler,
        payment_timeout_seconds=1,
        max_reconciliation_retries=1,
        reconciliation_retry_repo=retry_repo,
    )
    first_worker.run_once()
    first_worker.run_once()
    assert first_reconciler.calls == 1

    restarted_reconciler = FailingReconciler()
    restarted_worker = BackgroundWorker(
        payment_repo=payment_repo,
        payment_reconciler=restarted_reconciler,
        payment_timeout_seconds=1,
        max_reconciliation_retries=1,
        reconciliation_retry_repo=retry_repo,
    )
    restarted_worker.run_once()
    assert restarted_reconciler.calls == 0
