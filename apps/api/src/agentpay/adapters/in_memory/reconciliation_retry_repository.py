"""Lock-guarded local retry state; share this instance to simulate worker recreation."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime, timedelta

from agentpay.application.ports.reconciliation_retry_port import (
    ReconciliationRetryClaim,
    ReconciliationRetryState,
)
from agentpay.application.services.reconciliation_retry_schedule import (
    retry_backoff,
    validate_retry_claim,
    validate_retry_schedule,
)


@dataclass
class _RetryState:
    attempt_count: int
    next_retry_at: datetime
    locked_until: datetime | None = None
    completed: bool = False


class InMemoryReconciliationRetryRepository:
    """Local/test adapter, deliberately not persistent across process restarts."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._states: dict[tuple[str, str], _RetryState] = {}

    def get(self, tenant_id: str, attempt_id: str) -> ReconciliationRetryState | None:
        with self._lock:
            state = self._states.get((tenant_id, attempt_id))
            return (
                ReconciliationRetryState(
                    state.attempt_count, state.next_retry_at, state.locked_until, state.completed
                )
                if state is not None
                else None
            )

    def try_claim(
        self,
        tenant_id: str,
        attempt_id: str,
        *,
        now: datetime,
        max_attempts: int,
        initial_backoff_seconds: float,
        max_backoff_seconds: float,
        lease_seconds: float,
    ) -> ReconciliationRetryClaim | None:
        validate_retry_schedule(now, initial_backoff_seconds, max_backoff_seconds)
        validate_retry_claim(tenant_id, attempt_id, max_attempts, lease_seconds)
        with self._lock:
            state = self._states.setdefault((tenant_id, attempt_id), _RetryState(0, now))
            if (
                state.completed
                or state.attempt_count >= max_attempts
                or state.next_retry_at > now
                or (state.locked_until is not None and state.locked_until > now)
            ):
                return None
            state.attempt_count += 1
            state.locked_until = now + timedelta(seconds=lease_seconds)
            state.next_retry_at = now + timedelta(
                seconds=retry_backoff(
                    state.attempt_count, initial_backoff_seconds, max_backoff_seconds
                )
            )
            return ReconciliationRetryClaim(
                tenant_id, attempt_id, state.attempt_count, state.locked_until
            )

    def finish(
        self,
        claim: ReconciliationRetryClaim,
        *,
        now: datetime,
        resolved: bool,
        initial_backoff_seconds: float,
        max_backoff_seconds: float,
    ) -> bool:
        validate_retry_schedule(now, initial_backoff_seconds, max_backoff_seconds)
        with self._lock:
            state = self._states.get((claim.tenant_id, claim.attempt_id))
            if (
                state is None
                or state.completed
                or state.attempt_count != claim.attempt_count
                or state.locked_until != claim.locked_until
                or claim.locked_until <= now
            ):
                return False
            state.locked_until = None
            state.completed = resolved
            state.next_retry_at = now + timedelta(
                seconds=retry_backoff(
                    state.attempt_count, initial_backoff_seconds, max_backoff_seconds
                )
            )
            return True
