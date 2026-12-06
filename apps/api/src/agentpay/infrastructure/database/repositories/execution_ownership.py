"""Atomic execution ownership shared by SQL idempotency store instances (ADR-0033)."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime

from sqlalchemy import or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from agentpay.domain.errors import DependencyUnavailableError
from agentpay.domain.execution_ownership import (
    ExecutionOwnership,
    ExecutionPhase,
    has_complete_execution_result,
    is_execution_replay,
    may_acquire_execution,
    validate_execution_result_writer,
)
from agentpay.domain.payments import IdempotencyRecord
from agentpay.infrastructure.database.models.execution_ownership import (
    ExecutionOwnershipModel as Model,
)
from agentpay.infrastructure.database.models.payments import IdempotencyRecordModel
from agentpay.infrastructure.database.repositories.base import BaseSqlAlchemyRepository


class SqlAlchemyExecutionOwnershipStore(BaseSqlAlchemyRepository):
    """Commit ownership independently; bound sessions support settlement get/save only."""

    def _require_durable_execution(self) -> None:
        factory = self._session_or_factory
        if (
            not isinstance(factory, sessionmaker)
            or not isinstance(factory.kw.get("bind"), Engine)
            or factory.kw.get("binds")
        ):
            raise DependencyUnavailableError(
                "Execution ownership mutations require independently committed engine-bound session-factory transactions"
            )

    @contextmanager
    def _execution_session(self, *, durable: bool = False) -> Iterator[Session]:
        try:
            with self._session() as session:
                if durable:
                    self._require_durable_execution()
                    factory = self._session_or_factory
                    if not isinstance(factory, sessionmaker):
                        raise DependencyUnavailableError(
                            "Execution ownership requires a session factory"
                        )
                    engine = factory.kw["bind"]
                    if (
                        session.bind is not engine
                        or session.get_bind() is not engine
                        or session.get_bind(mapper=Model) is not engine
                        or session.get_bind(mapper=IdempotencyRecordModel) is not engine
                    ):
                        raise DependencyUnavailableError(
                            "Execution ownership cannot use caller-owned connections or routed transactions"
                        )
                yield session
        except SQLAlchemyError as exc:
            raise DependencyUnavailableError("Execution ownership storage unavailable") from exc

    @staticmethod
    def _execution_model(session: Session, tenant_id: str, key: str) -> Model | None:
        return session.scalar(
            select(Model)
            .where(Model.tenant_id == tenant_id, Model.key == key)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    @staticmethod
    def _execution_result(session: Session, tenant_id: str, key: str) -> IdempotencyRecord | None:
        model = session.scalar(
            select(IdempotencyRecordModel).where(
                IdempotencyRecordModel.tenant_id == tenant_id, IdempotencyRecordModel.key == key
            )
        )
        if model is None:
            return None
        return IdempotencyRecord(
            key=model.key,
            tenant_id=model.tenant_id,
            operation_type=model.operation_type,
            request_hash=model.request_hash,
            result_data=json.loads(model.result_data_json),
            created_at=model.created_at,
        )

    def acquire_execution(
        self,
        tenant_id: str,
        key: str,
        operation_type: str,
        request_fingerprint: str,
        owner_token: str,
        *,
        cart_id: str | None = None,
        approval_id: str | None = None,
    ) -> bool:
        self._require_durable_execution()
        candidate = ExecutionOwnership(
            tenant_id, key, owner_token, operation_type, request_fingerprint, cart_id=cart_id
        )
        with self._execution_session(durable=True) as session:
            dialect = session.get_bind().dialect.name
            if dialect not in ("sqlite", "postgresql"):
                raise DependencyUnavailableError("Unsupported execution ownership database")
            insert = sqlite_insert if dialect == "sqlite" else pg_insert
            inserted = session.scalar(
                insert(Model)
                .values(
                    tenant_id=tenant_id,
                    key=key,
                    owner_token=owner_token,
                    operation_type=operation_type,
                    request_fingerprint=request_fingerprint,
                    phase=ExecutionPhase.CLAIMED.value,
                    cart_id=cart_id,
                    created_at=candidate.created_at,
                    updated_at=candidate.updated_at,
                )
                .on_conflict_do_nothing(index_elements=["tenant_id", "key"])
                .returning(Model.key)
            )
            if inserted is not None:
                return True
            model = self._execution_model(session, tenant_id, key)
            if model is None:
                raise DependencyUnavailableError(
                    "Execution ownership disappeared during acquisition"
                )
            result = self._execution_result(session, tenant_id, key)
            if not may_acquire_execution(
                model.to_domain(), result, operation_type, request_fingerprint
            ):
                return False
            if is_execution_replay(model.to_domain(), result, operation_type, approval_id):
                return True
            model.owner_token = owner_token
            model.operation_type = operation_type
            model.request_fingerprint = request_fingerprint
            model.phase = ExecutionPhase.CLAIMED.value
            model.cart_id = cart_id
            model.payment_attempt_id = None
            model.updated_at = candidate.updated_at
            session.flush()
            return True

    def get_execution(self, tenant_id: str, key: str) -> ExecutionOwnership | None:
        with self._execution_session() as session:
            model = session.scalar(
                select(Model)
                .where(Model.tenant_id == tenant_id, Model.key == key)
                .execution_options(populate_existing=True)
            )
            return None if model is None else model.to_domain()

    def _transition_execution(
        self,
        tenant_id: str,
        key: str,
        owner_token: str,
        source: ExecutionPhase,
        target: ExecutionPhase,
    ) -> bool:
        self._require_durable_execution()
        with self._execution_session(durable=True) as session:
            changed = session.scalar(
                update(Model)
                .where(
                    Model.tenant_id == tenant_id,
                    Model.key == key,
                    Model.owner_token == owner_token,
                    Model.phase == source.value,
                )
                .values(phase=target.value, updated_at=datetime.now(UTC))
                .returning(Model.key)
            )
            return changed is not None

    def mark_execution_effects(self, tenant_id: str, key: str, owner_token: str) -> bool:
        return self._transition_execution(
            tenant_id, key, owner_token, ExecutionPhase.CLAIMED, ExecutionPhase.EFFECTS_STARTED
        )

    def mark_execution_dispatch(self, tenant_id: str, key: str, owner_token: str) -> bool:
        return self._transition_execution(
            tenant_id,
            key,
            owner_token,
            ExecutionPhase.EFFECTS_STARTED,
            ExecutionPhase.DISPATCH_STARTED,
        )

    def bind_execution_cart(self, tenant_id: str, key: str, owner_token: str, cart_id: str) -> bool:
        self._require_durable_execution()
        with self._execution_session(durable=True) as session:
            return (
                session.scalar(
                    update(Model)
                    .where(
                        Model.tenant_id == tenant_id,
                        Model.key == key,
                        Model.owner_token == owner_token,
                        Model.phase.in_(
                            [
                                ExecutionPhase.CLAIMED.value,
                                ExecutionPhase.EFFECTS_STARTED.value,
                                ExecutionPhase.DISPATCH_STARTED.value,
                            ]
                        ),
                        or_(Model.cart_id.is_(None), Model.cart_id == cart_id),
                    )
                    .values(cart_id=cart_id, updated_at=Model.updated_at)
                    .returning(Model.key)
                )
                is not None
            )

    def bind_execution_payment(
        self, tenant_id: str, key: str, owner_token: str, payment_attempt_id: str
    ) -> bool:
        self._require_durable_execution()
        with self._execution_session(durable=True) as session:
            return (
                session.scalar(
                    update(Model)
                    .where(
                        Model.tenant_id == tenant_id,
                        Model.key == key,
                        Model.owner_token == owner_token,
                        Model.phase == ExecutionPhase.DISPATCH_STARTED.value,
                        or_(
                            Model.payment_attempt_id.is_(None),
                            Model.payment_attempt_id == payment_attempt_id,
                        ),
                    )
                    .values(payment_attempt_id=payment_attempt_id, updated_at=datetime.now(UTC))
                    .returning(Model.key)
                )
                is not None
            )

    def finish_execution(self, tenant_id: str, key: str, owner_token: str) -> bool:
        self._require_durable_execution()
        with self._execution_session(durable=True) as session:
            # A write also serializes SQLite readers before examining result evidence.
            locked = session.scalar(
                update(Model)
                .where(
                    Model.tenant_id == tenant_id,
                    Model.key == key,
                    Model.owner_token == owner_token,
                    Model.phase.in_(
                        [
                            ExecutionPhase.CLAIMED.value,
                            ExecutionPhase.CANCELLED.value,
                            ExecutionPhase.EFFECTS_STARTED.value,
                            ExecutionPhase.DISPATCH_STARTED.value,
                        ]
                    ),
                )
                .values(updated_at=Model.updated_at)
                .returning(Model.key)
            )
            if locked is None:
                return False
            model = self._execution_model(session, tenant_id, key)
            if model is None:
                return False
            if model.phase not in (
                ExecutionPhase.CLAIMED.value,
                ExecutionPhase.CANCELLED.value,
            ) and not has_complete_execution_result(
                model.to_domain(), self._execution_result(session, tenant_id, key)
            ):
                return False
            model.phase = ExecutionPhase.FINISHED.value
            model.updated_at = datetime.now(UTC)
            session.flush()
            return True

    def cancel_execution(self, tenant_id: str, key: str, owner_token: str) -> bool:
        return self._transition_execution(
            tenant_id, key, owner_token, ExecutionPhase.CLAIMED, ExecutionPhase.CANCELLED
        )

    def list_stale_executions(self, before: datetime, limit: int = 100) -> list[ExecutionOwnership]:
        if before.tzinfo is None or before.utcoffset() is None or not 1 <= limit <= 1000:
            raise ValueError("A timezone-aware cutoff and limit between 1 and 1000 are required")
        with self._execution_session() as session:
            models = session.scalars(
                select(Model)
                .where(
                    Model.cart_id.is_not(None),
                    Model.phase.in_([ExecutionPhase.CLAIMED.value, ExecutionPhase.CANCELLED.value]),
                    Model.updated_at < before,
                )
                .order_by(Model.updated_at, Model.tenant_id, Model.key)
                .limit(limit)
            ).all()
            return [model.to_domain() for model in models]

    def _guard_execution_save(
        self, session: Session, tenant_id: str, record: IdempotencyRecord, owner_token: str | None
    ) -> None:
        key = record.key
        if owner_token is None:
            # Establish the same lock row even for a legacy/protocol-only result.
            # Otherwise a save that saw no row could race the first acquisition.
            dialect = session.get_bind().dialect.name
            if dialect not in ("sqlite", "postgresql"):
                raise DependencyUnavailableError("Unsupported execution ownership database")
            insert = sqlite_insert if dialect == "sqlite" else pg_insert
            now = datetime.now(UTC)
            session.execute(
                insert(Model)
                .values(
                    tenant_id=tenant_id,
                    key=key,
                    owner_token=f"result_{uuid.uuid4().hex}",
                    operation_type=record.operation_type,
                    request_fingerprint=hashlib.sha256(record.request_hash.encode()).hexdigest(),
                    phase=ExecutionPhase.FINISHED.value,
                    created_at=now,
                    updated_at=now,
                )
                .on_conflict_do_nothing(index_elements=["tenant_id", "key"])
            )
        session.execute(
            update(Model)
            .where(Model.tenant_id == tenant_id, Model.key == key)
            .values(updated_at=Model.updated_at)
        )
        model = self._execution_model(session, tenant_id, key)
        validate_execution_result_writer(None if model is None else model.to_domain(), owner_token)
