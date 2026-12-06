"""Property 18: Checkout claims are mutually exclusive.

# Feature: production-readiness-gap-closure, Property 18: Checkout claims are mutually exclusive
Validates: Requirements 13.3
"""

from __future__ import annotations

import tempfile
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

import agentpay.infrastructure.database.models  # noqa: F401
from agentpay.adapters.in_memory.audit_ledger import InMemoryAuditLedger
from agentpay.adapters.in_memory.identity_repository import (
    InMemoryAgentPermissionsRepository,
    InMemoryAgentRepository,
    InMemoryCredentialRepository,
    InMemoryTenantRepository,
)
from agentpay.adapters.in_memory.payment_repository import InMemoryIdempotencyStore
from agentpay.adapters.mock.mock_payment_provider import MockPaymentProvider
from agentpay.api.app import AgentPayApiApp
from agentpay.application.services.identity_service import AgentAuthorizationService
from agentpay.application.use_cases.purchase_flow import PurchaseOrchestrator
from agentpay.domain.cart import Cart, CartItem
from agentpay.domain.commerce import Inventory, Merchant, MerchantStatus, Product, ProductVariant
from agentpay.domain.identity import (
    Agent,
    AgentPermissions,
    AgentStatus,
    Credential,
    CredentialStatus,
    CredentialType,
    Tenant,
    TenantStatus,
)
from agentpay.domain.money import Money
from agentpay.domain.policy import SpendingLimits
from agentpay.infrastructure.database.base import Base
from agentpay.infrastructure.database.repositories.cart_repository import SqlAlchemyCartRepository
from agentpay.infrastructure.database.repositories.commerce_repository import (
    SqlAlchemyInventoryRepository,
    SqlAlchemyMerchantRepository,
    SqlAlchemyProductRepository,
    SqlAlchemyVariantRepository,
)
from agentpay.infrastructure.database.repositories.order_repository import SqlAlchemyOrderRepository
from agentpay.infrastructure.database.repositories.payment_repository import (
    SqlAlchemyIdempotencyStore,
    SqlAlchemyPaymentRepository,
)


@given(
    num_contenders=st.integers(min_value=2, max_value=8),
)
@settings(max_examples=100, deadline=None)
def test_property_18_checkout_claims_are_mutually_exclusive(num_contenders: int) -> None:
    # Feature: production-readiness-gap-closure, Property 18: Checkout claims are mutually exclusive
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_dir:
        db_file = Path(tmp_dir) / f"checkout_test_{uuid.uuid4().hex}.db"
        engine = create_engine(
            f"sqlite:///{db_file}",
            echo=False,
            connect_args={"timeout": 30.0},
        )
        with engine.connect() as conn:
            conn.execute(text("PRAGMA journal_mode=WAL;"))
            conn.execute(text("PRAGMA busy_timeout=5000;"))
            conn.commit()

        Base.metadata.create_all(bind=engine)
        session_factory: sessionmaker[Session] = sessionmaker(
            bind=engine, autoflush=False, expire_on_commit=False
        )

        tenant_id = f"tenant_{uuid.uuid4().hex[:8]}"
        agent_id = f"agent_{uuid.uuid4().hex[:8]}"
        principal_id = f"user_{uuid.uuid4().hex[:8]}"
        cart_id = f"cart_{uuid.uuid4().hex[:8]}"
        merchant_id = f"merch_{uuid.uuid4().hex[:8]}"
        product_id = f"prod_{uuid.uuid4().hex[:8]}"
        variant_id = f"var_{uuid.uuid4().hex[:8]}"

        # Seed shared repositories
        cart_repo = SqlAlchemyCartRepository(session_factory)
        merchant_repo = SqlAlchemyMerchantRepository(session_factory)
        product_repo = SqlAlchemyProductRepository(session_factory)
        variant_repo = SqlAlchemyVariantRepository(session_factory)
        inventory_repo = SqlAlchemyInventoryRepository(session_factory)
        order_repo = SqlAlchemyOrderRepository(session_factory)
        payment_repo = SqlAlchemyPaymentRepository(session_factory)

        merchant = Merchant(
            merchant_id=merchant_id, tenant_id=tenant_id, name="Store", status=MerchantStatus.ACTIVE
        )
        merchant_repo.save(tenant_id, merchant)

        product = Product(
            product_id=product_id,
            tenant_id=tenant_id,
            merchant_id=merchant_id,
            name="Item",
            category="General",
            description="Test Item",
        )
        product_repo.save(tenant_id, product)

        variant = ProductVariant(
            variant_id=variant_id,
            product_id=product_id,
            sku="SKU-1",
            name="Default Variant",
            price=Money(1000, "INR"),
        )
        variant_repo.save(tenant_id, variant)

        inventory = Inventory(
            variant_id=variant_id,
            tenant_id=tenant_id,
            available=100,
            reserved=0,
        )
        inventory_repo.save(tenant_id, inventory)

        cart = Cart(
            cart_id=cart_id,
            tenant_id=tenant_id,
            principal_id=principal_id,
            agent_id=agent_id,
            items=(CartItem(variant_id=variant_id, quantity=1),),
        )
        cart_repo.save(tenant_id, cart)

        tenant_repo = InMemoryTenantRepository()
        tenant_repo.save(
            Tenant(tenant_id=tenant_id, name="Test Tenant", status=TenantStatus.ACTIVE)
        )

        agent_repo = InMemoryAgentRepository()
        agent_repo.save(
            tenant_id,
            Agent(
                agent_id=agent_id,
                tenant_id=tenant_id,
                principal_id=principal_id,
                issuer="test",
                capabilities=("checkout.prepare", "payment.request", "catalog.search", "commerce"),
                scopes=(
                    "agent:read",
                    "agent:act",
                    "commerce:buy",
                    "commerce:write",
                    "action:request",
                ),
                created_at=datetime.now(UTC),
                expires_at=datetime.now(UTC).replace(year=2030),
                status=AgentStatus.ACTIVE,
            ),
        )

        perms_repo = InMemoryAgentPermissionsRepository()
        perms_repo.save(
            tenant_id,
            AgentPermissions(
                tenant_id=tenant_id,
                agent_id=agent_id,
                capabilities=("checkout.prepare", "payment.request", "catalog.search", "commerce"),
                limits=SpendingLimits(
                    per_transaction_minor=10_000_000,
                    daily_minor=100_000_000,
                    requires_approval_above_minor=10_000_000,
                ),
            ),
        )

        credential_repo = InMemoryCredentialRepository()
        raw_secret = f"secret_{uuid.uuid4().hex}"
        secret_hash = Credential.hash_secret(raw_secret)
        credential_repo.save(
            tenant_id,
            Credential(
                credential_id=f"cred_{uuid.uuid4().hex}",
                tenant_id=tenant_id,
                principal_id=agent_id,
                credential_type=CredentialType.API_KEY,
                secret_hash=secret_hash,
                scopes=(
                    "agent:read",
                    "agent:act",
                    "commerce:buy",
                    "commerce:write",
                    "action:request",
                ),
                expires_at=datetime.now(UTC).replace(year=2030),
                status=CredentialStatus.ACTIVE,
            ),
        )

        payment_provider = MockPaymentProvider()

        auth_service = AgentAuthorizationService(agent_repo=agent_repo, permissions_repo=perms_repo)

        orch1 = PurchaseOrchestrator(
            tenant_repo=tenant_repo,
            agent_repo=agent_repo,
            permissions_repo=perms_repo,
            merchant_repo=merchant_repo,
            product_repo=product_repo,
            variant_repo=variant_repo,
            inventory_repo=inventory_repo,
            cart_repo=cart_repo,
            order_repo=order_repo,
            payment_repo=payment_repo,
            payment_provider=payment_provider,
            idempotency_store=SqlAlchemyIdempotencyStore(session_factory),
            audit_ledger=InMemoryAuditLedger(),
            auth_service=auth_service,
        )
        orch2 = PurchaseOrchestrator(
            tenant_repo=tenant_repo,
            agent_repo=agent_repo,
            permissions_repo=perms_repo,
            merchant_repo=merchant_repo,
            product_repo=product_repo,
            variant_repo=variant_repo,
            inventory_repo=inventory_repo,
            cart_repo=cart_repo,
            order_repo=order_repo,
            payment_repo=payment_repo,
            payment_provider=payment_provider,
            idempotency_store=SqlAlchemyIdempotencyStore(session_factory),
            audit_ledger=InMemoryAuditLedger(),
            auth_service=auth_service,
        )

        app1 = AgentPayApiApp(
            orchestrator=orch1,
            credential_repo=credential_repo,
            idempotency_store=InMemoryIdempotencyStore(),
        )
        app2 = AgentPayApiApp(
            orchestrator=orch2,
            credential_repo=credential_repo,
            idempotency_store=InMemoryIdempotencyStore(),
        )

        barrier = threading.Barrier(num_contenders)
        results: list[tuple[int, dict[str, Any]]] = []
        lock = threading.Lock()

        def _worker(thread_idx: int) -> None:
            target_app = app1 if (thread_idx % 2 == 0) else app2
            req_headers = {
                "authorization": f"Bearer {raw_secret}",
                "x-tenant-id": tenant_id,
                "content-type": "application/json",
            }
            req_body = {
                "cart_id": cart_id,
                "currency": "INR",
                "amount_minor": 1000,
            }
            # Wait for all contenders to align at the barrier
            barrier.wait()
            status, body = target_app.handle_request(
                "POST",
                "/api/v1/agent/checkout",
                headers=req_headers,
                body=req_body,
            )
            with lock:
                results.append((status, body))

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(num_contenders)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        successes = [r for r in results if r[0] == 200]
        conflicts = [r for r in results if r[0] == 409]

        # Exactly one request SHALL reach payment creation and succeed
        assert len(successes) == 1, f"Expected exactly 1 success, got {len(successes)}: {results}"
        # Every other request SHALL receive 409 CHECKOUT_IN_PROGRESS
        assert len(conflicts) == num_contenders - 1, (
            f"Expected {num_contenders - 1} 409 conflicts, got {len(conflicts)}: {results}"
        )
        for _, conflict_body in conflicts:
            assert conflict_body.get("error", {}).get("code") == "CHECKOUT_IN_PROGRESS"

        # Payment provider SHALL have recorded exactly one payment
        assert len(payment_provider._attempts) == 1

        engine.dispose()
