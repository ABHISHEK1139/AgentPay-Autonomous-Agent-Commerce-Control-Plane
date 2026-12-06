"""Atomic retry reservation and fenced completion for SQLite/PostgreSQL (ADR-0032)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import CursorResult

from agentpay.application.ports.reconciliation_retry_port import (
    ReconciliationRetryClaim,
    ReconciliationRetryState,
)
from agentpay.application.services.reconciliation_retry_schedule import (
    retry_backoff,
    validate_retry_claim,
    validate_retry_schedule,
)
from agentpay.infrastructure.database.models.reconciliation_retry import ReconciliationRetryModel
from agentpay.infrastructure.database.repositories.base import BaseSqlAlchemyRepository


class SqlAlchemyReconciliationRetryRepository(BaseSqlAlchemyRepository):
    def get(self, tenant_id: str, attempt_id: str) -> ReconciliationRetryState | None:
        with self._session() as session:
            model = session.get(ReconciliationRetryModel, (tenant_id, attempt_id))
            if model is None:
                return None
            next_retry = model.next_retry_at
            deadline = model.locked_until
            return ReconciliationRetryState(
                model.attempt_count,
                next_retry.replace(tzinfo=UTC) if next_retry.tzinfo is None else next_retry,
                deadline.replace(tzinfo=UTC)
                if deadline is not None and deadline.tzinfo is None
                else deadline,
                model.completed,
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
        now = now.astimezone(UTC)
        model = ReconciliationRetryModel
        with self._session() as session:
            dialect = session.get_bind().dialect.name
            if dialect not in ("postgresql", "sqlite"):
                raise ValueError(
                    "Retry claims require PostgreSQL or SQLite atomic conflict handling"
                )
            insert = pg_insert(model) if dialect == "postgresql" else sqlite_insert(model)
            session.execute(
                insert.values(
                    tenant_id=tenant_id,
                    attempt_id=attempt_id,
                    attempt_count=0,
                    next_retry_at=now,
                    locked_until=None,
                    completed=False,
                ).on_conflict_do_nothing(index_elements=["tenant_id", "attempt_id"])
            )
            scope = (model.tenant_id == tenant_id, model.attempt_id == attempt_id)
            count = session.scalar(select(model.attempt_count).where(*scope))
            if count is None:
                raise RuntimeError("Retry reservation state disappeared")
            locked_until = now + timedelta(seconds=lease_seconds)
            result = session.execute(
                update(model)
                .where(
                    *scope,
                    model.attempt_count == count,
                    model.attempt_count < max_attempts,
                    model.completed.is_(False),
                    model.next_retry_at <= now,
                    (model.locked_until.is_(None)) | (model.locked_until <= now),
                )
                .values(
                    attempt_count=count + 1,
                    locked_until=locked_until,
                    next_retry_at=now
                    + timedelta(
                        seconds=retry_backoff(
                            count + 1, initial_backoff_seconds, max_backoff_seconds
                        )
                    ),
                )
                .execution_options(synchronize_session=False)
            )
            claimed = isinstance(result, CursorResult) and result.rowcount == 1
            session.commit()
            return (
                ReconciliationRetryClaim(tenant_id, attempt_id, count + 1, locked_until)
                if claimed
                else None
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
        now = now.astimezone(UTC)
        model = ReconciliationRetryModel
        with self._session() as session:
            result = session.execute(
                update(model)
                .where(
                    model.tenant_id == claim.tenant_id,
                    model.attempt_id == claim.attempt_id,
                    model.attempt_count == claim.attempt_count,
                    model.completed.is_(False),
                    model.locked_until == claim.locked_until,
                    model.locked_until > now,
                )
                .values(
                    completed=resolved,
                    locked_until=None,
                    next_retry_at=now
                    + timedelta(
                        seconds=retry_backoff(
                            claim.attempt_count, initial_backoff_seconds, max_backoff_seconds
                        )
                    ),
                )
                .execution_options(synchronize_session=False)
            )
            session.commit()
            return isinstance(result, CursorResult) and result.rowcount == 1
