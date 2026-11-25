"""SqlAlchemy implementation of RateLimiter using shared relational store (Req 13.2, ADR-0011)."""

from __future__ import annotations

import threading
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from agentpay.application.ports.rate_limit_port import RateLimiter, RateLimitResult
from agentpay.domain.errors import DependencyUnavailableError
from agentpay.infrastructure.database.models.rate_limit import RateLimitBucketModel


def build_tenant_rate_limit_key(tenant_id: str, scope_key: str) -> str:
    """Build an unambiguous, length-prefixed tenant-namespaced rate limit key (Req 1.4, 13.2).

    Escapes separator characters and prepends length of tenant_id to guarantee that
    distinct tenant IDs never collide even if IDs contain ':' or '%' separators.
    """
    escaped_tenant = tenant_id.replace("%", "%25").replace(":", "%3A")
    escaped_scope = scope_key.replace("%", "%25").replace(":", "%3A")
    return f"tenant:{len(tenant_id)}.{escaped_tenant}:{escaped_scope}"


class SqlAlchemyRateLimiter(RateLimiter):
    """Shared-state token bucket rate limiter backed by PostgreSQL/SQLite via SQLAlchemy (Req 13.2).

    Maintains token counts in integer milli-tokens (1 token = 1000 milli-tokens)
    and executes checks within a single row-level locked transaction per check.
    """

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        time_func: Callable[[], datetime] | None = None,
    ) -> None:
        self.session_factory = session_factory
        self._session_factory = session_factory
        self._time_func = time_func
        self._lock = threading.RLock()
        self._is_sqlite: bool | None = None

    def _sqlite_guard(self) -> AbstractContextManager[Any]:
        """Serialize multithreaded transactions for SQLite (where with_for_update is a no-op)."""
        if self._is_sqlite is not False:
            return self._lock
        return nullcontext()

    def check_rate_limit(
        self,
        key: str,
        cost: int = 1,
        capacity: int = 10,
        refill_rate_per_sec: float = 2.0,
    ) -> RateLimitResult:
        """Check rate limit for a key and consume tokens atomically."""
        now_dt = self._time_func() if self._time_func is not None else datetime.now(UTC)
        cost_milli = cost * 1000
        capacity_milli = capacity * 1000
        refill_rate_milli_sec = refill_rate_per_sec * 1000.0

        with self._sqlite_guard():
            for attempt in range(3):
                try:
                    with self.session_factory() as session:
                        bind = session.get_bind()
                        dialect = getattr(bind, "dialect", None)
                        dialect_name = getattr(dialect, "name", "sqlite")
                        if self._is_sqlite is None:
                            self._is_sqlite = dialect_name == "sqlite"

                        # ADR-0011 §134: First INSERT ... ON CONFLICT (bucket_key) DO NOTHING
                        # with a full bucket so two replicas creating the same bucket do not race.
                        if dialect_name == "postgresql":
                            pg_stmt = (
                                pg_insert(RateLimitBucketModel)
                                .values(
                                    bucket_key=key,
                                    tokens_milli=capacity_milli,
                                    capacity_milli=capacity_milli,
                                    updated_at=now_dt,
                                )
                                .on_conflict_do_nothing(index_elements=["bucket_key"])
                            )
                            session.execute(pg_stmt)
                        elif dialect_name == "sqlite":
                            sqlite_stmt = (
                                sqlite_insert(RateLimitBucketModel)
                                .values(
                                    bucket_key=key,
                                    tokens_milli=capacity_milli,
                                    capacity_milli=capacity_milli,
                                    updated_at=now_dt,
                                )
                                .on_conflict_do_nothing(index_elements=["bucket_key"])
                            )
                            session.execute(sqlite_stmt)

                        row = (
                            session.query(RateLimitBucketModel)
                            .filter_by(bucket_key=key)
                            .with_for_update()
                            .one_or_none()
                        )

                        if row is None:
                            # Fallback if dialect didn't insert
                            row = RateLimitBucketModel(
                                bucket_key=key,
                                tokens_milli=capacity_milli,
                                capacity_milli=capacity_milli,
                                updated_at=now_dt,
                            )
                            session.add(row)

                        # Compute refill based on elapsed time
                        # Ensure timezone awareness for SQLite/Postgres compatibility
                        row_updated_at = (
                            row.updated_at
                            if row.updated_at.tzinfo is not None
                            else row.updated_at.replace(tzinfo=UTC)
                        )
                        elapsed_seconds = max(0.0, (now_dt - row_updated_at).total_seconds())
                        refill_milli = int(elapsed_seconds * refill_rate_milli_sec)
                        current_milli = min(capacity_milli, row.tokens_milli + refill_milli)

                        if current_milli >= cost_milli:
                            remaining_milli = current_milli - cost_milli
                            row.tokens_milli = remaining_milli
                            row.capacity_milli = capacity_milli
                            row.updated_at = now_dt
                            session.commit()
                            return RateLimitResult(
                                allowed=True,
                                retry_after_seconds=0.0,
                                remaining=remaining_milli // 1000,
                                limit=capacity,
                                reset_time=now_dt.timestamp(),
                            )
                        else:
                            deficit_milli = cost_milli - current_milli
                            retry_after = (
                                round(deficit_milli / refill_rate_milli_sec, 2)
                                if refill_rate_milli_sec > 0
                                else 60.0
                            )
                            row.tokens_milli = current_milli
                            row.capacity_milli = capacity_milli
                            row.updated_at = now_dt
                            session.commit()
                            return RateLimitResult(
                                allowed=False,
                                retry_after_seconds=retry_after,
                                remaining=current_milli // 1000,
                                limit=capacity,
                                reset_time=now_dt.timestamp() + retry_after,
                            )
                except IntegrityError as err:
                    if attempt < 2:
                        continue
                    raise DependencyUnavailableError(
                        "Rate limit store is currently unavailable"
                    ) from err
                except OperationalError as err:
                    raise DependencyUnavailableError(
                        "Rate limit store is currently unavailable"
                    ) from err

            raise DependencyUnavailableError("Rate limit store is currently unavailable")

    def reset(self, key: str) -> None:
        """Reset or clear the rate limit bucket for a given key."""
        with self._sqlite_guard():
            try:
                with self.session_factory() as session:
                    session.query(RateLimitBucketModel).filter_by(bucket_key=key).delete()
                    session.commit()
            except OperationalError as err:
                raise DependencyUnavailableError(
                    "Rate limit store is currently unavailable"
                ) from err

    def delete_idle_buckets(self, older_than_seconds: int = 3600) -> int:
        """Housekeeping worker job to delete buckets idle for longer than threshold (Req 13.2)."""
        now_dt = self._time_func() if self._time_func is not None else datetime.now(UTC)
        cutoff = now_dt - timedelta(seconds=older_than_seconds)
        with self._sqlite_guard():
            try:
                with self.session_factory() as session:
                    deleted = (
                        session.query(RateLimitBucketModel)
                        .filter(RateLimitBucketModel.updated_at < cutoff)
                        .delete()
                    )
                    session.commit()
                    return int(deleted)
            except OperationalError as err:
                raise DependencyUnavailableError(
                    "Rate limit store is currently unavailable"
                ) from err
