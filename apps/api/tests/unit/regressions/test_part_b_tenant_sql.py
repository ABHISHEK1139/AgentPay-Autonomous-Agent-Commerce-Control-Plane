"""Part B tenant isolation probes against local in-memory SQLite only."""

from __future__ import annotations

from contextlib import suppress
from dataclasses import replace
from typing import Any

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from agentpay.domain.commerce import Inventory
from agentpay.domain.errors import (
    CrossTenantAccessError,
    InsufficientInventoryError,
    InvalidCommerceError,
)
from agentpay.domain.payments import ProviderTransactionMapping
from agentpay.infrastructure.database.base import Base
from agentpay.infrastructure.database.repositories.commerce_repository import (
    SqlAlchemyInventoryRepository,
)
from agentpay.infrastructure.database.repositories.provider_mapping_repository import (
    SqlAlchemyProviderTransactionMappingRepository,
)


def test_mapping_id_collision_cannot_move_another_tenants_record() -> None:
    """An ID owned by tenant A cannot be reassigned by a tenant B save."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    repo = SqlAlchemyProviderTransactionMappingRepository(sessionmaker(bind=engine))
    original = ProviderTransactionMapping(
        mapping_id="mapping_part_b_collision",
        tenant_id="tenant_a",
        attempt_id="attempt_a",
        provider="mock",
        provider_payment_id="provider_payment_a",
    )
    repo.save(original)
    # Either explicit rejection or an insert rejected by the primary key is safe.
    with suppress(CrossTenantAccessError, IntegrityError):
        repo.save(
            replace(
                original,
                tenant_id="tenant_b",
                attempt_id="attempt_b",
                provider_payment_id="provider_payment_b",
            )
        )
    persisted = repo.find_by_attempt_id("tenant_a", "attempt_a")
    assert persisted == original, "Unscoped save reassigned tenant A's existing mapping to tenant B"
    assert repo.find_by_attempt_id("tenant_b", "attempt_b") is None
    engine.dispose()


def test_same_tenant_mapping_update_is_scoped_and_preserves_routing() -> None:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    repo = SqlAlchemyProviderTransactionMappingRepository(sessionmaker(bind=engine))
    original = ProviderTransactionMapping(
        mapping_id="mapping_part_b_update",
        tenant_id="tenant_a",
        attempt_id="attempt_a",
        provider="mock",
        provider_payment_id="provider_payment_a",
    )
    repo.save(original)
    updates: list[str] = []

    def record_statement(
        _connection: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        if statement.lstrip().upper().startswith("UPDATE PROVIDER_TRANSACTION_MAPPINGS "):
            updates.append(statement)

    event.listen(engine, "before_cursor_execute", record_statement)
    updated = replace(original, order_id="order_a")
    try:
        repo.save(updated)
    finally:
        event.remove(engine, "before_cursor_execute", record_statement)
    assert updates and all("tenant_id" in sql.partition("WHERE")[2] for sql in updates)
    assert repo.find_by_attempt_id("tenant_a", "attempt_a") == updated
    assert repo.find_by_attempt_id("tenant_b", "attempt_a") is None
    assert repo.find_by_provider_transaction("mock", "provider_payment_a") == updated
    engine.dispose()


def test_inventory_release_cannot_update_another_tenants_record() -> None:
    """A tenant-scoped lookup must reject another tenant's globally unique variant ID."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    repo = SqlAlchemyInventoryRepository(sessionmaker(bind=engine))
    repo.save(
        "tenant_a", Inventory(variant_id="variant_a", tenant_id="tenant_a", available=2, reserved=1)
    )
    updates: list[str] = []

    def record_statement(
        _connection: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        if statement.lstrip().upper().startswith("UPDATE INVENTORY "):
            updates.append(statement)

    event.listen(engine, "before_cursor_execute", record_statement)
    try:
        with pytest.raises(InsufficientInventoryError):
            repo.release("tenant_b", "variant_a", 1)
    finally:
        event.remove(engine, "before_cursor_execute", record_statement)
    assert updates == [], "A denied tenant must not issue a state-changing inventory UPDATE"
    unchanged = repo.get("tenant_a", "variant_a")
    assert unchanged is not None and unchanged.reserved == 1
    engine.dispose()


@pytest.mark.parametrize("operation", ["release", "release_once"])
def test_sql_inventory_release_rejects_more_than_reserved(operation: str) -> None:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    repo = SqlAlchemyInventoryRepository(sessionmaker(bind=engine))
    repo.save(
        "tenant_a",
        Inventory(
            variant_id="variant_release_bound", tenant_id="tenant_a", available=2, reserved=1
        ),
    )

    with pytest.raises(InvalidCommerceError, match="only 1 units are reserved"):
        if operation == "release_once":
            repo.release_once("tenant_a", "variant_release_bound", 2, "operation_release_bound")
        else:
            repo.release("tenant_a", "variant_release_bound", 2)

    unchanged = repo.get("tenant_a", "variant_release_bound")
    assert unchanged is not None and unchanged.reserved == 1
    engine.dispose()


def test_scoped_inventory_lookup_and_release_cannot_touch_another_tenant() -> None:
    """Ordinary explicit tenant access remains isolated with globally unique IDs."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    repo = SqlAlchemyInventoryRepository(sessionmaker(bind=engine))
    original = Inventory(variant_id="variant_a", tenant_id="tenant_a", available=2, reserved=1)
    repo.save("tenant_a", original)
    assert repo.get("tenant_b", "variant_a") is None
    assert repo.get("tenant_a", "variant_a") == original
    engine.dispose()
