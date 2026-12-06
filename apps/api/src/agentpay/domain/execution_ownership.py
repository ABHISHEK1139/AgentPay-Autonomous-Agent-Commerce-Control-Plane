"""Durable execution ownership, separate from payment or action state (ADR-0033)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum

from agentpay.domain.errors import IdempotencyConflictError, IdempotencyInProgressError
from agentpay.domain.payments import IdempotencyRecord


class ExecutionPhase(StrEnum):
    CLAIMED = "CLAIMED"
    EFFECTS_STARTED = "EFFECTS_STARTED"
    DISPATCH_STARTED = "DISPATCH_STARTED"
    FINISHED = "FINISHED"
    CANCELLED = "CANCELLED"


@dataclass(frozen=True, slots=True)
class ExecutionOwnership:
    tenant_id: str
    key: str
    owner_token: str
    operation_type: str
    request_fingerprint: str
    phase: ExecutionPhase = ExecutionPhase.CLAIMED
    cart_id: str | None = None
    payment_attempt_id: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __post_init__(self) -> None:
        for name in ("tenant_id", "key", "owner_token", "operation_type", "request_fingerprint"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
        if not isinstance(self.phase, ExecutionPhase):
            raise ValueError("phase must be an ExecutionPhase")
        for name in ("created_at", "updated_at"):
            value = getattr(self, name)
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError(f"{name} must be timezone-aware")


def has_complete_execution_result(
    execution: ExecutionOwnership,
    result: IdempotencyRecord | None,
) -> bool:
    return (
        result is not None
        and result.result_data.get("execution_owner_token") == execution.owner_token
        and result.result_data.get("execution_result_complete") is True
    )


def may_acquire_execution(
    existing: ExecutionOwnership,
    result: IdempotencyRecord | None,
    operation_type: str,
    request_fingerprint: str,
) -> bool:
    """Completed result validation stays with the canonical request validator."""
    terminal = existing.phase in (ExecutionPhase.FINISHED, ExecutionPhase.CANCELLED)
    if existing.phase is ExecutionPhase.CANCELLED and existing.cart_id is not None:
        if (
            existing.operation_type != operation_type
            or existing.request_fingerprint != request_fingerprint
        ):
            raise IdempotencyConflictError("Cancelled checkout is bound to another request")
        return False
    if has_complete_execution_result(existing, result) or (terminal and result is not None):
        return True
    if (
        existing.operation_type != operation_type
        or existing.request_fingerprint != request_fingerprint
    ):
        raise IdempotencyConflictError("Execution key is bound to another request")
    return terminal


def is_execution_replay(
    existing: ExecutionOwnership,
    result: IdempotencyRecord | None,
    operation_type: str,
    approval_id: str | None = None,
) -> bool:
    """Keep settlement correlation on replay; only explicit approval may resume effects."""
    if result is None:
        return False
    complete = has_complete_execution_result(existing, result)
    terminal = existing.phase in (ExecutionPhase.FINISHED, ExecutionPhase.CANCELLED)
    if not complete and not terminal:
        return False
    continuation = (
        approval_id is not None
        and existing.operation_type == operation_type == result.operation_type
        and result.result_data.get("status") == "AWAITING_APPROVAL"
        and result.result_data.get("approval_id") == approval_id
    )
    return not continuation


def validate_execution_result_writer(
    execution: ExecutionOwnership | None,
    owner_token: str | None,
) -> None:
    if execution is None:
        if owner_token is not None:
            raise IdempotencyInProgressError("Execution ownership is missing")
        return
    if owner_token is not None:
        if (
            execution.owner_token != owner_token
            or execution.phase is ExecutionPhase.CANCELLED
            or (execution.phase is ExecutionPhase.FINISHED and execution.payment_attempt_id is None)
        ):
            raise IdempotencyInProgressError(
                "Execution ownership changed before result persistence"
            )
    elif execution.phase not in (ExecutionPhase.FINISHED, ExecutionPhase.CANCELLED):
        raise IdempotencyInProgressError("An active execution owns this result")
