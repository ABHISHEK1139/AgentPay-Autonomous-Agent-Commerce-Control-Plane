"""F65: only untouched durable ownership can release a stale checkout (ADR-0033)."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from threading import Barrier, Event

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session, SessionTransaction, sessionmaker

import agentpay.infrastructure.database.models  # noqa: F401
from agentpay.adapters.in_memory.commerce_repository import InMemoryCartRepository
from agentpay.adapters.in_memory.payment_repository import (
    InMemoryIdempotencyStore,
    InMemoryPaymentRepository,
)
from agentpay.adapters.mock.mock_payment_provider import MockPaymentProvider
from agentpay.application.ports.commerce_port import CartRepository
from agentpay.application.ports.payment_port import IdempotencyStore
from agentpay.application.services.execution_ownership import ExecutionClaim
from agentpay.application.services.reconciliation_service import PaymentReconciler
from agentpay.application.use_cases.purchase_flow import PurchaseOrchestrator
from agentpay.domain.cart import Cart, CartItem, CartStatus
from agentpay.domain.errors import DependencyUnavailableError, IdempotencyInProgressError
from agentpay.domain.execution_ownership import ExecutionOwnership, ExecutionPhase
from agentpay.domain.money import Money
from agentpay.domain.payments import (
    IdempotencyRecord,
    Order,
    OrderStatus,
    PaymentAttempt,
    PaymentStatus,
)
from agentpay.infrastructure.database.base import Base
from agentpay.infrastructure.database.repositories.cart_repository import SqlAlchemyCartRepository
from agentpay.infrastructure.database.repositories.payment_repository import (
    SqlAlchemyIdempotencyStore,
)

TENANT = "tenant_stale_cart"
CART_ID = "cart_stale"
KEY = "checkout_stale"
OWNER = "claim_original"


@dataclass
class CheckoutStores:
    carts: CartRepository
    executions: IdempotencyStore
    replica: Callable[[], tuple[CartRepository, IdempotencyStore]]

    def reconciler(self) -> PaymentReconciler:
        return PaymentReconciler(
            MockPaymentProvider(),
            InMemoryPaymentRepository(),
            cart_repo=self.carts,
            idempotency_store=self.executions,
        )


@pytest.fixture(params=["memory", "sqlite"])
def stores(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[CheckoutStores]:
    if request.param == "memory":
        carts = InMemoryCartRepository()
        executions = InMemoryIdempotencyStore()
        yield CheckoutStores(carts, executions, lambda: (carts, executions))
        return
    engine = create_engine(f"sqlite:///{tmp_path / 'f65.db'}", connect_args={"timeout": 10})
    Base.metadata.create_all(engine)
    factory: sessionmaker[Session] = sessionmaker(
        bind=engine, autoflush=False, expire_on_commit=False
    )

    def replica() -> tuple[CartRepository, IdempotencyStore]:
        return SqlAlchemyCartRepository(factory), SqlAlchemyIdempotencyStore(factory)

    carts_sql, executions_sql = replica()
    try:
        yield CheckoutStores(carts_sql, executions_sql, replica)
    finally:
        engine.dispose()


def _acquire(stores: CheckoutStores) -> ExecutionOwnership:
    assert stores.executions.acquire_execution(
        TENANT, KEY, "cart_checkout", "fingerprint_checkout", OWNER, cart_id=CART_ID
    )
    execution = stores.executions.get_execution(TENANT, KEY)
    assert execution is not None
    return execution


def _claim(stores: CheckoutStores) -> tuple[ExecutionOwnership, datetime]:
    execution = _acquire(stores)
    stores.carts.save(
        TENANT,
        Cart(
            CART_ID,
            TENANT,
            "principal_1",
            "agent_1",
            created_at=execution.created_at - timedelta(days=1),
            updated_at=execution.updated_at,
        ),
    )
    assert stores.carts.claim_for_checkout(
        TENANT,
        CART_ID,
        OWNER,
        now=execution.updated_at,
        execution_key=KEY,
        execution_store=stores.executions,
    )
    return execution, execution.updated_at + timedelta(hours=1)


def _assert_processing(stores: CheckoutStores, owner: str = OWNER) -> None:
    current = stores.carts.get(TENANT, CART_ID)
    assert current is not None
    assert current.status is CartStatus.PROCESSING
    assert current.checkout_claim_id == owner


def test_stale_untouched_claim_is_cancelled_before_release(stores: CheckoutStores) -> None:
    _, now = _claim(stores)

    assert stores.reconciler().reconcile_stale_checkout_claim(
        TENANT, CART_ID, now=now, execution_key=KEY
    )

    carts, executions = stores.replica()
    cart = carts.get(TENANT, CART_ID)
    assert cart is not None
    assert cart.status is CartStatus.ACTIVE
    assert cart.checkout_claim_id is None
    assert cart.checkout_claimed_at is None
    execution = executions.get_execution(TENANT, KEY)
    assert execution is not None
    assert execution.phase is ExecutionPhase.FINISHED
    # A paused original handler cannot resume effects or dispatch after recovery.
    assert executions.mark_execution_effects(TENANT, KEY, OWNER) is False
    assert executions.mark_execution_dispatch(TENANT, KEY, OWNER) is False
    assert (
        stores.reconciler().reconcile_stale_checkout_claim(
            TENANT, CART_ID, now=now, execution_key=KEY
        )
        is False
    )


@pytest.mark.parametrize(
    "cart_state", ["active", "missing", "other_owner", "checked_out", "abandoned"]
)
def test_stale_execution_without_its_cart_claim_is_retired(
    stores: CheckoutStores, monkeypatch: pytest.MonkeyPatch, cart_state: str
) -> None:
    execution = _acquire(stores)
    now = execution.updated_at + timedelta(hours=1)
    if cart_state != "missing":
        status = {
            "active": CartStatus.ACTIVE,
            "other_owner": CartStatus.ACTIVE,
            "checked_out": CartStatus.CHECKED_OUT,
            "abandoned": CartStatus.ABANDONED,
        }[cart_state]
        stores.carts.save(TENANT, Cart(CART_ID, TENANT, "principal_1", "agent_1", status=status))
        if cart_state == "other_owner":
            assert stores.carts.claim_for_checkout(TENANT, CART_ID, "claim_newer", now=now)
    before_cart = stores.carts.get(TENANT, CART_ID)

    def unexpected_release(*args: object, **kwargs: object) -> bool:
        pytest.fail("Recovery must not release a cart this execution does not own")

    monkeypatch.setattr(stores.carts, "mark_active", unexpected_release)
    assert (
        stores.reconciler().reconcile_stale_checkout_claim(
            TENANT, CART_ID, now=now, execution_key=KEY
        )
        is False
    )
    carts, executions = stores.replica()
    retired = executions.get_execution(TENANT, KEY)
    assert retired is not None and retired.phase is ExecutionPhase.FINISHED
    assert carts.get(TENANT, CART_ID) == before_cart
    assert executions.list_stale_executions(now) == []
    assert executions.bind_execution_cart(TENANT, KEY, OWNER, CART_ID) is False
    assert executions.mark_execution_effects(TENANT, KEY, OWNER) is False
    assert executions.mark_execution_dispatch(TENANT, KEY, OWNER) is False
    assert executions.acquire_execution(
        TENANT, KEY, "cart_checkout", "fingerprint_checkout", "claim_retry", cart_id=CART_ID
    )


@pytest.mark.parametrize("missing_cart", [False, True])
@pytest.mark.parametrize("age_seconds", [100, 300])
def test_unclaimed_execution_must_be_stale_before_cancellation(
    stores: CheckoutStores, missing_cart: bool, age_seconds: int
) -> None:
    execution = _acquire(stores)
    if not missing_cart:
        stores.carts.save(TENANT, Cart(CART_ID, TENANT, "principal_1", "agent_1"))
    assert (
        stores.reconciler().reconcile_stale_checkout_claim(
            TENANT,
            CART_ID,
            now=execution.updated_at + timedelta(seconds=age_seconds),
            execution_key=KEY,
        )
        is False
    )
    assert stores.executions.get_execution(TENANT, KEY) == execution


@pytest.mark.parametrize("missing", ["key", "store"])
def test_guarded_cart_claim_rejects_incomplete_execution_arguments(
    stores: CheckoutStores, missing: str
) -> None:
    _acquire(stores)
    stores.carts.save(TENANT, Cart(CART_ID, TENANT, "principal_1", "agent_1"))
    before = stores.carts.get(TENANT, CART_ID)
    assert (
        stores.carts.claim_for_checkout(
            TENANT,
            CART_ID,
            OWNER,
            execution_key=None if missing == "key" else KEY,
            execution_store=None if missing == "store" else stores.executions,
        )
        is False
    )
    assert stores.carts.get(TENANT, CART_ID) == before


@pytest.mark.parametrize("adapter", ["same", "different"])
def test_guarded_cart_claim_rejects_another_execution_store(
    stores: CheckoutStores, tmp_path: Path, adapter: str
) -> None:
    _claim(stores)
    assert stores.carts.mark_active(TENANT, CART_ID, expected_claim_id=OWNER)
    engine = create_engine(f"sqlite:///{tmp_path / 'foreign-executions.db'}")
    Base.metadata.create_all(engine)
    try:
        use_memory = isinstance(stores.executions, InMemoryIdempotencyStore) == (adapter == "same")
        foreign: IdempotencyStore = (
            InMemoryIdempotencyStore()
            if use_memory
            else SqlAlchemyIdempotencyStore(sessionmaker(engine))
        )
        # Both stores contain the same identity. A foreign/mismatched store must
        # not authorize the cart merely because its row or owner token exists.
        assert foreign.acquire_execution(
            TENANT, KEY, "cart_checkout", "fingerprint_checkout", OWNER, cart_id=CART_ID
        )
        before = stores.carts.get(TENANT, CART_ID)
        assert (
            stores.carts.claim_for_checkout(
                TENANT, CART_ID, OWNER, execution_key=KEY, execution_store=foreign
            )
            is False
        )
        assert stores.carts.get(TENANT, CART_ID) == before
        assert stores.carts.claim_for_checkout(
            TENANT, CART_ID, OWNER, execution_key=KEY, execution_store=stores.executions
        )
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "configuration",
    [
        "shared_engine",
        "cart_session",
        "execution_session",
        "cart_connection",
        "execution_connection",
        "cart_multibind",
        "execution_multibind",
        "separate_engine_same_database",
    ],
)
def test_guarded_sql_cart_claim_requires_independently_committed_shared_engine(
    tmp_path: Path, configuration: str
) -> None:
    url = f"sqlite:///{tmp_path / 'guard-bind.db'}"
    engine = create_engine(url)
    other_engine = create_engine(url)
    Base.metadata.create_all(engine)
    factory: sessionmaker[Session] = sessionmaker(engine)
    try:
        with engine.connect() as connection, Session(engine) as session:
            SqlAlchemyCartRepository(factory).save(
                TENANT, Cart(CART_ID, TENANT, "principal_1", "agent_1")
            )
            assert SqlAlchemyIdempotencyStore(factory).acquire_execution(
                TENANT, KEY, "cart_checkout", "fingerprint_checkout", OWNER, cart_id=CART_ID
            )
            cart_source: sessionmaker[Session] | Session = sessionmaker(engine)
            execution_source: sessionmaker[Session] | Session = sessionmaker(engine)
            if configuration == "cart_session":
                cart_source = session
            elif configuration == "execution_session":
                execution_source = session
            elif configuration == "cart_connection":
                cart_source = sessionmaker(connection)
            elif configuration == "execution_connection":
                execution_source = sessionmaker(connection)
            elif configuration == "cart_multibind":
                cart_source = sessionmaker(engine, binds={Base: engine})
            elif configuration == "execution_multibind":
                execution_source = sessionmaker(engine, binds={Base: engine})
            elif configuration == "separate_engine_same_database":
                execution_source = sessionmaker(other_engine)
            carts = SqlAlchemyCartRepository(cart_source)
            executions = SqlAlchemyIdempotencyStore(execution_source)
            allowed = configuration == "shared_engine"
            assert (
                carts.claim_for_checkout(
                    TENANT, CART_ID, OWNER, execution_key=KEY, execution_store=executions
                )
                is allowed
            )
            current = SqlAlchemyCartRepository(factory).get(TENANT, CART_ID)
            assert current is not None
            assert current.status is (CartStatus.PROCESSING if allowed else CartStatus.ACTIVE)
    finally:
        other_engine.dispose()
        engine.dispose()


@pytest.mark.parametrize(
    "autocommit_mode",
    [
        "engine_configuration",
        "engine_execution_options",
        "session_execution_options",
        "connection_execution_options",
        "raw_driver_isolation",
        "raw_driver_autocommit",
        "raw_driver_isolation_after_lock",
        "raw_driver_autocommit_after_lock",
        "raw_driver_commit_after_lock",
    ],
)
def test_guarded_sql_cart_claim_rejects_autocommit_before_cart_cas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, autocommit_mode: str
) -> None:
    url = f"sqlite:///{tmp_path / 'autocommit-claim.db'}"
    seed_engine = create_engine(url)
    engine = (
        create_engine(url, isolation_level="AUTOCOMMIT")
        if autocommit_mode == "engine_configuration"
        else create_engine(url)
    )
    if autocommit_mode == "engine_execution_options":
        engine = engine.execution_options(isolation_level="AUTOCOMMIT")
    Base.metadata.create_all(seed_engine)
    seed_factory = sessionmaker(seed_engine)
    seed_carts = SqlAlchemyCartRepository(seed_factory)
    seed_executions = SqlAlchemyIdempotencyStore(seed_factory)
    seed_carts.save(TENANT, Cart(CART_ID, TENANT, "principal_1", "agent_1"))
    assert seed_executions.acquire_execution(
        TENANT, KEY, "cart_checkout", "fingerprint_checkout", OWNER, cart_id=CART_ID
    )
    original = seed_executions.get_execution(TENANT, KEY)
    assert original is not None
    factory = sessionmaker(engine)
    carts = SqlAlchemyCartRepository(factory)
    executions = SqlAlchemyIdempotencyStore(factory)
    cart_updates: list[str] = []
    interrupted_transactions: list[str] = []

    def configure_connection(connection: Connection) -> None:
        driver = connection.connection.driver_connection
        assert driver is not None
        if autocommit_mode == "connection_execution_options":
            connection.execution_options(isolation_level="AUTOCOMMIT")
        elif autocommit_mode == "raw_driver_isolation":
            driver.isolation_level = None
            # SQLite reports this misleading label even without real transactions.
            assert connection.get_isolation_level() == "SERIALIZABLE"
        elif autocommit_mode == "raw_driver_autocommit":
            driver.autocommit = True

    def configure_session(session: Session, transaction: SessionTransaction) -> None:
        if transaction.parent is None:
            session.connection(execution_options={"isolation_level": "AUTOCOMMIT"})

    def before_execute(
        connection: Connection,
        cursor: object,
        statement: str,
        parameters: object,
        context: object,
        executemany: bool,
    ) -> None:
        if statement.lstrip().upper().startswith("UPDATE CARTS "):
            cart_updates.append(statement)

    require_transaction = carts._require_claim_transaction

    def interrupt_transaction(connection: Connection, *, locked: bool = False) -> None:
        # Inject only after scalar() has consumed UPDATE ... RETURNING. SQLite
        # cannot commit in after_cursor_execute while its result is still open.
        if locked:
            driver = connection.connection.driver_connection
            assert driver is not None
            assert driver.in_transaction is True
            if autocommit_mode == "raw_driver_isolation_after_lock":
                driver.isolation_level = None
                interrupted_transactions.append(autocommit_mode)
            elif autocommit_mode == "raw_driver_autocommit_after_lock":
                driver.autocommit = True
                interrupted_transactions.append(autocommit_mode)
            elif autocommit_mode == "raw_driver_commit_after_lock":
                driver.commit()
                interrupted_transactions.append(autocommit_mode)
        require_transaction(connection, locked=locked)

    event.listen(engine, "engine_connect", configure_connection)
    event.listen(engine, "before_cursor_execute", before_execute)
    monkeypatch.setattr(carts, "_require_claim_transaction", interrupt_transaction)
    if autocommit_mode == "session_execution_options":
        event.listen(factory, "after_transaction_create", configure_session)
    try:
        with pytest.raises(DependencyUnavailableError, match=r"transaction|AUTOCOMMIT"):
            carts.claim_for_checkout(
                TENANT, CART_ID, OWNER, execution_key=KEY, execution_store=executions
            )
        assert cart_updates == []
        assert interrupted_transactions == (
            [autocommit_mode] if autocommit_mode.endswith("_after_lock") else []
        )
        assert seed_executions.get_execution(TENANT, KEY) == original
        current = seed_carts.get(TENANT, CART_ID)
        assert current is not None and current.status is CartStatus.ACTIVE
        assert current.checkout_claim_id is None
        # Run recovery on another thread after rejection. A rejected cart CAS
        # cannot race after retirement and leave an unsweepable owned cart.
        reconciler = PaymentReconciler(
            MockPaymentProvider(),
            InMemoryPaymentRepository(),
            cart_repo=seed_carts,
            idempotency_store=seed_executions,
        )
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert (
                pool.submit(
                    reconciler.reconcile_stale_checkout_claim,
                    TENANT,
                    CART_ID,
                    execution_key=KEY,
                    now=original.updated_at + timedelta(hours=1),
                ).result(timeout=10)
                is False
            )
        retired = seed_executions.get_execution(TENANT, KEY)
        assert retired is not None and retired.phase is ExecutionPhase.FINISHED
        assert seed_carts.get(TENANT, CART_ID) == current
    finally:
        if autocommit_mode == "session_execution_options":
            event.remove(factory, "after_transaction_create", configure_session)
        event.remove(engine, "engine_connect", configure_connection)
        event.remove(engine, "before_cursor_execute", before_execute)
        engine.dispose()
        seed_engine.dispose()


@pytest.mark.parametrize(
    "phase",
    [
        ExecutionPhase.EFFECTS_STARTED,
        ExecutionPhase.DISPATCH_STARTED,
        ExecutionPhase.CANCELLED,
        ExecutionPhase.FINISHED,
    ],
)
def test_guarded_cart_claim_requires_untouched_execution(
    stores: CheckoutStores, phase: ExecutionPhase
) -> None:
    _acquire(stores)
    stores.carts.save(TENANT, Cart(CART_ID, TENANT, "principal_1", "agent_1"))
    if phase is ExecutionPhase.CANCELLED:
        assert stores.executions.cancel_execution(TENANT, KEY, OWNER)
    elif phase is ExecutionPhase.FINISHED:
        assert stores.executions.finish_execution(TENANT, KEY, OWNER)
    else:
        assert stores.executions.mark_execution_effects(TENANT, KEY, OWNER)
        if phase is ExecutionPhase.DISPATCH_STARTED:
            assert stores.executions.mark_execution_dispatch(TENANT, KEY, OWNER)
    assert (
        stores.carts.claim_for_checkout(
            TENANT, CART_ID, OWNER, execution_key=KEY, execution_store=stores.executions
        )
        is False
    )
    cart = stores.carts.get(TENANT, CART_ID)
    assert cart is not None and cart.status is CartStatus.ACTIVE


@pytest.mark.parametrize("identity", ["tenant", "key", "cart", "owner", "record", "operation"])
def test_guarded_cart_claim_requires_exact_execution_identity(
    stores: CheckoutStores, identity: str
) -> None:
    if identity == "operation":
        assert stores.executions.acquire_execution(
            TENANT, KEY, "purchase", "fingerprint_checkout", OWNER, cart_id=CART_ID
        )
    elif identity != "record":
        _acquire(stores)
    stores.carts.save(TENANT, Cart(CART_ID, TENANT, "principal_1", "agent_1"))
    assert (
        stores.carts.claim_for_checkout(
            "tenant_other" if identity == "tenant" else TENANT,
            "cart_other" if identity == "cart" else CART_ID,
            "claim_other" if identity == "owner" else OWNER,
            execution_key="key_other" if identity == "key" else KEY,
            execution_store=stores.executions,
        )
        is False
    )
    cart = stores.carts.get(TENANT, CART_ID)
    assert cart is not None and cart.status is CartStatus.ACTIVE


def test_guarded_cart_claim_holds_execution_ownership_through_cart_cas(
    stores: CheckoutStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    execution = _acquire(stores)
    now = execution.updated_at + timedelta(hours=1)
    stores.carts.save(TENANT, Cart(CART_ID, TENANT, "principal_1", "agent_1"))
    carts, executions = stores.replica()
    in_cart_cas = Event()
    allow_cart_cas = Event()
    cancel_started = Event()
    cancel_finished = Event()

    def pause() -> None:
        in_cart_cas.set()
        assert allow_cart_cas.wait(10), "Test did not release the guarded cart CAS"

    def cancel() -> bool:
        cancel_started.set()
        try:
            return executions.cancel_execution(TENANT, KEY, OWNER)
        finally:
            cancel_finished.set()

    if isinstance(stores.carts, InMemoryCartRepository):
        mark_processing = Cart.mark_processing

        def paused_processing(
            cart: Cart,
            now: datetime | None = None,
            claim_id: str | None = None,
            claimed_at: datetime | None = None,
        ) -> Cart:
            pause()
            return mark_processing(cart, now, claim_id, claimed_at)

        monkeypatch.setattr(Cart, "mark_processing", paused_processing)
    else:
        assert isinstance(stores.carts, SqlAlchemyCartRepository)
        factory = stores.carts._session_or_factory
        assert isinstance(factory, sessionmaker)
        engine = factory.kw["bind"]

        def paused_update(
            connection: Connection,
            cursor: object,
            statement: str,
            parameters: object,
            context: object,
            executemany: bool,
        ) -> None:
            if statement.lstrip().upper().startswith("UPDATE CARTS "):
                pause()

        event.listen(engine, "before_cursor_execute", paused_update)

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            claim_future = pool.submit(
                stores.carts.claim_for_checkout,
                TENANT,
                CART_ID,
                OWNER,
                execution_key=KEY,
                execution_store=stores.executions,
            )
            try:
                assert in_cart_cas.wait(10), "Guarded claim did not reach the cart CAS"
                cancel_future = pool.submit(cancel)
                assert cancel_started.wait(10)
                assert not cancel_finished.wait(0.1), "Cancellation bypassed the cart CAS guard"
            finally:
                allow_cart_cas.set()
            assert claim_future.result(timeout=10)
            assert cancel_future.result(timeout=10)
    finally:
        if not isinstance(stores.carts, InMemoryCartRepository):
            event.remove(engine, "before_cursor_execute", paused_update)
    # A crash before binding leaves an owned CANCELLED cart, which recovery can
    # release immediately. It never leaves a retired owner behind a live claim.
    _assert_processing(stores)
    assert stores.reconciler().reconcile_stale_checkout_claim(
        TENANT, CART_ID, now=now, execution_key=KEY
    )
    current = carts.get(TENANT, CART_ID)
    assert current is not None and current.status is CartStatus.ACTIVE
    retired = executions.get_execution(TENANT, KEY)
    assert retired is not None and retired.phase is ExecutionPhase.FINISHED


def test_claim_arriving_after_cancellation_is_rejected_before_retirement(
    stores: CheckoutStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    execution = _acquire(stores)
    now = execution.updated_at + timedelta(hours=1)
    stores.carts.save(TENANT, Cart(CART_ID, TENANT, "principal_1", "agent_1"))
    cancel = stores.executions.cancel_execution

    def race(tenant_id: str, key: str, owner_token: str) -> bool:
        assert cancel(tenant_id, key, owner_token)
        assert (
            stores.carts.claim_for_checkout(
                tenant_id,
                CART_ID,
                owner_token,
                now=now,
                execution_key=key,
                execution_store=stores.executions,
            )
            is False
        )
        return True

    monkeypatch.setattr(stores.executions, "cancel_execution", race)
    assert (
        stores.reconciler().reconcile_stale_checkout_claim(
            TENANT, CART_ID, now=now, execution_key=KEY
        )
        is False
    )
    cart = stores.carts.get(TENANT, CART_ID)
    assert cart is not None and cart.status is CartStatus.ACTIVE
    retired = stores.executions.get_execution(TENANT, KEY)
    assert retired is not None and retired.phase is ExecutionPhase.FINISHED


@pytest.mark.parametrize("newer_owner", [False, True])
def test_cancelled_handler_cannot_resume_cart_acquisition_or_effects(
    stores: CheckoutStores, newer_owner: bool
) -> None:
    execution = _acquire(stores)
    now = execution.updated_at + timedelta(hours=1)
    stores.carts.save(TENANT, Cart(CART_ID, TENANT, "principal_1", "agent_1"))
    claim = ExecutionClaim(
        stores.executions, TENANT, KEY, "cart_checkout", "fingerprint_checkout", OWNER
    )
    assert (
        stores.reconciler().reconcile_stale_checkout_claim(
            TENANT, CART_ID, now=now, execution_key=KEY
        )
        is False
    )
    carts, executions = stores.replica()
    orchestrator = PurchaseOrchestrator(cart_repo=carts, idempotency_store=executions)
    if newer_owner:
        assert executions.acquire_execution(
            TENANT, KEY, "cart_checkout", "fingerprint_checkout", "claim_newer", cart_id=CART_ID
        )
        assert carts.claim_for_checkout(
            TENANT,
            CART_ID,
            "claim_newer",
            now=now,
            execution_key=KEY,
            execution_store=executions,
        )
    assert (
        carts.claim_for_checkout(
            TENANT,
            CART_ID,
            OWNER,
            now=now,
            execution_key=KEY,
            execution_store=executions,
        )
        is False
    )
    before_execution = executions.get_execution(TENANT, KEY)
    with pytest.raises(IdempotencyInProgressError):
        orchestrator._claimed_execution_cart(TENANT, CART_ID, OWNER, claim)
    with pytest.raises(IdempotencyInProgressError):
        claim.effects()
    with pytest.raises(IdempotencyInProgressError):
        claim.dispatch()
    with pytest.raises(IdempotencyInProgressError):
        claim.bind_payment("payment_stale")
    if newer_owner:
        with pytest.raises(IdempotencyInProgressError):
            claim.save_result(
                IdempotencyRecord(
                    key=KEY,
                    tenant_id=TENANT,
                    operation_type="cart_checkout",
                    request_hash="fingerprint_checkout",
                    result_data={"cart_id": CART_ID},
                )
            )
    orchestrator._abandon_execution(claim, CART_ID)
    assert executions.get_execution(TENANT, KEY) == before_execution
    assert executions.get(TENANT, KEY) is None
    cart = carts.get(TENANT, CART_ID)
    assert cart is not None
    if newer_owner:
        assert cart.status is CartStatus.PROCESSING
        assert cart.checkout_claim_id == "claim_newer"
    else:
        assert cart.status is CartStatus.ACTIVE
        assert cart.checkout_claim_id is None


@pytest.mark.parametrize("cart_claimed_at_start", [False, True])
@pytest.mark.parametrize("late_at", ["before_finish", "after_finish"])
def test_guarded_late_claim_cannot_strand_cart_after_recovery_final_read(
    stores: CheckoutStores,
    monkeypatch: pytest.MonkeyPatch,
    cart_claimed_at_start: bool,
    late_at: str,
) -> None:
    if cart_claimed_at_start:
        _, now = _claim(stores)
    else:
        execution = _acquire(stores)
        now = execution.updated_at + timedelta(hours=1)
        stores.carts.save(TENANT, Cart(CART_ID, TENANT, "principal_1", "agent_1"))
    carts, executions = stores.replica()
    finish = stores.executions.finish_execution
    late_claims: list[bool] = []

    def late_claim() -> None:
        # The handler stops immediately after its cart CAS: no bind check or
        # handler cleanup can rescue a claim accepted in this retirement window.
        late_claims.append(
            carts.claim_for_checkout(
                TENANT,
                CART_ID,
                OWNER,
                now=now,
                execution_key=KEY,
                execution_store=executions,
            )
        )

    def retire(tenant_id: str, key: str, owner_token: str) -> bool:
        if late_at == "before_finish":
            late_claim()
        retired = finish(tenant_id, key, owner_token)
        if late_at == "after_finish":
            late_claim()
        return retired

    monkeypatch.setattr(stores.executions, "finish_execution", retire)
    assert (
        stores.reconciler().reconcile_stale_checkout_claim(
            TENANT, CART_ID, now=now, execution_key=KEY
        )
        is cart_claimed_at_start
    )
    assert late_claims == [False]
    cart = carts.get(TENANT, CART_ID)
    assert cart is not None and cart.status is CartStatus.ACTIVE
    assert cart.checkout_claim_id is None
    retired = executions.get_execution(TENANT, KEY)
    assert retired is not None and retired.phase is ExecutionPhase.FINISHED
    assert executions.list_stale_executions(now) == []
    assert executions.mark_execution_effects(TENANT, KEY, OWNER) is False
    assert executions.acquire_execution(
        TENANT, KEY, "cart_checkout", "fingerprint_checkout", "claim_retry", cart_id=CART_ID
    )


def test_legacy_late_claim_prevents_retirement_until_release_is_retried(
    stores: CheckoutStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    execution = _acquire(stores)
    now = execution.updated_at + timedelta(hours=1)
    stores.carts.save(TENANT, Cart(CART_ID, TENANT, "principal_1", "agent_1"))
    get_cart = stores.carts.get
    cancelled_reads = 0

    def race(tenant_id: str, cart_id: str) -> Cart | None:
        nonlocal cancelled_reads
        snapshot = get_cart(tenant_id, cart_id)
        current = stores.executions.get_execution(TENANT, KEY)
        if current is not None and current.phase is ExecutionPhase.CANCELLED:
            cancelled_reads += 1
            if cancelled_reads == 1:
                # Deliberately exercise the legacy/unfenced embedding API here.
                assert stores.carts.claim_for_checkout(tenant_id, cart_id, OWNER, now=now)
        return snapshot

    with monkeypatch.context() as patcher:
        patcher.setattr(stores.carts, "get", race)
        assert (
            stores.reconciler().reconcile_stale_checkout_claim(
                TENANT, CART_ID, now=now, execution_key=KEY
            )
            is False
        )
    _assert_processing(stores)
    cancelled = stores.executions.get_execution(TENANT, KEY)
    assert cancelled is not None and cancelled.phase is ExecutionPhase.CANCELLED
    assert (
        stores.executions.acquire_execution(
            TENANT, KEY, "cart_checkout", "fingerprint_checkout", "claim_retry", cart_id=CART_ID
        )
        is False
    )
    # Cancellation already proves no effects, so retry need not wait for the late
    # cart claim or the cancellation timestamp to age a second time.
    assert stores.reconciler().reconcile_stale_checkout_claim(
        TENANT, CART_ID, now=now, execution_key=KEY
    )
    cart = stores.carts.get(TENANT, CART_ID)
    assert cart is not None and cart.status is CartStatus.ACTIVE
    retired = stores.executions.get_execution(TENANT, KEY)
    assert retired is not None and retired.phase is ExecutionPhase.FINISHED


@pytest.mark.parametrize("failure_at", ["cancellation", "retirement"])
@pytest.mark.parametrize("missing_cart", [False, True])
def test_unclaimed_execution_recovery_retries_after_committed_cancellation(
    stores: CheckoutStores,
    monkeypatch: pytest.MonkeyPatch,
    failure_at: str,
    missing_cart: bool,
) -> None:
    execution = _acquire(stores)
    now = execution.updated_at + timedelta(hours=1)
    if not missing_cart:
        stores.carts.save(TENANT, Cart(CART_ID, TENANT, "principal_1", "agent_1"))
    cancel = stores.executions.cancel_execution

    def unavailable(*args: object) -> bool:
        raise DependencyUnavailableError("F65 interruption before retirement")

    def cancel_then_crash(tenant_id: str, key: str, owner_token: str) -> bool:
        assert cancel(tenant_id, key, owner_token)
        raise DependencyUnavailableError("F65 interruption after cancellation commits")

    with monkeypatch.context() as patcher:
        if failure_at == "cancellation":
            patcher.setattr(stores.executions, "cancel_execution", cancel_then_crash)
        else:
            patcher.setattr(stores.executions, "finish_execution", unavailable)
        with pytest.raises(DependencyUnavailableError):
            stores.reconciler().reconcile_stale_checkout_claim(
                TENANT, CART_ID, now=now, execution_key=KEY
            )
    carts, executions = stores.replica()
    cancelled = executions.get_execution(TENANT, KEY)
    assert cancelled is not None and cancelled.phase is ExecutionPhase.CANCELLED
    assert executions.mark_execution_effects(TENANT, KEY, OWNER) is False
    assert (
        PaymentReconciler(
            MockPaymentProvider(),
            InMemoryPaymentRepository(),
            cart_repo=carts,
            idempotency_store=executions,
        ).reconcile_stale_checkout_claim(
            TENANT, CART_ID, now=cancelled.updated_at + timedelta(seconds=1), execution_key=KEY
        )
        is False
    )
    retired = executions.get_execution(TENANT, KEY)
    assert retired is not None and retired.phase is ExecutionPhase.FINISHED
    assert executions.list_stale_executions(now) == []


def test_retired_unclaimed_executions_stop_occupying_bounded_sweep(
    stores: CheckoutStores,
) -> None:
    first = _acquire(stores)
    for suffix in ("second", "third"):
        assert stores.executions.acquire_execution(
            TENANT, suffix, "cart_checkout", suffix, suffix, cart_id=f"cart_{suffix}"
        )
    before = first.updated_at + timedelta(hours=1)
    batch = stores.executions.list_stale_executions(before, limit=2)
    assert len(batch) == 2
    for execution in batch:
        assert execution.cart_id is not None
        assert (
            stores.reconciler().reconcile_stale_checkout_claim(
                TENANT, execution.cart_id, now=before, execution_key=execution.key
            )
            is False
        )
    remaining = stores.executions.list_stale_executions(before, limit=2)
    assert len(remaining) == 1
    assert remaining[0].key not in {execution.key for execution in batch}


@pytest.mark.parametrize("fresh", ["cart", "execution", "boundary"])
def test_fresh_claim_or_operation_is_not_recovered(stores: CheckoutStores, fresh: str) -> None:
    execution, now = _claim(stores)
    if fresh == "cart":
        assert stores.carts.mark_active(TENANT, CART_ID, expected_claim_id=OWNER)
        assert stores.carts.claim_for_checkout(
            TENANT, CART_ID, OWNER, now=now - timedelta(seconds=100)
        )
    else:
        now = execution.updated_at + timedelta(seconds=300 if fresh == "boundary" else 100)
        assert stores.carts.mark_active(TENANT, CART_ID, expected_claim_id=OWNER)
        assert stores.carts.claim_for_checkout(TENANT, CART_ID, OWNER, now=now - timedelta(hours=1))

    assert (
        stores.reconciler().reconcile_stale_checkout_claim(
            TENANT, CART_ID, now=now, execution_key=KEY
        )
        is False
    )
    _assert_processing(stores)
    assert stores.executions.get_execution(TENANT, KEY) == execution


@pytest.mark.parametrize(
    "phase",
    [ExecutionPhase.EFFECTS_STARTED, ExecutionPhase.DISPATCH_STARTED, ExecutionPhase.FINISHED],
)
@pytest.mark.parametrize("with_cart_claim", [False, True])
def test_non_claimed_execution_never_releases_cart(
    stores: CheckoutStores, phase: ExecutionPhase, with_cart_claim: bool
) -> None:
    if with_cart_claim:
        _, now = _claim(stores)
    else:
        execution = _acquire(stores)
        now = execution.updated_at + timedelta(hours=1)
    if phase is ExecutionPhase.FINISHED:
        assert stores.executions.finish_execution(TENANT, KEY, OWNER)
    else:
        assert stores.executions.mark_execution_effects(TENANT, KEY, OWNER)
        if phase is ExecutionPhase.DISPATCH_STARTED:
            assert stores.executions.mark_execution_dispatch(TENANT, KEY, OWNER)

    assert (
        stores.reconciler().reconcile_stale_checkout_claim(
            TENANT, CART_ID, now=now, execution_key=KEY
        )
        is False
    )
    if with_cart_claim:
        _assert_processing(stores)
    else:
        assert stores.carts.get(TENANT, CART_ID) is None
    current = stores.executions.get_execution(TENANT, KEY)
    assert current is not None and current.phase is phase


@pytest.mark.parametrize(
    "field",
    [
        "tenant_id",
        "key",
        "cart_id",
        "operation_type",
        "payment_attempt_id",
    ],
)
def test_inconsistent_execution_identity_fails_closed(
    stores: CheckoutStores, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    execution, now = _claim(stores)
    returned = {
        "tenant_id": replace(execution, tenant_id="tenant_other"),
        "key": replace(execution, key="key_other"),
        "cart_id": replace(execution, cart_id="cart_other"),
        "operation_type": replace(execution, operation_type="purchase"),
        "payment_attempt_id": replace(execution, payment_attempt_id="payment_already_linked"),
    }[field]
    monkeypatch.setattr(stores.executions, "get_execution", lambda *_: returned)

    def unexpected_cancel(*args: object) -> bool:
        pytest.fail("Invalid identity must not reach cancellation")

    monkeypatch.setattr(stores.executions, "cancel_execution", unexpected_cancel)
    assert (
        stores.reconciler().reconcile_stale_checkout_claim(
            TENANT, CART_ID, now=now, execution_key=KEY
        )
        is False
    )
    _assert_processing(stores)


def test_inconsistent_execution_owner_cannot_pass_cancellation_cas(
    stores: CheckoutStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    execution, now = _claim(stores)
    returned = replace(execution, owner_token="claim_other")
    with monkeypatch.context() as patcher:
        patcher.setattr(stores.executions, "get_execution", lambda *_: returned)

        def unexpected_release(*args: object, **kwargs: object) -> bool:
            pytest.fail("A mismatched durable owner must not release or retire anything")

        patcher.setattr(stores.carts, "mark_active", unexpected_release)
        patcher.setattr(stores.executions, "finish_execution", unexpected_release)
        assert (
            stores.reconciler().reconcile_stale_checkout_claim(
                TENANT, CART_ID, now=now, execution_key=KEY
            )
            is False
        )
    assert stores.executions.get_execution(TENANT, KEY) == execution
    _assert_processing(stores)


@pytest.mark.parametrize("missing", ["key", "record", "store", "claim_id", "claim_time"])
def test_legacy_claim_without_execution_evidence_remains_closed(
    stores: CheckoutStores, missing: str
) -> None:
    execution, now = _claim(stores)
    reconciler = stores.reconciler()
    key: str | None = KEY
    if missing == "key":
        key = None
    elif missing == "record":
        key = "no_execution"
    elif missing == "store":
        reconciler._idempotency_store = None
    else:
        cart = stores.carts.get(TENANT, CART_ID)
        assert cart is not None
        stores.carts.save(
            TENANT,
            replace(
                cart,
                checkout_claim_id=None if missing == "claim_id" else OWNER,
                checkout_claimed_at=None if missing == "claim_time" else cart.checkout_claimed_at,
            ),
        )

    assert (
        reconciler.reconcile_stale_checkout_claim(TENANT, CART_ID, now=now, execution_key=key)
        is False
    )
    cart = stores.carts.get(TENANT, CART_ID)
    assert cart is not None and cart.status is CartStatus.PROCESSING
    assert stores.executions.get_execution(TENANT, KEY) == execution


def test_empty_payment_lookup_cannot_release_legacy_claim(stores: CheckoutStores) -> None:
    class EmptyLookupPaymentRepo(InMemoryPaymentRepository):
        def list_for_resource(
            self, tenant_id: str, resource_type: str, resource_id: str
        ) -> list[object]:
            return []

    _, now = _claim(stores)
    reconciler = PaymentReconciler(
        MockPaymentProvider(), EmptyLookupPaymentRepo(), cart_repo=stores.carts
    )
    assert reconciler.reconcile_stale_checkout_claim(TENANT, CART_ID, now=now) is False
    _assert_processing(stores)


def test_stale_claim_release_is_fenced_against_a_newer_checkout(
    stores: CheckoutStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, now = _claim(stores)
    release = stores.carts.mark_active

    def race(tenant_id: str, cart_id: str, expected_claim_id: str | None = None) -> bool:
        execution = stores.executions.get_execution(TENANT, KEY)
        assert execution is not None and execution.phase is ExecutionPhase.CANCELLED
        assert release(tenant_id, cart_id, expected_claim_id)
        assert stores.carts.claim_for_checkout(tenant_id, cart_id, "claim_newer", now=now)
        return release(tenant_id, cart_id, expected_claim_id)

    monkeypatch.setattr(stores.carts, "mark_active", race)
    assert (
        stores.reconciler().reconcile_stale_checkout_claim(
            TENANT, CART_ID, now=now, execution_key=KEY
        )
        is False
    )
    _assert_processing(stores, "claim_newer")
    retired = stores.executions.get_execution(TENANT, KEY)
    assert retired is not None and retired.phase is ExecutionPhase.FINISHED


@pytest.mark.parametrize("release_lands", [False, True])
def test_recovery_rereads_exact_owner_before_retirement(
    stores: CheckoutStores, monkeypatch: pytest.MonkeyPatch, release_lands: bool
) -> None:
    _, now = _claim(stores)
    release = stores.carts.mark_active

    def race(tenant_id: str, cart_id: str, expected_claim_id: str | None = None) -> bool:
        if release_lands:
            assert release(tenant_id, cart_id, expected_claim_id)
            assert stores.carts.claim_for_checkout(tenant_id, cart_id, OWNER, now=now)
        return release_lands

    with monkeypatch.context() as patcher:
        patcher.setattr(stores.carts, "mark_active", race)
        assert (
            stores.reconciler().reconcile_stale_checkout_claim(
                TENANT, CART_ID, now=now, execution_key=KEY
            )
            is release_lands
        )
    _assert_processing(stores)
    cancelled = stores.executions.get_execution(TENANT, KEY)
    assert cancelled is not None and cancelled.phase is ExecutionPhase.CANCELLED
    assert stores.executions.mark_execution_effects(TENANT, KEY, OWNER) is False
    assert stores.reconciler().reconcile_stale_checkout_claim(
        TENANT, CART_ID, now=now, execution_key=KEY
    )
    retired = stores.executions.get_execution(TENANT, KEY)
    assert retired is not None and retired.phase is ExecutionPhase.FINISHED


def test_original_effects_transition_wins_before_recovery_cas(
    stores: CheckoutStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, now = _claim(stores)
    cancel = stores.executions.cancel_execution

    def race(tenant_id: str, key: str, owner_token: str) -> bool:
        assert stores.executions.mark_execution_effects(tenant_id, key, owner_token)
        return cancel(tenant_id, key, owner_token)

    monkeypatch.setattr(stores.executions, "cancel_execution", race)
    assert (
        stores.reconciler().reconcile_stale_checkout_claim(
            TENANT, CART_ID, now=now, execution_key=KEY
        )
        is False
    )
    _assert_processing(stores)


def test_two_recovery_workers_have_one_winner(
    stores: CheckoutStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, now = _claim(stores)
    barrier = Barrier(2)
    replicas = [stores.replica(), stores.replica()]
    with monkeypatch.context() as patcher:
        for store in {id(executions): executions for _, executions in replicas}.values():
            get_execution = store.get_execution

            def synchronized_get(
                tenant_id: str,
                key: str,
                original: Callable[[str, str], ExecutionOwnership | None] = get_execution,
            ) -> ExecutionOwnership | None:
                snapshot = original(tenant_id, key)
                barrier.wait(timeout=10)
                return snapshot

            patcher.setattr(store, "get_execution", synchronized_get)

        def recover(index: int) -> bool:
            carts, executions = replicas[index]
            return PaymentReconciler(
                MockPaymentProvider(),
                InMemoryPaymentRepository(),
                cart_repo=carts,
                idempotency_store=executions,
            ).reconcile_stale_checkout_claim(TENANT, CART_ID, now=now, execution_key=KEY)

        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(recover, range(2))) == [False, True]


@pytest.mark.parametrize("failure_at", ["get", "cancel", "release"])
def test_storage_failure_keeps_cart_processing(
    stores: CheckoutStores, monkeypatch: pytest.MonkeyPatch, failure_at: str
) -> None:
    _, now = _claim(stores)

    def unavailable(*args: object, **kwargs: object) -> bool:
        raise DependencyUnavailableError("F65 injected store failure")

    if failure_at == "release":
        monkeypatch.setattr(stores.carts, "mark_active", unavailable)
    else:
        monkeypatch.setattr(
            stores.executions,
            "get_execution" if failure_at == "get" else "cancel_execution",
            unavailable,
        )
    with pytest.raises(DependencyUnavailableError):
        stores.reconciler().reconcile_stale_checkout_claim(
            TENANT, CART_ID, now=now, execution_key=KEY
        )
    _assert_processing(stores)
    if failure_at == "release":
        assert stores.executions.mark_execution_effects(TENANT, KEY, OWNER) is False


def test_cancelled_claim_retries_release_after_store_failure(
    stores: CheckoutStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, now = _claim(stores)

    def unavailable(*args: object, **kwargs: object) -> bool:
        raise DependencyUnavailableError("F65 interruption after cancellation")

    with monkeypatch.context() as patcher:
        patcher.setattr(stores.carts, "mark_active", unavailable)
        with pytest.raises(DependencyUnavailableError):
            stores.reconciler().reconcile_stale_checkout_claim(
                TENANT, CART_ID, now=now, execution_key=KEY
            )
    _assert_processing(stores)
    carts, executions = stores.replica()
    cancelled = executions.get_execution(TENANT, KEY)
    assert cancelled is not None and cancelled.phase is ExecutionPhase.CANCELLED
    cart = carts.get(TENANT, CART_ID)
    assert cart is not None
    carts.save(TENANT, replace(cart, checkout_claimed_at=cancelled.updated_at - timedelta(hours=1)))
    # Retry immediately after cancellation; the cart is stale even though the CAS is fresh.
    assert PaymentReconciler(
        MockPaymentProvider(),
        InMemoryPaymentRepository(),
        cart_repo=carts,
        idempotency_store=executions,
    ).reconcile_stale_checkout_claim(
        TENANT, CART_ID, now=cancelled.updated_at + timedelta(seconds=1), execution_key=KEY
    )
    assert executions.mark_execution_effects(TENANT, KEY, OWNER) is False
    retired = executions.get_execution(TENANT, KEY)
    assert retired is not None and retired.phase is ExecutionPhase.FINISHED


def test_cancelled_owner_is_retired_if_cart_release_already_committed(
    stores: CheckoutStores,
) -> None:
    _, now = _claim(stores)
    assert stores.executions.cancel_execution(TENANT, KEY, OWNER)
    assert stores.carts.mark_active(TENANT, CART_ID, expected_claim_id=OWNER)
    assert (
        stores.reconciler().reconcile_stale_checkout_claim(
            TENANT, CART_ID, now=now, execution_key=KEY
        )
        is False
    )
    retired = stores.executions.get_execution(TENANT, KEY)
    assert retired is not None and retired.phase is ExecutionPhase.FINISHED


def test_retirement_store_failure_is_retryable_after_release(
    stores: CheckoutStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, now = _claim(stores)

    def unavailable(*args: object) -> bool:
        raise DependencyUnavailableError("F65 interruption before retirement")

    with monkeypatch.context() as patcher:
        patcher.setattr(stores.executions, "finish_execution", unavailable)
        with pytest.raises(DependencyUnavailableError):
            stores.reconciler().reconcile_stale_checkout_claim(
                TENANT, CART_ID, now=now, execution_key=KEY
            )
    cart = stores.carts.get(TENANT, CART_ID)
    assert cart is not None and cart.status is CartStatus.ACTIVE
    assert stores.executions.mark_execution_effects(TENANT, KEY, OWNER) is False
    assert (
        stores.reconciler().reconcile_stale_checkout_claim(
            TENANT, CART_ID, now=now, execution_key=KEY
        )
        is False
    )
    retired = stores.executions.get_execution(TENANT, KEY)
    assert retired is not None and retired.phase is ExecutionPhase.FINISHED


def test_cancelled_old_owner_cannot_release_new_cart_claim(stores: CheckoutStores) -> None:
    _, now = _claim(stores)
    assert stores.executions.cancel_execution(TENANT, KEY, OWNER)
    assert stores.carts.mark_active(TENANT, CART_ID, expected_claim_id=OWNER)
    assert stores.carts.claim_for_checkout(
        TENANT, CART_ID, "claim_newer", now=now - timedelta(hours=1)
    )
    assert (
        stores.reconciler().reconcile_stale_checkout_claim(
            TENANT, CART_ID, now=now, execution_key=KEY
        )
        is False
    )
    _assert_processing(stores, "claim_newer")


@pytest.mark.parametrize("tenant,cart_id", [("tenant_other", CART_ID), (TENANT, "cart_other")])
def test_recovery_is_tenant_and_cart_scoped(
    stores: CheckoutStores, tenant: str, cart_id: str
) -> None:
    execution, now = _claim(stores)
    assert (
        stores.reconciler().reconcile_stale_checkout_claim(
            tenant, cart_id, now=now, execution_key=KEY
        )
        is False
    )
    _assert_processing(stores)
    assert stores.executions.get_execution(TENANT, KEY) == execution


@pytest.mark.parametrize("ttl", [-1.0, float("nan"), float("inf")])
def test_invalid_recovery_ttl_fails_closed(stores: CheckoutStores, ttl: float) -> None:
    _, now = _claim(stores)
    assert (
        stores.reconciler().reconcile_stale_checkout_claim(
            TENANT, CART_ID, ttl_seconds=ttl, now=now, execution_key=KEY
        )
        is False
    )
    _assert_processing(stores)


def test_mark_checked_out_requires_current_owner(stores: CheckoutStores) -> None:
    _, now = _claim(stores)
    assert stores.carts.mark_active(TENANT, CART_ID, expected_claim_id=OWNER)
    assert stores.carts.claim_for_checkout(TENANT, CART_ID, "claim_newer", now=now)
    for tenant, cart_id, owner in [
        (TENANT, CART_ID, OWNER),
        ("tenant_other", CART_ID, "claim_newer"),
        (TENANT, "cart_other", "claim_newer"),
        (TENANT, CART_ID, ""),
        (TENANT, CART_ID, " "),
    ]:
        assert stores.carts.mark_checked_out(tenant, cart_id, owner) is False
    _assert_processing(stores, "claim_newer")
    assert stores.carts.mark_checked_out(TENANT, CART_ID, "claim_newer")
    assert stores.carts.mark_checked_out(TENANT, CART_ID, "claim_newer") is False
    current = stores.carts.get(TENANT, CART_ID)
    assert current is not None
    assert current.status is CartStatus.CHECKED_OUT
    assert current.checkout_claim_id is None
    assert current.checkout_claimed_at is None


def test_mark_checked_out_cannot_complete_an_unclaimed_cart(stores: CheckoutStores) -> None:
    stores.carts.save(TENANT, Cart(CART_ID, TENANT, "principal_1", "agent_1"))
    assert stores.carts.mark_checked_out(TENANT, CART_ID, OWNER) is False


def _settlement(
    stores: CheckoutStores, terminal: PaymentStatus
) -> tuple[PaymentReconciler, PaymentAttempt, list[Order]]:
    _claim(stores)
    cart = stores.carts.get(TENANT, CART_ID)
    assert cart is not None
    stores.carts.save(
        TENANT,
        replace(cart, merchant_id="merchant_1", items=(CartItem("variant_1", 2),)),
    )
    assert stores.executions.mark_execution_effects(TENANT, KEY, OWNER)
    assert stores.executions.mark_execution_dispatch(TENANT, KEY, OWNER)
    assert stores.executions.bind_execution_payment(TENANT, KEY, OWNER, "payment_1")
    stores.executions.save(
        TENANT,
        IdempotencyRecord(
            key=KEY,
            tenant_id=TENANT,
            operation_type="cart_checkout",
            request_hash="fingerprint_checkout",
            result_data={"cart_id": CART_ID, "payment_id": "payment_1", "status": "EXECUTING"},
        ),
        owner_token=OWNER,
    )
    attempt = PaymentAttempt(
        "payment_1", "intent_1", TENANT, Money(200, "USD"), terminal, KEY, "mock"
    )
    orders = [
        Order(
            order_id="order_1",
            tenant_id=TENANT,
            merchant_id="merchant_1",
            buyer_id="principal_1",
            agent_id="agent_1",
            variant_id="variant_1",
            quantity=2,
            total_amount=attempt.amount,
            payment_attempt_id=attempt.attempt_id,
            status=OrderStatus.CANCELLED
            if terminal is PaymentStatus.FAILED
            else OrderStatus.CONFIRMED,
        )
    ]
    return stores.reconciler(), attempt, orders


@pytest.mark.parametrize(
    "terminal", [PaymentStatus.CAPTURED, PaymentStatus.AUTHORIZED, PaymentStatus.FAILED]
)
def test_terminal_settlement_transitions_only_its_linked_cart(
    stores: CheckoutStores, terminal: PaymentStatus
) -> None:
    reconciler, attempt, orders = _settlement(stores, terminal)
    reconciler._settle_order_group(attempt, orders, "f65_test")
    cart = stores.carts.get(TENANT, CART_ID)
    assert cart is not None
    assert cart.status is (
        CartStatus.ACTIVE if terminal is PaymentStatus.FAILED else CartStatus.CHECKED_OUT
    )
    assert cart.checkout_claim_id is None
    assert cart.checkout_claimed_at is None


@pytest.mark.parametrize("terminal", [PaymentStatus.CAPTURED, PaymentStatus.FAILED])
def test_terminal_settlement_preserves_newer_claim(
    stores: CheckoutStores, terminal: PaymentStatus
) -> None:
    reconciler, attempt, orders = _settlement(stores, terminal)
    assert stores.carts.mark_active(TENANT, CART_ID, expected_claim_id=OWNER)
    assert stores.carts.claim_for_checkout(TENANT, CART_ID, "claim_newer")
    reconciler._settle_order_group(attempt, orders, "f65_test")
    _assert_processing(stores, "claim_newer")


@pytest.mark.parametrize("terminal", [PaymentStatus.CAPTURED, PaymentStatus.FAILED])
def test_terminal_settlement_cart_update_is_atomic(
    stores: CheckoutStores, monkeypatch: pytest.MonkeyPatch, terminal: PaymentStatus
) -> None:
    reconciler, attempt, orders = _settlement(stores, terminal)
    complete = stores.carts.mark_checked_out
    release = stores.carts.mark_active

    def race(tenant_id: str, cart_id: str, expected_claim_id: str | None = None) -> bool:
        assert release(tenant_id, cart_id, expected_claim_id=OWNER)
        assert stores.carts.claim_for_checkout(tenant_id, cart_id, "claim_newer")
        if terminal is PaymentStatus.FAILED:
            return release(tenant_id, cart_id, expected_claim_id=expected_claim_id)
        assert expected_claim_id is not None
        return complete(tenant_id, cart_id, expected_claim_id=expected_claim_id)

    monkeypatch.setattr(
        stores.carts,
        "mark_active" if terminal is PaymentStatus.FAILED else "mark_checked_out",
        race,
    )
    reconciler._settle_order_group(attempt, orders, "f65_test")
    _assert_processing(stores, "claim_newer")


@pytest.mark.parametrize("evidence", ["missing", "payment", "owner", "cart", "phase"])
def test_terminal_settlement_requires_exact_execution_correlation(
    stores: CheckoutStores, monkeypatch: pytest.MonkeyPatch, evidence: str
) -> None:
    reconciler, attempt, orders = _settlement(stores, PaymentStatus.CAPTURED)
    execution = stores.executions.get_execution(TENANT, KEY)
    assert execution is not None
    returned = {
        "missing": None,
        "payment": replace(execution, payment_attempt_id="another_payment"),
        "owner": replace(execution, owner_token="another_owner"),
        "cart": replace(execution, cart_id="another_cart"),
        "phase": replace(execution, phase=ExecutionPhase.EFFECTS_STARTED),
    }[evidence]
    monkeypatch.setattr(stores.executions, "get_execution", lambda *_: returned)
    # Only inspect the cart fence here; malformed store reads cannot authorize result writes.
    monkeypatch.setattr(stores.executions, "save", lambda *args, **kwargs: None)
    reconciler._settle_order_group(attempt, orders, "f65_test")
    _assert_processing(stores)


@pytest.mark.parametrize("incomplete", ["empty", "pending", "wrong_payment", "wrong_tenant"])
def test_terminal_settlement_does_not_complete_incomplete_order_group(
    stores: CheckoutStores, incomplete: str
) -> None:
    reconciler, attempt, orders = _settlement(stores, PaymentStatus.CAPTURED)
    if incomplete == "empty":
        orders = []
    elif incomplete == "pending":
        orders = [replace(orders[0], status=OrderStatus.PENDING_PAYMENT)]
    elif incomplete == "wrong_payment":
        orders = [replace(orders[0], payment_attempt_id="payment_other")]
    else:
        orders = [replace(orders[0], tenant_id="tenant_other")]
    reconciler._settle_order_group(attempt, orders, "f65_test")
    _assert_processing(stores)
