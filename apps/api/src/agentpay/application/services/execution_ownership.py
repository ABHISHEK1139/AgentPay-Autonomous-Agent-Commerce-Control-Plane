"""Explicit per-invocation execution fencing (ADR-0033)."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime

from agentpay.application.ports.payment_port import IdempotencyStore
from agentpay.domain.errors import IdempotencyInProgressError
from agentpay.domain.execution_ownership import ExecutionPhase
from agentpay.domain.payments import IdempotencyRecord


@dataclass(slots=True)
class ExecutionClaim:
    """Local handle, never shared through mutable orchestrator state.

    A missing store preserves the explicit non-durable test/embedding mode; it
    does not provide concurrent exclusion. Production factories must supply the
    shared durable IdempotencyStore. Even this mode tracks dispatch uncertainty.
    """

    store: IdempotencyStore | None
    tenant_id: str
    key: str
    operation_type: str
    request_fingerprint: str
    owner_token: str
    phase: ExecutionPhase = ExecutionPhase.CLAIMED
    result_persisted: bool = False
    replay_only: bool = False
    compensated: bool = False
    saved_result: IdempotencyRecord | None = None
    claimed_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def effects(self) -> None:
        if self.replay_only:
            raise IdempotencyInProgressError("A cached replay cannot begin execution effects")
        if self.phase is not ExecutionPhase.CLAIMED:
            return
        if self.store is not None and not self.store.mark_execution_effects(
            self.tenant_id, self.key, self.owner_token
        ):
            raise IdempotencyInProgressError("Execution ownership changed before effects")
        self.phase = ExecutionPhase.EFFECTS_STARTED

    def dispatch(self) -> None:
        self.effects()
        if self.store is not None and not self.store.mark_execution_dispatch(
            self.tenant_id, self.key, self.owner_token
        ):
            raise IdempotencyInProgressError("Execution ownership changed before dispatch")
        self.phase = ExecutionPhase.DISPATCH_STARTED

    @property
    def uncertain_dispatch(self) -> bool:
        return self.phase is ExecutionPhase.DISPATCH_STARTED

    def bind_payment(self, attempt_id: str) -> None:
        if self.store is not None and not self.store.bind_execution_payment(
            self.tenant_id, self.key, self.owner_token, attempt_id
        ):
            raise IdempotencyInProgressError("Execution ownership changed during payment binding")

    def save_result(self, record: IdempotencyRecord, *, complete: bool = False) -> None:
        if self.replay_only:
            raise IdempotencyInProgressError("A cached replay cannot replace its owner's result")
        if self.store is None:
            return
        data = dict(record.result_data)
        data["execution_owner_token"] = self.owner_token
        data["execution_result_complete"] = complete
        self.store.save(
            self.tenant_id, replace(record, result_data=data), owner_token=self.owner_token
        )
        self.saved_result = record
        self.result_persisted = complete

    def abandon_untouched(self) -> None:
        if self.store is not None and self.phase is ExecutionPhase.CLAIMED:
            self.store.cancel_execution(self.tenant_id, self.key, self.owner_token)

    def finish(self) -> None:
        if self.store is None:
            return
        if self.phase is ExecutionPhase.CLAIMED and not self.result_persisted:
            self.abandon_untouched()
        elif self.result_persisted:
            # A retry may already have reentered a complete persisted result.
            self.store.finish_execution(self.tenant_id, self.key, self.owner_token)
