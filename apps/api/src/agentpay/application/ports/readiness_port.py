"""Readiness port definitions (§14, F-14, Requirements 14.2, 14.3)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable


@dataclass(frozen=True)
class CheckResult:
    """Outcome of a single readiness probe."""

    name: str
    healthy: bool
    error_message: str | None = None


@dataclass(frozen=True)
class ReadinessReport:
    """Summary of all readiness probes."""

    ready: bool
    checks: dict[str, str]
    failed_checks: list[str]


@runtime_checkable
class ReadinessChecker(Protocol):
    """Protocol for evaluating service readiness."""

    def check_readiness(self) -> ReadinessReport:
        """Evaluate database, migrations, shared state, and payment provider."""
        ...


__all__ = ["CheckResult", "ReadinessChecker", "ReadinessReport"]
