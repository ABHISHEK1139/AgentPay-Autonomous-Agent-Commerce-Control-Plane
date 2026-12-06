"""Bounded retry scheduling shared by durable and in-memory adapters."""

from __future__ import annotations

import math
from datetime import datetime


def validate_retry_schedule(
    now: datetime, initial_backoff_seconds: float, max_backoff_seconds: float
) -> None:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Retry timestamps must be timezone-aware")
    if (
        not math.isfinite(initial_backoff_seconds)
        or not math.isfinite(max_backoff_seconds)
        or initial_backoff_seconds < 0
        or max_backoff_seconds < initial_backoff_seconds
    ):
        raise ValueError("Retry backoff must be finite, non-negative and capped")


def retry_backoff(attempt_count: int, initial_seconds: float, max_seconds: float) -> float:
    """Cap before doubling, avoiding exponent overflow for large persisted counters."""
    delay = initial_seconds
    if delay == 0:
        return 0
    for _ in range(attempt_count - 1):
        if delay >= max_seconds / 2:
            return max_seconds
        delay *= 2
    return min(delay, max_seconds)


def validate_retry_claim(
    tenant_id: str, attempt_id: str, max_attempts: int, lease_seconds: float
) -> None:
    if not tenant_id.strip() or not attempt_id.strip():
        raise ValueError("Retry claims require tenant and attempt identity")
    cap: object = max_attempts
    if isinstance(cap, bool) or not isinstance(cap, int) or cap < 0:
        raise ValueError("Retry cap must be a non-negative integer")
    if not math.isfinite(lease_seconds) or lease_seconds <= 0:
        raise ValueError("Retry lease must be positive and finite")
