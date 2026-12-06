"""Transactional Outbox Dispatcher (§106)."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any, Protocol

from agentpay.application.services.event_bus import EventBus, EventDeliveryInProgressError
from agentpay.domain.outbox import OutboxEvent

logger = logging.getLogger(__name__)


class OutboxRepositoryProtocol(Protocol):
    """Protocol for OutboxRepository needed by dispatcher."""

    def claim_pending(
        self,
        worker_id: str,
        lease_seconds: int = 30,
        tenant_id: str | None = None,
        limit: int = 50,
    ) -> list[OutboxEvent]: ...

    def list_pending(self, tenant_id: str | None = None, limit: int = 100) -> list[OutboxEvent]: ...

    def mark_dispatched(
        self,
        tenant_id: str,
        event_id: str,
        *,
        worker_id: str | None = None,
        locked_until: datetime | None = None,
    ) -> bool: ...

    def record_failure(
        self,
        tenant_id: str,
        event_id: str,
        error: str,
        *,
        worker_id: str | None = None,
        locked_until: datetime | None = None,
    ) -> bool: ...


class OutboxDispatcher:
    """Dispatch pending events with at-least-once delivery and fenced worker leases (§106)."""

    def __init__(
        self,
        outbox_repo: Any,
        event_bus: EventBus,
        worker_id: str | None = None,
        lease_seconds: int = 30,
    ) -> None:
        self.outbox_repo = outbox_repo
        self.event_bus = event_bus
        self.worker_id = worker_id or f"wrk_{uuid.uuid4().hex[:12]}"
        self.lease_seconds = lease_seconds

    def dispatch_batch(self, limit: int = 50) -> tuple[int, int]:
        """Return counts of completed and failed transitions under current leases."""
        leased = hasattr(self.outbox_repo, "claim_pending")
        if leased:
            pending_events: list[OutboxEvent] = self.outbox_repo.claim_pending(
                worker_id=self.worker_id,
                lease_seconds=self.lease_seconds,
                limit=limit,
            )
        else:
            pending_events = self.outbox_repo.list_pending(limit=limit)

        dispatched = 0
        failed = 0
        for event in pending_events:
            tenant_id, event_id = event.tenant_id, event.event_id
            # Capture this claim before running subscribers. Reclaims must not
            # change the owner/deadline used to acknowledge this delivery.
            owner, deadline = event.locked_by, event.locked_until
            if leased and (
                owner != self.worker_id or deadline is None or deadline <= datetime.now(UTC)
            ):
                continue
            fence = {"worker_id": owner, "locked_until": deadline} if leased else {}
            try:
                self.event_bus.publish(event)
                completed = self.outbox_repo.mark_dispatched(tenant_id, event_id, **fence)
                if completed is not False:
                    dispatched += 1
            except EventDeliveryInProgressError:
                # An in-flight publish is not a successful duplicate. Leave the
                # claim for retry rather than acknowledging unfinished work.
                logger.debug("Outbox event %s is already being delivered", event_id)
            except Exception as exc:
                logger.error("Failed to dispatch outbox event %s: %s", event_id, exc)
                recorded = self.outbox_repo.record_failure(tenant_id, event_id, str(exc), **fence)
                if recorded is not False:
                    failed += 1
        return (dispatched, failed)
