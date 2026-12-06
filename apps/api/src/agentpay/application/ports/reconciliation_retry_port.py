"""Tenant-scoped scheduler claims; operational state is separate from payment state."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


@dataclass(frozen=True, slots=True)
class ReconciliationRetryClaim:
    tenant_id: str
    attempt_id: str
    attempt_count: int
    locked_until: datetime


@dataclass(frozen=True, slots=True)
class ReconciliationRetryState:
    attempt_count: int
    next_retry_at: datetime
    locked_until: datetime | None
    completed: bool


class ReconciliationRetryRepository(Protocol):
    def get(self, tenant_id: str, attempt_id: str) -> ReconciliationRetryState | None:
        """Inspect the budget without exposing mutation or cross-tenant scans."""
        ...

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
        """Atomically reserve and persist one poll slot before any provider call."""
        ...

    def finish(
        self,
        claim: ReconciliationRetryClaim,
        *,
        now: datetime,
        resolved: bool,
        initial_backoff_seconds: float,
        max_backoff_seconds: float,
    ) -> bool:
        """Complete only this unexpired generation; retain history after resolution."""
        ...
