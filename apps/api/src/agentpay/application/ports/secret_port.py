"""Port and value objects for rotating configuration secrets (Req 20.3, 20.4, ADR-0008)."""

from __future__ import annotations

import hmac
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, runtime_checkable


@dataclass(frozen=True, slots=True)
class RotatingSecret:
    """Container for active secret and an expiring previous secret during rotation."""

    current: str
    previous: str | None = None
    previous_valid_until: datetime | None = None
    extra_secrets: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.current, str):
            raise ValueError("current secret must be a non-empty string")
        if not self.current.strip():
            raise ValueError("current secret must be a non-empty string")
        if self.previous is not None:
            if not isinstance(self.previous, str):
                raise ValueError("previous secret, if provided, must be a non-empty string")
            if not self.previous.strip():
                raise ValueError("previous secret, if provided, must be a non-empty string")
            if self.previous_valid_until is None:
                raise ValueError("previous_valid_until is required when previous secret is set")
            if (
                self.previous_valid_until.tzinfo is None
                or self.previous_valid_until.utcoffset() is None
            ):
                raise ValueError("previous_valid_until must be timezone-aware (UTC)")

    @classmethod
    def from_string(cls, secret: str) -> RotatingSecret:
        """Parse single or comma-separated candidate secrets."""
        parts = [s.strip() for s in secret.split(",") if s.strip()]
        if not parts:
            raise ValueError("current secret must be a non-empty string")
        if len(parts) == 1:
            return cls(current=parts[0])
        return cls(current=parts[0], extra_secrets=tuple(parts[1:]))

    def get_active_secrets(self, now: datetime) -> list[str]:
        """Return list of secrets valid at timestamp 'now'."""
        secrets = [self.current]
        if self.previous and self.previous_valid_until and now < self.previous_valid_until:
            secrets.append(self.previous)
        for extra in self.extra_secrets:
            secrets.append(extra)
        return secrets

    def matches(self, signature: str, expected_fn: Callable[[str], str], now: datetime) -> bool:
        """Check if any active secret satisfies the signature comparison."""
        for sec in self.get_active_secrets(now):
            expected = expected_fn(sec)
            if hmac.compare_digest(expected, signature):
                return True
        return False


@runtime_checkable
class SecretProvider(Protocol):
    """Protocol for loading secrets."""

    def get(self, name: str) -> str | None: ...

    def get_rotating(self, name: str) -> RotatingSecret | None: ...
