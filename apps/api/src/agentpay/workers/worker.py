"""Background worker runtime (§104, §105, §106)."""

from __future__ import annotations

import logging
import math
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from agentpay.adapters.in_memory.reconciliation_retry_repository import (
    InMemoryReconciliationRetryRepository,
)
from agentpay.application.ports.payment_port import IdempotencyStore
from agentpay.application.ports.reconciliation_retry_port import ReconciliationRetryRepository
from agentpay.application.services.event_bus import EventBus
from agentpay.application.services.reconciliation_service import PaymentReconciler
from agentpay.domain.approval import ApprovalStatus
from agentpay.domain.errors import ApprovalConcurrencyError
from agentpay.domain.payments import PaymentStatus
from agentpay.workers.dispatcher import OutboxDispatcher

logger = logging.getLogger(__name__)


_RECONCILABLE_PAYMENT_STATUSES = (
    PaymentStatus.CREATED,
    PaymentStatus.AUTHORIZED,
    PaymentStatus.PENDING,
    PaymentStatus.UNKNOWN,
)


class BackgroundWorker:
    """Unified background worker running outbox dispatching and reconciliation jobs (§104, §105, §106)."""

    def __init__(
        self,
        outbox_repo: Any | None = None,
        event_bus: EventBus | None = None,
        payment_repo: Any | None = None,
        payment_reconciler: Any | None = None,
        approval_repo: Any | None = None,
        approval_ttl_seconds: float = 3600,
        payment_timeout_seconds: int = 300,
        worker_id: str | None = None,
        outbox_lease_seconds: int = 30,
        max_reconciliation_retries: int = 5,
        reconciliation_initial_backoff_seconds: float = 2.0,
        reconciliation_max_backoff_seconds: float = 60.0,
        reconciliation_retry_repo: ReconciliationRetryRepository | None = None,
        reconciliation_lease_seconds: float = 60.0,
        idempotency_store: IdempotencyStore | None = None,
        checkout_claim_ttl_seconds: float = 300.0,
    ) -> None:
        self.outbox_repo = outbox_repo
        self.event_bus = event_bus or EventBus()
        self.payment_repo = payment_repo
        self.payment_reconciler = payment_reconciler
        self.approval_repo = approval_repo
        self.approval_ttl_seconds = approval_ttl_seconds
        self.payment_timeout_seconds = payment_timeout_seconds
        self.worker_id = worker_id or f"wrk_{uuid.uuid4().hex[:12]}"
        self.outbox_lease_seconds = outbox_lease_seconds
        self.max_reconciliation_retries = max_reconciliation_retries
        self.reconciliation_initial_backoff_seconds = reconciliation_initial_backoff_seconds
        self.reconciliation_max_backoff_seconds = reconciliation_max_backoff_seconds
        self.reconciliation_retry_repo = (
            reconciliation_retry_repo
            if reconciliation_retry_repo is not None
            else InMemoryReconciliationRetryRepository()
        )
        self.reconciliation_lease_seconds = reconciliation_lease_seconds
        self.idempotency_store = idempotency_store
        ttl_value: object = checkout_claim_ttl_seconds
        if (
            isinstance(ttl_value, bool)
            or not isinstance(ttl_value, (int, float))
            or not math.isfinite(ttl_value)
            or ttl_value <= 0
        ):
            raise ValueError("checkout_claim_ttl_seconds must be a positive finite number")
        self.checkout_claim_ttl_seconds = checkout_claim_ttl_seconds

        self.dispatcher = (
            OutboxDispatcher(
                self.outbox_repo,
                self.event_bus,
                worker_id=self.worker_id,
                lease_seconds=self.outbox_lease_seconds,
            )
            if self.outbox_repo
            else None
        )

        self._running = False
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def run_once(self) -> dict[str, int]:
        """Executes a single tick across all background jobs.

        Designed for hermetic, deterministic testing without background threads.
        """
        stats = {
            "outbox_dispatched": 0,
            "outbox_failed": 0,
            "reconciled_payments": 0,
            "expired_approvals": 0,
            "recovered_checkouts": 0,
        }

        # 1. Outbox dispatch
        if self.dispatcher:
            dispatched, failed = self.dispatcher.dispatch_batch()
            stats["outbox_dispatched"] = dispatched
            stats["outbox_failed"] = failed

        # 2. Reconcile attempts left pending by a timeout or missed provider webhook.
        if self.payment_repo and self.payment_reconciler:
            stats["reconciled_payments"] = self._reconcile_stuck_payments()

        # 3. Approval expiration sweep
        if self.approval_repo:
            stats["expired_approvals"] = self._expire_stale_approvals()

        if self.idempotency_store is not None and isinstance(
            self.payment_reconciler, PaymentReconciler
        ):
            stats["recovered_checkouts"] = self._recover_untouched_checkouts()

        return stats

    def _recover_untouched_checkouts(self) -> int:
        """Cancel stale untouched owners; never poll or repeat a financial operation."""
        if self.idempotency_store is None or not isinstance(
            self.payment_reconciler, PaymentReconciler
        ):
            return 0
        now = datetime.now(UTC)
        cutoff = now - timedelta(seconds=self.checkout_claim_ttl_seconds)
        executions = self.idempotency_store.list_stale_executions(cutoff, limit=100)
        recovered = 0
        for execution in executions:
            if execution.cart_id is None:
                continue
            try:
                released = self.payment_reconciler.reconcile_stale_checkout_claim(
                    execution.tenant_id,
                    execution.cart_id,
                    ttl_seconds=self.checkout_claim_ttl_seconds,
                    now=now,
                    execution_key=execution.key,
                )
                recovered += int(released)
            except Exception:
                logger.exception(
                    "Checkout recovery failed; retaining ownership for tenant %s cart %s",
                    execution.tenant_id,
                    execution.cart_id,
                )
        return recovered

    def _reconcile_stuck_payments(self) -> int:
        if self.payment_repo is None or self.payment_reconciler is None:
            return 0

        reconciled = 0
        now = datetime.now(UTC)
        cutoff = now - timedelta(seconds=self.payment_timeout_seconds)

        # In-memory repo or custom list method
        attempts: list[Any] = []
        if hasattr(self.payment_repo, "list_by_status"):
            for status in _RECONCILABLE_PAYMENT_STATUSES:
                attempts.extend(self.payment_repo.list_by_status(status))
        elif hasattr(self.payment_repo, "_attempts"):
            # in-memory store inspection fallback
            with getattr(self.payment_repo, "_lock", threading.Lock()):
                raw_attempts = list(self.payment_repo._attempts.values())
                if raw_attempts and isinstance(raw_attempts[0], dict):
                    attempts = [
                        a
                        for tenant_attempts in self.payment_repo._attempts.values()
                        for a in tenant_attempts.values()
                        if getattr(a, "status", None) in _RECONCILABLE_PAYMENT_STATUSES
                    ]
                else:
                    attempts = [
                        a
                        for a in self.payment_repo._attempts.values()
                        if getattr(a, "status", None) in _RECONCILABLE_PAYMENT_STATUSES
                    ]

        for attempt in attempts:
            attempt_time = getattr(attempt, "created_at", now)
            if attempt_time <= cutoff:
                attempt_id = getattr(attempt, "attempt_id", "")
                tenant_id = getattr(attempt, "tenant_id", "")
                # Persist the budget and schedule before polling; crashes consume a slot.
                claim = self.reconciliation_retry_repo.try_claim(
                    tenant_id,
                    attempt_id,
                    now=datetime.now(UTC),
                    max_attempts=self.max_reconciliation_retries,
                    initial_backoff_seconds=self.reconciliation_initial_backoff_seconds,
                    max_backoff_seconds=self.reconciliation_max_backoff_seconds,
                    lease_seconds=self.reconciliation_lease_seconds,
                )
                if claim is None:
                    continue
                # Storage lock/commit waits may consume the lease before it returns.
                if claim.locked_until <= datetime.now(UTC):
                    logger.warning(
                        "Reconciliation retry lease expired before polling payment %s", attempt_id
                    )
                    continue

                resolved = False
                try:
                    if isinstance(self.payment_reconciler, PaymentReconciler):
                        result = self.payment_reconciler.reconcile_timeout(
                            attempt, poll_deadline=claim.locked_until
                        )
                    else:
                        result = self.payment_reconciler.reconcile_timeout(attempt)
                    result_status = getattr(result, "status", None)
                    resolved = isinstance(result_status, PaymentStatus) and (
                        result_status not in _RECONCILABLE_PAYMENT_STATUSES
                    )
                except Exception as exc:
                    logger.warning(
                        "Reconciliation failed for payment %s (attempt %d/%d): %s",
                        attempt_id,
                        claim.attempt_count,
                        self.max_reconciliation_retries,
                        exc,
                    )
                finished = self.reconciliation_retry_repo.finish(
                    claim,
                    now=datetime.now(UTC),
                    resolved=resolved,
                    initial_backoff_seconds=self.reconciliation_initial_backoff_seconds,
                    max_backoff_seconds=self.reconciliation_max_backoff_seconds,
                )
                if resolved and finished:
                    reconciled += 1
                if not finished:
                    logger.warning("Reconciliation retry lease lost for payment %s", attempt_id)

        return reconciled

    def _expire_stale_approvals(self) -> int:
        if self.approval_repo is None:
            return 0

        expired_count = 0
        now = datetime.now(UTC)

        approvals: list[Any] = []
        if hasattr(self.approval_repo, "list_all_pending_for_maintenance"):
            approvals = self.approval_repo.list_all_pending_for_maintenance()
        elif hasattr(self.approval_repo, "list_pending"):
            try:
                approvals = self.approval_repo.list_pending()
            except TypeError:
                approvals = []
        elif hasattr(self.approval_repo, "_approvals"):
            with getattr(self.approval_repo, "_lock", threading.Lock()):
                raw_values = list(self.approval_repo._approvals.values())
                if raw_values and isinstance(raw_values[0], dict):
                    approvals = [
                        app
                        for tenant_apps in self.approval_repo._approvals.values()
                        for app in tenant_apps.values()
                        if getattr(app, "status", None) == ApprovalStatus.PENDING
                    ]
                else:
                    approvals = [
                        app
                        for app in self.approval_repo._approvals.values()
                        if getattr(app, "status", None) == ApprovalStatus.PENDING
                    ]

        for app in approvals:
            req_time = getattr(app, "requested_at", now)
            approval_expiry = getattr(app, "expires_at", None)
            expiry_time = (
                approval_expiry
                if approval_expiry is not None
                else req_time + timedelta(seconds=self.approval_ttl_seconds)
            )
            if expiry_time <= now:
                try:
                    expired_app = app.expire(decided_at=now)
                    if hasattr(self.approval_repo, "save"):
                        try:
                            self.approval_repo.save(
                                app.tenant_id,
                                expired_app,
                                expected_status=ApprovalStatus.PENDING,
                            )
                            expired_count += 1
                        except TypeError:
                            self.approval_repo.save(app.tenant_id, expired_app)
                            expired_count += 1
                except ApprovalConcurrencyError as exc:
                    logger.debug(
                        "Approval %s resolved concurrently before expiration: %s",
                        getattr(app, "approval_id", "unknown"),
                        exc,
                    )
                except Exception as exc:
                    logger.warning(
                        "Failed to expire approval %s: %s",
                        getattr(app, "approval_id", "unknown"),
                        exc,
                    )

        return expired_count

    def start(self, interval_seconds: float = 1.0) -> None:
        """Starts background worker polling thread."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                if self._running:
                    return
                raise RuntimeError("Previous worker thread is still stopping")
            self._running = True
            self._thread = threading.Thread(
                target=self._run_loop, args=(interval_seconds,), daemon=True
            )
            self._thread.start()

    def stop(self, timeout_seconds: float = 2.0) -> None:
        """Stops background worker polling thread."""
        with self._lock:
            self._running = False
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout_seconds)

    def _run_loop(self, interval_seconds: float) -> None:
        while self._running:
            try:
                self.run_once()
            except Exception as exc:
                logger.error("Error in background worker loop: %s", exc)
            time.sleep(interval_seconds)
