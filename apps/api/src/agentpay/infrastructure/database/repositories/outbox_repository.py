"""SQLAlchemy implementation of OutboxRepository (§49, §50, §106)."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.sql.elements import ColumnElement

from agentpay.domain.errors import CrossTenantAccessError
from agentpay.domain.outbox import OutboxEvent, OutboxStatus
from agentpay.infrastructure.database.models.outbox import OutboxEventModel
from agentpay.infrastructure.database.repositories.base import BaseSqlAlchemyRepository


class SqlAlchemyOutboxRepository(BaseSqlAlchemyRepository):
    """SQLAlchemy 2.0 repository for OutboxEvent entities with tenant isolation (§49, §50, §106)."""

    def __init__(self, session_or_factory: sessionmaker[Session] | Session) -> None:
        super().__init__(session_or_factory)
        self._claim_lock = threading.Lock()

    def get(self, tenant_id: str, event_id: str) -> OutboxEvent | None:
        """Retrieves an outbox event scoped by tenant_id."""
        with self._session() as session:
            stmt = select(OutboxEventModel).where(
                OutboxEventModel.tenant_id == tenant_id,
                OutboxEventModel.event_id == event_id,
            )
            model = session.scalar(stmt)
            if model is None:
                return None
            return model.to_domain()

    def save(self, tenant_id: str, event: OutboxEvent) -> None:
        """Saves or updates an outbox event, verifying tenant match."""
        if event.tenant_id != tenant_id:
            raise CrossTenantAccessError(
                f"OutboxEvent tenant '{event.tenant_id}' does not match context '{tenant_id}'"
            )

        with self._session() as session:
            stmt = select(OutboxEventModel).where(
                OutboxEventModel.tenant_id == tenant_id,
                OutboxEventModel.event_id == event.event_id,
            )
            model = session.scalar(stmt)
            if model is None:
                model = OutboxEventModel.from_domain(event)
                session.add(model)
            else:
                model.status = (
                    event.status.value if hasattr(event.status, "value") else str(event.status)
                )
                model.retry_count = event.retry_count
                model.dispatched_at = event.dispatched_at
                model.error_message = event.error_message
                model.locked_by = event.locked_by
                model.locked_until = event.locked_until
                model.next_retry_at = event.next_retry_at
            session.commit()

    def claim_pending(
        self,
        worker_id: str,
        lease_seconds: int = 30,
        tenant_id: str | None = None,
        limit: int = 50,
        at: datetime | None = None,
    ) -> list[OutboxEvent]:
        """Atomically claims eligible pending/stale outbox events under a worker lease (§106, B-OUT-01)."""
        now = at or datetime.now(UTC)
        with self._claim_lock, self._session() as session:
            cond_pending = (OutboxEventModel.status == OutboxStatus.PENDING.value) & (
                (OutboxEventModel.next_retry_at.is_(None)) | (OutboxEventModel.next_retry_at <= now)
            )
            cond_expired_lease = (
                (OutboxEventModel.status == OutboxStatus.PROCESSING.value)
                & (OutboxEventModel.locked_until.is_not(None))
                & (OutboxEventModel.locked_until < now)
            )

            stmt = select(OutboxEventModel).where(cond_pending | cond_expired_lease)
            if tenant_id is not None:
                stmt = stmt.where(OutboxEventModel.tenant_id == tenant_id)
            stmt = stmt.order_by(OutboxEventModel.created_at).limit(limit)

            dialect_name = ""
            bind = session.get_bind()
            if hasattr(bind, "dialect"):
                dialect_name = getattr(bind.dialect, "name", "")
            if dialect_name in ("postgresql", "mysql", "oracle"):
                stmt = stmt.with_for_update(skip_locked=True)

            models = session.scalars(stmt).all()
            claimed_events: list[OutboxEvent] = []
            for model in models:
                claim = session.execute(
                    update(OutboxEventModel)
                    .where(
                        OutboxEventModel.tenant_id == model.tenant_id,
                        OutboxEventModel.event_id == model.event_id,
                        cond_pending | cond_expired_lease,
                    )
                    .values(
                        status=OutboxStatus.PROCESSING.value,
                        locked_by=worker_id,
                        locked_until=now + timedelta(seconds=lease_seconds),
                    )
                    .execution_options(synchronize_session=False)
                )
                if isinstance(claim, CursorResult) and claim.rowcount == 1:
                    session.refresh(model)
                    claimed_events.append(model.to_domain())
            session.commit()
            return claimed_events

    def list_pending(self, tenant_id: str | None = None, limit: int = 100) -> list[OutboxEvent]:
        """Lists pending outbox events ordered by created_at."""
        now = datetime.now(UTC)
        with self._session() as session:
            cond_pending = (OutboxEventModel.status == OutboxStatus.PENDING.value) & (
                (OutboxEventModel.next_retry_at.is_(None)) | (OutboxEventModel.next_retry_at <= now)
            )
            cond_expired_lease = (
                (OutboxEventModel.status == OutboxStatus.PROCESSING.value)
                & (OutboxEventModel.locked_until.is_not(None))
                & (OutboxEventModel.locked_until < now)
            )

            stmt = select(OutboxEventModel).where(cond_pending | cond_expired_lease)
            if tenant_id is not None:
                stmt = stmt.where(OutboxEventModel.tenant_id == tenant_id)
            stmt = stmt.order_by(OutboxEventModel.created_at).limit(limit)
            models = session.scalars(stmt).all()
            return [m.to_domain() for m in models]

    @staticmethod
    def _transition_conditions(
        tenant_id: str,
        event_id: str,
        worker_id: str | None,
        locked_until: datetime | None,
        now: datetime,
    ) -> list[ColumnElement[bool]]:
        conditions = [
            OutboxEventModel.tenant_id == tenant_id,
            OutboxEventModel.event_id == event_id,
            OutboxEventModel.status.in_(
                (OutboxStatus.PENDING.value, OutboxStatus.PROCESSING.value)
            ),
        ]
        if worker_id is not None or locked_until is not None:
            conditions.extend(
                (
                    OutboxEventModel.status == OutboxStatus.PROCESSING.value,
                    OutboxEventModel.locked_by == worker_id,
                    OutboxEventModel.locked_until == locked_until,
                    OutboxEventModel.locked_until > now,
                )
            )
        return conditions

    def mark_dispatched(
        self,
        tenant_id: str,
        event_id: str,
        *,
        worker_id: str | None = None,
        locked_until: datetime | None = None,
    ) -> bool:
        """Complete only the current lease; terminal records never move backwards."""
        now = datetime.now(UTC)
        conditions = self._transition_conditions(tenant_id, event_id, worker_id, locked_until, now)
        with self._session() as session:
            result = session.execute(
                update(OutboxEventModel)
                .where(*conditions)
                .values(
                    status=OutboxStatus.DISPATCHED.value,
                    dispatched_at=now,
                    error_message=None,
                    locked_by=None,
                    locked_until=None,
                    next_retry_at=None,
                )
            )
            session.commit()
            return isinstance(result, CursorResult) and result.rowcount == 1

    def record_failure(
        self,
        tenant_id: str,
        event_id: str,
        error: str,
        backoff_base_seconds: float = 2.0,
        at: datetime | None = None,
        *,
        worker_id: str | None = None,
        locked_until: datetime | None = None,
    ) -> bool:
        """Compute backoff and retry only if the claimed record is still current."""
        now = at or datetime.now(UTC)
        conditions = self._transition_conditions(tenant_id, event_id, worker_id, locked_until, now)
        with self._session() as session:
            model = session.scalar(select(OutboxEventModel).where(*conditions))
            if model is None:
                return False
            retry_count = model.retry_count + 1
            exhausted = retry_count >= model.max_retries
            next_retry_at = (
                None
                if exhausted
                else now + timedelta(seconds=(2.0 ** (retry_count - 1)) * backoff_base_seconds)
            )
            result = session.execute(
                update(OutboxEventModel)
                .where(
                    *conditions,
                    OutboxEventModel.status == model.status,
                    OutboxEventModel.retry_count == model.retry_count,
                    OutboxEventModel.locked_by == model.locked_by,
                    OutboxEventModel.locked_until == model.locked_until,
                )
                .values(
                    retry_count=retry_count,
                    error_message=error,
                    locked_by=None,
                    locked_until=None,
                    status=OutboxStatus.FAILED.value if exhausted else OutboxStatus.PENDING.value,
                    next_retry_at=next_retry_at,
                )
                .execution_options(synchronize_session=False)
            )
            session.commit()
            return isinstance(result, CursorResult) and result.rowcount == 1

    def count(self, tenant_id: str | None = None, status: OutboxStatus | None = None) -> int:
        """Counts outbox events matching criteria."""
        with self._session() as session:
            stmt = select(func.count(OutboxEventModel.event_id))
            if tenant_id is not None:
                stmt = stmt.where(OutboxEventModel.tenant_id == tenant_id)
            if status is not None:
                stmt = stmt.where(OutboxEventModel.status == status.value)
            res = session.scalar(stmt)
            return int(res or 0)
