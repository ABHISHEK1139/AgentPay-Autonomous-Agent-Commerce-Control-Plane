"""Application Factory for AgentPay ASGI API (§8, §13, §49).

Provides a clean `create_app` factory for instantiating the full AgentPay
API application with either in-memory adapters (for fast hermetic testing and development)
or SQLAlchemy 2.0 relational database repositories (for persistent deployments).
"""

from __future__ import annotations

import logging
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

from agentpay.adapters.decision import JEVDecisionEngine
from agentpay.adapters.in_memory.acp_session_repository import (
    InMemoryAcpCheckoutSessionRepository,
)
from agentpay.adapters.in_memory.approval_repository import InMemoryApprovalRepository
from agentpay.adapters.in_memory.audit_ledger import InMemoryAuditLedger
from agentpay.adapters.in_memory.commerce_repository import (
    InMemoryCartRepository,
    InMemoryEvidenceRepository,
    InMemoryInventoryRepository,
    InMemoryMerchantRepository,
    InMemoryProductRepository,
    InMemoryVariantRepository,
)
from agentpay.adapters.in_memory.daily_spend_ledger import InMemoryDailySpendLedger
from agentpay.adapters.in_memory.emergency_pause_store import (
    InMemoryEmergencyPauseStore,
)
from agentpay.adapters.in_memory.identity_repository import (
    InMemoryAgentPermissionsRepository,
    InMemoryAgentRepository,
    InMemoryCredentialRepository,
    InMemoryTenantRepository,
)
from agentpay.adapters.in_memory.payment_repository import (
    InMemoryIdempotencyStore,
    InMemoryOrderRepository,
    InMemoryPaymentRepository,
    InMemoryProviderTransactionMappingRepository,
    InMemoryProviderWebhookEventRepository,
    InMemoryRefundRepository,
)
from agentpay.adapters.in_memory.rate_limiter import InMemoryRateLimiter
from agentpay.adapters.mock.mock_decision_engine import MockDecisionEngine
from agentpay.adapters.mock.mock_payment_provider import MockPaymentProvider
from agentpay.adapters.model_gateway import (
    ModelGateway,
    OpenAiCompatibleModelProvider,
    OpenRouterModelProvider,
    OrcaRouterModelProvider,
)
from agentpay.adapters.payments.stripe_test_mode_provider import StripeTestModeProvider
from agentpay.adapters.razorpay_payment_provider import InMemoryRazorpaySimulator
from agentpay.adapters.razorpay_sandbox_provider import RazorpaySandboxProvider
from agentpay.adapters.stripe_payment_provider import InMemoryStripeSimulator
from agentpay.api.app import AgentPayApiApp
from agentpay.application.ports.approval_port import DecisionEngine
from agentpay.application.ports.payment_port import PaymentProvider
from agentpay.application.ports.rate_limit_port import RateLimiter
from agentpay.application.ports.secret_port import SecretProvider
from agentpay.application.services.abuse_detector import AbuseDetector
from agentpay.application.services.approval_service import ApprovalService
from agentpay.application.services.identity_service import AgentAuthorizationService
from agentpay.application.services.readiness_service import ReadinessService
from agentpay.application.services.reconciliation_service import PaymentReconciler
from agentpay.application.use_cases.purchase_flow import PurchaseOrchestrator
from agentpay.config.config import (
    AppConfig,
    ConfigValidationError,
    DecisionEngineType,
    Environment,
    PaymentProviderType,
    is_placeholder_secret,
)
from agentpay.config.secrets import EnvSecretProvider, FileMountSecretProvider
from agentpay.domain.commerce import (
    Inventory,
    Merchant,
    MerchantStatus,
    Product,
    ProductVariant,
)
from agentpay.domain.identity import (
    Agent,
    AgentPermissions,
    AgentStatus,
    Credential,
    CredentialStatus,
    CredentialType,
    Tenant,
    TenantStatus,
    UserRole,
)
from agentpay.domain.money import Money
from agentpay.domain.policy import SpendingLimits
from agentpay.infrastructure.database.base import Base
from agentpay.infrastructure.database.repositories.acp_session_repository import (
    SqlAlchemyAcpCheckoutSessionRepository,
)
from agentpay.infrastructure.database.repositories.agent_repository import (
    SqlAlchemyAgentPermissionsRepository,
    SqlAlchemyAgentRepository,
)
from agentpay.infrastructure.database.repositories.approval_repository import (
    SqlAlchemyApprovalRepository,
)
from agentpay.infrastructure.database.repositories.audit_ledger import (
    SqlAlchemyAuditRepository,
)
from agentpay.infrastructure.database.repositories.cart_repository import (
    SqlAlchemyCartRepository,
)
from agentpay.infrastructure.database.repositories.commerce_repository import (
    SqlAlchemyEvidenceRepository,
    SqlAlchemyInventoryRepository,
    SqlAlchemyMerchantRepository,
    SqlAlchemyProductRepository,
    SqlAlchemyVariantRepository,
)
from agentpay.infrastructure.database.repositories.credential_repository import (
    SqlAlchemyCredentialRepository,
)
from agentpay.infrastructure.database.repositories.daily_spend_repository import (
    SqlAlchemyDailySpendLedger,
)
from agentpay.infrastructure.database.repositories.emergency_pause_repository import (
    SqlAlchemyEmergencyPauseRepository,
)
from agentpay.infrastructure.database.repositories.order_repository import (
    SqlAlchemyOrderRepository,
)
from agentpay.infrastructure.database.repositories.payment_repository import (
    SqlAlchemyIdempotencyStore,
    SqlAlchemyPaymentRepository,
    SqlAlchemyRefundRepository,
)
from agentpay.infrastructure.database.repositories.provider_mapping_repository import (
    SqlAlchemyProviderTransactionMappingRepository,
)
from agentpay.infrastructure.database.repositories.rate_limit_repository import (
    SqlAlchemyRateLimiter,
)
from agentpay.infrastructure.database.repositories.tenant_repository import (
    SqlAlchemyTenantRepository,
)
from agentpay.infrastructure.database.repositories.webhook_event_repository import (
    SqlAlchemyProviderWebhookEventRepository,
)
from agentpay.infrastructure.database.session import (
    create_database_engine,
    create_session_factory,
)
from agentpay.security.tokens import (
    DpopReplayRepository,
    DpopValidator,
    InMemoryDpopReplayRepository,
    IssuerConfig,
    JwksCache,
    JwtTokenValidator,
    SqlAlchemyDpopReplayRepository,
)

logger = logging.getLogger(__name__)


def seed_initial_demo_data(
    tenant_id: str,
    tenant_repo: Any,
    agent_repo: Any,
    perms_repo: Any,
    merchant_repo: Any,
    product_repo: Any,
    variant_repo: Any,
    inventory_repo: Any,
    credential_repo: Any,
) -> None:
    """Seed baseline tenant, agent, merchant, products, and credentials for development (§112)."""
    now = datetime.now(UTC)

    # 1. Tenant
    tenant_repo.save(
        Tenant(
            tenant_id=tenant_id,
            name="Acme Autonomous Commerce",
            status=TenantStatus.ACTIVE,
        )
    )

    # 2. Agent
    agent = Agent(
        agent_id="agent_01",
        tenant_id=tenant_id,
        principal_id="user_01",
        issuer="https://auth.agentpay.local",
        capabilities=("catalog.search", "cart.create", "payment.request", "checkout.prepare"),
        scopes=("commerce:read", "commerce:write"),
        created_at=now,
        expires_at=now + timedelta(days=365),
        status=AgentStatus.ACTIVE,
    )
    agent_repo.save(tenant_id, agent)

    # 3. Agent Permissions
    perms = AgentPermissions(
        agent_id="agent_01",
        tenant_id=tenant_id,
        capabilities=("catalog.search", "cart.create", "payment.request", "checkout.prepare"),
        limits=SpendingLimits(
            per_transaction_minor=2000000,  # ₹20,000 hard ceiling (§112 Scenario 3)
            daily_minor=5000000,  # ₹50,000 daily limit
            requires_approval_above_minor=200000,  # ₹2,000 autonomous threshold (§112 Scenario 2)
        ),
        allowed_categories=("electronics", "computers", "software", "accessories"),
        requires_approval_above_minor=200000,
    )
    perms_repo.save(tenant_id, perms)

    # 4. Merchant
    merchant = Merchant(
        merchant_id="merch_01",
        tenant_id=tenant_id,
        name="Official Enterprise Hardware",
        status=MerchantStatus.ACTIVE,
    )
    merchant_repo.save(tenant_id, merchant)

    # 5. Products & Variants
    p1 = Product(
        product_id="prod_01",
        tenant_id=tenant_id,
        merchant_id="merch_01",
        name="Pro Laptop",
        category="computers",
        description="High-performance autonomous developer workstation",
    )
    product_repo.save(tenant_id, p1)

    v1 = ProductVariant(
        variant_id="var_01",
        product_id="prod_01",
        sku="SKU-PRO-LAPTOP-16",
        name="16GB Unified Memory / 512GB SSD",
        price=Money(129900, "INR"),  # ₹1,299.00 (under ₹2,000 autonomous threshold)
    )
    variant_repo.save(tenant_id, v1)

    p2 = Product(
        product_id="prod_02",
        tenant_id=tenant_id,
        merchant_id="merch_01",
        name="Enterprise Server Rack",
        category="computers",
        description="Dual socket enterprise compute cluster node",
    )
    product_repo.save(tenant_id, p2)

    v2 = ProductVariant(
        variant_id="var_02",
        product_id="prod_02",
        sku="SKU-ENT-SERVER-02",
        name="64 Core / 256GB RAM",
        price=Money(500000, "INR"),  # ₹5,000.00 (triggers human approval)
    )
    variant_repo.save(tenant_id, v2)

    # 6. Inventory
    inventory_repo.save(
        tenant_id,
        Inventory(variant_id="var_01", tenant_id=tenant_id, available=50, reserved=0),
    )
    inventory_repo.save(
        tenant_id,
        Inventory(variant_id="var_02", tenant_id=tenant_id, available=10, reserved=0),
    )

    # 7. Credentials
    exp = datetime(2099, 1, 1, tzinfo=UTC)

    # Admin Bearer Token (matches web control center default)
    admin_token = "test_bearer_admin_token"  # noqa: S105
    credential_repo.save(
        tenant_id,
        Credential(
            credential_id="cred_admin_01",
            tenant_id=tenant_id,
            principal_id="usr_admin_01",
            credential_type=CredentialType.BEARER_TOKEN,
            secret_hash=Credential.hash_secret(admin_token),
            expires_at=exp,
            status=CredentialStatus.ACTIVE,
            role=UserRole.ADMIN,
            scopes=("admin", "operator", "commerce:read", "commerce:write"),
        ),
    )

    # Agent API Key
    agent_key = "apk_test_agent_key_tenant_01"
    credential_repo.save(
        tenant_id,
        Credential(
            credential_id="cred_agent_01",
            tenant_id=tenant_id,
            principal_id="agent_01",
            credential_type=CredentialType.API_KEY,
            secret_hash=Credential.hash_secret(agent_key),
            expires_at=exp,
            status=CredentialStatus.ACTIVE,
            role=None,
            scopes=("agent", "commerce:read", "commerce:write"),
        ),
    )

    # Buyer API Key
    buyer_key = "apk_test_buyer_key_tenant_01"
    credential_repo.save(
        tenant_id,
        Credential(
            credential_id="cred_buyer_01",
            tenant_id=tenant_id,
            principal_id="usr_buyer_01",
            credential_type=CredentialType.API_KEY,
            secret_hash=Credential.hash_secret(buyer_key),
            expires_at=exp,
            status=CredentialStatus.ACTIVE,
            role=UserRole.BUYER,
            scopes=("commerce:read", "commerce:write"),
        ),
    )


def _verify_database_schema_ready(engine: Any) -> None:
    """Verify that required database tables exist in sandbox/production before application boot (§49, AP-007).

    Deployments must run migrations explicitly (e.g. `alembic upgrade head` or `agentpay migrate`).
    Fails fast if migrations have not been applied.
    """
    from sqlalchemy import inspect

    inspector = inspect(engine)
    existing_tables = set(inspector.get_table_names())
    required_tables = {
        "tenants",
        "agents",
        "agent_permissions",
        "credentials",
        "merchants",
        "products",
        "product_variants",
        "inventory",
        "carts",
        "cart_items",
        "approvals",
        "payment_attempts",
        "orders",
        "idempotency_records",
        "audit_events",
        "provider_webhook_events",
        "provider_transaction_mappings",
        "emergency_pause_records",
    }
    from agentpay.infrastructure.database.models import Base

    required_tables.update(Base.metadata.tables)
    missing = required_tables - existing_tables
    if missing or "alembic_version" not in existing_tables:
        missing_desc = sorted(missing or {"alembic_version"})
        raise ConfigValidationError(
            f"Database schema is not ready for environment. Missing required tables: {missing_desc}. "
            "Run 'agentpay migrate' or 'alembic upgrade head' before starting in production or sandbox mode (§49, AP-007)."
        )

    missing_columns = {
        name: sorted(set(table.columns.keys()) - {c["name"] for c in inspector.get_columns(name)})
        for name, table in Base.metadata.tables.items()
    }
    missing_columns = {name: columns for name, columns in missing_columns.items() if columns}
    if missing_columns:
        raise ConfigValidationError(
            f"Database schema is not ready. Missing required columns: {missing_columns}. "
            "Run 'agentpay migrate' or 'alembic upgrade head' before starting."
        )


def create_app(
    config_or_db: AppConfig | str | None = None,
    *,
    config: AppConfig | None = None,
    database_url: str | None = None,
    seed_demo_data: bool | None = None,
    tenant_id: str | None = None,
    webhook_secret: str | None = None,
    require_observability_auth: bool | None = None,
    payment_provider: PaymentProvider | None = None,
    decision_engine: DecisionEngine | None = None,
    abuse_detector: AbuseDetector | None = None,
    secret_provider: SecretProvider | None = None,
) -> AgentPayApiApp:
    """Instantiate and wire a complete AgentPay application instance (§8, §13, §49, AP-005).

    Resolves validated immutable AppConfig, dynamically constructs configured payment provider
    and decision engine, and wires persistence repositories.
    """
    # 1. Resolve configuration
    if isinstance(config_or_db, AppConfig):
        cfg = config_or_db
    elif config is not None:
        cfg = config
    else:
        cfg = AppConfig.from_env()

    overrides: dict[str, Any] = {}
    if isinstance(config_or_db, str):
        overrides["database_url"] = config_or_db
    if database_url is not None:
        overrides["database_url"] = database_url
    if seed_demo_data is not None:
        overrides["seed_demo_data"] = seed_demo_data
    if tenant_id is not None:
        overrides["tenant_id"] = tenant_id
    if webhook_secret is not None:
        overrides["generic_webhook_secret"] = webhook_secret
    if require_observability_auth is not None:
        overrides["require_observability_auth"] = require_observability_auth

    # Webhook signing must never silently fall back to a publicly-known value.
    # Sandbox/production already fail closed in AppConfig.__post_init__; for
    # local/dev convenience generate a random per-process secret so the demo
    # server (`agentpay serve`) keeps working out of the box.
    cfg_for_secret_check = cfg.with_overrides(**overrides) if overrides else cfg
    if not cfg_for_secret_check.razorpay_webhook_secret:
        if cfg_for_secret_check.is_production_like:
            raise ConfigValidationError(
                "RAZORPAY_WEBHOOK_SECRET is required in "
                f"'{cfg_for_secret_check.environment.value}' environment (§61)."
            )
        overrides["razorpay_webhook_secret"] = secrets.token_hex(32)

    if not cfg_for_secret_check.stripe_webhook_secret:
        if cfg_for_secret_check.is_production_like:
            raise ConfigValidationError(
                "STRIPE_WEBHOOK_SECRET is required in "
                f"'{cfg_for_secret_check.environment.value}' environment (§61)."
            )
        overrides["stripe_webhook_secret"] = secrets.token_hex(32)

    if not cfg_for_secret_check.generic_webhook_secret:
        overrides["generic_webhook_secret"] = secrets.token_hex(32)

    if (
        not cfg_for_secret_check.x402_signing_secret
        and cfg_for_secret_check.environment == Environment.LOCAL
    ):
        overrides["x402_signing_secret"] = secrets.token_hex(32)
        logger.warning("Generated ephemeral 32-byte x402 signing secret for local environment")

    if webhook_secret is None:
        webhook_secret = overrides.get("generic_webhook_secret")

    if overrides:
        cfg = cfg.with_overrides(**overrides)

    tenant_repo: Any
    agent_repo: Any
    perms_repo: Any
    credential_repo: Any
    merchant_repo: Any
    product_repo: Any
    variant_repo: Any
    inventory_repo: Any
    evidence_repo: Any
    cart_repo: Any
    acp_session_repo: Any
    approval_repo: Any
    payment_repo: Any
    refund_repo: Any
    order_repo: Any
    idempotency_store: Any
    audit_ledger: Any
    webhook_event_repo: Any
    emergency_pause_store: Any
    provider_mapping_repo: Any
    daily_spend_ledger: Any
    session_factory: Any | None = None

    if cfg.database_url:
        engine = create_database_engine(cfg.database_url)
        if cfg.is_production_like:
            _verify_database_schema_ready(engine)
        else:
            Base.metadata.create_all(engine)
        session_factory = create_session_factory(engine)

        tenant_repo = SqlAlchemyTenantRepository(session_factory)
        agent_repo = SqlAlchemyAgentRepository(session_factory)
        perms_repo = SqlAlchemyAgentPermissionsRepository(session_factory)
        credential_repo = SqlAlchemyCredentialRepository(session_factory)
        merchant_repo = SqlAlchemyMerchantRepository(session_factory)
        product_repo = SqlAlchemyProductRepository(session_factory)
        variant_repo = SqlAlchemyVariantRepository(session_factory)
        inventory_repo = SqlAlchemyInventoryRepository(session_factory)
        evidence_repo = SqlAlchemyEvidenceRepository(session_factory)
        cart_repo = SqlAlchemyCartRepository(session_factory)
        acp_session_repo = SqlAlchemyAcpCheckoutSessionRepository(session_factory)
        approval_repo = SqlAlchemyApprovalRepository(session_factory)
        payment_repo = SqlAlchemyPaymentRepository(session_factory)
        refund_repo = SqlAlchemyRefundRepository(session_factory)
        order_repo = SqlAlchemyOrderRepository(session_factory)
        idempotency_store = SqlAlchemyIdempotencyStore(session_factory)
        audit_ledger = SqlAlchemyAuditRepository(session_factory)
        webhook_event_repo = SqlAlchemyProviderWebhookEventRepository(session_factory)
        emergency_pause_store = SqlAlchemyEmergencyPauseRepository(session_factory)
        provider_mapping_repo = SqlAlchemyProviderTransactionMappingRepository(session_factory)
        daily_spend_ledger = SqlAlchemyDailySpendLedger(session_factory)
    else:
        tenant_repo = InMemoryTenantRepository()
        agent_repo = InMemoryAgentRepository()
        perms_repo = InMemoryAgentPermissionsRepository()
        credential_repo = InMemoryCredentialRepository()
        merchant_repo = InMemoryMerchantRepository()
        product_repo = InMemoryProductRepository()
        variant_repo = InMemoryVariantRepository()
        inventory_repo = InMemoryInventoryRepository()
        evidence_repo = InMemoryEvidenceRepository()
        cart_repo = InMemoryCartRepository()
        acp_session_repo = InMemoryAcpCheckoutSessionRepository()
        approval_repo = InMemoryApprovalRepository()
        payment_repo = InMemoryPaymentRepository()
        refund_repo = InMemoryRefundRepository()
        order_repo = InMemoryOrderRepository()
        idempotency_store = InMemoryIdempotencyStore()
        audit_ledger = InMemoryAuditLedger()
        webhook_event_repo = InMemoryProviderWebhookEventRepository()
        emergency_pause_store = InMemoryEmergencyPauseStore()
        provider_mapping_repo = InMemoryProviderTransactionMappingRepository()
        daily_spend_ledger = InMemoryDailySpendLedger()

    if secret_provider is None:
        import os
        from pathlib import Path

        secrets_dir = os.environ.get("AGENTPAY_SECRETS_DIR", "/run/secrets")
        if Path(secrets_dir).is_dir():
            secret_provider = FileMountSecretProvider(secrets_dir)
        elif cfg.environment == Environment.PRODUCTION:
            raise ConfigValidationError(
                f"A configured SecretProvider adapter (e.g. FileMountSecretProvider) is required in "
                f"'{cfg.environment.value}' environment (§58, Req 20.3)."
            )
        else:
            secret_provider = EnvSecretProvider()

    # 2. Dynamically wire PaymentProvider
    if payment_provider is None:
        if cfg.payment_provider == PaymentProviderType.MOCK:
            payment_provider = MockPaymentProvider()
        elif cfg.payment_provider == PaymentProviderType.IN_MEMORY_STRIPE:
            payment_provider = InMemoryStripeSimulator(
                api_key=cfg.stripe_api_key or "sk_test_placeholder_key_for_testing",
                webhook_secret=cfg.stripe_webhook_secret,
            )
        elif cfg.payment_provider in (
            PaymentProviderType.STRIPE_TEST_MODE,
            PaymentProviderType.STRIPE,
        ):
            payment_provider = StripeTestModeProvider(
                api_key=cfg.stripe_api_key or "sk_test_local_default_key_32chars",
                webhook_secret=cfg.stripe_webhook_secret or "",
            )
        elif cfg.payment_provider == PaymentProviderType.RAZORPAY_SANDBOX or (
            cfg.environment == Environment.SANDBOX
            and cfg.payment_provider == PaymentProviderType.RAZORPAY
        ):
            payment_provider = RazorpaySandboxProvider(
                key_id=cfg.razorpay_key_id or "",
                key_secret=cfg.razorpay_key_secret or "",
                webhook_secret=cfg.razorpay_webhook_secret or "",
            )
        elif cfg.payment_provider in (
            PaymentProviderType.IN_MEMORY_RAZORPAY,
            PaymentProviderType.RAZORPAY,
        ):
            payment_provider = InMemoryRazorpaySimulator(
                key_id=cfg.razorpay_key_id or "rzp_test_placeholder_id",
                key_secret=cfg.razorpay_key_secret or "rzp_test_placeholder_secret",
                webhook_secret=cfg.razorpay_webhook_secret,
            )
        else:
            raise ConfigValidationError(f"Unsupported payment provider: {cfg.payment_provider}")

    # 3. Dynamically wire DecisionEngine
    if decision_engine is None:
        if cfg.decision_engine == DecisionEngineType.MOCK:
            decision_engine = MockDecisionEngine()
        elif cfg.decision_engine == DecisionEngineType.OPENROUTER:
            decision_engine = ModelGateway(
                provider=OpenRouterModelProvider(
                    api_key=cfg.openrouter_api_key or "",
                    base_url=cfg.openrouter_base_url,
                    model=cfg.openrouter_model,
                )
            )
        elif cfg.decision_engine in (DecisionEngineType.ORCAROUTER,):
            decision_engine = ModelGateway(
                provider=OrcaRouterModelProvider(
                    api_key=cfg.orcarouter_api_key or "",
                    base_url=cfg.orcarouter_base_url,
                    model=cfg.orcarouter_model,
                )
            )
        elif cfg.decision_engine == DecisionEngineType.OPENAI_COMPATIBLE:
            decision_engine = ModelGateway(
                provider=OpenAiCompatibleModelProvider(
                    api_key=cfg.model_api_key or "",
                    base_url=cfg.model_base_url,
                    model=cfg.model_name,
                    provider_name=cfg.model_provider_name,
                    timeout_seconds=cfg.model_provider_timeout_seconds,
                    extra_headers=(
                        {"User-Agent": cfg.model_user_agent} if cfg.model_user_agent else None
                    ),
                    allow_private_network=cfg.model_allow_private_network,
                ),
                timeout_seconds=cfg.model_gateway_timeout_seconds,
            )
        elif cfg.decision_engine == DecisionEngineType.JEV:
            jev_provider = JEVDecisionEngine(
                endpoint_url=cfg.jev_endpoint_url or "",
                api_key=cfg.jev_api_key,
                timeout_seconds=cfg.model_gateway_timeout_seconds,
            )
            decision_engine = ModelGateway(
                provider=jev_provider,
                timeout_seconds=cfg.model_gateway_timeout_seconds,
            )
        elif cfg.decision_engine == DecisionEngineType.MODEL_GATEWAY:
            if cfg.openrouter_api_key and not is_placeholder_secret(cfg.openrouter_api_key):
                decision_engine = ModelGateway(
                    provider=OpenRouterModelProvider(
                        api_key=cfg.openrouter_api_key,
                        base_url=cfg.openrouter_base_url,
                        model=cfg.openrouter_model,
                    )
                )
            elif cfg.orcarouter_api_key and not is_placeholder_secret(cfg.orcarouter_api_key):
                decision_engine = ModelGateway(
                    provider=OrcaRouterModelProvider(
                        api_key=cfg.orcarouter_api_key,
                        base_url=cfg.orcarouter_base_url,
                        model=cfg.orcarouter_model,
                    )
                )
            else:
                decision_engine = ModelGateway()
        else:
            raise ConfigValidationError(f"Unsupported decision engine: {cfg.decision_engine}")

    auth_service = AgentAuthorizationService(
        tenant_repo=tenant_repo,
        agent_repo=agent_repo,
        permissions_repo=perms_repo,
    )
    approval_service = ApprovalService(
        approval_repo=approval_repo,
        pending_ttl_seconds=cfg.approval_ttl_seconds,
        execution_window_seconds=cfg.approval_execution_window_seconds,
    )

    orchestrator = PurchaseOrchestrator(
        tenant_repo=tenant_repo,
        agent_repo=agent_repo,
        permissions_repo=perms_repo,
        auth_service=auth_service,
        merchant_repo=merchant_repo,
        product_repo=product_repo,
        variant_repo=variant_repo,
        inventory_repo=inventory_repo,
        evidence_repo=evidence_repo,
        cart_repo=cart_repo,
        decision_engine=decision_engine,
        approval_service=approval_service,
        approval_repo=approval_repo,
        payment_provider=payment_provider,
        payment_repo=payment_repo,
        order_repo=order_repo,
        idempotency_store=idempotency_store,
        audit_ledger=audit_ledger,
        provider_mapping_repo=provider_mapping_repo,
        daily_spend_ledger=daily_spend_ledger,
    )

    if cfg.seed_demo_data:
        seed_initial_demo_data(
            tenant_id=cfg.tenant_id,
            tenant_repo=tenant_repo,
            agent_repo=agent_repo,
            perms_repo=perms_repo,
            merchant_repo=merchant_repo,
            product_repo=product_repo,
            variant_repo=variant_repo,
            inventory_repo=inventory_repo,
            credential_repo=credential_repo,
        )

    if abuse_detector is None:
        abuse_detector = AbuseDetector(
            audit_ledger=audit_ledger,
            agent_repo=agent_repo,
        )

    # 4. Token Validator wiring (ADR-0010, F-10)
    token_issuers_map: dict[str, IssuerConfig] = {}
    for iss in cfg.token_issuers:
        token_issuers_map[iss] = IssuerConfig(
            issuer=iss,
            audience=cfg.token_audience,
            tenant_claim=cfg.token_tenant_claim,
        )

    jwks_cache = JwksCache(issuers=token_issuers_map)
    dpop_replay_repo: DpopReplayRepository
    if session_factory is not None:
        dpop_replay_repo = SqlAlchemyDpopReplayRepository(session_factory)
    else:
        dpop_replay_repo = InMemoryDpopReplayRepository()

    dpop_validator = DpopValidator(
        replay_repo=dpop_replay_repo,
        public_base_url=cfg.public_base_url,
    )
    token_validator = JwtTokenValidator(
        jwks_cache=jwks_cache,
        dpop_validator=dpop_validator,
        environment=cfg.environment.value,
        default_audience=cfg.token_audience,
        max_agent_token_lifetime_seconds=cfg.max_agent_token_lifetime_seconds,
        dpop_required=cfg.dpop_required,
    )

    rate_limiter: RateLimiter
    if session_factory is not None:
        rate_limiter = SqlAlchemyRateLimiter(session_factory)
    else:
        rate_limiter = InMemoryRateLimiter()

    readiness_service = ReadinessService(
        session_factory=session_factory,
        rate_limiter=rate_limiter,
        config=cfg,
    )

    reconciler = PaymentReconciler(
        payment_provider=payment_provider,
        payment_repo=payment_repo,
        order_repo=order_repo,
        inventory_repo=inventory_repo,
        audit_ledger=audit_ledger,
        provider_mapping_repo=provider_mapping_repo,
        webhook_event_repo=webhook_event_repo,
        refund_repo=refund_repo,
        cart_repo=cart_repo,
        daily_spend_ledger=daily_spend_ledger,
        idempotency_store=idempotency_store,
    )
    app = AgentPayApiApp(
        orchestrator=orchestrator,
        reconciler=reconciler,
        credential_repo=credential_repo,
        rate_limiter=rate_limiter,
        idempotency_store=idempotency_store,
        webhook_event_repo=webhook_event_repo,
        emergency_pause_store=emergency_pause_store,
        refund_repo=refund_repo,
        webhook_secret=cfg.generic_webhook_secret or webhook_secret,
        razorpay_webhook_secret=cfg.razorpay_webhook_secret,
        stripe_webhook_secret=cfg.stripe_webhook_secret,
        provider_mapping_repo=provider_mapping_repo,
        require_observability_auth=cfg.require_observability_auth,
        config=cfg,
        abuse_detector=abuse_detector,
        session_factory=session_factory,
        token_validator=token_validator,
        readiness_service=readiness_service,
        acp_session_repo=acp_session_repo,
        secret_provider=secret_provider,
    )
    if cfg.otel_exporter_otlp_endpoint and not cfg.otel_sdk_disabled:
        from agentpay.infrastructure.observability import get_tracer
        from agentpay.infrastructure.observability.otlp_export import configure as configure_otlp

        sink = configure_otlp(
            endpoint=cfg.otel_exporter_otlp_endpoint,
            max_queue=cfg.otel_max_queue,
            disabled=cfg.otel_sdk_disabled,
            environment=cfg.environment.value,
        )
        if sink is not None:
            get_tracer().set_span_sink(sink)

    return app
