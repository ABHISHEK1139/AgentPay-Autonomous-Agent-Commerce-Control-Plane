"""Durable atomic daily spend allocations and settlement transactions (F-40/F-49)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date

from sqlalchemy import case, delete, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.sql.dml import Insert
from sqlalchemy.sql.elements import ColumnElement

from agentpay.application.ports.daily_spend_port import (
    DailySpendAllocation,
    DailySpendLedger,
    DailySpendReservation,
    DailySpendSettlement,
)
from agentpay.domain.errors import (
    DependencyUnavailableError,
    IdempotencyConflictError,
    InvalidPaymentError,
)
from agentpay.infrastructure.database.models.commerce import InventoryModel
from agentpay.infrastructure.database.models.daily_spend import (
    DailySpendAllocationModel,
    DailySpendLedgerModel,
)
from agentpay.infrastructure.database.models.order import OrderModel
from agentpay.infrastructure.database.models.payment import PaymentAttemptModel
from agentpay.infrastructure.database.repositories.audit_ledger import SqlAlchemyAuditRepository
from agentpay.infrastructure.database.repositories.base import BaseSqlAlchemyRepository
from agentpay.infrastructure.database.repositories.cart_repository import SqlAlchemyCartRepository
from agentpay.infrastructure.database.repositories.commerce_repository import (
    SqlAlchemyInventoryRepository,
)
from agentpay.infrastructure.database.repositories.order_repository import SqlAlchemyOrderRepository
from agentpay.infrastructure.database.repositories.payment_repository import (
    SqlAlchemyIdempotencyStore,
    SqlAlchemyPaymentRepository,
    SqlAlchemyRefundRepository,
)
from agentpay.infrastructure.database.repositories.provider_mapping_repository import (
    SqlAlchemyProviderTransactionMappingRepository,
)
from agentpay.infrastructure.database.repositories.webhook_event_repository import (
    SqlAlchemyProviderWebhookEventRepository,
)


class _SettlementSession(Session):
    """Adapt repositories' explicit commits to the enclosing settlement transaction."""

    def commit(self) -> None:
        self.flush()

    def rollback(self) -> None:
        # An adapter must not roll back earlier effects then continue and report success.
        # The scope rolls everything back and surfaces a retryable error instead.
        raise DependencyUnavailableError("Payment settlement conflicted; retry reconciliation")


class SqlAlchemyDailySpendLedger(BaseSqlAlchemyRepository, DailySpendLedger):
    def __init__(self, session_or_factory: sessionmaker[Session] | Session) -> None:
        super().__init__(session_or_factory)

    @staticmethod
    def _insert(
        session: Session,
        model: type[DailySpendLedgerModel]
        | type[DailySpendAllocationModel] = DailySpendLedgerModel,
    ) -> Insert:
        if session.get_bind().dialect.name == "postgresql":
            return pg_insert(model)
        return sqlite_insert(model)

    @staticmethod
    def _reservation(row: DailySpendAllocationModel) -> DailySpendReservation:
        return DailySpendReservation(
            tenant_id=row.tenant_id,
            allocation_id=row.allocation_id,
            agent_id=row.agent_id,
            utc_day=row.spend_date,
            amount_minor=row.amount_minor,
            payment_attempt_id=row.payment_attempt_id,
            cart_id=row.cart_id,
            released=row.released,
        )

    @staticmethod
    def _balance_key(
        tenant_id: str, agent_id: str, utc_day: date
    ) -> tuple[ColumnElement[bool], ...]:
        return (
            DailySpendLedgerModel.tenant_id == tenant_id,
            DailySpendLedgerModel.agent_id == agent_id,
            DailySpendLedgerModel.spend_date == utc_day,
        )

    def get_spent_today(self, tenant_id: str, agent_id: str, utc_day: date) -> int:
        try:
            with self._session() as session:
                value = session.execute(
                    select(DailySpendLedgerModel.spent_minor).where(
                        *self._balance_key(tenant_id, agent_id, utc_day)
                    )
                ).scalar_one_or_none()
                return int(value or 0)
        except (OperationalError, IntegrityError) as err:
            raise DependencyUnavailableError("Daily spend ledger is currently unavailable") from err

    def _add_identity(
        self,
        session: Session,
        tenant_id: str,
        agent_id: str,
        utc_day: date,
        amount_minor: int,
        allocation_id: str | None,
    ) -> bool:
        """Return True for a fresh identity (or an anonymous allocation)."""
        if allocation_id is None:
            return True
        stmt = (
            self._insert(session, DailySpendAllocationModel)
            .values(
                tenant_id=tenant_id,
                allocation_id=allocation_id,
                agent_id=agent_id,
                spend_date=utc_day,
                amount_minor=amount_minor,
                released=False,
            )
            .on_conflict_do_nothing(  # type: ignore[attr-defined]
                index_elements=["tenant_id", "allocation_id"]
            )
            .returning(DailySpendAllocationModel.allocation_id)
        )
        if session.scalar(stmt) is not None:
            return True
        prior = session.scalar(
            select(DailySpendAllocationModel).where(
                DailySpendAllocationModel.tenant_id == tenant_id,
                DailySpendAllocationModel.allocation_id == allocation_id,
            )
        )
        if (
            prior is None
            or prior.agent_id != agent_id
            or prior.spend_date != utc_day
            or prior.amount_minor != amount_minor
            or prior.released
        ):
            raise IdempotencyConflictError("Daily spend allocation identity was already used")
        return False

    def try_allocate(
        self,
        tenant_id: str,
        agent_id: str,
        utc_day: date,
        amount_minor: int,
        expected_spent_minor: int,
        allocation_id: str | None = None,
    ) -> DailySpendAllocation:
        try:
            with self._session() as session:
                if not self._add_identity(
                    session, tenant_id, agent_id, utc_day, amount_minor, allocation_id
                ):
                    raise IdempotencyConflictError(
                        "Daily spend allocation identity was already used"
                    )
                # Create a zero row first so a stale nonzero expectation cannot insert spend.
                session.execute(
                    self._insert(session)
                    .values(
                        tenant_id=tenant_id, agent_id=agent_id, spend_date=utc_day, spent_minor=0
                    )
                    .on_conflict_do_nothing(  # type: ignore[attr-defined]
                        index_elements=["tenant_id", "agent_id", "spend_date"]
                    )
                )
                updated = session.scalar(
                    update(DailySpendLedgerModel)
                    .where(
                        *self._balance_key(tenant_id, agent_id, utc_day),
                        DailySpendLedgerModel.spent_minor == expected_spent_minor,
                    )
                    .values(spent_minor=DailySpendLedgerModel.spent_minor + amount_minor)
                    .returning(DailySpendLedgerModel.spent_minor)
                )
                if updated is None and allocation_id is not None:
                    session.execute(
                        delete(DailySpendAllocationModel).where(
                            DailySpendAllocationModel.tenant_id == tenant_id,
                            DailySpendAllocationModel.allocation_id == allocation_id,
                        )
                    )
                return DailySpendAllocation(expected_spent_minor, updated is not None)
        except (OperationalError, IntegrityError) as err:
            raise DependencyUnavailableError("Daily spend ledger is currently unavailable") from err

    def allocate(
        self,
        tenant_id: str,
        agent_id: str,
        utc_day: date,
        amount_minor: int,
        allocation_id: str | None = None,
    ) -> None:
        try:
            with self._session() as session:
                if not self._add_identity(
                    session, tenant_id, agent_id, utc_day, amount_minor, allocation_id
                ):
                    return
                stmt = (
                    self._insert(session)
                    .values(
                        tenant_id=tenant_id,
                        agent_id=agent_id,
                        spend_date=utc_day,
                        spent_minor=amount_minor,
                    )
                    .on_conflict_do_update(  # type: ignore[attr-defined]
                        index_elements=["tenant_id", "agent_id", "spend_date"],
                        set_={"spent_minor": DailySpendLedgerModel.spent_minor + amount_minor},
                    )
                )
                session.execute(stmt)
        except (OperationalError, IntegrityError) as err:
            raise DependencyUnavailableError("Daily spend ledger is currently unavailable") from err

    def _release(
        self, session: Session, tenant_id: str, agent_id: str, utc_day: date, amount_minor: int
    ) -> None:
        remaining = DailySpendLedgerModel.spent_minor - amount_minor
        stmt = (
            self._insert(session)
            .values(tenant_id=tenant_id, agent_id=agent_id, spend_date=utc_day, spent_minor=0)
            .on_conflict_do_update(  # type: ignore[attr-defined]
                index_elements=["tenant_id", "agent_id", "spend_date"],
                # Scalar max(x, 0) is SQLite-specific; CASE works in PostgreSQL as well.
                set_={"spent_minor": case((remaining > 0, remaining), else_=0)},
            )
        )
        session.execute(stmt)

    def release(self, tenant_id: str, agent_id: str, utc_day: date, amount_minor: int) -> None:
        try:
            with self._session() as session:
                self._release(session, tenant_id, agent_id, utc_day, amount_minor)
        except (OperationalError, IntegrityError) as err:
            raise DependencyUnavailableError("Daily spend ledger is currently unavailable") from err

    def get_allocation(self, tenant_id: str, allocation_id: str) -> DailySpendReservation | None:
        with self._session() as session:
            row = session.scalar(
                select(DailySpendAllocationModel).where(
                    DailySpendAllocationModel.tenant_id == tenant_id,
                    DailySpendAllocationModel.allocation_id == allocation_id,
                )
            )
            return self._reservation(row) if row else None

    def bind_payment(
        self, tenant_id: str, allocation_id: str, attempt_id: str, cart_id: str | None = None
    ) -> None:
        with self._session() as session:
            row = session.scalar(
                select(DailySpendAllocationModel)
                .where(
                    DailySpendAllocationModel.tenant_id == tenant_id,
                    DailySpendAllocationModel.allocation_id == allocation_id,
                )
                .with_for_update()
            )
            if row is None:
                raise InvalidPaymentError("Daily spend allocation does not exist")
            if row.payment_attempt_id not in (None, attempt_id) or row.cart_id not in (
                None,
                cart_id,
            ):
                raise IdempotencyConflictError(
                    "Daily spend allocation is bound to another payment/cart"
                )
            row.payment_attempt_id = attempt_id
            row.cart_id = cart_id
            session.flush()

    def find_by_payment(self, tenant_id: str, attempt_id: str) -> DailySpendReservation | None:
        with self._session() as session:
            row = session.scalar(
                select(DailySpendAllocationModel).where(
                    DailySpendAllocationModel.tenant_id == tenant_id,
                    DailySpendAllocationModel.payment_attempt_id == attempt_id,
                )
            )
            return self._reservation(row) if row else None

    def release_allocation(self, tenant_id: str, allocation_id: str) -> bool:
        try:
            with self._session() as session:
                row = session.execute(
                    update(DailySpendAllocationModel)
                    .where(
                        DailySpendAllocationModel.tenant_id == tenant_id,
                        DailySpendAllocationModel.allocation_id == allocation_id,
                        DailySpendAllocationModel.released.is_(False),
                    )
                    .values(released=True)
                    .returning(
                        DailySpendAllocationModel.agent_id,
                        DailySpendAllocationModel.spend_date,
                        DailySpendAllocationModel.amount_minor,
                    )
                ).one_or_none()
                if row is None:
                    return False
                self._release(session, tenant_id, row.agent_id, row.spend_date, row.amount_minor)
                return True
        except (OperationalError, IntegrityError) as err:
            raise DependencyUnavailableError("Daily spend ledger is currently unavailable") from err

    @contextmanager
    def settlement_scope(
        self, tenant_id: str, attempt_id: str
    ) -> Iterator[DailySpendSettlement | None]:
        """One local database transaction; no lease can survive a process crash.

        PostgreSQL locks the payment and affected inventory rows. SQLite acquires its
        writer lock before reading state. Bound repositories only flush, so nested
        repository writes never open another writer or prematurely commit effects.
        """
        with self._session() as source:
            bind = source.get_bind()
        with _SettlementSession(bind=bind, expire_on_commit=False) as session:
            try:
                if bind.dialect.name == "sqlite":
                    session.execute(text("BEGIN IMMEDIATE"))
                session.execute(
                    select(PaymentAttemptModel)
                    .where(
                        PaymentAttemptModel.tenant_id == tenant_id,
                        PaymentAttemptModel.attempt_id == attempt_id,
                    )
                    .with_for_update()
                ).all()
                variants = select(OrderModel.variant_id).where(
                    OrderModel.tenant_id == tenant_id, OrderModel.payment_attempt_id == attempt_id
                )
                session.execute(
                    select(InventoryModel)
                    .where(
                        InventoryModel.tenant_id == tenant_id,
                        InventoryModel.variant_id.in_(variants),
                    )
                    .order_by(InventoryModel.variant_id)
                    .with_for_update()
                ).all()
                yield DailySpendSettlement(
                    ledger=SqlAlchemyDailySpendLedger(session),
                    payment_repo=SqlAlchemyPaymentRepository(session),
                    order_repo=SqlAlchemyOrderRepository(session),
                    inventory_repo=SqlAlchemyInventoryRepository(session),
                    cart_repo=SqlAlchemyCartRepository(session),
                    idempotency_store=SqlAlchemyIdempotencyStore(session),
                    audit_ledger=SqlAlchemyAuditRepository(session),
                    refund_repo=SqlAlchemyRefundRepository(session),
                    provider_mapping_repo=SqlAlchemyProviderTransactionMappingRepository(session),
                    webhook_event_repo=SqlAlchemyProviderWebhookEventRepository(session),
                )
                Session.commit(session)
            except Exception:
                Session.rollback(session)
                raise
