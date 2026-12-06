"""SQLAlchemy implementation of CartRepository port (§38, §49, §50, ADR-0006)."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.engine import Connection, CursorResult, Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from agentpay.application.ports.commerce_port import CartRepository
from agentpay.application.ports.payment_port import IdempotencyStore
from agentpay.domain.cart import Cart, CartStatus
from agentpay.domain.errors import (
    CrossTenantAccessError,
    DependencyUnavailableError,
    InvalidCommerceError,
)
from agentpay.domain.execution_ownership import ExecutionPhase
from agentpay.infrastructure.database.models.cart import CartItemModel, CartModel
from agentpay.infrastructure.database.models.execution_ownership import ExecutionOwnershipModel
from agentpay.infrastructure.database.repositories.base import BaseSqlAlchemyRepository
from agentpay.infrastructure.database.repositories.payment_repository import (
    SqlAlchemyIdempotencyStore,
)

_POSTGRES_TRANSACTION_IN_PROGRESS = 2  # libpq PQTRANS_INTRANS, shared by psycopg 2/3.


class SqlAlchemyCartRepository(BaseSqlAlchemyRepository, CartRepository):
    """SQLAlchemy-backed repository for Cart persistence with strict tenant scoping."""

    def __init__(self, session_or_factory: sessionmaker[Session] | Session) -> None:
        super().__init__(session_or_factory)

    def get(self, tenant_id: str, cart_id: str) -> Cart | None:
        with self._session() as session:
            stmt = select(CartModel).where(
                CartModel.tenant_id == tenant_id,
                CartModel.cart_id == cart_id,
            )
            model = session.scalar(stmt)
            if model is None:
                return None
            return model.to_domain()

    def save(self, tenant_id: str, cart: Cart) -> None:
        if cart.tenant_id != tenant_id:
            raise CrossTenantAccessError(
                f"Cart tenant '{cart.tenant_id}' does not match partition '{tenant_id}'"
            )

        with self._session() as session:
            stmt = select(CartModel).where(
                CartModel.tenant_id == tenant_id,
                CartModel.cart_id == cart.cart_id,
            )
            existing = session.scalar(stmt)
            if existing is None:
                session.add(CartModel.from_domain(cart))
            else:
                if (
                    existing.status in (CartStatus.PROCESSING.value, CartStatus.CHECKED_OUT.value)
                    and cart.status == CartStatus.ACTIVE
                ):
                    raise InvalidCommerceError(
                        f"Cannot overwrite cart '{cart.cart_id}' in state '{existing.status}' with ACTIVE state"
                    )
                existing.principal_id = cart.principal_id
                existing.agent_id = cart.agent_id
                existing.merchant_id = cart.merchant_id
                existing.status = cart.status.value
                existing.checkout_claim_id = cart.checkout_claim_id
                existing.checkout_claimed_at = cart.checkout_claimed_at
                existing.updated_at = cart.updated_at
                session.query(CartItemModel).filter(CartItemModel.cart_id == cart.cart_id).delete(
                    synchronize_session=False
                )
                session.add_all(
                    [
                        CartItemModel(
                            cart_id=cart.cart_id,
                            position=position,
                            variant_id=item.variant_id,
                            quantity=item.quantity,
                        )
                        for position, item in enumerate(cart.items)
                    ]
                )
            session.commit()

    def list_for_principal(self, tenant_id: str, principal_id: str) -> list[Cart]:
        with self._session() as session:
            stmt = (
                select(CartModel)
                .where(
                    CartModel.tenant_id == tenant_id,
                    CartModel.principal_id == principal_id,
                )
                .order_by(CartModel.created_at)
            )
            models = session.scalars(stmt).all()
            return [m.to_domain() for m in models]

    def mark_processing(self, tenant_id: str, cart_id: str) -> bool:
        with self._session() as session:
            stmt = (
                update(CartModel)
                .where(
                    CartModel.tenant_id == tenant_id,
                    CartModel.cart_id == cart_id,
                    CartModel.status == CartStatus.ACTIVE.value,
                )
                .values(
                    status=CartStatus.PROCESSING.value,
                    updated_at=datetime.now(UTC),
                )
            )
            result = session.execute(stmt)
            session.commit()
            rowcount = result.rowcount if isinstance(result, CursorResult) else 0
            return rowcount > 0

    def mark_active(
        self, tenant_id: str, cart_id: str, expected_claim_id: str | None = None
    ) -> bool:
        with self._session() as session:
            filters = [
                CartModel.tenant_id == tenant_id,
                CartModel.cart_id == cart_id,
                CartModel.status == CartStatus.PROCESSING.value,
            ]
            if expected_claim_id is not None:
                filters.append(CartModel.checkout_claim_id == expected_claim_id)
            stmt = (
                update(CartModel)
                .where(*filters)
                .values(
                    status=CartStatus.ACTIVE.value,
                    checkout_claim_id=None,
                    checkout_claimed_at=None,
                    updated_at=datetime.now(UTC),
                )
            )
            result = session.execute(stmt)
            session.commit()
            rowcount = result.rowcount if isinstance(result, CursorResult) else 0
            return rowcount > 0

    def mark_checked_out(self, tenant_id: str, cart_id: str, expected_claim_id: str) -> bool:
        if not expected_claim_id or not expected_claim_id.strip():
            return False
        with self._session() as session:
            stmt = (
                update(CartModel)
                .where(
                    CartModel.tenant_id == tenant_id,
                    CartModel.cart_id == cart_id,
                    CartModel.status == CartStatus.PROCESSING.value,
                    CartModel.checkout_claim_id == expected_claim_id,
                )
                .values(
                    status=CartStatus.CHECKED_OUT.value,
                    checkout_claim_id=None,
                    checkout_claimed_at=None,
                    updated_at=datetime.now(UTC),
                )
            )
            result = session.execute(stmt)
            session.commit()
            rowcount = result.rowcount if isinstance(result, CursorResult) else 0
            return rowcount > 0

    @staticmethod
    def _require_claim_transaction(connection: Connection, *, locked: bool = False) -> None:
        """SQLAlchemy autobegin alone cannot prove that the DBAPI retains locks."""
        driver = connection.connection.driver_connection
        isolation = connection.get_execution_options().get("isolation_level")
        dialect = connection.dialect.name
        autocommit = getattr(driver, "autocommit", None)
        if (
            isolation == "AUTOCOMMIT"
            or autocommit is True
            or (
                dialect == "sqlite"
                and autocommit is not False
                and getattr(driver, "isolation_level", None) is None
            )
            or (dialect == "postgresql" and autocommit is not False)
            or dialect not in ("sqlite", "postgresql")
        ):
            raise DependencyUnavailableError(
                "Guarded cart acquisition requires a real transaction; AUTOCOMMIT is unsupported"
            )
        if not locked:
            return
        if dialect == "sqlite":
            transaction_open = getattr(driver, "in_transaction", False) is True
        else:
            status = getattr(getattr(driver, "info", None), "transaction_status", None)
            if status is None:
                get_status = getattr(driver, "get_transaction_status", None)
                status = get_status() if callable(get_status) else None
            transaction_open = status == _POSTGRES_TRANSACTION_IN_PROGRESS
        if not connection.in_transaction() or not transaction_open:
            raise DependencyUnavailableError(
                "Guarded cart acquisition lost its execution-lock transaction"
            )

    def claim_for_checkout(
        self,
        tenant_id: str,
        cart_id: str,
        claim_id: str,
        now: datetime | None = None,
        *,
        execution_key: str | None = None,
        execution_store: IdempotencyStore | None = None,
    ) -> bool:
        guarded = execution_key is not None or execution_store is not None
        execution_bind: Engine | None = None
        if guarded:
            if execution_key is None or not isinstance(execution_store, SqlAlchemyIdempotencyStore):
                return False
            cart_factory = self._session_or_factory
            execution_factory = execution_store._session_or_factory
            if (
                not isinstance(cart_factory, sessionmaker)
                or not isinstance(execution_factory, sessionmaker)
                or cart_factory.kw.get("binds")
                or execution_factory.kw.get("binds")
            ):
                return False
            execution_bind = execution_factory.kw.get("bind")
            if (
                not isinstance(execution_bind, Engine)
                or cart_factory.kw.get("bind") is not execution_bind
            ):
                return False
        now_dt = now or datetime.now(UTC)
        try:
            with self._session() as session:
                if guarded:
                    if (
                        session.bind is not execution_bind
                        or session.get_bind() is not execution_bind
                        or session.get_bind(mapper=CartModel) is not execution_bind
                        or session.get_bind(mapper=ExecutionOwnershipModel) is not execution_bind
                    ):
                        raise DependencyUnavailableError(
                            "Guarded cart acquisition requires one shared execution/cart database bind"
                        )
                    connection = session.connection()
                    self._require_claim_transaction(connection)
                    # UPDATE obtains the row/write lock on PostgreSQL and SQLite.
                    # Retain it through the cart CAS and commit; EXISTS or a prior
                    # read would still allow cancellation between check and write.
                    locked = session.scalar(
                        update(ExecutionOwnershipModel)
                        .where(
                            ExecutionOwnershipModel.tenant_id == tenant_id,
                            ExecutionOwnershipModel.key == execution_key,
                            ExecutionOwnershipModel.owner_token == claim_id,
                            ExecutionOwnershipModel.cart_id == cart_id,
                            ExecutionOwnershipModel.operation_type == "cart_checkout",
                            ExecutionOwnershipModel.phase == ExecutionPhase.CLAIMED.value,
                            ExecutionOwnershipModel.payment_attempt_id.is_(None),
                        )
                        .values(updated_at=ExecutionOwnershipModel.updated_at)
                        .returning(ExecutionOwnershipModel.key)
                    )
                    if locked is None:
                        return False
                    self._require_claim_transaction(connection, locked=True)
                stmt = (
                    update(CartModel)
                    .where(
                        CartModel.tenant_id == tenant_id,
                        CartModel.cart_id == cart_id,
                        CartModel.status == CartStatus.ACTIVE.value,
                    )
                    .values(
                        status=CartStatus.PROCESSING.value,
                        checkout_claim_id=claim_id,
                        checkout_claimed_at=now_dt,
                        updated_at=now_dt,
                    )
                )
                result = session.execute(stmt)
                session.commit()
                rowcount = result.rowcount if isinstance(result, CursorResult) else 0
                return rowcount > 0
        except OperationalError as err:
            raise DependencyUnavailableError("Cart store is currently unavailable") from err
