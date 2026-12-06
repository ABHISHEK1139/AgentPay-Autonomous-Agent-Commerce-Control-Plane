"""Application-owned local daily spend service for direct hermetic construction."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import date

from agentpay.application.ports.daily_spend_port import (
    DailySpendAllocation,
    DailySpendLedger,
    DailySpendReservation,
    DailySpendSettlement,
)
from agentpay.domain.errors import IdempotencyConflictError, InvalidPaymentError


class LocalDailySpendLedger(DailySpendLedger):
    """Single-process fallback; production composition injects a durable ledger."""

    def __init__(self) -> None:
        self._balances: dict[tuple[str, str, date], int] = {}
        self._allocations: dict[tuple[str, str], DailySpendReservation] = {}
        self._lock = threading.RLock()

    def get_spent_today(self, tenant_id: str, agent_id: str, utc_day: date) -> int:
        with self._lock:
            return self._balances.get((tenant_id, agent_id, utc_day), 0)

    def _existing_allocation(
        self,
        tenant_id: str,
        agent_id: str,
        utc_day: date,
        allocation_id: str | None,
        amount_minor: int,
    ) -> DailySpendReservation | None:
        prior = self._allocations.get((tenant_id, allocation_id)) if allocation_id else None
        if prior and (
            prior.agent_id != agent_id
            or prior.utc_day != utc_day
            or prior.amount_minor != amount_minor
            or prior.released
        ):
            raise IdempotencyConflictError("Daily spend allocation identity was already used")
        return prior

    def try_allocate(
        self,
        tenant_id: str,
        agent_id: str,
        utc_day: date,
        amount_minor: int,
        expected_spent_minor: int,
        allocation_id: str | None = None,
    ) -> DailySpendAllocation:
        with self._lock:
            key = (tenant_id, agent_id, utc_day)
            current = self._balances.get(key, 0)
            if self._existing_allocation(tenant_id, agent_id, utc_day, allocation_id, amount_minor):
                raise IdempotencyConflictError("Daily spend allocation identity was already used")
            if current != expected_spent_minor:
                return DailySpendAllocation(current, False)
            self.allocate(tenant_id, agent_id, utc_day, amount_minor, allocation_id)
            return DailySpendAllocation(current, True)

    def allocate(
        self,
        tenant_id: str,
        agent_id: str,
        utc_day: date,
        amount_minor: int,
        allocation_id: str | None = None,
    ) -> None:
        with self._lock:
            if self._existing_allocation(tenant_id, agent_id, utc_day, allocation_id, amount_minor):
                return
            key = (tenant_id, agent_id, utc_day)
            self._balances[key] = self._balances.get(key, 0) + amount_minor
            if allocation_id:
                self._allocations[(tenant_id, allocation_id)] = DailySpendReservation(
                    tenant_id, allocation_id, agent_id, utc_day, amount_minor
                )

    def release(self, tenant_id: str, agent_id: str, utc_day: date, amount_minor: int) -> None:
        with self._lock:
            key = (tenant_id, agent_id, utc_day)
            self._balances[key] = max(0, self._balances.get(key, 0) - amount_minor)

    def get_allocation(self, tenant_id: str, allocation_id: str) -> DailySpendReservation | None:
        with self._lock:
            return self._allocations.get((tenant_id, allocation_id))

    def bind_payment(
        self, tenant_id: str, allocation_id: str, attempt_id: str, cart_id: str | None = None
    ) -> None:
        with self._lock:
            prior = self.get_allocation(tenant_id, allocation_id)
            if prior is None:
                raise InvalidPaymentError("Daily spend allocation does not exist")
            if prior.payment_attempt_id not in (None, attempt_id):
                raise IdempotencyConflictError("Daily spend allocation is bound to another payment")
            if prior.cart_id not in (None, cart_id):
                raise IdempotencyConflictError("Daily spend allocation is bound to another cart")
            if any(
                row.tenant_id == tenant_id
                and row.payment_attempt_id == attempt_id
                and row.allocation_id != allocation_id
                for row in self._allocations.values()
            ):
                raise IdempotencyConflictError("Payment is bound to another daily spend allocation")
            self._allocations[(tenant_id, allocation_id)] = replace(
                prior, payment_attempt_id=attempt_id, cart_id=cart_id
            )

    def find_by_payment(self, tenant_id: str, attempt_id: str) -> DailySpendReservation | None:
        with self._lock:
            return next(
                (
                    row
                    for row in self._allocations.values()
                    if row.tenant_id == tenant_id and row.payment_attempt_id == attempt_id
                ),
                None,
            )

    def release_allocation(self, tenant_id: str, allocation_id: str) -> bool:
        with self._lock:
            prior = self.get_allocation(tenant_id, allocation_id)
            if prior is None or prior.released:
                return False
            self.release(tenant_id, prior.agent_id, prior.utc_day, prior.amount_minor)
            self._allocations[(tenant_id, allocation_id)] = replace(prior, released=True)
            return True

    @contextmanager
    def settlement_scope(
        self, tenant_id: str, attempt_id: str
    ) -> Iterator[DailySpendSettlement | None]:
        # Shared by orchestrator and reconciler; duplicate notifications cannot race.
        with self._lock:
            yield None
