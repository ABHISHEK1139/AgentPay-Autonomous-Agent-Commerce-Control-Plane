"""Both worker runtimes recover only durably untouched checkouts (ADR-0033)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from importlib import import_module
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from agentpay.adapters.in_memory.commerce_repository import InMemoryCartRepository
from agentpay.adapters.in_memory.payment_repository import (
    InMemoryIdempotencyStore,
    InMemoryPaymentRepository,
)
from agentpay.application.ports.commerce_port import CartRepository
from agentpay.application.ports.payment_port import IdempotencyStore
from agentpay.application.services.reconciliation_service import PaymentReconciler
from agentpay.config.config import AppConfig, ConfigValidationError
from agentpay.domain.cart import Cart, CartStatus
from agentpay.domain.execution_ownership import ExecutionPhase
from agentpay.infrastructure.database.models import Base
from agentpay.infrastructure.database.repositories.cart_repository import SqlAlchemyCartRepository
from agentpay.infrastructure.database.repositories.payment_repository import (
    SqlAlchemyIdempotencyStore,
)

NOW = datetime.now(UTC)


@pytest.mark.parametrize("runtime", ["agentpay.workers.worker", "agentpay_worker.worker"])
@pytest.mark.parametrize("adapter", ["memory", "sql"])
def test_worker_sweep_recovers_only_untouched_cart_and_fences_old_handler(
    runtime: str, adapter: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[5] / "apps/worker/src"))
    module = import_module(runtime)
    old = NOW - timedelta(hours=1)
    clock = Mock(wraps=datetime)
    clock.now.return_value = old
    monkeypatch.setattr("agentpay.domain.execution_ownership.datetime", clock)
    engine = create_engine(f"sqlite:///{tmp_path / 'checkout-sweep.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine)
    carts: CartRepository = (
        SqlAlchemyCartRepository(factory) if adapter == "sql" else InMemoryCartRepository()
    )
    store: IdempotencyStore = (
        SqlAlchemyIdempotencyStore(factory) if adapter == "sql" else InMemoryIdempotencyStore()
    )
    try:
        for name in ("untouched", "effects", "dispatch", "legacy", "fresh"):
            claimed = NOW if name == "fresh" else old
            carts.save(
                "tenant-a",
                Cart(name, "tenant-a", "buyer", "agent", created_at=old, updated_at=old),
            )
            assert carts.claim_for_checkout("tenant-a", name, f"owner-{name}", now=claimed)
            if name == "legacy":
                continue
            clock.now.return_value = claimed
            assert store.acquire_execution(
                "tenant-a", name, "cart_checkout", f"hash-{name}", f"owner-{name}", cart_id=name
            )
            if name in ("effects", "dispatch"):
                assert store.mark_execution_effects("tenant-a", name, f"owner-{name}")
            if name == "dispatch":
                assert store.mark_execution_dispatch("tenant-a", name, f"owner-{name}")
        clock.now.return_value = NOW
        monkeypatch.setattr(module, "datetime", clock)
        provider = Mock()
        reconciler = PaymentReconciler(
            provider, InMemoryPaymentRepository(), cart_repo=carts, idempotency_store=store
        )
        worker = module.BackgroundWorker(
            payment_reconciler=reconciler,
            idempotency_store=store,
            checkout_claim_ttl_seconds=300,
        )
        assert worker.run_once()["recovered_checkouts"] == 1
        cart = carts.get("tenant-a", "untouched")
        assert cart is not None and cart.status is CartStatus.ACTIVE
        assert not store.mark_execution_effects("tenant-a", "untouched", "owner-untouched")
        execution = store.get_execution("tenant-a", "untouched")
        assert execution is not None and execution.phase in (
            ExecutionPhase.CANCELLED,
            ExecutionPhase.FINISHED,
        )
        for name in ("effects", "dispatch", "legacy", "fresh"):
            cart = carts.get("tenant-a", name)
            assert cart is not None and cart.status is CartStatus.PROCESSING
        assert worker.run_once()["recovered_checkouts"] == 0
        assert provider.mock_calls == []
    finally:
        engine.dispose()


@pytest.mark.parametrize("value", [True, 0, -1, float("nan"), float("inf")])
def test_checkout_recovery_configuration_requires_positive_finite_ttl(value: float) -> None:
    with pytest.raises(ConfigValidationError, match="CHECKOUT_CLAIM_TTL"):
        AppConfig(checkout_claim_ttl_seconds=value)
