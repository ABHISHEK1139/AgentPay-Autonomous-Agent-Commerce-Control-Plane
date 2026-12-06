"""ASGI Application and HTTP API endpoints for AgentPay (§13, §21, §38, §67).

Provides:
- Standardized error envelopes for all failures (§13).
- Machine-readable agent endpoints (`/agent/...`, §38).
- Public versioned API endpoints (`/api/v1/...`).
- Emergency Kill Switch controls (§21, §67).
- Multi-tenant boundary enforcement on every request (§49, §50).
- Hermetic ASGI dispatch and test client for fast local testing without network services.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import os
import secrets
import time
import uuid
from collections.abc import Callable, Coroutine, Mapping, Sequence
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs

import jwt

from agentpay.adapters.in_memory.acp_session_repository import (
    InMemoryAcpCheckoutSessionRepository,
)
from agentpay.adapters.in_memory.commerce_repository import InMemoryCartRepository
from agentpay.adapters.in_memory.emergency_pause_store import (
    InMemoryEmergencyPauseStore,
)
from agentpay.adapters.in_memory.identity_repository import InMemoryCredentialRepository
from agentpay.adapters.in_memory.payment_repository import (
    InMemoryIdempotencyStore,
    InMemoryPaymentRepository,
    InMemoryProviderTransactionMappingRepository,
    InMemoryProviderWebhookEventRepository,
)
from agentpay.adapters.in_memory.rate_limiter import InMemoryRateLimiter
from agentpay.adapters.mock.mock_payment_provider import MockPaymentProvider
from agentpay.adapters.protocols import (
    AcpAdapter,
    Ap2Adapter,
    MalformedPayloadError,
    MandateVerificationError,
    MissingCurrencyError,
    ProtocolError,
    UapAdapter,
    UnsupportedActionError,
    UnsupportedPaymentAssetError,
    UnsupportedProtocolVersionError,
    X402Adapter,
)
from agentpay.adapters.protocols.acp_checkout_sessions import (
    SUPPORTED_ACP_API_VERSIONS,
    AcpCheckoutSessionService,
    AcpSessionError,
    AcpSessionNotFoundError,
    AcpSessionStateError,
    to_acp_session_payload,
)
from agentpay.adapters.protocols.ap2_mandates import Ap2MandateVerifier
from agentpay.adapters.webhooks.generic_verifier import GenericWebhookVerifier
from agentpay.adapters.webhooks.razorpay_verifier import RazorpayWebhookVerifier
from agentpay.adapters.webhooks.stripe_verifier import StripeWebhookVerifier
from agentpay.api.openapi.builder import get_openapi_spec
from agentpay.api.routes import ROUTES, RouteMatchStatus
from agentpay.api.schemas import (
    ActionSubmissionRequest,
    ApiErrorDetail,
    ApiErrorResponse,
)
from agentpay.api.serving import AsgiServingApp
from agentpay.application.ports.acp_session_port import AcpCheckoutSessionRepository
from agentpay.application.ports.emergency_pause_port import EmergencyPauseStore
from agentpay.application.ports.identity_port import CredentialRepository
from agentpay.application.ports.payment_port import (
    IdempotencyStore,
    ProviderTransactionMappingRepository,
    ProviderWebhookEventRepository,
    RefundRepository,
)
from agentpay.application.ports.rate_limit_port import RateLimiter
from agentpay.application.ports.readiness_port import ReadinessChecker
from agentpay.application.ports.secret_port import SecretProvider
from agentpay.application.ports.token_port import (
    TokenRejected,
    TokenValidator,
    ValidatedPrincipal,
)
from agentpay.application.ports.webhook_port import WebhookRejected
from agentpay.application.services.abuse_detector import AbuseDetector
from agentpay.application.services.readiness_service import ReadinessService
from agentpay.application.services.reconciliation_service import PaymentReconciler
from agentpay.application.services.webhook_ingestion import WebhookIngestionService
from agentpay.application.services.webhook_tenant_resolver import WebhookTenantResolver
from agentpay.application.use_cases.purchase_flow import (
    PurchaseExecutionResult,
    PurchaseOrchestrator,
)
from agentpay.config.config import AppConfig, ConfigValidationError, Environment
from agentpay.domain.action_request import (
    ActionRequest,
    ActionStatus,
    AuthorizationMode,
    Intent,
    ResourceRef,
)
from agentpay.domain.approval import Approval, ApprovalAlreadyConsumedError
from agentpay.domain.currencies import CurrencyRegistry
from agentpay.domain.errors import (
    ApprovalAuthorizationError,
    ApprovalBindingMismatchError,
    ApprovalConcurrencyError,
    ApprovalExpiredError,
    CheckoutInProgressError,
    CrossTenantAccessError,
    DependencyUnavailableError,
    DomainError,
    IdempotencyConflictError,
    IdempotencyInProgressError,
    InsufficientInventoryError,
    PrivilegeEscalationAttemptError,
    RateLimitExceededError,
    ToolExecutionUnavailableError,
    UnauthorizedToolAccessError,
    UnknownToolError,
)
from agentpay.domain.identity import (
    AgentStatus,
    Credential,
    CredentialStatus,
    CredentialType,
    UserRole,
)
from agentpay.domain.money import Money
from agentpay.domain.payments import IdempotencyRecord
from agentpay.infrastructure.caching.bounded_recent_keys import BoundedRecentKeys
from agentpay.infrastructure.database.repositories.rate_limit_repository import (
    build_tenant_rate_limit_key,
)
from agentpay.infrastructure.observability.json_log_formatter import (
    bound_log_context,
    set_log_action_id,
    set_log_order_id,
    set_log_payment_id,
)
from agentpay.infrastructure.observability.trace_context import (
    generate_trace_id,
    parse_traceparent,
)
from agentpay.security.client_ip import ClientIpResolver

Scope = dict[str, Any]
Receive = Callable[[], Coroutine[Any, Any, dict[str, Any]]]
Send = Callable[[dict[str, Any]], Coroutine[Any, Any, None]]

_current_trace_id: ContextVar[str | None] = ContextVar("_current_trace_id", default=None)
_current_response_headers: ContextVar[dict[str, str] | None] = ContextVar(
    "_current_response_headers", default=None
)
MAX_REQUEST_BODY_BYTES: int = 1024 * 1024  # 1 MiB payload limit (§62, B-SRV-01)
logger = logging.getLogger("agentpay.api")


class ApiResponse(tuple[Any, ...]):
    """HTTP response 2-tuple (status_code, body) compatible with tuple unpacking, with .headers attribute."""

    _headers: dict[str, str]

    def __new__(
        cls,
        status_code: int,
        body: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> ApiResponse:
        inst = super().__new__(cls, (status_code, body))
        inst._headers = {k.lower(): str(v) for k, v in (headers or {}).items()}
        return inst

    @property
    def status_code(self) -> int:
        return self[0]  # type: ignore[no-any-return]

    @property
    def body(self) -> dict[str, Any]:
        return self[1]  # type: ignore[no-any-return]

    @property
    def headers(self) -> dict[str, str]:
        return dict(self._headers)

    def as_tuple(self) -> tuple[int, dict[str, Any], dict[str, str]]:
        return (self[0], self[1], dict(self._headers))


class AgentPayApiApp:
    """Core HTTP Application exposing AgentPay control plane APIs."""

    def __init__(
        self,
        orchestrator: PurchaseOrchestrator,
        credential_repo: CredentialRepository | None = None,
        rate_limiter: RateLimiter | None = None,
        mutating_agent_capacity: int = 10,
        mutating_agent_refill_rate: float = 2.0,
        mutating_tenant_capacity: int = 50,
        mutating_tenant_refill_rate: float = 10.0,
        read_agent_capacity: int = 100,
        read_agent_refill_rate: float = 20.0,
        read_tenant_capacity: int = 500,
        read_tenant_refill_rate: float = 100.0,
        webhook_secret: str | None = None,
        razorpay_webhook_secret: str | None = None,
        stripe_webhook_secret: str | None = None,
        x402_signing_secret: str | None = None,
        client_ip_resolver: ClientIpResolver | None = None,
        reconciler: PaymentReconciler | None = None,
        idempotency_store: IdempotencyStore | None = None,
        provider_mapping_repo: ProviderTransactionMappingRepository | None = None,
        webhook_event_repo: ProviderWebhookEventRepository | None = None,
        refund_repo: RefundRepository | None = None,
        require_observability_auth: bool = False,
        config: AppConfig | None = None,
        emergency_pause_store: EmergencyPauseStore | None = None,
        abuse_detector: AbuseDetector | None = None,
        session_factory: Any | None = None,
        token_validator: TokenValidator | None = None,
        readiness_service: ReadinessChecker | None = None,
        acp_session_repo: AcpCheckoutSessionRepository | None = None,
        secret_provider: SecretProvider | None = None,
        ap2_trust_anchors: Mapping[str, Sequence[Any]] | None = None,
    ) -> None:
        self.secret_provider: SecretProvider | None = secret_provider
        self._ap2_trust_anchors: dict[str, tuple[Any, ...]] = {
            str(k): tuple(v) for k, v in (ap2_trust_anchors or {}).items()
        }
        self.session_factory: Any | None = session_factory
        self.config: AppConfig | None = config
        self.token_validator: TokenValidator | None = token_validator
        self.readiness_service: ReadinessChecker = (
            readiness_service
            if readiness_service is not None
            else ReadinessService(
                session_factory=self.session_factory,
                rate_limiter=rate_limiter,
                config=self.config,
            )
        )
        self._agent_status_cache: dict[
            tuple[str, str], tuple[AgentStatus, float, tuple[str, ...], str | None]
        ] = {}
        self.emergency_pause_store: EmergencyPauseStore = (
            emergency_pause_store
            if emergency_pause_store is not None
            else InMemoryEmergencyPauseStore()
        )
        self.orchestrator = orchestrator
        self.credential_repo: CredentialRepository = (
            credential_repo if credential_repo is not None else InMemoryCredentialRepository()
        )
        self.rate_limiter: RateLimiter = (
            rate_limiter if rate_limiter is not None else InMemoryRateLimiter()
        )
        self._fallback_rate_limiter: RateLimiter = InMemoryRateLimiter()
        self._mutating_agent_capacity = mutating_agent_capacity
        self._mutating_agent_refill_rate = mutating_agent_refill_rate
        self._mutating_tenant_capacity = mutating_tenant_capacity
        self._mutating_tenant_refill_rate = mutating_tenant_refill_rate
        self._read_agent_capacity = read_agent_capacity
        self._read_agent_refill_rate = read_agent_refill_rate
        self._read_tenant_capacity = read_tenant_capacity
        self._read_tenant_refill_rate = read_tenant_refill_rate
        self.webhook_secret: str | None = webhook_secret

        env_req_obs = os.environ.get("AGENTPAY_REQUIRE_OBSERVABILITY_AUTH", "").lower() in (
            "true",
            "1",
            "yes",
        )
        if config is not None:
            self.require_observability_auth: bool = (
                require_observability_auth
                if require_observability_auth
                else config.require_observability_auth
            )
        else:
            self.require_observability_auth = require_observability_auth or env_req_obs

        if abuse_detector is not None:
            self.abuse_detector: AbuseDetector = abuse_detector
        else:
            ledger = getattr(orchestrator, "_audit_ledger", None)
            agent_repo = getattr(orchestrator, "_agent_repo", None)
            self.abuse_detector = AbuseDetector(audit_ledger=ledger, agent_repo=agent_repo)

        if idempotency_store is not None:
            self.idempotency_store = idempotency_store
        elif orchestrator._idempotency_store is not None:
            store = orchestrator._idempotency_store
            if not isinstance(store, IdempotencyStore):
                raise TypeError(f"Expected IdempotencyStore, got {type(store).__name__}")
            self.idempotency_store = store
        else:
            self.idempotency_store = InMemoryIdempotencyStore()

        mapping_repo = (
            provider_mapping_repo
            or getattr(orchestrator, "_provider_mapping_repo", None)
            or InMemoryProviderTransactionMappingRepository()
        )
        if getattr(orchestrator, "_provider_mapping_repo", None) is None:
            orchestrator._provider_mapping_repo = mapping_repo
        wb_repo = (
            webhook_event_repo
            or getattr(orchestrator, "_webhook_event_repo", None)
            or InMemoryProviderWebhookEventRepository()
        )
        self.webhook_event_repo: ProviderWebhookEventRepository = wb_repo
        self.refund_repo: RefundRepository | None = refund_repo or getattr(
            orchestrator, "_refund_repo", None
        )

        if reconciler is not None:
            self.reconciler = reconciler
            if getattr(self.reconciler, "_provider_mapping_repo", None) is None:
                self.reconciler._provider_mapping_repo = mapping_repo
            if getattr(self.reconciler, "_webhook_event_repo", None) is None:
                self.reconciler._webhook_event_repo = wb_repo
            if (
                getattr(self.reconciler, "_refund_repo", None) is None
                and self.refund_repo is not None
            ):
                self.reconciler._refund_repo = self.refund_repo
        else:
            provider = getattr(orchestrator, "_payment_provider", None) or MockPaymentProvider()
            pay_repo = getattr(orchestrator, "_payment_repo", None) or InMemoryPaymentRepository()
            self.reconciler = PaymentReconciler(
                payment_provider=provider,
                payment_repo=pay_repo,
                order_repo=getattr(orchestrator, "_order_repo", None),
                inventory_repo=getattr(orchestrator, "_inventory_repo", None),
                audit_ledger=getattr(orchestrator, "_audit_ledger", None),
                provider_mapping_repo=mapping_repo,
                webhook_event_repo=wb_repo,
                refund_repo=self.refund_repo,
            )

        self.provider_mapping_repo = mapping_repo
        self.razorpay_webhook_secret: str | None = (
            razorpay_webhook_secret
            or (config.razorpay_webhook_secret if config else None)
            or getattr(getattr(self.reconciler, "_provider", None), "webhook_secret", None)
            or webhook_secret
        )
        self.stripe_webhook_secret: str | None = (
            stripe_webhook_secret
            or (config.stripe_webhook_secret if config else None)
            or getattr(getattr(self.reconciler, "_provider", None), "webhook_secret", None)
            or webhook_secret
        )
        self.generic_webhook_secret: str | None = (
            config.generic_webhook_secret if config else None
        ) or webhook_secret

        self._last_response_headers: dict[str, str] = {}
        self.client_ip_resolver = client_ip_resolver or ClientIpResolver.from_cidrs(
            config.trusted_proxies if config else ()
        )
        dedup_max = config.webhook_dedup_cache_max if config else 100_000
        self.webhook_dedup_cache = BoundedRecentKeys(max_entries=dedup_max)
        self.tenant_resolver = WebhookTenantResolver(mapping_repo=self.provider_mapping_repo)
        self.webhook_ingestion_service = WebhookIngestionService(
            dedup_cache=self.webhook_dedup_cache,
            webhook_event_repo=self.webhook_event_repo,
            tenant_resolver=self.tenant_resolver,
            reconciler=self.reconciler,
            audit_ledger=getattr(self.reconciler, "_audit_ledger", None),
        )
        self.acp_adapter = AcpAdapter()
        self.ap2_adapter = Ap2Adapter()
        self.uap_adapter = UapAdapter()
        effective_x402_secret = x402_signing_secret or (
            config.x402_signing_secret if config else None
        )
        if not effective_x402_secret:
            if config is not None and config.is_production_like:
                raise ConfigValidationError(
                    "AGENTPAY_X402_SIGNING_SECRET is required in "
                    f"'{config.environment.value}' environment (§7.2)."
                )
            effective_x402_secret = secrets.token_hex(32)
        self.x402_adapter = X402Adapter(signing_secret=effective_x402_secret)
        self.acp_session_repo: AcpCheckoutSessionRepository = (
            acp_session_repo
            or getattr(orchestrator, "_acp_session_repo", None)
            or InMemoryAcpCheckoutSessionRepository()
        )
        self.acp_session_service = AcpCheckoutSessionService(
            session_repo=self.acp_session_repo,
            cart_repo=getattr(orchestrator, "_cart_repo", None) or InMemoryCartRepository(),
            orchestrator=self.orchestrator,
        )
        self.ap2_mandate_verifier = Ap2MandateVerifier(
            idempotency_store=self.idempotency_store,
        )
        self._serving_app = AsgiServingApp(
            app=self,
            max_inflight=(config.max_inflight_requests if config else 64),
            drain_timeout_seconds=(config.drain_timeout_seconds if config else 25.0),
            body_read_timeout_seconds=(config.body_read_timeout_seconds if config else 30.0),
        )

    @property
    def last_response_headers(self) -> dict[str, str]:
        return dict(self._last_response_headers)

    def _update_response_headers(self, headers: dict[str, str]) -> None:
        current_headers = _current_response_headers.get()
        if current_headers is None:
            self._last_response_headers.update(headers)
        else:
            current_headers.update(headers)

    def _extract_protocol_tenant(self, path: str, body: dict[str, Any] | None) -> str:
        """Extract tenant context from protocol payload when header is omitted."""
        if not body or not isinstance(body, dict):
            return ""
        if "/acp/" in path:
            buyer = body.get("buyer")
            if isinstance(buyer, dict) and buyer.get("tenant_id"):
                return str(buyer["tenant_id"])
        elif "/ap2/" in path:
            payer = body.get("payer")
            if isinstance(payer, dict) and payer.get("tenant_id"):
                return str(payer["tenant_id"])
        elif "/uap/" in path:
            hdr = body.get("header")
            if isinstance(hdr, dict) and hdr.get("tenant"):
                return str(hdr["tenant"])
        elif "/x402/" in path:
            if body.get("tenant_id"):
                return str(body["tenant_id"])
        if body.get("tenant_id"):
            return str(body["tenant_id"])
        return ""

    @property
    def _emergency_paused(self) -> bool:
        """Legacy read-only alias delegating to authoritative emergency_pause_store (F-22)."""
        return self.is_emergency_paused

    @property
    def is_emergency_paused(self) -> bool:
        """Return True if emergency pause is active in authoritative store (§21, §67, AP-008, F-22)."""
        return bool(self.emergency_pause_store.get_status().get("paused"))

    def is_emergency_paused_for(self, tenant_id: str = "") -> bool:
        """Check if emergency pause is active for the platform or a specific tenant in authoritative store (§21, §67, AP-008, B-PAUSE-01, F-22)."""
        return self.emergency_pause_store.is_paused_for(tenant_id)

    def pause_emergency(self, operator_id: str, reason: str, scope: str = "ALL") -> None:
        """Trigger emergency kill switch (§21, §67, AP-008, B-PAUSE-01)."""
        self.emergency_pause_store.pause(operator_id=operator_id, reason=reason, scope=scope)

    def resume_emergency(self, operator_id: str, scope: str = "ALL") -> None:
        """Resume normal autonomous operations (§21, §67, AP-008, B-PAUSE-01)."""
        self.emergency_pause_store.resume(operator_id=operator_id, scope=scope)

    def get_emergency_status(self) -> dict[str, Any]:
        """Return current emergency kill switch status (§21, §67, AP-008)."""
        store_status = self.emergency_pause_store.get_status()
        is_paused = bool(store_status.get("paused"))
        scopes_set: set[str] = set()
        for raw_scope in store_status.get("scopes", []):
            scope_str = str(raw_scope)
            if not scope_str:
                continue
            scopes_set.add(scope_str)
            if scope_str != "ALL":
                bare_tenant = (
                    scope_str[len("tenant:") :] if scope_str.startswith("tenant:") else scope_str
                )
                scopes_set.add(bare_tenant)
                scopes_set.add(f"tenant:{bare_tenant}")
        metadata = dict(store_status.get("metadata") or {})
        if "paused_by" in metadata and "operator_id" not in metadata:
            metadata["operator_id"] = metadata["paused_by"]
        return {
            "paused": is_paused,
            "emergency_paused": is_paused,
            "scopes": sorted(scopes_set),
            "metadata": metadata,
        }

    def _sanitize_dependency_error(self, err: Exception | str) -> str:
        """Sanitize error message to prevent leaking internal database hosts, ports, or credentials (§14.2)."""
        msg = str(err)
        lower = msg.lower()
        if any(
            token in lower
            for token in (
                "connection refused",
                "operationalerror",
                "could not connect",
                "psycopg",
                "sqlite3",
                "sql:",
                "password",
                "dsn",
                "10.",
                "192.168.",
                "172.",
                "127.0.0.1",
                "localhost",
            )
        ):
            return "Required dependency is currently unavailable"
        return msg or "Required dependency is currently unavailable"

    def _error_response(
        self,
        status_code: int,
        code: str,
        message: str,
        request_id: str | None = None,
        details: dict[str, Any] | None = None,
        trace_id: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        effective_trace_id = trace_id or _current_trace_id.get()
        if code == "IDEMPOTENCY_IN_PROGRESS":
            headers = {"retry-after": "2", **(headers or {})}
        if headers:
            self._update_response_headers(headers)
        if code == "DEPENDENCY_UNAVAILABLE":
            message = self._sanitize_dependency_error(message)
        err = ApiErrorResponse(
            error=ApiErrorDetail(
                code=code,
                message=message,
                request_id=request_id or f"req_{uuid.uuid4().hex[:12]}",
                details=details or {},
                trace_id=effective_trace_id,
            )
        )
        return status_code, err.to_dict()

    def _is_mutating_route(self, path: str, method: str) -> bool:
        """Determine if an endpoint is a high-risk/mutating financial route (§62)."""
        if method != "POST":
            return False
        return (
            path
            in ("/api/v1/actions", "/agent/actions", "/agent/checkout", "/api/v1/agent/checkout")
            or path.startswith("/agent/carts")
            or path.startswith("/api/v1/acp/checkout_sessions")
            or path.startswith("/api/v1/protocols/")
            or path.startswith("/api/v1/tools/")
            or path.startswith("/agent/tools/")
            or (
                path.startswith("/api/v1/approvals/")
                and any(
                    path.endswith(f"/{action}")
                    for action in ("approve", "reject", "grant", "execute")
                )
            )
        )

    def _is_read_route(self, path: str, method: str) -> bool:
        """Determine if an endpoint is a read-only resource route (§62)."""
        return method == "GET" and (
            path == "/agent/catalog"
            or path.startswith("/agent/products/")
            or path.startswith("/agent/carts")
            or path.startswith("/api/v1/acp/checkout_sessions")
            or path.startswith("/api/v1/protocols/acp/checkout_sessions")
            or path.startswith("/api/v1/approvals")
        )

    def _required_scope(self, path: str, method: str) -> str | None:
        """Map a route to the credential scope it requires (§14, §17)."""
        if self._is_mutating_route(path, method):
            return "commerce:write"
        if self._is_read_route(path, method):
            return "commerce:read"
        return None

    def _check_scope(
        self,
        cred: Credential,
        path: str,
        method: str,
        request_id: str,
    ) -> tuple[int, dict[str, Any]] | None:
        """Reject credentials that lack the scope required by this route (§14, §17).

        Scopes were previously stored but never enforced, so any authenticated
        credential could reach any commerce endpoint. Enforcement is explicit per
        route class rather than implicit from role.
        """
        required = self._required_scope(path, method)
        if required is None or cred.has_scope(required):
            return None
        return self._error_response(
            403,
            "INSUFFICIENT_SCOPE",
            f"Credential lacks required scope '{required}' for {method} {path}",
            request_id,
            details={
                "required_scope": required,
                "granted_scopes": sorted(cred.scopes),
            },
        )

    def _check_rate_limits(
        self,
        path: str,
        method: str,
        tenant_id: str,
        principal_id: str,
        request_id: str,
    ) -> tuple[int, dict[str, Any], dict[str, str]] | None:
        """Evaluate dual-tier rate limiting (agent bucket + tenant bucket) (§52, §62).

        Returns:
            (status_code, error_body, headers) if rate limit exceeded, else None.
        """
        is_mutating = self._is_mutating_route(path, method)
        is_read = self._is_read_route(path, method)

        if not is_mutating and not is_read:
            return None

        if is_mutating:
            agent_cap = self._mutating_agent_capacity
            agent_refill = self._mutating_agent_refill_rate
            tenant_cap = self._mutating_tenant_capacity
            tenant_refill = self._mutating_tenant_refill_rate
            agent_key = build_tenant_rate_limit_key(tenant_id, f"agent:{principal_id}")
            tenant_key = build_tenant_rate_limit_key(tenant_id, "root")
        else:
            agent_cap = self._read_agent_capacity
            agent_refill = self._read_agent_refill_rate
            tenant_cap = self._read_tenant_capacity
            tenant_refill = self._read_tenant_refill_rate
            agent_key = build_tenant_rate_limit_key(tenant_id, f"agent:read:{principal_id}")
            tenant_key = build_tenant_rate_limit_key(tenant_id, "read")

        active_limiter = self.rate_limiter
        # 1. Check Agent Bucket
        try:
            agent_res = active_limiter.check_rate_limit(
                key=agent_key,
                cost=1,
                capacity=agent_cap,
                refill_rate_per_sec=agent_refill,
            )
        except DependencyUnavailableError:
            if is_mutating:
                status, body = self._error_response(
                    503,
                    "DEPENDENCY_UNAVAILABLE",
                    "Shared rate limiter store is currently unavailable",
                    request_id=request_id,
                )
                return status, body, {}
            active_limiter = self._fallback_rate_limiter
            agent_res = active_limiter.check_rate_limit(
                key=agent_key,
                cost=1,
                capacity=agent_cap,
                refill_rate_per_sec=agent_refill,
            )

        if not agent_res.allowed:
            retry_secs = max(1, math.ceil(agent_res.retry_after_seconds))
            details = {
                "retry_after_seconds": agent_res.retry_after_seconds,
                "limit": agent_res.limit,
                "remaining": agent_res.remaining,
                "scope": "agent",
            }
            rl_headers = {
                "retry-after": str(retry_secs),
                "x-ratelimit-limit": str(agent_res.limit),
                "x-ratelimit-remaining": str(agent_res.remaining),
                "x-ratelimit-reset": str(math.ceil(agent_res.reset_time)),
            }
            status, body = self._error_response(
                429,
                "RATE_LIMIT_EXCEEDED",
                f"Rate limit exceeded. Please retry after {retry_secs} seconds.",
                request_id=request_id,
                details=details,
                headers=rl_headers,
            )
            return status, body, rl_headers

        # 2. Check Tenant Bucket
        try:
            tenant_res = active_limiter.check_rate_limit(
                key=tenant_key,
                cost=1,
                capacity=tenant_cap,
                refill_rate_per_sec=tenant_refill,
            )
        except DependencyUnavailableError:
            if is_mutating:
                status, body = self._error_response(
                    503,
                    "DEPENDENCY_UNAVAILABLE",
                    "Shared rate limiter store is currently unavailable",
                    request_id=request_id,
                )
                return status, body, {}
            active_limiter = self._fallback_rate_limiter
            tenant_res = active_limiter.check_rate_limit(
                key=tenant_key,
                cost=1,
                capacity=tenant_cap,
                refill_rate_per_sec=tenant_refill,
            )
        if not tenant_res.allowed:
            retry_secs = max(1, math.ceil(tenant_res.retry_after_seconds))
            details = {
                "retry_after_seconds": tenant_res.retry_after_seconds,
                "limit": tenant_res.limit,
                "remaining": tenant_res.remaining,
                "scope": "tenant",
            }
            rl_headers = {
                "retry-after": str(retry_secs),
                "x-ratelimit-limit": str(tenant_res.limit),
                "x-ratelimit-remaining": str(tenant_res.remaining),
                "x-ratelimit-reset": str(math.ceil(tenant_res.reset_time)),
            }
            status, body = self._error_response(
                429,
                "RATE_LIMIT_EXCEEDED",
                f"Rate limit exceeded. Please retry after {retry_secs} seconds.",
                request_id=request_id,
                details=details,
                headers=rl_headers,
            )
            return status, body, rl_headers

        # Both passed: store rate limit headers for success responses
        self._update_response_headers(
            {
                "x-ratelimit-limit": str(agent_res.limit),
                "x-ratelimit-remaining": str(agent_res.remaining),
                "x-ratelimit-reset": str(math.ceil(agent_res.reset_time)),
            }
        )
        return None

    def _extract_client_ip(self, headers: dict[str, str], peer_address: str | None = None) -> str:
        """Extract client IP address strictly according to proxy trust rules (Req 6, ADR-0009)."""
        return self.client_ip_resolver.resolve(headers=headers, peer_address=peer_address)

    def _authenticate_request(
        self,
        headers: dict[str, str],
        request_id: str,
        peer_address: str | None = None,
        method: str = "",
        url: str = "",
    ) -> tuple[Credential | None, tuple[int, dict[str, Any]] | None]:
        """Extract and verify caller credentials from Authorization or X-API-Key headers (§14, ADR-0010)."""
        auth_header = headers.get("authorization", "").strip()
        api_key_header = headers.get("x-api-key", "").strip()

        raw_secret: str | None = None
        is_dpop: bool = False
        is_api_key: bool = False
        if auth_header:
            lower_auth = auth_header.lower()
            if lower_auth.startswith("bearer ") or lower_auth.startswith("apikey "):
                raw_secret = auth_header[7:].strip()
                if lower_auth.startswith("apikey "):
                    is_api_key = True
            elif lower_auth.startswith("dpop "):
                raw_secret = auth_header[5:].strip()
                is_dpop = True
            else:
                if self.abuse_detector is not None:
                    self.abuse_detector.record_auth_failure(
                        client_ip=self._extract_client_ip(headers, peer_address=peer_address),
                        tenant_id="SYSTEM",
                        asserted_tenant_hint=headers.get("x-tenant-id", ""),
                    )
                return None, self._error_response(
                    401,
                    "UNAUTHENTICATED",
                    "Unsupported authorization scheme (expected Bearer, DPoP, or ApiKey)",
                    request_id,
                )
        elif api_key_header:
            raw_secret = api_key_header
            is_api_key = True

        if not raw_secret:
            if self.abuse_detector is not None:
                self.abuse_detector.record_auth_failure(
                    client_ip=self._extract_client_ip(headers, peer_address=peer_address),
                    tenant_id="SYSTEM",
                    asserted_tenant_hint=headers.get("x-tenant-id", ""),
                )
            return None, self._error_response(
                401,
                "UNAUTHENTICATED",
                "Authentication credentials required via 'Authorization: Bearer <token>' or 'X-API-Key: <key>'",
                request_id,
            )

        if (
            is_api_key
            and self.config is not None
            and self.config.environment == Environment.PRODUCTION
            and not getattr(self.config, "allow_api_keys_in_production", False)
        ):
            if self.abuse_detector is not None:
                self.abuse_detector.record_auth_failure(
                    client_ip=self._extract_client_ip(headers, peer_address=peer_address),
                    tenant_id="SYSTEM",
                    asserted_tenant_hint=headers.get("x-tenant-id", ""),
                )
            return None, self._error_response(
                401,
                "UNAUTHENTICATED",
                "API key authentication is not permitted in production without AGENTPAY_ALLOW_API_KEYS_IN_PRODUCTION=true",
                request_id,
            )

        # Check for standards-based JWT token (RFC 9068, ADR-0010)
        if raw_secret.count(".") == 2 and self.token_validator is not None:
            dpop_proof = headers.get("dpop")
            try:
                unverified = jwt.decode(
                    raw_secret,
                    options={
                        "verify_signature": False,
                        "verify_exp": False,
                        "verify_nbf": False,
                        "verify_aud": False,
                        "verify_iss": False,
                    },
                )
                if (
                    isinstance(unverified.get("cnf"), dict)
                    and unverified["cnf"].get("jkt")
                    and not is_dpop
                ):
                    if self.abuse_detector is not None:
                        self.abuse_detector.record_auth_failure(
                            client_ip=self._extract_client_ip(headers, peer_address=peer_address),
                            tenant_id="SYSTEM",
                            asserted_tenant_hint=headers.get("x-tenant-id", ""),
                        )
                    return None, self._error_response(
                        401,
                        "UNAUTHENTICATED",
                        "DPoP-bound access token presented with Bearer scheme (expected DPoP scheme)",
                        request_id,
                    )

                principal = self.token_validator.validate(
                    raw_secret,
                    method=method,
                    url=url,
                    dpop_proof=dpop_proof,
                )
            except TokenRejected as err:
                if self.abuse_detector is not None:
                    self.abuse_detector.record_auth_failure(
                        client_ip=self._extract_client_ip(headers, peer_address=peer_address),
                        tenant_id="SYSTEM",
                        asserted_tenant_hint=headers.get("x-tenant-id", ""),
                    )
                return None, self._error_response(
                    401,
                    err.code,
                    str(err),
                    request_id,
                )
            except DependencyUnavailableError:
                raise
            except Exception as err:
                if self.abuse_detector is not None:
                    self.abuse_detector.record_auth_failure(
                        client_ip=self._extract_client_ip(headers, peer_address=peer_address),
                        tenant_id="SYSTEM",
                        asserted_tenant_hint=headers.get("x-tenant-id", ""),
                    )
                return None, self._error_response(
                    401,
                    "UNAUTHENTICATED",
                    f"Token validation failed: {err}",
                    request_id,
                )

            effective_scopes = tuple(principal.scopes)
            principal_id = principal.principal_id
            if principal.agent_id:
                cache_key = (principal.tenant_id, principal.agent_id)
                now_ts = time.time()
                cached = self._agent_status_cache.get(cache_key)
                if cached and (now_ts - cached[1] <= 2.0):
                    agent_status, _, agent_scopes, agent_principal = cached
                else:
                    agent = None
                    if self.orchestrator._agent_repo is not None:
                        agent = self.orchestrator._agent_repo.get(
                            principal.tenant_id, principal.agent_id
                        )
                    if agent is None:
                        if self.abuse_detector is not None:
                            self.abuse_detector.record_auth_failure(
                                client_ip=self._extract_client_ip(
                                    headers, peer_address=peer_address
                                ),
                                tenant_id="SYSTEM",
                                asserted_tenant_hint=headers.get("x-tenant-id", ""),
                            )
                        return None, self._error_response(
                            401,
                            "UNAUTHENTICATED",
                            f"Agent '{principal.agent_id}' not found",
                            request_id,
                        )
                    agent_status = agent.status
                    agent_scopes = tuple(agent.scopes)
                    agent_principal = agent.principal_id
                    self._agent_status_cache[cache_key] = (
                        agent_status,
                        now_ts,
                        agent_scopes,
                        agent_principal,
                    )

                if agent_status in (
                    AgentStatus.REVOKED,
                    AgentStatus.SUSPENDED,
                    AgentStatus.QUARANTINED,
                    AgentStatus.EXPIRED,
                ):
                    if self.abuse_detector is not None:
                        self.abuse_detector.record_auth_failure(
                            client_ip=self._extract_client_ip(headers, peer_address=peer_address),
                            tenant_id="SYSTEM",
                            asserted_tenant_hint=headers.get("x-tenant-id", ""),
                        )
                    return None, self._error_response(
                        401,
                        "UNAUTHENTICATED",
                        f"Agent '{principal.agent_id}' is {agent_status.value.lower()}",
                        request_id,
                    )

                effective_scopes = (
                    tuple(principal.scopes & set(agent_scopes))
                    if agent_scopes
                    else tuple(principal.scopes)
                )
                principal_id = principal.agent_id

            token_cred = Credential(
                credential_id=f"token_{principal.subject}",
                tenant_id=principal.tenant_id,
                principal_id=principal_id,
                credential_type=CredentialType.BEARER_TOKEN,
                secret_hash=hashlib.sha256(raw_secret.encode("utf-8")).hexdigest(),
                expires_at=principal.expires_at,
                status=CredentialStatus.ACTIVE,
                role=None,
                scopes=effective_scopes,
                validated_principal=principal,
            )
            return token_cred, None

        secret_hash = Credential.hash_secret(raw_secret)
        cred = self.credential_repo.get_by_secret_hash(secret_hash)
        if cred is None:
            if self.abuse_detector is not None:
                self.abuse_detector.record_auth_failure(
                    client_ip=self._extract_client_ip(headers, peer_address=peer_address),
                    tenant_id="SYSTEM",
                    asserted_tenant_hint=headers.get("x-tenant-id", ""),
                )
            return None, self._error_response(
                401,
                "UNAUTHENTICATED",
                "Invalid authentication credentials",
                request_id,
            )

        # Defense in depth (§14): the lookup is indexed by hash, but the presented
        # secret must still verify against the record that was returned. This keeps
        # authentication correct even if a repository returns a colliding or stale
        # row, rather than trusting the index alone.
        if not cred.verify_secret(raw_secret):
            if self.abuse_detector is not None:
                self.abuse_detector.record_auth_failure(
                    client_ip=self._extract_client_ip(headers, peer_address=peer_address),
                    tenant_id="SYSTEM",
                    asserted_tenant_hint=headers.get("x-tenant-id", ""),
                )
            return None, self._error_response(
                401,
                "UNAUTHENTICATED",
                "Invalid authentication credentials",
                request_id,
            )

        if cred.status is CredentialStatus.REVOKED:
            if self.abuse_detector is not None:
                self.abuse_detector.record_auth_failure(
                    client_ip=self._extract_client_ip(headers, peer_address=peer_address),
                    tenant_id="SYSTEM",
                    asserted_tenant_hint=headers.get("x-tenant-id", ""),
                )
            return None, self._error_response(
                401,
                "UNAUTHENTICATED",
                "Credential has been revoked",
                request_id,
            )

        if cred.is_expired() or cred.status is CredentialStatus.EXPIRED:
            if self.abuse_detector is not None:
                self.abuse_detector.record_auth_failure(
                    client_ip=self._extract_client_ip(headers, peer_address=peer_address),
                    tenant_id="SYSTEM",
                    asserted_tenant_hint=headers.get("x-tenant-id", ""),
                )
            return None, self._error_response(
                401,
                "UNAUTHENTICATED",
                "Credential has expired",
                request_id,
            )

        if not cred.is_active:
            if self.abuse_detector is not None:
                self.abuse_detector.record_auth_failure(
                    client_ip=self._extract_client_ip(headers, peer_address=peer_address),
                    tenant_id="SYSTEM",
                    asserted_tenant_hint=headers.get("x-tenant-id", ""),
                )
            return None, self._error_response(
                401,
                "UNAUTHENTICATED",
                "Credential is not active",
                request_id,
            )

        return cred, None

    #: Roles permitted to initiate or execute commerce actions (§16, §151).
    #: Auditors are read-only and merchant administrators own catalog data, so neither
    #: may spend a tenant's money through the buyer surface.
    _COMMERCE_ACTOR_ROLES: frozenset[UserRole] = frozenset(
        {UserRole.BUYER, UserRole.ADMIN, UserRole.AGENT_OPERATOR, UserRole.FINANCE}
    )
    #: Roles trusted to act for any principal or agent inside their own tenant (§16).
    _ACT_ON_BEHALF_ROLES: frozenset[UserRole] = frozenset(
        {UserRole.ADMIN, UserRole.AGENT_OPERATOR, UserRole.FINANCE}
    )
    #: Roles that may read every approval in their tenant (§16, §66).
    _APPROVAL_READ_ALL_ROLES: frozenset[UserRole] = frozenset(
        {UserRole.ADMIN, UserRole.AGENT_OPERATOR, UserRole.FINANCE, UserRole.AUDITOR}
    )
    #: Roles that may execute an approved action for any agent in their tenant (§16, §20).
    _APPROVAL_EXECUTE_ALL_ROLES: frozenset[UserRole] = frozenset(
        {UserRole.ADMIN, UserRole.AGENT_OPERATOR, UserRole.FINANCE}
    )

    def _check_actor_identity(
        self,
        cred: Credential,
        *,
        tenant_id: str,
        agent_id: str | None,
        principal_id: str | None,
        request_id: str,
        context: str,
    ) -> tuple[int, dict[str, Any]] | None:
        """Reject callers asserting an identity they do not own (§14, §15, AP-009).

        The authenticated credential is the only source of truth. An agent may only
        act as itself; a buyer may only act for its own principal using an agent bound
        to that principal. Tenant operator roles (ADMIN, AGENT_OPERATOR, FINANCE) may
        act on behalf of any principal in their own tenant, which the caller has
        already proven by passing the tenant-binding check. Auditors and merchant
        administrators may not initiate commerce actions at all.
        """
        if cred.validated_principal is not None:
            p: ValidatedPrincipal = cred.validated_principal
            if tenant_id != p.tenant_id:
                return self._error_response(
                    403,
                    "IDENTITY_MISMATCH",
                    f"Asserted tenant_id '{tenant_id}' does not match token claim '{p.tenant_id}'",
                    request_id,
                    details={"token_tenant_id": p.tenant_id, "asserted_tenant_id": tenant_id},
                )
            if agent_id is not None and p.agent_id is not None and agent_id != p.agent_id:
                return self._error_response(
                    403,
                    "IDENTITY_MISMATCH",
                    f"Asserted agent_id '{agent_id}' does not match token claim '{p.agent_id}'",
                    request_id,
                    details={"token_agent_id": p.agent_id, "asserted_agent_id": agent_id},
                )
            if principal_id is not None and p.principal_id and principal_id != p.principal_id:
                return self._error_response(
                    403,
                    "IDENTITY_MISMATCH",
                    f"Asserted principal_id '{principal_id}' does not match token claim '{p.principal_id}'",
                    request_id,
                    details={
                        "token_principal_id": p.principal_id,
                        "asserted_principal_id": principal_id,
                    },
                )

        if cred.tenant_id != tenant_id and cred.tenant_id != "SYSTEM":
            return self._error_response(
                403,
                "CROSS_TENANT_ACCESS_DENIED",
                f"Authenticated credential tenant '{cred.tenant_id}' does not match context tenant '{tenant_id}'",
                request_id,
                details={
                    "credential_tenant_id": cred.tenant_id,
                    "asserted_tenant_id": tenant_id,
                },
            )

        if cred.role is None:
            if agent_id is not None and agent_id != cred.principal_id:
                return self._error_response(
                    403,
                    "AGENT_IMPERSONATION_DENIED",
                    f"Authenticated agent '{cred.principal_id}' cannot act as agent "
                    f"'{agent_id}' for {context}",
                    request_id,
                    details={
                        "authenticated_agent": cred.principal_id,
                        "asserted_agent": agent_id,
                    },
                )
            if self.orchestrator._agent_repo is not None:
                agent = self.orchestrator._agent_repo.get(tenant_id, cred.principal_id)
                if agent is not None:
                    if agent.tenant_id != tenant_id:
                        return self._error_response(
                            403,
                            "CROSS_TENANT_ACCESS_DENIED",
                            f"Agent '{cred.principal_id}' belongs to tenant '{agent.tenant_id}', not '{tenant_id}'",
                            request_id,
                            details={
                                "authenticated_agent": cred.principal_id,
                                "agent_tenant": agent.tenant_id,
                                "asserted_tenant": tenant_id,
                            },
                        )
                    if principal_id is not None and agent.principal_id != principal_id:
                        return self._error_response(
                            403,
                            "PRINCIPAL_IMPERSONATION_DENIED",
                            f"Authenticated agent '{cred.principal_id}' is delegated by principal "
                            f"'{agent.principal_id}', cannot act for '{principal_id}' during {context}",
                            request_id,
                            details={
                                "authenticated_agent": cred.principal_id,
                                "asserted_principal": principal_id,
                                "agent_principal": agent.principal_id,
                            },
                        )
            return None

        if cred.role not in self._COMMERCE_ACTOR_ROLES:
            return self._error_response(
                403,
                "ROLE_NOT_PERMITTED",
                f"Role '{cred.role.value}' may not perform {context}",
                request_id,
                details={"role": cred.role.value, "context": context},
            )

        if cred.role in self._ACT_ON_BEHALF_ROLES:
            if (
                agent_id is not None
                and principal_id is not None
                and self.orchestrator._agent_repo is not None
            ):
                agent = self.orchestrator._agent_repo.get(tenant_id, agent_id)
                if agent is not None:
                    if agent.tenant_id != tenant_id:
                        return self._error_response(
                            403,
                            "CROSS_TENANT_ACCESS_DENIED",
                            f"Agent '{agent_id}' belongs to tenant '{agent.tenant_id}', not '{tenant_id}'",
                            request_id,
                            details={
                                "asserted_agent": agent_id,
                                "agent_tenant": agent.tenant_id,
                                "asserted_tenant": tenant_id,
                            },
                        )
                    if agent.principal_id != principal_id:
                        return self._error_response(
                            403,
                            "PRINCIPAL_IMPERSONATION_DENIED",
                            f"Agent '{agent_id}' is delegated by principal '{agent.principal_id}', "
                            f"not '{principal_id}' during {context}",
                            request_id,
                            details={
                                "asserted_principal": principal_id,
                                "asserted_agent": agent_id,
                                "agent_principal": agent.principal_id,
                            },
                        )
            return None

        # BUYER: may only act for its own principal (§16, §20).
        if principal_id is not None and principal_id != cred.principal_id:
            return self._error_response(
                403,
                "PRINCIPAL_IMPERSONATION_DENIED",
                f"Authenticated principal '{cred.principal_id}' cannot act for "
                f"principal '{principal_id}' during {context}",
                request_id,
                details={
                    "authenticated_principal": cred.principal_id,
                    "asserted_principal": principal_id,
                },
            )
        if agent_id is not None and self.orchestrator._agent_repo is not None:
            agent = self.orchestrator._agent_repo.get(tenant_id, agent_id)
            if agent is not None:
                if agent.tenant_id != tenant_id:
                    return self._error_response(
                        403,
                        "CROSS_TENANT_ACCESS_DENIED",
                        f"Agent '{agent_id}' belongs to tenant '{agent.tenant_id}', not '{tenant_id}'",
                        request_id,
                        details={
                            "asserted_agent": agent_id,
                            "agent_tenant": agent.tenant_id,
                            "asserted_tenant": tenant_id,
                        },
                    )
                if agent.principal_id != cred.principal_id:
                    return self._error_response(
                        403,
                        "AGENT_IMPERSONATION_DENIED",
                        f"Agent '{agent_id}' is not delegated by principal '{cred.principal_id}'",
                        request_id,
                        details={
                            "authenticated_principal": cred.principal_id,
                            "asserted_agent": agent_id,
                            "agent_principal": agent.principal_id,
                        },
                    )
        return None

    def _approval_visible_to(self, cred: Credential, approval: Approval) -> bool:
        """Return whether a caller may read this approval record (§49, §50, §66).

        Auditors and approver roles see the whole tenant; agents and ordinary humans
        see only approvals bound to their own agent or principal identity.
        """
        if cred.role in self._APPROVAL_READ_ALL_ROLES:
            return True
        if cred.role is None:
            return cred.principal_id == approval.binding.agent_id
        return cred.principal_id == approval.binding.principal_id

    def _authorize_approval_execution(
        self, cred: Credential, approval: Approval, request_id: str
    ) -> tuple[int, dict[str, Any]] | None:
        """Authorize a caller to execute the action bound to an approval (§20, §66).

        An agent may only execute its own approvals. Operator roles may execute on
        behalf of any agent in the tenant; a buyer may execute only approvals bound to
        their own principal. Auditors and merchant administrators may never execute.
        """
        if cred.role is None:
            if cred.principal_id != approval.binding.agent_id:
                return self._error_response(
                    403,
                    "AGENT_IMPERSONATION_DENIED",
                    f"Authenticated agent '{cred.principal_id}' cannot execute approval "
                    f"'{approval.approval_id}' bound to agent '{approval.binding.agent_id}'",
                    request_id,
                    details={
                        "authenticated_agent": cred.principal_id,
                        "bound_agent": approval.binding.agent_id,
                    },
                )
            return None
        if cred.role in self._APPROVAL_EXECUTE_ALL_ROLES:
            return None
        if cred.role is UserRole.BUYER and cred.principal_id == approval.binding.principal_id:
            return None
        return self._error_response(
            403,
            "APPROVAL_AUTHORIZATION_DENIED",
            f"Role '{cred.role.value}' may not execute approvals on behalf of principal "
            f"'{approval.binding.principal_id}'",
            request_id,
            details={
                "principal_id": cred.principal_id,
                "role": cred.role.value,
                "bound_principal": approval.binding.principal_id,
            },
        )

    def _binding_override_error(
        self,
        approval: Approval,
        body: dict[str, Any],
        request_id: str,
    ) -> tuple[int, dict[str, Any]] | None:
        """Reject body fields that contradict the immutable approval binding (§20, §0.4).

        Bound parameters are read from the approval record, never from the request.
        Supplying a contradicting value is rejected rather than silently ignored so a
        caller cannot believe it changed what was approved.
        """
        mismatches: dict[str, dict[str, Any]] = {}
        checks: tuple[tuple[str, str, Any, Any], ...] = (
            ("action_id", "Action ID", body.get("action_id"), approval.binding.action_id),
            ("agent_id", "Agent", body.get("agent_id"), approval.binding.agent_id),
            (
                "principal_id",
                "Principal",
                body.get("principal_id"),
                approval.binding.principal_id,
            ),
            ("resource_id", "Resource", body.get("resource_id"), approval.binding.resource_id),
            (
                "amount_minor",
                "Amount",
                body.get("amount_minor"),
                approval.binding.amount.minor_units,
            ),
            ("currency", "Currency", body.get("currency"), approval.binding.currency),
        )
        messages: list[str] = []
        for field_name, label, supplied, bound in checks:
            if supplied is None:
                continue
            if str(supplied) != str(bound):
                mismatches[field_name] = {"supplied": supplied, "bound": bound}
                messages.append(f"{label} mismatch: supplied '{supplied}' != bound '{bound}'")
        supplied_purpose = body.get("intent_purpose")
        if (
            approval.intent_purpose is not None
            and supplied_purpose is not None
            and supplied_purpose != approval.intent_purpose
        ):
            mismatches["intent_purpose"] = {
                "supplied": supplied_purpose,
                "bound": approval.intent_purpose,
            }
            messages.append("Intent purpose differs from the approval request")
        if not mismatches:
            return None
        return self._error_response(
            422,
            "APPROVAL_BINDING_MISMATCH",
            "; ".join(messages),
            request_id,
            details={"mismatches": mismatches},
        )

    def _approval_intent_purpose(
        self,
        tenant_id: str,
        credential: Credential,
        approval_id: object,
        supplied_purpose: object,
        fallback: str,
        request_id: str,
    ) -> tuple[str, tuple[int, dict[str, Any]] | None]:
        """Authorize approval access before restoring or validating private intent."""
        if approval_id is not None and (
            not isinstance(approval_id, str) or not approval_id.strip()
        ):
            return fallback, self._error_response(
                422,
                "INVALID_APPROVAL_ID",
                "approval_id must be a non-empty string when supplied",
                request_id,
            )
        if supplied_purpose is not None and (
            not isinstance(supplied_purpose, str) or not supplied_purpose.strip()
        ):
            return fallback, self._error_response(
                422,
                "INVALID_INTENT_PURPOSE",
                "intent_purpose must be a non-empty string when supplied",
                request_id,
            )
        if not isinstance(approval_id, str) or not approval_id:
            return (supplied_purpose if supplied_purpose is not None else fallback), None
        repository = self.orchestrator._approval_repo
        approval = repository.get(tenant_id, approval_id) if repository is not None else None
        if approval is None:
            return (supplied_purpose if supplied_purpose is not None else fallback), None
        authorization_error = self._authorize_approval_execution(credential, approval, request_id)
        if authorization_error is not None:
            return fallback, authorization_error
        mismatch = self._binding_override_error(
            approval, {"intent_purpose": supplied_purpose}, request_id
        )
        if mismatch is not None:
            return fallback, mismatch
        if approval.intent_purpose is not None:
            return approval.intent_purpose, None
        if supplied_purpose is not None:
            return supplied_purpose, None
        return fallback, None

    def _authorize_acp_session_access(
        self,
        cred: Credential,
        *,
        tenant_id: str,
        session_id: str,
        request_id: str,
        context: str,
    ) -> tuple[int, dict[str, Any]] | None:
        """Enforce caller/agent ownership on an existing ACP checkout session (§14, §15, ADR-0010)."""
        session = self.acp_session_repo.get(tenant_id, session_id)
        if session is None:
            return None
        cart = self.acp_session_service.cart_repo.get(tenant_id, session.cart_id)
        if cart is None:
            return None
        return self._check_actor_identity(
            cred,
            tenant_id=tenant_id,
            agent_id=cart.agent_id,
            principal_id=cart.principal_id,
            request_id=request_id,
            context=context,
        )

    def _resolve_ap2_trust_anchors(self, tenant_id: str) -> tuple[Any, ...]:
        """Resolve per-tenant AP2 v0.2 ECDSA trust anchors without global fallback (§18.4, ADR-0016)."""
        if tenant_id in self._ap2_trust_anchors:
            return self._ap2_trust_anchors[tenant_id]
        if self.config is not None and tenant_id in self.config.ap2_trust_anchors:
            return self.config.ap2_trust_anchors[tenant_id]
        return ()

    def handle_request(
        self,
        method: str,
        path: str,
        headers: dict[str, str],
        body: Any = None,
        raw_body: bytes | None = None,
        *,
        peer_address: str | None = None,
    ) -> ApiResponse:
        """Synchronous dispatch for hermetic testing and clean request processing."""
        hdrs = {k.lower(): v for k, v in headers.items()}
        request_id = hdrs.get("x-request-id", f"req_{uuid.uuid4().hex[:12]}")
        trace_header = hdrs.get("traceparent")
        parsed_ctx = parse_traceparent(trace_header) if trace_header else None
        trace_id = (
            hdrs.get("x-trace-id")
            or (parsed_ctx.trace_id if parsed_ctx is not None else None)
            or (generate_trace_id() if trace_header else f"trace_{uuid.uuid4().hex[:12]}")
        )
        tenant_id = hdrs.get("x-tenant-id", "")
        response_headers = {
            "x-trace-id": trace_id,
            "x-request-id": request_id,
            "content-security-policy": "default-src 'none'; frame-ancestors 'none'",
            "strict-transport-security": "max-age=63072000; includeSubDomains; preload",
            "x-content-type-options": "nosniff",
            "x-frame-options": "DENY",
            "referrer-policy": "strict-origin-when-cross-origin",
        }

        ctx_token = _current_trace_id.set(trace_id)
        headers_token = _current_response_headers.set(response_headers)
        with bound_log_context(trace_id=trace_id, request_id=request_id, tenant_id=tenant_id):
            try:
                # Request body size boundary enforcement (§62, B-SRV-01)
                if raw_body is not None and len(raw_body) > MAX_REQUEST_BODY_BYTES:
                    status_code, resp_data = self._error_response(
                        413,
                        "PAYLOAD_TOO_LARGE",
                        f"Request body exceeds maximum permitted size of {MAX_REQUEST_BODY_BYTES} bytes",
                        request_id,
                        details={
                            "max_bytes": MAX_REQUEST_BODY_BYTES,
                            "received_bytes": len(raw_body),
                        },
                    )
                    return ApiResponse(status_code, resp_data, response_headers)

                content_length_str = hdrs.get("content-length", "")
                if content_length_str:
                    try:
                        cl = int(content_length_str)
                        if cl > MAX_REQUEST_BODY_BYTES:
                            status_code, resp_data = self._error_response(
                                413,
                                "PAYLOAD_TOO_LARGE",
                                f"Request body exceeds maximum permitted size of {MAX_REQUEST_BODY_BYTES} bytes",
                                request_id,
                                details={"max_bytes": MAX_REQUEST_BODY_BYTES, "declared_bytes": cl},
                            )
                            return ApiResponse(status_code, resp_data, response_headers)
                    except ValueError:
                        pass

                # Strict Content-Type enforcement on mutating requests with non-empty body (§12, Feature 17)
                method_upper = method.upper()
                if method_upper in ("POST", "PUT", "PATCH"):
                    has_body = (raw_body is not None and len(raw_body) > 0) or (body is not None)
                    if has_body:
                        ct = hdrs.get("content-type", "").strip().lower()
                        if ct.split(";", maxsplit=1)[0].strip() != "application/json":
                            status_code, resp_data = self._error_response(
                                415,
                                "UNSUPPORTED_MEDIA_TYPE",
                                "Content-Type must be application/json for mutating requests",
                                request_id,
                            )
                            return ApiResponse(status_code, resp_data, response_headers)

                status_code, resp_data = self._dispatch(
                    method,
                    path,
                    hdrs,
                    body,
                    request_id,
                    tenant_id,
                    trace_id,
                    raw_body=raw_body,
                    peer_address=peer_address,
                )
                return ApiResponse(status_code, resp_data, response_headers)
            except DependencyUnavailableError as err:
                status_code, resp_data = self._error_response(
                    503,
                    "DEPENDENCY_UNAVAILABLE",
                    str(err),
                    request_id,
                )
                return ApiResponse(status_code, resp_data, response_headers)
            except RateLimitExceededError as err:
                ceil_secs = max(1, math.ceil(err.retry_after_seconds))
                rl_headers = {
                    "retry-after": str(ceil_secs),
                }
                status_code, resp_data = self._error_response(
                    429,
                    "RATE_LIMIT_EXCEEDED",
                    str(err),
                    request_id,
                    details={
                        "retry_after_seconds": err.retry_after_seconds,
                        "scope": err.scope,
                    },
                    headers=rl_headers,
                )
                return ApiResponse(status_code, resp_data, response_headers)
            except UnknownToolError as err:
                status_code, resp_data = self._error_response(
                    400, "UNKNOWN_TOOL", str(err), request_id
                )
                return ApiResponse(status_code, resp_data, response_headers)
            except UnauthorizedToolAccessError as err:
                status_code, resp_data = self._error_response(
                    403, "UNAUTHORIZED_TOOL_ACCESS", str(err), request_id
                )
                return ApiResponse(status_code, resp_data, response_headers)
            except Exception:
                status_code, resp_data = self._error_response(
                    500,
                    "INTERNAL_ERROR",
                    "An unexpected internal error occurred",
                    request_id,
                    trace_id=trace_id,
                )
                return ApiResponse(status_code, resp_data, response_headers)
            finally:
                self._last_response_headers = dict(response_headers)
                _current_response_headers.reset(headers_token)
                _current_trace_id.reset(ctx_token)

    def handle_request_with_headers(
        self,
        method: str,
        path: str,
        headers: dict[str, str],
        body: Any = None,
        raw_body: bytes | None = None,
        *,
        peer_address: str | None = None,
    ) -> tuple[int, dict[str, Any], dict[str, str]]:
        """Dispatch returning explicit 3-tuple (status_code, body, headers)."""
        resp = self.handle_request(
            method, path, headers, body, raw_body=raw_body, peer_address=peer_address
        )
        return resp.status_code, resp.body, resp.headers

    def _get_razorpay_verifier(self) -> RazorpayWebhookVerifier:
        rotating = (
            self.secret_provider.get_rotating("RAZORPAY_WEBHOOK_SECRET")
            if self.secret_provider is not None
            else None
        )
        secret = rotating or self.razorpay_webhook_secret
        if not secret:
            raise WebhookRejected(
                500,
                "WEBHOOK_SECRET_NOT_CONFIGURED",
                "Razorpay webhook signing secret is not configured; refusing to verify signatures",
            )
        return RazorpayWebhookVerifier(secret)

    def _get_stripe_verifier(self) -> StripeWebhookVerifier:
        rotating = (
            self.secret_provider.get_rotating("STRIPE_WEBHOOK_SECRET")
            if self.secret_provider is not None
            else None
        )
        secret = rotating or self.stripe_webhook_secret
        if not secret:
            raise WebhookRejected(
                500,
                "WEBHOOK_SECRET_NOT_CONFIGURED",
                "Stripe webhook signing secret is not configured; refusing to verify signatures",
            )
        return StripeWebhookVerifier(secret)

    def _get_generic_verifier(self) -> GenericWebhookVerifier:
        rotating = None
        if self.secret_provider is not None:
            rotating = self.secret_provider.get_rotating("AGENTPAY_GENERIC_WEBHOOK_SECRET")
            if rotating is None and not (self.config and self.config.is_production_like):
                rotating = self.secret_provider.get_rotating("AGENTPAY_WEBHOOK_SECRET")
        secret = rotating or self.generic_webhook_secret or self.webhook_secret
        if not secret:
            raise WebhookRejected(
                500,
                "WEBHOOK_SECRET_NOT_CONFIGURED",
                "Webhook signing secret is not configured; refusing to verify signatures",
            )
        return GenericWebhookVerifier(secret)

    def _handle_payment_webhook(
        self,
        headers: dict[str, str],
        body: dict[str, Any] | None,
        request_id: str,
        tenant_id: str,
        trace_id: str,
        raw_body: bytes | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Process incoming provider payment webhook with HMAC validation and replay protection (ADR-0008)."""
        if self.config and self.config.environment == Environment.PRODUCTION:
            return self._error_response(
                404,
                "ENDPOINT_NOT_FOUND",
                "Generic webhook endpoint is disabled in production",
                request_id,
            )

        raw_bytes: bytes = b""
        if raw_body is not None:
            raw_bytes = raw_body
        elif body is not None:
            raw_bytes = json.dumps(body, separators=(",", ":")).encode("utf-8")
        else:
            return self._error_response(
                400, "INVALID_PAYLOAD", "Missing or invalid JSON payload", request_id
            )

        try:
            verifier = self._get_generic_verifier()
        except WebhookRejected as exc:
            return self._error_response(exc.http_status, exc.code, exc.message, request_id)

        try:
            verified = verifier.verify(headers, raw_bytes)
        except WebhookRejected as exc:
            return self._error_response(
                exc.http_status, exc.code, exc.message, request_id, details=exc.details
            )

        outcome = self.webhook_ingestion_service.ingest(verified, trace_id, request_id)
        return outcome.http_status, outcome.body

    def _handle_razorpay_webhook(
        self,
        headers: dict[str, str],
        body: dict[str, Any] | None,
        request_id: str,
        tenant_id: str,
        trace_id: str,
        raw_body: bytes | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Process incoming Razorpay webhook with raw-body HMAC-SHA256 verification (ADR-0008)."""
        raw_bytes: bytes = b""
        if raw_body is not None:
            raw_bytes = raw_body
        elif body is not None:
            raw_bytes = json.dumps(body, separators=(",", ":")).encode("utf-8")
        else:
            return self._error_response(
                400, "INVALID_PAYLOAD", "Missing or invalid JSON payload", request_id
            )

        try:
            verifier = self._get_razorpay_verifier()
        except WebhookRejected as exc:
            return self._error_response(exc.http_status, exc.code, exc.message, request_id)

        try:
            verified = verifier.verify(headers, raw_bytes)
        except WebhookRejected as exc:
            return self._error_response(
                exc.http_status, exc.code, exc.message, request_id, details=exc.details
            )

        outcome = self.webhook_ingestion_service.ingest(verified, trace_id, request_id)
        return outcome.http_status, outcome.body

    def _handle_stripe_webhook(
        self,
        headers: dict[str, str],
        body: dict[str, Any] | None,
        request_id: str,
        tenant_id: str,
        trace_id: str,
        raw_body: bytes | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Process incoming Stripe webhook with HMAC-SHA256 signature verification (ADR-0008)."""
        raw_bytes: bytes = b""
        if raw_body is not None:
            raw_bytes = raw_body
        elif body is not None:
            raw_bytes = json.dumps(body, separators=(",", ":")).encode("utf-8")
        else:
            return self._error_response(
                400, "INVALID_PAYLOAD", "Missing or invalid JSON payload", request_id
            )

        try:
            verifier = self._get_stripe_verifier()
        except WebhookRejected as exc:
            return self._error_response(exc.http_status, exc.code, exc.message, request_id)

        try:
            verified = verifier.verify(headers, raw_bytes)
        except WebhookRejected as exc:
            return self._error_response(
                exc.http_status, exc.code, exc.message, request_id, details=exc.details
            )

        outcome = self.webhook_ingestion_service.ingest(verified, trace_id, request_id)
        return outcome.http_status, outcome.body

    def _dispatch(
        self,
        method: str,
        path: str,
        headers: dict[str, str],
        body: Any,
        request_id: str,
        tenant_id: str,
        trace_id: str = "",
        raw_body: bytes | None = None,
        *,
        peer_address: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        # Normalize path: strip query string and trailing slashes (§13)
        path, _, query_string = path.partition("?")
        path = path.rstrip("/") or "/"

        # Guard against non-object JSON bodies on mutating routes (§13, B-API-01, Req 10.2)
        if method in ("POST", "PUT", "PATCH") and body is not None and not isinstance(body, dict):
            if path in (
                "/api/v1/webhooks/payments",
                "/api/v1/webhooks/razorpay",
                "/api/v1/webhooks/stripe",
            ):
                return self._error_response(
                    400, "INVALID_PAYLOAD", "Missing or invalid JSON payload", request_id
                )
            return self._error_response(
                422,
                "INVALID_REQUEST_BODY",
                "Request body must be a JSON object",
                request_id,
                details={"received_type": type(body).__name__},
            )

        # Authenticate if caller supplied credentials on any protected route
        has_auth = bool(headers.get("authorization") or headers.get("x-api-key"))
        # Credential from early authentication, reused by the main gate below so a
        # single-use DPoP proof is validated exactly once per request (RFC 9449 §11.1, F-63).
        cred_early: Credential | None = None
        if (
            has_auth
            and path
            not in (
                "/api/v1/health",
                "/api/v1/ready",
                "/ready",
                "/api/v1/metrics",
                "/api/v1/security/sbom",
                "/openapi.json",
                "/.well-known/agent-commerce",
                "/.well-known/agent-capability.json",
                "/.well-known/agent-configuration",
            )
            and not path.startswith("/api/v1/webhooks/")
        ):
            cred_early, auth_err_early = self._authenticate_request(
                headers, request_id, peer_address=peer_address, method=method, url=path
            )
            if auth_err_early is not None:
                return auth_err_early
            # Reject non-operators probing emergency namespace (§21, §67, B-PAUSE-01)
            if (
                path.startswith("/api/v1/emergency/")
                and cred_early is not None
                and not cred_early.is_operator_or_admin()
            ):
                return self._error_response(
                    403,
                    "UNAUTHORIZED_OPERATOR",
                    "Emergency control routes require AGENT_OPERATOR or ADMIN role",
                    request_id,
                    details={
                        "principal_id": cred_early.principal_id,
                        "role": cred_early.role.value if cred_early.role else None,
                        "required_roles": ["ADMIN", "AGENT_OPERATOR"],
                    },
                )

        # Route Table Gating & Method Enforcement (§12, Req 10.3, 15.5, F-11)
        route_match = ROUTES.match(method, path)
        if route_match.status == RouteMatchStatus.NOT_FOUND:
            return self._error_response(
                404, "ENDPOINT_NOT_FOUND", f"Cannot {method} {path}", request_id
            )
        if route_match.status == RouteMatchStatus.METHOD_NOT_ALLOWED:
            allowed = sorted(route_match.allowed_methods)
            allowed_str = ", ".join(allowed)
            return self._error_response(
                405,
                "METHOD_NOT_ALLOWED",
                f"Method {method} not allowed for {path}. Permitted: {allowed_str}",
                request_id,
                details={"allowed_methods": allowed},
                headers={"allow": allowed_str},
            )

        # 1a. Readiness check (§14, Requirements 14.2, 14.3, Property 19)
        if path in ("/api/v1/ready", "/ready") and method == "GET":
            report = self.readiness_service.check_readiness()
            if report.ready:
                return 200, {"status": "READY", "checks": report.checks}
            return 503, {"status": "NOT_READY", "failed_checks": report.failed_checks}

        # 1. Health check
        if path == "/api/v1/health" and method == "GET":
            resp: dict[str, Any] = {
                "status": "healthy",
                "emergency_paused": self.is_emergency_paused,
                "version": "1.0.0-mvp",
            }
            if self.config is not None:
                resp["environment"] = self.config.environment.value
                resp["payment_provider"] = self.config.payment_provider.value
                resp["decision_engine"] = self.config.decision_engine.value
            return 200, resp

        # 1b. Observability Metrics (§47, B-OBS-01)
        if path == "/api/v1/metrics" and method == "GET":
            if self.require_observability_auth:
                cred, auth_err = self._authenticate_request(
                    headers, request_id, peer_address=peer_address, method=method, url=path
                )
                if auth_err is not None or cred is None:
                    return (
                        auth_err
                        if auth_err is not None
                        else self._error_response(
                            401,
                            "UNAUTHENTICATED",
                            "Authentication required for observability metrics",
                            request_id,
                        )
                    )
                if not cred.is_operator_or_admin():
                    return self._error_response(
                        403,
                        "UNAUTHORIZED_OBSERVABILITY_ACCESS",
                        "Metrics inspection requires AGENT_OPERATOR or ADMIN role",
                        request_id,
                        details={
                            "principal_id": cred.principal_id,
                            "role": cred.role.value if cred.role else None,
                            "required_roles": ["ADMIN", "AGENT_OPERATOR"],
                        },
                    )
            elif headers.get("authorization") or headers.get("x-api-key"):
                _, auth_err = self._authenticate_request(
                    headers, request_id, peer_address=peer_address, method=method, url=path
                )
                if auth_err is not None:
                    return auth_err

            from agentpay.infrastructure.observability import get_meter

            meter = get_meter()
            return 200, {
                "metrics": meter.collect(),
                "prometheus": meter.to_prometheus(),
            }

        # 1c. Supply Chain Security SBOM & Provenance (§57, §130, B-OBS-01)
        if path == "/api/v1/security/sbom" and method == "GET":
            if self.require_observability_auth:
                cred, auth_err = self._authenticate_request(
                    headers, request_id, peer_address=peer_address, method=method, url=path
                )
                if auth_err is not None or cred is None:
                    return (
                        auth_err
                        if auth_err is not None
                        else self._error_response(
                            401,
                            "UNAUTHENTICATED",
                            "Authentication required for SBOM and provenance access",
                            request_id,
                        )
                    )
                if not cred.is_operator_or_admin():
                    return self._error_response(
                        403,
                        "UNAUTHORIZED_OBSERVABILITY_ACCESS",
                        "SBOM metadata inspection requires AGENT_OPERATOR or ADMIN role",
                        request_id,
                        details={
                            "principal_id": cred.principal_id,
                            "role": cred.role.value if cred.role else None,
                            "required_roles": ["ADMIN", "AGENT_OPERATOR"],
                        },
                    )
            elif headers.get("authorization") or headers.get("x-api-key"):
                _, auth_err = self._authenticate_request(
                    headers, request_id, peer_address=peer_address, method=method, url=path
                )
                if auth_err is not None:
                    return auth_err

            from agentpay.security.sbom import get_sbom_metadata

            return 200, get_sbom_metadata()

        # 2. OpenAPI Specification
        if path == "/openapi.json" and method == "GET":
            return 200, get_openapi_spec()

        # 2.5 Webhook Ingestion (§61) - Dedicated unauthenticated/signature-verified routes!
        if path == "/api/v1/webhooks/payments" and method == "POST":
            return self._handle_payment_webhook(
                headers, body, request_id, tenant_id, trace_id, raw_body=raw_body
            )

        if path == "/api/v1/webhooks/razorpay" and method == "POST":
            return self._handle_razorpay_webhook(
                headers, body, request_id, tenant_id, trace_id, raw_body=raw_body
            )

        if path == "/api/v1/webhooks/stripe" and method == "POST":
            return self._handle_stripe_webhook(
                headers, body, request_id, tenant_id, trace_id, raw_body=raw_body
            )

        # Public machine-readable discovery. Tenant-scoped commerce routes remain gated.
        if path in (
            "/.well-known/agent-commerce",
            "/.well-known/agent-capability.json",
            "/.well-known/agent-configuration",
            "/.well-known/agent-configuration",
        ):
            provider = self.config.payment_provider.value if self.config is not None else "mock"
            configured_currencies = (
                list(self.config.supported_currencies)
                if self.config is not None
                else ["INR", "USD", "EUR", "GBP"]
            )
            valid_currencies = [
                c.upper() for c in configured_currencies if CurrencyRegistry.is_supported(c.upper())
            ]
            return 200, {
                "name": "AgentPay",
                "version": "1.0",
                "commerce": {
                    "catalog": "/agent/catalog",
                    "checkout": "/api/v1/actions",
                    "carts": "/agent/carts",
                    "cart_checkout": "/agent/checkout",
                    "payment_webhook": "/api/v1/webhooks/razorpay",
                },
                "authentication": {
                    "schemes": ["Bearer", "ApiKey"],
                    "tenant_header": "X-Tenant-ID",
                },
                "payments": {
                    "provider": "razorpay" if "razorpay" in provider else provider,
                    "mode": provider,
                },
                "currencies": valid_currencies,
                "protocols": [
                    {
                        "name": "ACP",
                        "conformance_level": "adapter prototype",
                        "spec_version": "2026-04-17",
                        "spec_url": "https://github.com/agentic-commerce-protocol/agentic-commerce-protocol",
                    },
                    {
                        "name": "AP2",
                        "conformance_level": "adapter prototype",
                        "spec_version": "v0.2",
                        "spec_url": "https://github.com/google-agentic-commerce/AP2",
                    },
                    {
                        "name": "x402",
                        "conformance_level": "adapter prototype",
                        "spec_version": "2",
                        "spec_url": "https://github.com/x402-foundation/x402",
                    },
                    {
                        "name": "UAP",
                        "conformance_level": "experimental internal format",
                        "spec_version": "agentpay-internal",
                        "spec_url": "https://agentpay.dev/protocols/uap",
                    },
                ],
                "legacy_routes": [
                    {
                        "path": "/api/v1/protocols/acp/checkout",
                        "conformance_level": "experimental internal format",
                    },
                    {
                        "path": "/api/v1/protocols/ap2/mandates",
                        "conformance_level": "experimental internal format",
                    },
                    {
                        "path": "/api/v1/protocols/uap/rpc",
                        "conformance_level": "experimental internal format",
                    },
                    {
                        "path": "/api/v1/protocols/x402/pay",
                        "conformance_level": "experimental internal format",
                    },
                ],
            }

        # --- AUTHENTICATION ENFORCEMENT (§14) ---
        if cred_early is not None:
            cred, auth_err = cred_early, None
        else:
            cred, auth_err = self._authenticate_request(
                headers, request_id, peer_address=peer_address, method=method, url=path
            )
        if auth_err is not None or cred is None:
            return (
                auth_err
                if auth_err is not None
                else self._error_response(
                    401, "UNAUTHENTICATED", "Authentication required", request_id
                )
            )

        # Reject body identity mismatch against token claims (Req 12.7, Property 16)
        if cred.validated_principal is not None and isinstance(body, dict):
            p = cred.validated_principal
            bt = body.get("tenant_id")
            ba = body.get("agent_id")
            bp = body.get("principal_id")
            if bt is not None and bt != p.tenant_id:
                return self._error_response(
                    403,
                    "IDENTITY_MISMATCH",
                    f"Body tenant_id '{bt}' does not match token claim '{p.tenant_id}'",
                    request_id,
                    details={"token_tenant_id": p.tenant_id, "body_tenant_id": bt},
                )
            if ba is not None and p.agent_id is not None and ba != p.agent_id:
                return self._error_response(
                    403,
                    "IDENTITY_MISMATCH",
                    f"Body agent_id '{ba}' does not match token claim '{p.agent_id}'",
                    request_id,
                    details={"token_agent_id": p.agent_id, "body_agent_id": ba},
                )
            if bp is not None and p.principal_id and bp != p.principal_id:
                return self._error_response(
                    403,
                    "IDENTITY_MISMATCH",
                    f"Body principal_id '{bp}' does not match token claim '{p.principal_id}'",
                    request_id,
                    details={"token_principal_id": p.principal_id, "body_principal_id": bp},
                )

        # 1a. System Configuration Diagnostics (§13, AP-005, F-21)
        if path == "/api/v1/system/config" and method == "GET":
            if not cred.is_operator_or_admin():
                return self._error_response(
                    403,
                    "FORBIDDEN",
                    "System configuration requires AGENT_OPERATOR or ADMIN role",
                    request_id,
                    details={
                        "principal_id": cred.principal_id,
                        "role": cred.role.value if cred.role else None,
                        "required_roles": ["ADMIN", "AGENT_OPERATOR"],
                    },
                )
            if self.config is not None:
                return 200, self.config.safe_summary()
            return 200, {
                "environment": "local",
                "payment_provider": "mock",
                "decision_engine": "mock",
                "persistence": "in_memory",
                "demo_data_seeded": True,
                "require_observability_auth": False,
                "capabilities": {
                    "payments_live": False,
                    "razorpay_configured": False,
                    "stripe_configured": False,
                    "model_gateway_enabled": False,
                },
            }

        # 3. Emergency Status & Controls (§21, §67, B-PAUSE-01)
        # Platform-level operator controls operate cluster-wide; require AGENT_OPERATOR or ADMIN role
        if path.startswith("/api/v1/emergency/"):
            if not cred.is_operator_or_admin():
                return self._error_response(
                    403,
                    "UNAUTHORIZED_OPERATOR",
                    "Emergency control routes require AGENT_OPERATOR or ADMIN role",
                    request_id,
                    details={
                        "principal_id": cred.principal_id,
                        "role": cred.role.value if cred.role else None,
                        "required_roles": ["ADMIN", "AGENT_OPERATOR"],
                    },
                )

            if path == "/api/v1/emergency/status" and method == "GET":
                return 200, self.get_emergency_status()

            if path == "/api/v1/emergency/pause" and method == "POST":
                req_data = body if isinstance(body, dict) else {}
                asserted_operator = req_data.get("operator_id")
                if asserted_operator is not None and str(asserted_operator) != cred.principal_id:
                    return self._error_response(
                        403,
                        "OPERATOR_IMPERSONATION_DENIED",
                        f"Authenticated principal '{cred.principal_id}' cannot act as operator '{asserted_operator}'",
                        request_id,
                        details={
                            "authenticated_principal": cred.principal_id,
                            "asserted_operator": str(asserted_operator),
                        },
                    )
                operator_id = cred.principal_id

                is_platform_authority = (
                    cred.tenant_id == "SYSTEM"
                    or cred.has_scope("*")
                    or cred.has_scope("platform:admin")
                    or cred.has_scope("system:admin")
                )

                if is_platform_authority:
                    scope = str(req_data.get("scope", "ALL"))
                else:
                    if "scope" in req_data and req_data["scope"] is not None:
                        requested_scope = str(req_data["scope"]).strip()
                        if requested_scope in ("ALL", "*"):
                            return self._error_response(
                                403,
                                "CROSS_TENANT_ACCESS_DENIED",
                                f"Tenant admin for '{cred.tenant_id}' cannot pause cluster-wide scope '{requested_scope}'",
                                request_id,
                                details={
                                    "tenant_id": cred.tenant_id,
                                    "requested_scope": requested_scope,
                                },
                            )
                        norm_target = (
                            requested_scope[len("tenant:") :]
                            if requested_scope.startswith("tenant:")
                            else requested_scope
                        )
                        if norm_target != cred.tenant_id:
                            return self._error_response(
                                403,
                                "CROSS_TENANT_ACCESS_DENIED",
                                f"Tenant admin for '{cred.tenant_id}' cannot pause foreign tenant '{norm_target}'",
                                request_id,
                                details={
                                    "tenant_id": cred.tenant_id,
                                    "requested_scope": requested_scope,
                                },
                            )
                        scope = f"tenant:{cred.tenant_id}"
                    else:
                        scope = f"tenant:{cred.tenant_id}"

                reason = str(req_data.get("reason", "Manual emergency pause"))
                self.pause_emergency(operator_id=operator_id, reason=reason, scope=scope)
                status = self.get_emergency_status()
                return 200, {
                    "status": "PAUSED",
                    "paused": status["paused"],
                    "emergency_paused": status["emergency_paused"],
                    "scopes": status["scopes"],
                    "metadata": status["metadata"],
                }

            if path == "/api/v1/emergency/resume" and method == "POST":
                req_data = body if isinstance(body, dict) else {}
                asserted_operator = req_data.get("operator_id")
                if asserted_operator is not None and str(asserted_operator) != cred.principal_id:
                    return self._error_response(
                        403,
                        "OPERATOR_IMPERSONATION_DENIED",
                        f"Authenticated principal '{cred.principal_id}' cannot act as operator '{asserted_operator}'",
                        request_id,
                        details={
                            "authenticated_principal": cred.principal_id,
                            "asserted_operator": str(asserted_operator),
                        },
                    )
                operator_id = cred.principal_id

                is_platform_authority = (
                    cred.tenant_id == "SYSTEM"
                    or cred.has_scope("*")
                    or cred.has_scope("platform:admin")
                    or cred.has_scope("system:admin")
                )

                if is_platform_authority:
                    scope = str(req_data.get("scope", "ALL"))
                else:
                    if "scope" in req_data and req_data["scope"] is not None:
                        requested_scope = str(req_data["scope"]).strip()
                        if requested_scope in ("ALL", "*"):
                            return self._error_response(
                                403,
                                "CROSS_TENANT_ACCESS_DENIED",
                                f"Tenant admin for '{cred.tenant_id}' cannot resume cluster-wide scope '{requested_scope}'",
                                request_id,
                                details={
                                    "tenant_id": cred.tenant_id,
                                    "requested_scope": requested_scope,
                                },
                            )
                        norm_target = (
                            requested_scope[len("tenant:") :]
                            if requested_scope.startswith("tenant:")
                            else requested_scope
                        )
                        if norm_target != cred.tenant_id:
                            return self._error_response(
                                403,
                                "CROSS_TENANT_ACCESS_DENIED",
                                f"Tenant admin for '{cred.tenant_id}' cannot resume foreign tenant '{norm_target}'",
                                request_id,
                                details={
                                    "tenant_id": cred.tenant_id,
                                    "requested_scope": requested_scope,
                                },
                            )
                        scope = f"tenant:{cred.tenant_id}"
                    else:
                        scope = f"tenant:{cred.tenant_id}"

                self.resume_emergency(operator_id=operator_id, scope=scope)
                status = self.get_emergency_status()
                is_still_paused = status["paused"]
                return 200, {
                    "status": "PAUSED" if is_still_paused else "ACTIVE",
                    "paused": is_still_paused,
                    "emergency_paused": is_still_paused,
                    "scopes": status["scopes"],
                    "metadata": status["metadata"],
                }

            return self._error_response(
                404, "ENDPOINT_NOT_FOUND", f"Cannot {method} {path}", request_id
            )

        # --- TENANT BINDING ENFORCEMENT FOR TENANT-SCOPED ROUTES (§49, §50, ADR-0016) ---
        is_new_protocol_route = (
            path == "/api/v1/acp/checkout_sessions"
            or path.startswith("/api/v1/acp/checkout_sessions/")
            or path == "/api/v1/protocols/acp/checkout_sessions"
            or path.startswith("/api/v1/protocols/acp/checkout_sessions/")
            or path.startswith("/api/v1/protocols/ap2/v0.2/")
        )
        if not tenant_id:
            if is_new_protocol_route:
                tenant_id = cred.tenant_id
            elif path.startswith("/api/v1/protocols/") or path.startswith("/api/v1/acp/"):
                tenant_id = self._extract_protocol_tenant(path, body) or cred.tenant_id

        if not tenant_id:
            if self.config and self.config.is_production_like:
                tenant_id = cred.tenant_id
            else:
                return self._error_response(
                    400, "MISSING_TENANT_HEADER", "X-Tenant-ID header is required", request_id
                )

        if tenant_id != cred.tenant_id:
            return self._error_response(
                403,
                "CROSS_TENANT_ACCESS_DENIED",
                f"Asserted tenant '{tenant_id}' does not match authenticated credential tenant '{cred.tenant_id}'",
                request_id,
                details={
                    "asserted_tenant_id": tenant_id,
                    "credential_tenant_id": cred.tenant_id,
                },
            )

        # --- CREDENTIAL SCOPE ENFORCEMENT (§14, §17) ---
        scope_err = self._check_scope(cred, path, method, request_id)
        if scope_err is not None:
            return scope_err

        # --- RATE LIMITING ENFORCEMENT (§52, §62) ---
        # Bucket by the authenticated principal only. A body-supplied agent_id must
        # never rotate the bucket, or a caller could evade its own limit (§62).
        effective_principal = cred.principal_id

        rate_limit_err = self._check_rate_limits(
            path=path,
            method=method,
            tenant_id=tenant_id,
            principal_id=effective_principal,
            request_id=request_id,
        )
        if rate_limit_err is not None:
            status_code, err_body, _ = rate_limit_err
            return status_code, err_body

        # 5. Agent Catalog endpoints (§38)
        if path == "/agent/catalog" and method == "GET":
            if self.abuse_detector is not None:
                client_ip = self._extract_client_ip(headers, peer_address=peer_address)
                sec_event = self.abuse_detector.record_catalog_query(
                    tenant_id=tenant_id, client_ip=client_ip
                )
                if sec_event is not None and sec_event.action_taken.value in (
                    "RATE_LIMIT",
                    "BLOCK",
                ):
                    return self._error_response(
                        429,
                        "RATE_LIMIT_EXCEEDED",
                        "Catalog query rate limit exceeded due to scraping burst detection",
                        request_id,
                        details={"client_ip": client_ip, "event_id": sec_event.event_id},
                    )
            query = parse_qs(query_string).get("q", [""])[0].strip()
            products = []
            if self.orchestrator._product_repo is not None:
                products = self.orchestrator._product_repo.search(tenant_id, query)
            return 200, {
                "products": [
                    {
                        "product_id": p.product_id,
                        "name": p.name,
                        "category": p.category,
                        "merchant_id": p.merchant_id,
                        "variants": [
                            {
                                "variant_id": variant.variant_id,
                                "sku": variant.sku,
                                "name": variant.name,
                                "price_minor": variant.price.minor_units,
                                "currency": variant.price.currency,
                                "available": (
                                    inventory.effective_available
                                    if (
                                        self.orchestrator._inventory_repo is not None
                                        and (
                                            inventory := self.orchestrator._inventory_repo.get(
                                                tenant_id, variant.variant_id
                                            )
                                        )
                                        is not None
                                    )
                                    else 0
                                ),
                            }
                            for variant in (
                                self.orchestrator._variant_repo.list_by_product(
                                    tenant_id, p.product_id
                                )
                                if self.orchestrator._variant_repo is not None
                                else []
                            )
                        ],
                    }
                    for p in products
                ]
            }

        if path.startswith("/agent/products/") and method == "GET":
            parts = path.strip("/").split("/")
            if len(parts) < 3 or not parts[2]:
                return self._error_response(
                    404,
                    "PRODUCT_NOT_FOUND",
                    "Product endpoint requires a valid product ID",
                    request_id,
                )
            product_id = parts[2]
            if len(parts) == 3:
                # GET /agent/products/{id}
                prod = None
                if self.orchestrator._product_repo is not None:
                    prod = self.orchestrator._product_repo.get(tenant_id, product_id)
                if prod is None:
                    return self._error_response(
                        404, "PRODUCT_NOT_FOUND", f"Product '{product_id}' not found", request_id
                    )
                return 200, {
                    "product_id": prod.product_id,
                    "name": prod.name,
                    "category": prod.category,
                    "description": prod.description,
                }
            elif len(parts) == 4 and parts[3] == "inventory":
                # GET /agent/products/{id}/inventory
                inv = None
                if self.orchestrator._inventory_repo is not None:
                    inv = self.orchestrator._inventory_repo.get(tenant_id, product_id)
                return 200, {
                    "resource_id": product_id,
                    "variant_id": product_id,
                    "available": inv.available if inv else 0,
                    "reserved": inv.reserved if inv else 0,
                    "effective_available": inv.effective_available if inv else 0,
                }
            elif len(parts) == 4 and parts[3] == "evidence":
                # GET /agent/products/{id}/evidence (§32, §38)
                payload = self.orchestrator.list_catalog_evidence(tenant_id, product_id)
                if payload["product_id"] is None and payload["variant_id"] is None:
                    return self._error_response(
                        404,
                        "PRODUCT_NOT_FOUND",
                        f"Product or variant '{product_id}' not found",
                        request_id,
                    )
                return 200, payload

        # 4a. Shopping Cart endpoints (§38, ADR-0006)
        if path == "/agent/carts" or path.startswith("/agent/carts/"):
            parts = path.strip("/").split("/")
            cart_repo = self.orchestrator._cart_repo

            if path == "/agent/carts" and method == "POST":
                req = body or {}
                agent_id = str(req.get("agent_id") or cred.principal_id)

                asserted_principal = req.get("principal_id")
                identity_err = self._check_actor_identity(
                    cred,
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    principal_id=str(asserted_principal) if asserted_principal else None,
                    request_id=request_id,
                    context="cart creation",
                )
                if identity_err is not None:
                    return identity_err

                principal_id = req.get("principal_id")
                if principal_id:
                    principal_id = str(principal_id)
                else:
                    agent_obj = (
                        self.orchestrator._agent_repo.get(tenant_id, agent_id)
                        if self.orchestrator._agent_repo is not None
                        else None
                    )
                    if agent_obj is None:
                        return self._error_response(
                            404,
                            "AGENT_NOT_FOUND",
                            f"Agent '{agent_id}' not found",
                            request_id,
                        )
                    principal_id = agent_obj.principal_id

                try:
                    cart = self.orchestrator.create_cart(
                        tenant_id=tenant_id,
                        agent_id=agent_id,
                        principal_id=principal_id,
                        trace_id=trace_id,
                    )
                except DomainError as err:
                    return self._error_response(400, err.code, str(err), request_id)

                created_payload = self.orchestrator.get_cart_payload(tenant_id, cart.cart_id)
                if created_payload is None:
                    return self._error_response(
                        404, "CART_NOT_FOUND", f"Cart '{cart.cart_id}' not found", request_id
                    )
                created_payload["trace_id"] = trace_id
                return 201, created_payload

            if len(parts) == 3 and method == "GET":
                cart_id = parts[2]
                cart_payload = self.orchestrator.get_cart_payload(tenant_id, cart_id)
                if cart_payload is None:
                    return self._error_response(
                        404, "CART_NOT_FOUND", f"Cart '{cart_id}' not found", request_id
                    )
                identity_err = self._check_actor_identity(
                    cred,
                    tenant_id=tenant_id,
                    agent_id=str(cart_payload["agent_id"]),
                    principal_id=str(cart_payload["principal_id"]),
                    request_id=request_id,
                    context="cart read",
                )
                if identity_err is not None:
                    return identity_err
                cart_payload["trace_id"] = trace_id
                return 200, cart_payload

            if len(parts) == 4 and parts[3] == "items" and method == "POST":
                cart_id = parts[2]
                req = body or {}
                variant_id = req.get("variant_id")
                if not isinstance(variant_id, str) or not variant_id.strip():
                    return self._error_response(
                        422,
                        "INVALID_REQUEST_BODY",
                        "variant_id must be a non-empty string",
                        request_id,
                    )
                qty_raw = req.get("quantity", 1)
                if (
                    isinstance(qty_raw, (bool, float))
                    or not isinstance(qty_raw, int)
                    or qty_raw <= 0
                ):
                    return self._error_response(
                        422,
                        "INVALID_QUANTITY",
                        "quantity must be a positive integer",
                        request_id,
                        details={"received": qty_raw},
                    )

                if cart_repo is not None:
                    existing_cart = cart_repo.get(tenant_id, cart_id)
                    if existing_cart is None:
                        return self._error_response(
                            404, "CART_NOT_FOUND", f"Cart '{cart_id}' not found", request_id
                        )
                    identity_err = self._check_actor_identity(
                        cred,
                        tenant_id=tenant_id,
                        agent_id=existing_cart.agent_id,
                        principal_id=existing_cart.principal_id,
                        request_id=request_id,
                        context="cart item addition",
                    )
                    if identity_err is not None:
                        return identity_err

                try:
                    cart = self.orchestrator.add_cart_item(
                        tenant_id=tenant_id,
                        cart_id=cart_id,
                        variant_id=variant_id,
                        quantity=qty_raw,
                        trace_id=trace_id,
                    )
                except InsufficientInventoryError as err:
                    return self._error_response(409, "INSUFFICIENT_INVENTORY", str(err), request_id)
                except CrossTenantAccessError as err:
                    return self._error_response(
                        403, "CROSS_TENANT_ACCESS_DENIED", str(err), request_id
                    )
                except DomainError as err:
                    return self._error_response(400, err.code, str(err), request_id)

                item_payload = self.orchestrator.get_cart_payload(tenant_id, cart.cart_id)
                if item_payload is None:
                    return self._error_response(
                        404, "CART_NOT_FOUND", f"Cart '{cart.cart_id}' not found", request_id
                    )
                item_payload["trace_id"] = trace_id
                return 200, item_payload

            if (
                len(parts) == 5
                and parts[3] == "items"
                and parts[4] == "remove"
                and method == "POST"
            ):
                cart_id = parts[2]
                req = body or {}
                variant_id = req.get("variant_id")
                if not isinstance(variant_id, str) or not variant_id.strip():
                    return self._error_response(
                        422,
                        "INVALID_REQUEST_BODY",
                        "variant_id must be a non-empty string",
                        request_id,
                    )

                if cart_repo is not None:
                    existing_cart = cart_repo.get(tenant_id, cart_id)
                    if existing_cart is None:
                        return self._error_response(
                            404, "CART_NOT_FOUND", f"Cart '{cart_id}' not found", request_id
                        )
                    identity_err = self._check_actor_identity(
                        cred,
                        tenant_id=tenant_id,
                        agent_id=existing_cart.agent_id,
                        principal_id=existing_cart.principal_id,
                        request_id=request_id,
                        context="cart item removal",
                    )
                    if identity_err is not None:
                        return identity_err

                try:
                    cart = self.orchestrator.remove_cart_item(
                        tenant_id=tenant_id,
                        cart_id=cart_id,
                        variant_id=variant_id,
                        trace_id=trace_id,
                    )
                except CrossTenantAccessError as err:
                    return self._error_response(
                        403, "CROSS_TENANT_ACCESS_DENIED", str(err), request_id
                    )
                except DomainError as err:
                    return self._error_response(400, err.code, str(err), request_id)

                remove_payload = self.orchestrator.get_cart_payload(tenant_id, cart.cart_id)
                if remove_payload is None:
                    return self._error_response(
                        404, "CART_NOT_FOUND", f"Cart '{cart.cart_id}' not found", request_id
                    )
                remove_payload["trace_id"] = trace_id
                return 200, remove_payload

            return self._error_response(
                404, "ENDPOINT_NOT_FOUND", f"Cannot {method} {path}", request_id
            )

        if path in ("/agent/checkout", "/api/v1/agent/checkout") and method == "POST":
            if self.is_emergency_paused_for(tenant_id):
                return self._error_response(
                    503,
                    "EMERGENCY_PAUSE_ACTIVE",
                    "Autonomous payment processing is temporarily suspended by emergency control",
                    request_id,
                )

            req = body or {}
            cart_repo = self.orchestrator._cart_repo
            checkout_cart_id = req.get("cart_id") or req.get("resource_id")
            if not isinstance(checkout_cart_id, str) or not checkout_cart_id.strip():
                return self._error_response(
                    422,
                    "INVALID_REQUEST_BODY",
                    "cart_id must be a non-empty string",
                    request_id,
                )

            checkout_cart = (
                cart_repo.get(tenant_id, checkout_cart_id) if cart_repo is not None else None
            )
            if checkout_cart is None:
                return self._error_response(
                    404, "CART_NOT_FOUND", f"Cart '{checkout_cart_id}' not found", request_id
                )

            # The cart is the source of truth for who is paying and which agent is
            # executing. Contradicting body values are rejected rather than silently
            # ignored so the caller cannot believe it changed the bound identities (§20).
            agent_id = checkout_cart.agent_id
            asserted_agent = req.get("agent_id")
            if asserted_agent is not None and str(asserted_agent) != agent_id:
                return self._error_response(
                    422,
                    "AGENT_BINDING_MISMATCH",
                    f"agent_id '{asserted_agent}' does not match cart agent '{agent_id}'",
                    request_id,
                )
            asserted_principal = req.get("principal_id")
            if asserted_principal is not None and str(asserted_principal) != (
                checkout_cart.principal_id
            ):
                return self._error_response(
                    422,
                    "PRINCIPAL_BINDING_MISMATCH",
                    f"principal_id '{asserted_principal}' does not match cart principal "
                    f"'{checkout_cart.principal_id}'",
                    request_id,
                )

            identity_err = self._check_actor_identity(
                cred,
                tenant_id=tenant_id,
                agent_id=agent_id,
                principal_id=checkout_cart.principal_id,
                request_id=request_id,
                context="cart checkout",
            )
            if identity_err is not None:
                return identity_err

            amt_raw = req.get("amount_minor")
            if amt_raw is None:
                return self._error_response(
                    422,
                    "INVALID_REQUEST_BODY",
                    "Missing required field: amount_minor",
                    request_id,
                )
            if isinstance(amt_raw, (bool, float)) or not isinstance(amt_raw, int) or amt_raw <= 0:
                return self._error_response(
                    422,
                    "INVALID_AMOUNT",
                    "amount_minor must be a positive integer in minor units",
                    request_id,
                    details={"received": amt_raw},
                )

            checkout_currency = req.get("currency")
            if not isinstance(checkout_currency, str) or not checkout_currency.strip():
                return self._error_response(
                    422,
                    "MISSING_CURRENCY",
                    "currency must be an explicit non-empty ISO 4217 code",
                    request_id,
                )

            approval_id = req.get("approval_id")
            purpose, purpose_error = self._approval_intent_purpose(
                tenant_id,
                cred,
                approval_id,
                req.get("intent_purpose"),
                "cart checkout",
                request_id,
            )
            if purpose_error is not None:
                return purpose_error

            action = ActionRequest(
                action_id=str(req.get("action_id") or f"act_{uuid.uuid4().hex[:12]}"),
                tenant_id=tenant_id,
                principal_id=checkout_cart.principal_id,
                agent_id=agent_id,
                domain=str(req.get("domain", "commerce")),
                action="checkout",
                resource=ResourceRef(type="cart", id=checkout_cart_id),
                requested_at=datetime.now(UTC),
                intent=Intent(purpose=purpose),
                amount=Money(amt_raw, checkout_currency),
                authorization_mode=AuthorizationMode.AUTONOMOUS,
            )

            set_log_action_id(action.action_id)
            try:
                if approval_id:
                    cart_res = self.orchestrator.execute_approved_cart_purchase(
                        approval_id=str(approval_id),
                        action=action,
                        tenant_id=tenant_id,
                        idempotency_key=req.get("idempotency_key"),
                        trace_id=trace_id,
                    )
                else:
                    cart_res = self.orchestrator.execute_cart_purchase(
                        action=action,
                        tenant_id=tenant_id,
                        cart_id=checkout_cart_id,
                        idempotency_key=req.get("idempotency_key"),
                        trace_id=trace_id,
                    )
                if cart_res.payment is not None:
                    set_log_payment_id(cart_res.payment.attempt_id)
                if cart_res.orders:
                    set_log_order_id(cart_res.orders[0].order_id)
            except ApprovalAlreadyConsumedError as err:
                return self._error_response(409, "APPROVAL_ALREADY_CONSUMED", str(err), request_id)
            except ApprovalExpiredError as err:
                return self._error_response(409, err.code, str(err), request_id)
            except ApprovalBindingMismatchError as err:
                return self._error_response(422, "APPROVAL_BINDING_MISMATCH", str(err), request_id)
            except CrossTenantAccessError as err:
                return self._error_response(403, "CROSS_TENANT_ACCESS_DENIED", str(err), request_id)
            except PrivilegeEscalationAttemptError as err:
                return self._error_response(
                    403, "PRIVILEGE_ESCALATION_DENIED", str(err), request_id
                )
            except InsufficientInventoryError as err:
                return self._error_response(409, "INSUFFICIENT_INVENTORY", str(err), request_id)
            except CheckoutInProgressError as err:
                return self._error_response(409, "CHECKOUT_IN_PROGRESS", str(err), request_id)
            except IdempotencyInProgressError as err:
                return self._error_response(409, err.code, str(err), request_id)
            except DependencyUnavailableError as err:
                return self._error_response(503, "DEPENDENCY_UNAVAILABLE", str(err), request_id)
            except IdempotencyConflictError as err:
                return self._error_response(409, "IDEMPOTENCY_CONFLICT", str(err), request_id)
            except DomainError as err:
                return self._error_response(400, err.code, str(err), request_id)

            if (
                cart_res.status == ActionStatus.FAILED
                and cart_res.rejection_reason
                and (
                    "already in progress" in cart_res.rejection_reason
                    or "not ACTIVE" in cart_res.rejection_reason
                )
            ):
                return self._error_response(
                    409,
                    "CHECKOUT_IN_PROGRESS",
                    cart_res.rejection_reason,
                    request_id,
                )

            order_ids = [order.order_id for order in cart_res.orders]
            return 200, {
                "action_id": cart_res.action_id,
                "status": cart_res.status.value,
                "decision": cart_res.decision.value,
                "cart_id": cart_res.cart.cart_id if cart_res.cart else checkout_cart_id,
                "cart_status": cart_res.cart.status.value if cart_res.cart else None,
                "order_id": order_ids[0] if order_ids else None,
                "order_ids": order_ids,
                "payment_id": cart_res.payment.attempt_id if cart_res.payment else None,
                "approval_id": cart_res.approval.approval_id if cart_res.approval else None,
                "rejection_reason": cart_res.rejection_reason,
                "trace_id": trace_id,
            }

        # 4b. Tool Execution endpoints (§26, §27)
        is_v1_tool = path.startswith("/api/v1/tools/") and method == "POST"
        is_agent_tool = path.startswith("/agent/tools/") and method == "POST"
        if is_v1_tool or is_agent_tool:
            parts = path.strip("/").split("/")
            tool_name = ""
            if is_v1_tool and len(parts) >= 4:
                tool_name = parts[3]
            elif is_agent_tool and len(parts) >= 3:
                tool_name = parts[2]

            if not tool_name:
                return self._error_response(
                    400, "MISSING_TOOL_NAME", "Tool name is required in request path", request_id
                )

            req_data = body or {}
            agent_id = str(req_data.get("agent_id") or cred.principal_id)
            asserted_principal = req_data.get("principal_id")
            identity_err = self._check_actor_identity(
                cred,
                tenant_id=tenant_id,
                agent_id=agent_id,
                principal_id=str(asserted_principal) if asserted_principal is not None else None,
                request_id=request_id,
                context="tool execution",
            )
            if identity_err is not None:
                return identity_err
            parameters = req_data.get("parameters") or req_data.get("params") or {}
            if not isinstance(parameters, dict):
                parameters = {}

            try:
                res_dict = self.orchestrator.execute_tool(
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    tool_name=tool_name,
                    parameters=parameters,
                    trace_id=trace_id,
                )
                res_dict["trace_id"] = trace_id
                return 200, res_dict
            except UnknownToolError as err:
                return self._error_response(400, "UNKNOWN_TOOL", str(err), request_id)
            except UnauthorizedToolAccessError as err:
                return self._error_response(403, "UNAUTHORIZED_TOOL_ACCESS", str(err), request_id)
            except CrossTenantAccessError as err:
                return self._error_response(403, "CROSS_TENANT_ACCESS_DENIED", str(err), request_id)
            except PrivilegeEscalationAttemptError as err:
                return self._error_response(
                    403, "PRIVILEGE_ESCALATION_DENIED", str(err), request_id
                )
            except ToolExecutionUnavailableError as err:
                return self._error_response(501, err.code, str(err), request_id)
            except DomainError as err:
                return self._error_response(400, err.code, str(err), request_id)

        # 5. Autonomous Action Execution (POST /api/v1/actions or POST /agent/actions)
        if (path in ("/api/v1/actions", "/agent/actions")) and method == "POST":
            if self.is_emergency_paused_for(tenant_id):
                return self._error_response(
                    503,
                    "EMERGENCY_PAUSE_ACTIVE",
                    "Autonomous payment processing is temporarily suspended by emergency control",
                    request_id,
                )

            req = body or {}
            try:
                amt_raw = req.get("amount_minor")
                if amt_raw is None:
                    return self._error_response(
                        422,
                        "INVALID_REQUEST_BODY",
                        "Missing required field: amount_minor",
                        request_id,
                    )
                if (
                    isinstance(amt_raw, (bool, float))
                    or not isinstance(amt_raw, int)
                    or amt_raw <= 0
                ):
                    return self._error_response(
                        422,
                        "INVALID_AMOUNT",
                        "amount_minor must be a positive integer in minor units",
                        request_id,
                        details={"received": amt_raw},
                    )

                qty_raw = req.get("quantity", 1)
                if (
                    isinstance(qty_raw, (bool, float))
                    or not isinstance(qty_raw, int)
                    or qty_raw <= 0
                ):
                    return self._error_response(
                        422,
                        "INVALID_QUANTITY",
                        "quantity must be a positive integer",
                        request_id,
                        details={"received": qty_raw},
                    )

                action_currency = req.get("currency")
                if not isinstance(action_currency, str) or not action_currency.strip():
                    return self._error_response(
                        422,
                        "MISSING_CURRENCY",
                        "currency must be an explicit non-empty ISO 4217 code",
                        request_id,
                    )

                sub = ActionSubmissionRequest(
                    action_id=req["action_id"],
                    principal_id=req["principal_id"],
                    agent_id=req["agent_id"],
                    domain=req.get("domain", "commerce"),
                    action=req.get("action", "purchase"),
                    resource_type=req.get("resource_type", "product"),
                    resource_id=req["resource_id"],
                    amount_minor=amt_raw,
                    currency=action_currency,
                    intent_purpose=req.get("intent_purpose", "procurement"),
                    variant_id=req["variant_id"],
                    quantity=qty_raw,
                    idempotency_key=req.get("idempotency_key"),
                    approval_id=req.get("approval_id"),
                )
            except (KeyError, ValueError, TypeError) as err:
                return self._error_response(
                    422, "INVALID_REQUEST_BODY", f"Missing or invalid field: {err}", request_id
                )

            # --- ACTOR IDENTITY BINDING (§14, §15, AP-009) ---
            identity_err = self._check_actor_identity(
                cred,
                tenant_id=tenant_id,
                agent_id=sub.agent_id,
                principal_id=sub.principal_id,
                request_id=request_id,
                context="action submission",
            )
            if identity_err is not None:
                return identity_err

            purpose, purpose_error = self._approval_intent_purpose(
                tenant_id,
                cred,
                sub.approval_id,
                req.get("intent_purpose"),
                "procurement",
                request_id,
            )
            if purpose_error is not None:
                return purpose_error

            try:
                action = ActionRequest(
                    action_id=sub.action_id,
                    tenant_id=tenant_id,
                    principal_id=sub.principal_id,
                    agent_id=sub.agent_id,
                    domain=sub.domain,
                    action=sub.action,
                    resource=ResourceRef(type=sub.resource_type, id=sub.resource_id),
                    requested_at=datetime.now(UTC),
                    intent=Intent(purpose=purpose),
                    amount=Money(sub.amount_minor, sub.currency),
                    authorization_mode=AuthorizationMode.AUTONOMOUS,
                )

                set_log_action_id(action.action_id)
                if sub.approval_id:
                    res: PurchaseExecutionResult = self.orchestrator.execute_approved_purchase(
                        approval_id=sub.approval_id,
                        action=action,
                        tenant_id=tenant_id,
                        variant_id=sub.variant_id,
                        quantity=sub.quantity,
                        idempotency_key=sub.idempotency_key,
                        trace_id=trace_id,
                    )
                else:
                    res = self.orchestrator.execute_purchase(
                        action=action,
                        tenant_id=tenant_id,
                        variant_id=sub.variant_id,
                        quantity=sub.quantity,
                        idempotency_key=sub.idempotency_key,
                        trace_id=trace_id,
                    )
                if res.payment is not None:
                    set_log_payment_id(res.payment.attempt_id)
                if res.order is not None:
                    set_log_order_id(res.order.order_id)
            except ApprovalAlreadyConsumedError as err:
                return self._error_response(409, "APPROVAL_ALREADY_CONSUMED", str(err), request_id)
            except ApprovalExpiredError as err:
                return self._error_response(409, err.code, str(err), request_id)
            except ApprovalBindingMismatchError as err:
                return self._error_response(422, "APPROVAL_BINDING_MISMATCH", str(err), request_id)
            except CrossTenantAccessError as err:
                return self._error_response(403, "CROSS_TENANT_ACCESS_DENIED", str(err), request_id)
            except PrivilegeEscalationAttemptError as err:
                return self._error_response(
                    403, "PRIVILEGE_ESCALATION_DENIED", str(err), request_id
                )
            except InsufficientInventoryError as err:
                return self._error_response(409, "INSUFFICIENT_INVENTORY", str(err), request_id)
            except CheckoutInProgressError as err:
                return self._error_response(409, "CHECKOUT_IN_PROGRESS", str(err), request_id)
            except IdempotencyInProgressError as err:
                return self._error_response(409, err.code, str(err), request_id)
            except DependencyUnavailableError as err:
                return self._error_response(503, "DEPENDENCY_UNAVAILABLE", str(err), request_id)
            except IdempotencyConflictError as err:
                return self._error_response(409, "IDEMPOTENCY_CONFLICT", str(err), request_id)
            except DomainError as err:
                return self._error_response(400, err.code, str(err), request_id)

            return 200, {
                "action_id": res.action_id,
                "status": res.status.value,
                "decision": res.decision.value,
                "order_id": res.order.order_id if res.order else None,
                "payment_id": res.payment.attempt_id if res.payment else None,
                "approval_id": res.approval.approval_id if res.approval else None,
                "rejection_reason": res.rejection_reason,
                "trace_id": trace_id,
            }

        # 6. Approvals (GET /api/v1/approvals or GET /api/v1/approvals/{id} or POST /api/v1/approvals/{id}/*)
        if path == "/api/v1/approvals" and method == "GET":
            pending_list: list[dict[str, Any]] = []
            if self.orchestrator._approval_repo is not None:
                repo = self.orchestrator._approval_repo
                pending_approvals = repo.list_pending(tenant_id)
                for a in pending_approvals:
                    # Approvals are tenant-scoped but not tenant-public: agents and
                    # ordinary humans only see requests bound to their own identity (§49, §50).
                    if not self._approval_visible_to(cred, a):
                        continue
                    pending_list.append(
                        {
                            "approval_id": a.approval_id,
                            "tenant_id": a.tenant_id,
                            "agent_id": a.binding.agent_id,
                            "principal_id": a.binding.principal_id,
                            "action_id": a.binding.action_id,
                            "status": a.status.value,
                            "amount_minor": a.binding.amount.minor_units,
                            "currency": a.binding.amount.currency,
                            "merchant_id": a.binding.merchant_id,
                            "resource_id": a.binding.resource_id,
                            "action_version": a.binding.action_version,
                            "intent_purpose": a.intent_purpose,
                            "requested_at": a.requested_at.isoformat(),
                        }
                    )
            return 200, {"approvals": pending_list}

        if path.startswith("/api/v1/approvals/") and method == "GET":
            parts = path.strip("/").split("/")
            if len(parts) == 4:
                approval_id = parts[3]
                if self.orchestrator._approval_repo is None:
                    return self._error_response(
                        404, "NOT_FOUND", "Approval repository not configured", request_id
                    )
                appr_obj = self.orchestrator._approval_repo.get(tenant_id, approval_id)
                if appr_obj is None:
                    return self._error_response(
                        404, "NOT_FOUND", f"Approval '{approval_id}' not found", request_id
                    )
                if not self._approval_visible_to(cred, appr_obj):
                    return self._error_response(
                        403,
                        "APPROVAL_AUTHORIZATION_DENIED",
                        f"Caller '{cred.principal_id}' may not read approval '{approval_id}'",
                        request_id,
                    )
                return 200, {
                    "approval_id": appr_obj.approval_id,
                    "tenant_id": appr_obj.tenant_id,
                    "agent_id": appr_obj.binding.agent_id,
                    "principal_id": appr_obj.binding.principal_id,
                    "action_id": appr_obj.binding.action_id,
                    "status": appr_obj.status.value,
                    "amount_minor": appr_obj.binding.amount.minor_units,
                    "currency": appr_obj.binding.amount.currency,
                    "merchant_id": appr_obj.binding.merchant_id,
                    "resource_id": appr_obj.binding.resource_id,
                    "action_version": appr_obj.binding.action_version,
                    "intent_purpose": appr_obj.intent_purpose,
                    "requested_at": appr_obj.requested_at.isoformat(),
                    "approver_id": appr_obj.approver_id,
                    "decided_at": appr_obj.decided_at.isoformat() if appr_obj.decided_at else None,
                    "reason": appr_obj.reason,
                }

        if path.startswith("/api/v1/approvals/") and method == "POST":
            parts = path.strip("/").split("/")
            if len(parts) == 5:
                approval_id = parts[3]
                sub_action = parts[4]
                req = body or {}

                if sub_action == "execute":
                    if self.is_emergency_paused_for(tenant_id):
                        return self._error_response(
                            503,
                            "EMERGENCY_PAUSE_ACTIVE",
                            "Autonomous payment processing is temporarily suspended by emergency control",
                            request_id,
                        )
                    appr = (
                        self.orchestrator._approval_repo.get(tenant_id, approval_id)
                        if self.orchestrator._approval_repo
                        else None
                    )
                    if appr is None:
                        return self._error_response(
                            404, "NOT_FOUND", f"Approval '{approval_id}' not found", request_id
                        )

                    # The caller must be entitled to act for the agent/principal the
                    # approval is bound to, and may never override bound parameters.
                    exec_err = self._authorize_approval_execution(cred, appr, request_id)
                    if exec_err is not None:
                        return exec_err
                    override_err = self._binding_override_error(appr, req, request_id)
                    if override_err is not None:
                        return override_err

                    # Cart checkout approvals dispatch to the multi-item pipeline (ADR-0006)
                    cart_for_approval = (
                        self.orchestrator._cart_repo.get(tenant_id, appr.binding.resource_id)
                        if self.orchestrator._cart_repo is not None
                        else None
                    )
                    if cart_for_approval is not None or str(req.get("resource_type", "")) == "cart":
                        try:
                            cart_action = ActionRequest(
                                action_id=appr.binding.action_id,
                                tenant_id=tenant_id,
                                principal_id=appr.binding.principal_id,
                                agent_id=appr.binding.agent_id,
                                domain=str(req.get("domain", "commerce")),
                                action="checkout",
                                resource=ResourceRef(type="cart", id=appr.binding.resource_id),
                                requested_at=datetime.now(UTC),
                                intent=Intent(
                                    purpose=appr.intent_purpose
                                    or str(req.get("intent_purpose", "cart checkout"))
                                ),
                                amount=Money(
                                    appr.binding.amount.minor_units,
                                    appr.binding.currency,
                                ),
                                authorization_mode=AuthorizationMode.AUTONOMOUS,
                                version=appr.binding.action_version,
                            )
                            cart_res = self.orchestrator.execute_approved_cart_purchase(
                                approval_id=approval_id,
                                action=cart_action,
                                tenant_id=tenant_id,
                                idempotency_key=req.get("idempotency_key"),
                                trace_id=trace_id,
                            )
                        except ApprovalAlreadyConsumedError as err:
                            return self._error_response(
                                409, "APPROVAL_ALREADY_CONSUMED", str(err), request_id
                            )
                        except ApprovalExpiredError as err:
                            return self._error_response(409, err.code, str(err), request_id)
                        except ApprovalBindingMismatchError as err:
                            return self._error_response(
                                422, "APPROVAL_BINDING_MISMATCH", str(err), request_id
                            )
                        except CrossTenantAccessError as err:
                            return self._error_response(
                                403, "CROSS_TENANT_ACCESS_DENIED", str(err), request_id
                            )
                        except PrivilegeEscalationAttemptError as err:
                            return self._error_response(
                                403, "PRIVILEGE_ESCALATION_DENIED", str(err), request_id
                            )
                        except InsufficientInventoryError as err:
                            return self._error_response(
                                409, "INSUFFICIENT_INVENTORY", str(err), request_id
                            )
                        except IdempotencyInProgressError as err:
                            return self._error_response(409, err.code, str(err), request_id)
                        except DependencyUnavailableError as err:
                            return self._error_response(503, err.code, str(err), request_id)
                        except IdempotencyConflictError as err:
                            return self._error_response(
                                409, "IDEMPOTENCY_CONFLICT", str(err), request_id
                            )
                        except DomainError as err:
                            return self._error_response(400, err.code, str(err), request_id)

                        cart_order_ids = [order.order_id for order in cart_res.orders]
                        return 200, {
                            "action_id": cart_res.action_id,
                            "status": cart_res.status.value,
                            "decision": cart_res.decision.value,
                            "cart_id": (
                                cart_res.cart.cart_id if cart_res.cart else appr.binding.resource_id
                            ),
                            "cart_status": cart_res.cart.status.value if cart_res.cart else None,
                            "order_id": cart_order_ids[0] if cart_order_ids else None,
                            "order_ids": cart_order_ids,
                            "payment_id": (
                                cart_res.payment.attempt_id if cart_res.payment else None
                            ),
                            "approval_id": approval_id,
                            "rejection_reason": cart_res.rejection_reason,
                            "trace_id": trace_id,
                        }

                    qty_raw = req.get("quantity", 1)
                    if (
                        isinstance(qty_raw, (bool, float))
                        or not isinstance(qty_raw, int)
                        or qty_raw <= 0
                    ):
                        return self._error_response(
                            422,
                            "INVALID_QUANTITY",
                            "quantity must be a positive integer",
                            request_id,
                            details={"received": qty_raw},
                        )

                    # Every bound field comes from the approval record. The caller may
                    # supply operational hints only; contradictions were rejected above.
                    action_id = appr.binding.action_id
                    agent_id = appr.binding.agent_id
                    principal_id = appr.binding.principal_id
                    resource_id = appr.binding.resource_id
                    variant_id = str(req.get("variant_id") or resource_id)
                    quantity = qty_raw
                    amount_minor = appr.binding.amount.minor_units
                    currency = appr.binding.currency

                    try:
                        action = ActionRequest(
                            action_id=action_id,
                            tenant_id=tenant_id,
                            principal_id=principal_id,
                            agent_id=agent_id,
                            domain=str(req.get("domain", "commerce")),
                            action=str(req.get("action", "purchase")),
                            resource=ResourceRef(
                                type=str(req.get("resource_type", "product")), id=resource_id
                            ),
                            requested_at=datetime.now(UTC),
                            intent=Intent(
                                purpose=appr.intent_purpose
                                or str(req.get("intent_purpose", "procurement"))
                            ),
                            amount=Money(amount_minor, currency),
                            authorization_mode=AuthorizationMode.AUTONOMOUS,
                            version=appr.binding.action_version,
                        )
                        res = self.orchestrator.execute_approved_purchase(
                            approval_id=approval_id,
                            action=action,
                            tenant_id=tenant_id,
                            variant_id=variant_id,
                            quantity=quantity,
                            idempotency_key=req.get("idempotency_key"),
                            trace_id=trace_id,
                        )
                    except ApprovalAlreadyConsumedError as err:
                        return self._error_response(
                            409, "APPROVAL_ALREADY_CONSUMED", str(err), request_id
                        )
                    except ApprovalExpiredError as err:
                        return self._error_response(409, err.code, str(err), request_id)
                    except ApprovalBindingMismatchError as err:
                        return self._error_response(
                            422, "APPROVAL_BINDING_MISMATCH", str(err), request_id
                        )
                    except CrossTenantAccessError as err:
                        return self._error_response(
                            403, "CROSS_TENANT_ACCESS_DENIED", str(err), request_id
                        )
                    except PrivilegeEscalationAttemptError as err:
                        return self._error_response(
                            403, "PRIVILEGE_ESCALATION_DENIED", str(err), request_id
                        )
                    except InsufficientInventoryError as err:
                        return self._error_response(
                            409, "INSUFFICIENT_INVENTORY", str(err), request_id
                        )
                    except IdempotencyInProgressError as err:
                        return self._error_response(409, err.code, str(err), request_id)
                    except DependencyUnavailableError as err:
                        return self._error_response(503, err.code, str(err), request_id)
                    except IdempotencyConflictError as err:
                        return self._error_response(
                            409, "IDEMPOTENCY_CONFLICT", str(err), request_id
                        )
                    except DomainError as err:
                        return self._error_response(400, err.code, str(err), request_id)

                    return 200, {
                        "action_id": res.action_id,
                        "status": res.status.value,
                        "decision": res.decision.value,
                        "order_id": res.order.order_id if res.order else None,
                        "payment_id": res.payment.attempt_id if res.payment else None,
                        "approval_id": approval_id,
                        "rejection_reason": res.rejection_reason,
                        "trace_id": trace_id,
                    }

                if cred.role is None:
                    return self._error_response(
                        403,
                        "AGENT_CANNOT_APPROVE",
                        f"Agent '{cred.principal_id}' cannot grant or reject human approvals (§2.1, §20, AP-009)",
                        request_id,
                        details={"principal_id": cred.principal_id, "role": "agent"},
                    )

                approver_id = str(req.get("approver_id") or cred.principal_id)
                reason = str(req.get("reason", ""))

                # The recorded approver is always the authenticated caller. A body
                # value naming somebody else is a forged approval attempt (§20, §66).
                if approver_id != cred.principal_id:
                    return self._error_response(
                        403,
                        "APPROVAL_AUTHORIZATION_DENIED",
                        "approver_id must match the authenticated principal",
                        request_id,
                        details={
                            "authenticated_principal": cred.principal_id,
                            "supplied_approver_id": approver_id,
                        },
                    )

                try:
                    if sub_action in ("approve", "grant"):
                        updated = self.orchestrator._approval_service.grant_approval(
                            approval_id=approval_id,
                            approver_id=approver_id,
                            tenant_id=tenant_id,
                            approver_role=cred.role,
                            caller_principal_id=cred.principal_id,
                        )
                    elif sub_action == "reject":
                        updated = self.orchestrator._approval_service.reject_approval(
                            approval_id=approval_id,
                            approver_id=approver_id,
                            reason=reason,
                            tenant_id=tenant_id,
                            approver_role=cred.role,
                            caller_principal_id=cred.principal_id,
                        )
                    else:
                        return self._error_response(
                            404, "NOT_FOUND", f"Unknown approval action '{sub_action}'", request_id
                        )
                except ApprovalAuthorizationError as err:
                    return self._error_response(403, err.code, str(err), request_id)
                except ApprovalConcurrencyError as err:
                    return self._error_response(409, err.code, str(err), request_id)
                except ApprovalExpiredError as err:
                    return self._error_response(409, err.code, str(err), request_id)
                except DomainError as err:
                    return self._error_response(400, err.code, str(err), request_id)

                return 200, {
                    "approval_id": updated.approval_id,
                    "status": updated.status.value,
                    "approver_id": updated.approver_id,
                }

        # 6c. ACP 2026-04-17 Checkout Sessions (§18.2, §18.3, ADR-0016)
        if (
            path in ("/api/v1/acp/checkout_sessions", "/api/v1/protocols/acp/checkout_sessions")
            or path.startswith("/api/v1/acp/checkout_sessions/")
            or path.startswith("/api/v1/protocols/acp/checkout_sessions/")
        ):
            api_version = headers.get("api-version") or headers.get("API-Version")
            if not api_version or api_version not in SUPPORTED_ACP_API_VERSIONS:
                return self._error_response(
                    400,
                    "UNSUPPORTED_PROTOCOL_VERSION",
                    f"Unsupported or missing API-Version: '{api_version}'. Supported: {sorted(SUPPORTED_ACP_API_VERSIONS)}",
                    request_id,
                )

            clean_acp_path = path.replace("/api/v1/protocols/acp/", "/api/v1/acp/")

            if method == "POST":
                idempotency_key = headers.get("idempotency-key") or headers.get("Idempotency-Key")
                if not idempotency_key:
                    return self._error_response(
                        400,
                        "IDEMPOTENCY_KEY_REQUIRED",
                        "Idempotency-Key header is required for ACP checkout session mutating requests (§18.3, §42)",
                        request_id,
                    )

                if self.is_emergency_paused_for(tenant_id):
                    return self._error_response(
                        503,
                        "EMERGENCY_PAUSE_ACTIVE",
                        "Autonomous payment processing is temporarily suspended by emergency control",
                        request_id,
                    )

                # Enforce actor-identity binding BEFORE idempotency replay or state mutation (§14, §15, ADR-0010, ADR-0016)
                if clean_acp_path == "/api/v1/acp/checkout_sessions":
                    req_body = body or {}
                    eff_agent_id = str(
                        req_body.get("agent_id")
                        or (cred.principal_id if cred.role is None else "agent_01")
                    )
                    asserted_principal = req_body.get("principal_id")
                    agent_repo = getattr(self.orchestrator, "_agent_repo", None)
                    agent = (
                        agent_repo.get(tenant_id, eff_agent_id) if agent_repo is not None else None
                    )
                    eff_principal_id = (
                        str(asserted_principal)
                        if asserted_principal is not None
                        else (
                            agent.principal_id
                            if agent is not None
                            else (cred.principal_id or "user_01")
                        )
                    )
                    identity_err = self._check_actor_identity(
                        cred,
                        tenant_id=tenant_id,
                        agent_id=eff_agent_id,
                        principal_id=eff_principal_id,
                        request_id=request_id,
                        context="ACP checkout session creation",
                    )
                    if identity_err is not None:
                        return identity_err
                else:
                    if clean_acp_path.endswith("/complete"):
                        target_session_id = clean_acp_path[
                            len("/api/v1/acp/checkout_sessions/") : -len("/complete")
                        ]
                    elif clean_acp_path.endswith("/cancel"):
                        target_session_id = clean_acp_path[
                            len("/api/v1/acp/checkout_sessions/") : -len("/cancel")
                        ]
                    elif clean_acp_path.endswith("/expire"):
                        target_session_id = clean_acp_path[
                            len("/api/v1/acp/checkout_sessions/") : -len("/expire")
                        ]
                    else:
                        target_session_id = clean_acp_path[len("/api/v1/acp/checkout_sessions/") :]
                    identity_err = self._authorize_acp_session_access(
                        cred,
                        tenant_id=tenant_id,
                        session_id=target_session_id,
                        request_id=request_id,
                        context="ACP checkout session mutation",
                    )
                    if identity_err is not None:
                        return identity_err

                raw_body = json.dumps(body or {}, sort_keys=True).encode("utf-8")
                req_hash = hashlib.sha256(raw_body).hexdigest()
                # Scope the key to the authenticated identity and endpoint (ADR-0016 §2,
                # ADR-0025, F-60) so another caller can never replay this caller's response.
                actor_kind = "agent" if cred.role is None else cred.role.value
                idem_key = (
                    f"acp:{actor_kind}:{cred.principal_id}:{clean_acp_path}:{idempotency_key}"
                )

                existing_record = self.idempotency_store.get(tenant_id, idem_key)
                if existing_record is not None:
                    if existing_record.request_hash == req_hash:
                        self._update_response_headers({"Idempotent-Replayed": "true"})
                        return (
                            existing_record.result_data.get("status_code", 200),
                            existing_record.result_data.get("body", {}),
                        )
                    return self._error_response(
                        409,
                        "IDEMPOTENCY_KEY_REUSED",
                        f"Idempotency-Key '{idempotency_key}' was previously used with a different request payload (§42)",
                        request_id,
                    )

                try:
                    if clean_acp_path == "/api/v1/acp/checkout_sessions":
                        session, cart = self.acp_session_service.create_session(
                            tenant_id=tenant_id,
                            principal_id=eff_principal_id,
                            agent_id=eff_agent_id,
                            items=(body or {}).get("items", []),
                            ttl_seconds=(body or {}).get("ttl_seconds", 3600),
                            api_version=api_version,
                        )
                        resp_body = to_acp_session_payload(
                            session, cart, orchestrator=self.orchestrator
                        )
                        self.idempotency_store.save(
                            tenant_id,
                            IdempotencyRecord(
                                key=idem_key,
                                tenant_id=tenant_id,
                                operation_type="acp_session_create",
                                request_hash=req_hash,
                                result_data={"status_code": 201, "body": resp_body},
                            ),
                        )
                        return 201, resp_body

                    if clean_acp_path.endswith("/complete"):
                        session_id = clean_acp_path[
                            len("/api/v1/acp/checkout_sessions/") : -len("/complete")
                        ]
                        session, result = self.acp_session_service.complete_session(
                            tenant_id=tenant_id,
                            session_id=session_id,
                            payment_data=(body or {}).get("payment_data"),
                            idempotency_key=idempotency_key,
                        )
                        updated_cart = self.acp_session_service.cart_repo.get(
                            tenant_id, session.cart_id
                        )
                        resp_body = {
                            "session": (
                                to_acp_session_payload(
                                    session, updated_cart, orchestrator=self.orchestrator
                                )
                                if updated_cart
                                else {}
                            ),
                            "result": {
                                "status": result.status.value,
                                "orders": [o.order_id for o in result.orders],
                            },
                        }
                        self.idempotency_store.save(
                            tenant_id,
                            IdempotencyRecord(
                                key=idem_key,
                                tenant_id=tenant_id,
                                operation_type="acp_session_complete",
                                request_hash=req_hash,
                                result_data={"status_code": 200, "body": resp_body},
                            ),
                        )
                        return 200, resp_body

                    if clean_acp_path.endswith("/cancel"):
                        session_id = clean_acp_path[
                            len("/api/v1/acp/checkout_sessions/") : -len("/cancel")
                        ]
                        session, cart = self.acp_session_service.cancel_session(
                            tenant_id=tenant_id,
                            session_id=session_id,
                        )
                        resp_body = to_acp_session_payload(
                            session, cart, orchestrator=self.orchestrator
                        )
                        self.idempotency_store.save(
                            tenant_id,
                            IdempotencyRecord(
                                key=idem_key,
                                tenant_id=tenant_id,
                                operation_type="acp_session_cancel",
                                request_hash=req_hash,
                                result_data={"status_code": 200, "body": resp_body},
                            ),
                        )
                        return 200, resp_body

                    if clean_acp_path.endswith("/expire"):
                        session_id = clean_acp_path[
                            len("/api/v1/acp/checkout_sessions/") : -len("/expire")
                        ]
                        session, cart = self.acp_session_service.expire_session(
                            tenant_id=tenant_id,
                            session_id=session_id,
                        )
                        resp_body = to_acp_session_payload(
                            session, cart, orchestrator=self.orchestrator
                        )
                        self.idempotency_store.save(
                            tenant_id,
                            IdempotencyRecord(
                                key=idem_key,
                                tenant_id=tenant_id,
                                operation_type="acp_session_expire",
                                request_hash=req_hash,
                                result_data={"status_code": 200, "body": resp_body},
                            ),
                        )
                        return 200, resp_body

                    # POST /api/v1/acp/checkout_sessions/{session_id} (update)
                    session_id = clean_acp_path[len("/api/v1/acp/checkout_sessions/") :]
                    session, cart = self.acp_session_service.update_session(
                        tenant_id=tenant_id,
                        session_id=session_id,
                        items=(body or {}).get("items"),
                    )
                    resp_body = to_acp_session_payload(
                        session, cart, orchestrator=self.orchestrator
                    )
                    self.idempotency_store.save(
                        tenant_id,
                        IdempotencyRecord(
                            key=idem_key,
                            tenant_id=tenant_id,
                            operation_type="acp_session_update",
                            request_hash=req_hash,
                            result_data={"status_code": 200, "body": resp_body},
                        ),
                    )
                    return 200, resp_body
                except AcpSessionNotFoundError as err:
                    return self._error_response(404, err.code, str(err), request_id, err.details)
                except AcpSessionStateError as err:
                    state_status = 409 if err.code == "CHECKOUT_IN_PROGRESS" else 400
                    return self._error_response(
                        state_status, err.code, str(err), request_id, err.details
                    )
                except AcpSessionError as err:
                    acp_err_status = 422 if err.code == "MISSING_CURRENCY" else 400
                    return self._error_response(
                        acp_err_status, err.code, str(err), request_id, err.details
                    )
                except DomainError as err:
                    return self._error_response(400, err.code, str(err), request_id)

            if method == "GET":
                session_id = clean_acp_path[len("/api/v1/acp/checkout_sessions/") :]
                identity_err = self._authorize_acp_session_access(
                    cred,
                    tenant_id=tenant_id,
                    session_id=session_id,
                    request_id=request_id,
                    context="ACP checkout session lookup",
                )
                if identity_err is not None:
                    return identity_err
                try:
                    session, cart = self.acp_session_service.get_session(
                        tenant_id=tenant_id, session_id=session_id
                    )
                    return 200, to_acp_session_payload(
                        session, cart, orchestrator=self.orchestrator
                    )
                except AcpSessionNotFoundError as err:
                    return self._error_response(404, err.code, str(err), request_id, err.details)
                except AcpSessionError as err:
                    acp_err_status = 422 if err.code == "MISSING_CURRENCY" else 400
                    return self._error_response(
                        acp_err_status, err.code, str(err), request_id, err.details
                    )
                except DomainError as err:
                    return self._error_response(400, err.code, str(err), request_id)

        # AP2 v0.2 Mandate Verification (§18.4, §18.5, ADR-0016)
        if (
            path.startswith("/api/v1/protocols/ap2/v0.2/checkouts/")
            and path.endswith("/mandates")
            and method == "POST"
        ):
            if self.is_emergency_paused_for(tenant_id):
                return self._error_response(
                    503,
                    "EMERGENCY_PAUSE_ACTIVE",
                    "Autonomous payment processing is temporarily suspended by emergency control",
                    request_id,
                )
            req_body = body or {}
            if "public_key" in req_body:
                return self._error_response(
                    422,
                    "INVALID_REQUEST_BODY",
                    "Untrusted request-body 'public_key' is not accepted; AP2 signatures require configured tenant trust anchors",
                    request_id,
                )
            co_jwt = req_body.get("checkout_jwt")
            co_mandate = req_body.get("checkout_mandate_sd_jwt")
            pm_mandate = req_body.get("payment_mandate_sd_jwt")
            if not co_jwt or not co_mandate or not pm_mandate:
                return self._error_response(
                    400,
                    "MALFORMED_PAYLOAD",
                    "Missing required checkout_jwt, checkout_mandate_sd_jwt, or payment_mandate_sd_jwt",
                    request_id,
                )
            trust_anchors = self._resolve_ap2_trust_anchors(tenant_id)
            if not trust_anchors:
                return self._error_response(
                    422,
                    "MANDATE_VERIFICATION_FAILED",
                    "No trusted AP2 verification key configured for tenant",
                    request_id,
                    {"reason": "untrusted_mandate"},
                )
            # Bind the mandate to the server-side checkout named in the path, after
            # authorizing the caller and before consuming the mandate (F-62, ADR-0016 §3
            # step 8, ADR-0025).
            ap2_session_id = path[len("/api/v1/protocols/ap2/v0.2/checkouts/") : -len("/mandates")]
            ap2_session = self.acp_session_repo.get(tenant_id, ap2_session_id)
            ap2_cart = (
                self.acp_session_service.cart_repo.get(tenant_id, ap2_session.cart_id)
                if ap2_session is not None
                else None
            )
            if ap2_session is None or ap2_cart is None:
                return self._error_response(
                    404,
                    "CHECKOUT_NOT_FOUND",
                    f"Checkout '{ap2_session_id}' not found",
                    request_id,
                )
            identity_err = self._check_actor_identity(
                cred,
                tenant_id=tenant_id,
                agent_id=ap2_cart.agent_id,
                principal_id=ap2_cart.principal_id,
                request_id=request_id,
                context="AP2 mandate presentation",
            )
            if identity_err is not None:
                return identity_err
            if not ap2_session.is_open or ap2_session.is_expired():
                return self._error_response(
                    409,
                    "CHECKOUT_NOT_OPEN",
                    f"Checkout '{ap2_session_id}' is '{ap2_session.status}' and cannot accept a mandate",
                    request_id,
                )
            cart_view = self.orchestrator.get_cart_payload(tenant_id, ap2_cart.cart_id) or {}
            bound_amount = cart_view.get("total_minor")
            bound_currency = cart_view.get("currency")
            bound_merchant = cart_view.get("merchant_id")
            bound_lines: dict[str, int] = {}
            for line in cart_view.get("items", []):
                line_variant = str(line.get("variant_id") or "")
                bound_lines[line_variant] = bound_lines.get(line_variant, 0) + int(
                    line.get("quantity") or 0
                )
            if (
                not isinstance(bound_amount, int)
                or not isinstance(bound_currency, str)
                or not bound_currency
                or not isinstance(bound_merchant, str)
                or not bound_merchant
                or not bound_lines
            ):
                return self._error_response(
                    409,
                    "CHECKOUT_NOT_PRICED",
                    f"Checkout '{ap2_session_id}' has no priced single-merchant cart to bind",
                    request_id,
                )
            body_mismatches: dict[str, dict[str, Any]] = {}
            for field_name, bound_value in (
                ("expected_amount_minor", bound_amount),
                ("expected_currency", bound_currency),
                ("expected_merchant_id", bound_merchant),
            ):
                supplied = req_body.get(field_name)
                if supplied is None:
                    continue
                if field_name == "expected_currency":
                    matches = str(supplied).upper() == bound_currency.upper()
                else:
                    matches = supplied == bound_value
                if not matches:
                    body_mismatches[field_name] = {"supplied": supplied, "bound": bound_value}
            if body_mismatches:
                return self._error_response(
                    422,
                    "AP2_BINDING_MISMATCH",
                    "Request expectations contradict the server-side checkout",
                    request_id,
                    {"mismatches": body_mismatches},
                )
            try:
                verified = self.ap2_mandate_verifier.verify_mandate(
                    tenant_id=tenant_id,
                    checkout_jwt_str=str(co_jwt),
                    checkout_mandate_sd_jwt=str(co_mandate),
                    payment_mandate_sd_jwt=str(pm_mandate),
                    trusted_keys=trust_anchors,
                    expected_merchant_id=bound_merchant,
                    expected_amount_minor=bound_amount,
                    expected_currency=bound_currency,
                    expected_line_items=bound_lines,
                    expected_checkout_id=ap2_session_id,
                )
                return 200, {
                    "status": "VERIFIED",
                    "checkout_id": ap2_session_id,
                    "mandate_id": verified.transaction_id,
                    "amount_minor": verified.amount_minor,
                    "currency": verified.currency,
                    "merchant_id": verified.merchant_id,
                    "order_ref": verified.order_ref,
                    "disclosures": verified.disclosures,
                }
            except MissingCurrencyError as err:
                return self._error_response(422, err.code, str(err), request_id, err.details)
            except MandateVerificationError as err:
                return self._error_response(422, err.code, str(err), request_id, err.details)
            except DomainError as err:
                return self._error_response(422, err.code, str(err), request_id)

        # 7. Protocol Adapter Endpoints (§107, §108)
        if (
            path in ("/api/v1/protocols/acp/checkout", "/api/v1/protocols/acp/actions")
            and method == "POST"
        ):
            if self.is_emergency_paused_for(tenant_id):
                return self._error_response(
                    503,
                    "EMERGENCY_PAUSE_ACTIVE",
                    "Autonomous payment processing is temporarily suspended by emergency control",
                    request_id,
                )
            try:
                acp_req = self.acp_adapter.parse_payload(body or {})
                if tenant_id and acp_req.buyer.tenant_id and tenant_id != acp_req.buyer.tenant_id:
                    return self._error_response(
                        403,
                        "CROSS_TENANT_ACCESS_DENIED",
                        "Header tenant does not match buyer tenant",
                        request_id,
                    )
                action, metadata = self.acp_adapter.to_action_request(acp_req, tenant_id=tenant_id)
            except MissingCurrencyError as err:
                return self._error_response(422, err.code, str(err), request_id, err.details)
            except UnsupportedPaymentAssetError as err:
                return self._error_response(422, err.code, str(err), request_id, err.details)
            except MandateVerificationError as err:
                return self._error_response(422, err.code, str(err), request_id, err.details)
            except MalformedPayloadError as err:
                return self._error_response(422, err.code, str(err), request_id, err.details)
            except UnsupportedProtocolVersionError as err:
                return self._error_response(400, err.code, str(err), request_id, err.details)
            except UnsupportedActionError as err:
                return self._error_response(400, err.code, str(err), request_id, err.details)
            except ProtocolError as err:
                return self._error_response(400, err.code, str(err), request_id, err.details)
            except DomainError as err:
                return self._error_response(422, err.code, str(err), request_id)

            # Protocol payloads may not assert an identity the credential does not own.
            identity_err = self._check_actor_identity(
                cred,
                tenant_id=tenant_id,
                agent_id=action.agent_id,
                principal_id=action.principal_id,
                request_id=request_id,
                context="ACP checkout",
            )
            if identity_err is not None:
                return identity_err

            try:
                res = self.orchestrator.execute_purchase(
                    action=action,
                    tenant_id=tenant_id,
                    variant_id=metadata.get("variant_id", ""),
                    quantity=metadata.get("quantity", 1),
                    idempotency_key=metadata.get("idempotency_key"),
                    trace_id=trace_id,
                )
            except CrossTenantAccessError as err:
                return self._error_response(403, "CROSS_TENANT_ACCESS_DENIED", str(err), request_id)
            except PrivilegeEscalationAttemptError as err:
                return self._error_response(
                    403, "PRIVILEGE_ESCALATION_DENIED", str(err), request_id
                )
            except InsufficientInventoryError as err:
                return self._error_response(409, "INSUFFICIENT_INVENTORY", str(err), request_id)
            except CheckoutInProgressError as err:
                return self._error_response(409, "CHECKOUT_IN_PROGRESS", str(err), request_id)
            except IdempotencyInProgressError as err:
                return self._error_response(409, err.code, str(err), request_id)
            except DependencyUnavailableError as err:
                return self._error_response(503, "DEPENDENCY_UNAVAILABLE", str(err), request_id)
            except IdempotencyConflictError as err:
                return self._error_response(409, "IDEMPOTENCY_CONFLICT", str(err), request_id)
            except DomainError as err:
                return self._error_response(400, err.code, str(err), request_id)

            acp_resp = self.acp_adapter.from_execution_result(acp_req, res)
            acp_dict = acp_resp.to_dict()
            acp_dict["trace_id"] = trace_id
            return 200, acp_dict

        if (
            path in ("/api/v1/protocols/ap2/mandates", "/api/v1/protocols/ap2/payments")
            and method == "POST"
        ):
            if self.is_emergency_paused_for(tenant_id):
                return self._error_response(
                    503,
                    "EMERGENCY_PAUSE_ACTIVE",
                    "Autonomous payment processing is temporarily suspended by emergency control",
                    request_id,
                )
            try:
                ap2_req = self.ap2_adapter.parse_payload(body or {})
                if tenant_id and ap2_req.payer.tenant_id and tenant_id != ap2_req.payer.tenant_id:
                    return self._error_response(
                        403,
                        "CROSS_TENANT_ACCESS_DENIED",
                        "Header tenant does not match payer tenant",
                        request_id,
                    )
                action, metadata = self.ap2_adapter.to_action_request(ap2_req, tenant_id=tenant_id)
            except MissingCurrencyError as err:
                return self._error_response(422, err.code, str(err), request_id, err.details)
            except UnsupportedPaymentAssetError as err:
                return self._error_response(422, err.code, str(err), request_id, err.details)
            except MandateVerificationError as err:
                return self._error_response(422, err.code, str(err), request_id, err.details)
            except MalformedPayloadError as err:
                return self._error_response(422, err.code, str(err), request_id, err.details)
            except UnsupportedProtocolVersionError as err:
                return self._error_response(400, err.code, str(err), request_id, err.details)
            except UnsupportedActionError as err:
                return self._error_response(400, err.code, str(err), request_id, err.details)
            except ProtocolError as err:
                return self._error_response(400, err.code, str(err), request_id, err.details)
            except DomainError as err:
                return self._error_response(422, err.code, str(err), request_id)

            # Protocol payloads may not assert an identity the credential does not own.
            identity_err = self._check_actor_identity(
                cred,
                tenant_id=tenant_id,
                agent_id=action.agent_id,
                principal_id=action.principal_id,
                request_id=request_id,
                context="AP2 payment",
            )
            if identity_err is not None:
                return identity_err

            try:
                v_id = metadata.get("variant_id", "")
                # No auto-provisioning: unknown variants fail closed in
                # execute_purchase (VARIANT_NOT_FOUND) rather than being created
                # at an attacker-declared price (§2.4).
                res = self.orchestrator.execute_purchase(
                    action=action,
                    tenant_id=tenant_id,
                    variant_id=v_id,
                    quantity=metadata.get("quantity", 1),
                    idempotency_key=metadata.get("idempotency_key"),
                    trace_id=trace_id,
                )
            except CrossTenantAccessError as err:
                return self._error_response(403, "CROSS_TENANT_ACCESS_DENIED", str(err), request_id)
            except PrivilegeEscalationAttemptError as err:
                return self._error_response(
                    403, "PRIVILEGE_ESCALATION_DENIED", str(err), request_id
                )
            except InsufficientInventoryError as err:
                return self._error_response(409, "INSUFFICIENT_INVENTORY", str(err), request_id)
            except IdempotencyInProgressError as err:
                return self._error_response(409, err.code, str(err), request_id)
            except DependencyUnavailableError as err:
                return self._error_response(503, err.code, str(err), request_id)
            except IdempotencyConflictError as err:
                return self._error_response(409, err.code, str(err), request_id)
            except DomainError as err:
                return self._error_response(400, err.code, str(err), request_id)

            ap2_resp = self.ap2_adapter.from_execution_result(ap2_req, res)
            ap2_dict = ap2_resp.to_dict()
            ap2_dict["trace_id"] = trace_id
            return 200, ap2_dict

        if (
            path in ("/api/v1/protocols/uap/rpc", "/api/v1/protocols/uap/messages")
            and method == "POST"
        ):
            if self.is_emergency_paused_for(tenant_id):
                return self._error_response(
                    503,
                    "EMERGENCY_PAUSE_ACTIVE",
                    "Autonomous payment processing is temporarily suspended by emergency control",
                    request_id,
                )
            try:
                uap_req = self.uap_adapter.parse_payload(body or {})
                if tenant_id and uap_req.header.tenant and tenant_id != uap_req.header.tenant:
                    return self._error_response(
                        403,
                        "CROSS_TENANT_ACCESS_DENIED",
                        "Header tenant does not match message tenant",
                        request_id,
                    )
                action, metadata = self.uap_adapter.to_action_request(uap_req, tenant_id=tenant_id)
            except MissingCurrencyError as err:
                return self._error_response(422, err.code, str(err), request_id, err.details)
            except UnsupportedPaymentAssetError as err:
                return self._error_response(422, err.code, str(err), request_id, err.details)
            except MandateVerificationError as err:
                return self._error_response(422, err.code, str(err), request_id, err.details)
            except MalformedPayloadError as err:
                return self._error_response(422, err.code, str(err), request_id, err.details)
            except UnsupportedProtocolVersionError as err:
                return self._error_response(400, err.code, str(err), request_id, err.details)
            except UnsupportedActionError as err:
                return self._error_response(400, err.code, str(err), request_id, err.details)
            except ProtocolError as err:
                return self._error_response(400, err.code, str(err), request_id, err.details)
            except DomainError as err:
                return self._error_response(422, err.code, str(err), request_id)

            # Protocol payloads may not assert an identity the credential does not own.
            identity_err = self._check_actor_identity(
                cred,
                tenant_id=tenant_id,
                agent_id=action.agent_id,
                principal_id=action.principal_id,
                request_id=request_id,
                context="UAP invocation",
            )
            if identity_err is not None:
                return identity_err

            try:
                v_id = metadata.get("variant_id", "")
                # No auto-provisioning: unknown variants fail closed in
                # execute_purchase (VARIANT_NOT_FOUND) rather than being created
                # at an attacker-declared price (§2.4).
                res = self.orchestrator.execute_purchase(
                    action=action,
                    tenant_id=tenant_id,
                    variant_id=v_id,
                    quantity=metadata.get("quantity", 1),
                    idempotency_key=metadata.get("idempotency_key"),
                    trace_id=trace_id,
                )
            except CrossTenantAccessError as err:
                return self._error_response(403, "CROSS_TENANT_ACCESS_DENIED", str(err), request_id)
            except PrivilegeEscalationAttemptError as err:
                return self._error_response(
                    403, "PRIVILEGE_ESCALATION_DENIED", str(err), request_id
                )
            except InsufficientInventoryError as err:
                return self._error_response(409, "INSUFFICIENT_INVENTORY", str(err), request_id)
            except IdempotencyInProgressError as err:
                return self._error_response(409, err.code, str(err), request_id)
            except DependencyUnavailableError as err:
                return self._error_response(503, err.code, str(err), request_id)
            except IdempotencyConflictError as err:
                return self._error_response(409, err.code, str(err), request_id)
            except DomainError as err:
                return self._error_response(400, err.code, str(err), request_id)

            uap_resp = self.uap_adapter.from_execution_result(uap_req, res)
            uap_dict = uap_resp.to_dict()
            uap_dict["trace_id"] = trace_id
            return 200, uap_dict

        if (
            path in ("/api/v1/protocols/x402/pay", "/api/v1/protocols/x402/challenge")
            and method == "POST"
        ):
            if self.is_emergency_paused_for(tenant_id):
                return self._error_response(
                    503,
                    "EMERGENCY_PAUSE_ACTIVE",
                    "Autonomous payment processing is temporarily suspended by emergency control",
                    request_id,
                )
            try:
                x402_req = self.x402_adapter.parse_payload(body or {})
                if tenant_id and x402_req.tenant_id and tenant_id != x402_req.tenant_id:
                    return self._error_response(
                        403,
                        "CROSS_TENANT_ACCESS_DENIED",
                        "Header tenant does not match payload tenant",
                        request_id,
                    )
                action, metadata = self.x402_adapter.to_action_request(
                    x402_req, tenant_id=tenant_id
                )
            except MissingCurrencyError as err:
                return self._error_response(422, err.code, str(err), request_id, err.details)
            except UnsupportedPaymentAssetError as err:
                return self._error_response(422, err.code, str(err), request_id, err.details)
            except MandateVerificationError as err:
                return self._error_response(422, err.code, str(err), request_id, err.details)
            except MalformedPayloadError as err:
                return self._error_response(422, err.code, str(err), request_id, err.details)
            except UnsupportedProtocolVersionError as err:
                return self._error_response(400, err.code, str(err), request_id, err.details)
            except UnsupportedActionError as err:
                return self._error_response(400, err.code, str(err), request_id, err.details)
            except ProtocolError as err:
                return self._error_response(400, err.code, str(err), request_id, err.details)
            except DomainError as err:
                return self._error_response(422, err.code, str(err), request_id)

            # Protocol payloads may not assert an identity the credential does not own.
            identity_err = self._check_actor_identity(
                cred,
                tenant_id=tenant_id,
                agent_id=action.agent_id,
                principal_id=action.principal_id,
                request_id=request_id,
                context="x402 payment",
            )
            if identity_err is not None:
                return identity_err

            try:
                v_id = metadata.get("variant_id", "")
                # No auto-provisioning: unknown variants fail closed in
                # execute_purchase (VARIANT_NOT_FOUND) rather than being created
                # at an attacker-declared price (§2.4).
                res = self.orchestrator.execute_purchase(
                    action=action,
                    tenant_id=tenant_id,
                    variant_id=v_id,
                    quantity=metadata.get("quantity", 1),
                    idempotency_key=metadata.get("idempotency_key"),
                    trace_id=trace_id,
                )
            except CrossTenantAccessError as err:
                return self._error_response(403, "CROSS_TENANT_ACCESS_DENIED", str(err), request_id)
            except PrivilegeEscalationAttemptError as err:
                return self._error_response(
                    403, "PRIVILEGE_ESCALATION_DENIED", str(err), request_id
                )
            except InsufficientInventoryError as err:
                return self._error_response(409, "INSUFFICIENT_INVENTORY", str(err), request_id)
            except IdempotencyInProgressError as err:
                return self._error_response(409, err.code, str(err), request_id)
            except DependencyUnavailableError as err:
                return self._error_response(503, err.code, str(err), request_id)
            except IdempotencyConflictError as err:
                return self._error_response(409, err.code, str(err), request_id)
            except DomainError as err:
                return self._error_response(400, err.code, str(err), request_id)

            x402_resp = self.x402_adapter.from_execution_result(x402_req, res)
            x402_dict = x402_resp.to_dict()
            x402_dict["trace_id"] = trace_id
            return 200, x402_dict

        return self._error_response(
            404, "ENDPOINT_NOT_FOUND", f"Cannot {method} {path}", request_id
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """ASGI 3.0 interface implementation, delegating to AsgiServingApp (§14, ADR-0012)."""
        await self._serving_app(scope, receive, send)


_DEFAULT_ROLE_SENTINEL = object()


class UnconfiguredClientAuthError(RuntimeError):
    """Raised when ApiTestClient makes a request requiring authentication without an explicit caller persona or credentials (§14)."""


class ApiTestClient:
    """Fast, synchronous client for testing the AgentPay HTTP API with explicit test authentication."""

    def __init__(
        self,
        app: AgentPayApiApp,
        default_tenant: str = "tenant_01",
        default_role: UserRole | None = None,
        auth_mode: str = "unconfigured",
    ) -> None:
        self.app = app
        self.default_tenant = default_tenant
        self.default_role = default_role
        self._tokens_by_tenant: dict[str, str] = {}
        self._api_keys_by_tenant: dict[str, str] = {}
        self._auth_mode: str = auth_mode
        self._active_principal: str | None = None
        self._active_role: UserRole | None = default_role
        self._active_scopes: tuple[str, ...] | None = None

    def _clone(self) -> ApiTestClient:
        """Create an immutable context clone sharing app and token caches."""
        clone = ApiTestClient(
            app=self.app,
            default_tenant=self.default_tenant,
            default_role=self.default_role,
            auth_mode=self._auth_mode,
        )
        clone._tokens_by_tenant = self._tokens_by_tenant
        clone._api_keys_by_tenant = self._api_keys_by_tenant
        clone._active_principal = self._active_principal
        clone._active_role = self._active_role
        clone._active_scopes = self._active_scopes
        return clone

    def as_admin(
        self,
        tenant_id: str | None = None,
        principal_id: str | None = None,
        scopes: tuple[str, ...] | None = None,
    ) -> ApiTestClient:
        """Return a client context configured with valid administrator credentials (§14, §67)."""
        clone = self._clone()
        clone.default_tenant = tenant_id or self.default_tenant
        clone._auth_mode = "admin"
        clone.default_role = UserRole.ADMIN
        clone._active_principal = principal_id or "usr_test_admin"
        clone._active_role = UserRole.ADMIN
        clone._active_scopes = scopes
        return clone

    def as_system_admin(
        self,
        principal_id: str = "sys_admin",
        scopes: tuple[str, ...] = ("*", "platform:admin"),
    ) -> ApiTestClient:
        """Return a client context configured with platform-level system authority (§14, §67)."""
        return self.as_admin(tenant_id="SYSTEM", principal_id=principal_id, scopes=scopes)

    def as_agent(
        self,
        agent_id: str = "agent_01",
        tenant_id: str | None = None,
    ) -> ApiTestClient:
        """Return a client context configured with valid agent credentials (§14, §15)."""
        clone = self._clone()
        clone.default_tenant = tenant_id or self.default_tenant
        clone._auth_mode = "agent"
        clone.default_role = None
        clone._active_principal = agent_id
        clone._active_role = None
        return clone

    def as_unauthenticated(self) -> ApiTestClient:
        """Return a client context with credential auto-injection explicitly disabled (§14)."""
        clone = self._clone()
        clone._auth_mode = "unauthenticated"
        clone.default_role = None
        clone._active_principal = None
        clone._active_role = None
        return clone

    def as_buyer(
        self,
        tenant_id: str | None = None,
        principal_id: str = "usr_test_buyer",
    ) -> ApiTestClient:
        """Return a client context configured with standard buyer credentials (§14).

        ``principal_id`` lets a test authenticate as the specific human principal a
        fixture has delegated to an agent, instead of asserting that identity in a
        request body, which the API now correctly rejects (§14, §15).
        """
        clone = self._clone()
        clone.default_tenant = tenant_id or self.default_tenant
        clone._auth_mode = "buyer"
        clone.default_role = UserRole.BUYER
        clone._active_principal = principal_id
        clone._active_role = UserRole.BUYER
        return clone

    def create_token(
        self,
        tenant_id: str = "tenant_01",
        principal_id: str | None = None,
        role: UserRole | None = UserRole.BUYER,
        status: CredentialStatus = CredentialStatus.ACTIVE,
        expires_at: datetime | None = None,
        scopes: tuple[str, ...] | None = None,
        raw_token: str | None = None,
    ) -> str:
        """Create and store a Bearer token credential in the app's credential repository."""
        if role in (UserRole.ADMIN, UserRole.AGENT_OPERATOR):
            effective_principal = principal_id or "usr_test_admin"
            effective_scopes = (
                scopes
                if scopes is not None
                else ("admin", "operator", "commerce:read", "commerce:write")
            )
        elif role is None:
            effective_principal = principal_id or "agent_01"
            effective_scopes = (
                scopes if scopes is not None else ("agent", "commerce:read", "commerce:write")
            )
        else:
            effective_principal = principal_id or "usr_test_buyer"
            effective_scopes = scopes if scopes is not None else ("commerce:read", "commerce:write")

        token = raw_token or f"test_bearer_{tenant_id}_{secrets.token_urlsafe(32)}"
        secret_hash = Credential.hash_secret(token)
        cred_id = f"cred_{uuid.uuid4().hex[:8]}"
        exp = expires_at or datetime(2099, 1, 1, tzinfo=UTC)

        cred = Credential(
            credential_id=cred_id,
            tenant_id=tenant_id,
            principal_id=effective_principal,
            credential_type=CredentialType.BEARER_TOKEN,
            secret_hash=secret_hash,
            expires_at=exp,
            status=status,
            role=role,
            scopes=effective_scopes,
        )
        if hasattr(self.app, "credential_repo") and self.app.credential_repo is not None:
            self.app.credential_repo.save(tenant_id, cred)
        return token

    def create_api_key(
        self,
        tenant_id: str = "tenant_01",
        principal_id: str | None = None,
        role: UserRole | None = UserRole.BUYER,
        status: CredentialStatus = CredentialStatus.ACTIVE,
        expires_at: datetime | None = None,
        scopes: tuple[str, ...] | None = None,
        raw_key: str | None = None,
    ) -> str:
        """Create and store an API key credential in the app's credential repository."""
        if role in (UserRole.ADMIN, UserRole.AGENT_OPERATOR):
            effective_principal = principal_id or "usr_test_admin"
            effective_scopes = (
                scopes
                if scopes is not None
                else ("admin", "operator", "commerce:read", "commerce:write")
            )
        elif role is None:
            effective_principal = principal_id or "agent_01"
            effective_scopes = (
                scopes if scopes is not None else ("agent", "commerce:read", "commerce:write")
            )
        else:
            effective_principal = principal_id or "usr_test_buyer"
            effective_scopes = scopes if scopes is not None else ("commerce:read", "commerce:write")

        key = raw_key or f"apk_{tenant_id}_{secrets.token_urlsafe(32)}"
        secret_hash = Credential.hash_secret(key)
        cred_id = f"cred_apk_{uuid.uuid4().hex[:8]}"
        exp = expires_at or datetime(2099, 1, 1, tzinfo=UTC)

        cred = Credential(
            credential_id=cred_id,
            tenant_id=tenant_id,
            principal_id=effective_principal,
            credential_type=CredentialType.API_KEY,
            secret_hash=secret_hash,
            expires_at=exp,
            status=status,
            role=role,
            scopes=effective_scopes,
        )
        if hasattr(self.app, "credential_repo") and self.app.credential_repo is not None:
            self.app.credential_repo.save(tenant_id, cred)
        return key

    def get_or_create_token(
        self,
        tenant_id: str,
        role: UserRole | object | None = _DEFAULT_ROLE_SENTINEL,
        principal_id: str | None = None,
        scopes: tuple[str, ...] | None = None,
    ) -> str:
        """Retrieve cached token or provision a new one for the given tenant, principal, and role."""
        effective_role: UserRole | None
        if role is _DEFAULT_ROLE_SENTINEL:
            effective_role = self.default_role
        else:
            if role is not None and not isinstance(role, UserRole):
                raise TypeError(f"Expected UserRole or None, got {type(role).__name__}")
            effective_role = role

        if effective_role in (UserRole.ADMIN, UserRole.AGENT_OPERATOR):
            pid = principal_id or "usr_test_admin"
            eff_scopes = (
                scopes
                if scopes is not None
                else ("admin", "operator", "commerce:read", "commerce:write")
            )
        elif effective_role is None:
            pid = principal_id or "agent_01"
            eff_scopes = (
                scopes if scopes is not None else ("agent", "commerce:read", "commerce:write")
            )
        else:
            pid = principal_id or "usr_test_buyer"
            eff_scopes = scopes if scopes is not None else ("commerce:read", "commerce:write")

        role_key = effective_role.value if effective_role is not None else "none"
        # Scopes are part of the cache identity: two tokens for the same principal
        # with different grants must not be silently interchanged (§14, §17).
        scope_key = ",".join(sorted(eff_scopes))
        key = f"{tenant_id}:{pid}:{role_key}:{scope_key}"
        if key not in self._tokens_by_tenant:
            self._tokens_by_tenant[key] = self.create_token(
                tenant_id=tenant_id,
                principal_id=pid,
                role=effective_role,
                scopes=eff_scopes,
            )
        return self._tokens_by_tenant[key]

    @property
    def last_response_headers(self) -> dict[str, str]:
        """Return response headers from the most recent request."""
        return self.app.last_response_headers

    def request(
        self,
        method: str,
        path: str,
        headers: dict[str, str] | None = None,
        json_body: Any = None,
        auth: bool = True,
        raw_body: bytes | None = None,
        peer_address: str | None = None,
    ) -> ApiResponse:
        hdrs = {k.lower(): v for k, v in (headers or {}).items()}

        clean_path = path.partition("?")[0].rstrip("/") or "/"
        require_obs_auth = getattr(self.app, "require_observability_auth", False)
        is_public_path = clean_path in (
            "/api/v1/health",
            "/api/v1/ready",
            "/ready",
            "/openapi.json",
            "/api/v1/webhooks/payments",
            "/api/v1/webhooks/razorpay",
            "/api/v1/webhooks/stripe",
            "/.well-known/agent-commerce",
            "/.well-known/agent-capability.json",
            "/.well-known/agent-configuration",
        ) or (not require_obs_auth and clean_path in ("/api/v1/metrics", "/api/v1/security/sbom"))

        # Explicit authentication management (§14)
        if auth and not is_public_path:
            has_explicit_auth = "authorization" in hdrs or "x-api-key" in hdrs
            if not has_explicit_auth:
                if self._auth_mode == "unauthenticated":
                    pass  # Explicitly stripped credentials; hits endpoint unauthenticated
                elif self._auth_mode == "admin":
                    target_tenant = (
                        hdrs.get("x-tenant-id")
                        or self.app._extract_protocol_tenant(path, json_body)
                        or self.default_tenant
                    )
                    eff_scopes = (
                        self._active_scopes
                        if self._active_scopes is not None
                        else ("admin", "operator", "commerce:read", "commerce:write")
                    )
                    token = self.get_or_create_token(
                        tenant_id=target_tenant,
                        role=UserRole.ADMIN,
                        principal_id=self._active_principal or "usr_test_admin",
                        scopes=eff_scopes,
                    )
                    hdrs["authorization"] = f"Bearer {token}"
                elif self._auth_mode == "agent":
                    target_tenant = (
                        hdrs.get("x-tenant-id")
                        or self.app._extract_protocol_tenant(path, json_body)
                        or self.default_tenant
                    )
                    token = self.get_or_create_token(
                        tenant_id=target_tenant,
                        role=None,
                        principal_id=self._active_principal or "agent_01",
                        scopes=("agent", "commerce:read", "commerce:write"),
                    )
                    hdrs["authorization"] = f"Bearer {token}"
                elif self._auth_mode in ("buyer", "default"):
                    target_tenant = (
                        hdrs.get("x-tenant-id")
                        or self.app._extract_protocol_tenant(path, json_body)
                        or self.default_tenant
                    )
                    token = self.get_or_create_token(
                        tenant_id=target_tenant,
                        role=UserRole.BUYER,
                        principal_id=self._active_principal or "usr_test_buyer",
                        scopes=("commerce:read", "commerce:write"),
                    )
                    hdrs["authorization"] = f"Bearer {token}"
                elif self._auth_mode == "unconfigured":
                    raise UnconfiguredClientAuthError(
                        f"ApiTestClient requires explicit caller persona on protected endpoint '{path}'. "
                        "Use .as_buyer(), .as_admin(), .as_agent(), or .as_unauthenticated(), "
                        "or supply an explicit Authorization or X-API-Key header (§14)."
                    )

        # Strict Content-Type enforcement (§17, Feature 17): Auto-inject Content-Type for mutating requests with body
        # unless test deliberately specified or omitted it via "__OMIT__".
        if method.upper() in ("POST", "PUT", "PATCH") and (json_body is not None or raw_body):
            if "content-type" not in hdrs:
                hdrs["content-type"] = "application/json"
            elif hdrs["content-type"] == "__OMIT__":
                del hdrs["content-type"]

        return self.app.handle_request(
            method,
            path,
            hdrs,
            json_body,
            raw_body=raw_body,
            peer_address=peer_address or "127.0.0.1",
        )

    def request_with_headers(
        self,
        method: str,
        path: str,
        headers: dict[str, str] | None = None,
        json_body: Any = None,
        auth: bool = True,
        raw_body: bytes | None = None,
        peer_address: str | None = None,
    ) -> tuple[int, dict[str, Any], dict[str, str]]:
        resp = self.request(
            method,
            path,
            headers=headers,
            json_body=json_body,
            auth=auth,
            raw_body=raw_body,
            peer_address=peer_address,
        )
        return resp.status_code, resp.body, resp.headers

    def get(
        self,
        path: str,
        headers: dict[str, str] | None = None,
        auth: bool = True,
    ) -> ApiResponse:
        return self.request("GET", path, headers=headers, auth=auth)

    def post(
        self,
        path: str,
        json_body: Any = None,
        headers: dict[str, str] | None = None,
        auth: bool = True,
    ) -> ApiResponse:
        return self.request("POST", path, headers=headers, json_body=json_body, auth=auth)

    def post_webhook(
        self,
        event_type: str,
        payload: dict[str, Any],
        tenant_id: str = "tenant_01",
        secret: str | None = None,
        timestamp: int | None = None,
        custom_signature: str | None = None,
        headers: dict[str, str] | None = None,
        raw_body: bytes | None = None,
    ) -> ApiResponse:
        """Submit a signed provider payment webhook event (§61)."""
        full_payload = dict(payload)
        if "event_type" not in full_payload:
            full_payload["event_type"] = event_type
        if "tenant_id" not in full_payload and tenant_id:
            full_payload["tenant_id"] = tenant_id

        ts_int = timestamp if timestamp is not None else int(datetime.now(UTC).timestamp())
        raw_json = json.dumps(full_payload, separators=(",", ":"), sort_keys=True)
        # Always capture raw bytes so the handler verifies the exact byte
        # sequence (Stripe convention: HMAC over `timestamp.raw_body`).
        effective_raw_body = raw_body if raw_body is not None else raw_json.encode("utf-8")
        canonical = f"{ts_int}.".encode() + effective_raw_body

        effective_secret = (
            secret
            if secret is not None
            else getattr(self.app, "webhook_secret", "whsec_test_secret_32bytes_minimum_length")
        )

        hdrs: dict[str, str] = {}
        if tenant_id:
            hdrs["x-tenant-id"] = tenant_id
        hdrs["x-webhook-timestamp"] = str(ts_int)

        if custom_signature == "__OMIT__":
            pass  # omit signature header for testing missing header
        elif custom_signature is not None:
            hdrs["x-webhook-signature"] = custom_signature
        else:
            hdrs["x-webhook-signature"] = hmac.new(
                effective_secret.encode("utf-8"),
                canonical,
                hashlib.sha256,
            ).hexdigest()

        if headers:
            hdrs.update(headers)

        return self.request(
            "POST",
            "/api/v1/webhooks/payments",
            headers=hdrs,
            json_body=full_payload,
            auth=False,
            raw_body=effective_raw_body,
        )

    def post_razorpay_webhook(
        self,
        payload: dict[str, Any] | bytes,
        secret: str | None = None,
        custom_signature: str | None = None,
        headers: dict[str, str] | None = None,
        raw_body: bytes | None = None,
    ) -> ApiResponse:
        """Submit a signed Razorpay webhook event with X-Razorpay-Signature (§61)."""
        effective_secret = (
            secret
            if secret is not None
            else (
                getattr(self.app, "razorpay_webhook_secret", None)
                or getattr(self.app, "webhook_secret", None)
                or "whsec_test_secret_32bytes_minimum_length"
            )
        )
        body_bytes: bytes
        json_body: Any
        if isinstance(payload, bytes):
            body_bytes = payload
            try:
                json_body = json.loads(payload.decode("utf-8")) if payload else None
            except Exception:
                json_body = None
        else:
            json_body = payload
            body_bytes = (
                raw_body
                if raw_body is not None
                else json.dumps(payload, separators=(",", ":")).encode("utf-8")
            )

        hdrs: dict[str, str] = {}
        if custom_signature == "__OMIT__":
            pass
        elif custom_signature is not None:
            hdrs["x-razorpay-signature"] = custom_signature
        else:
            hdrs["x-razorpay-signature"] = hmac.new(
                effective_secret.encode("utf-8"),
                body_bytes,
                hashlib.sha256,
            ).hexdigest()

        if headers:
            hdrs.update(headers)

        return self.request(
            "POST",
            "/api/v1/webhooks/razorpay",
            headers=hdrs,
            json_body=json_body,
            auth=False,
            raw_body=body_bytes,
        )

    def post_stripe_webhook(
        self,
        payload: dict[str, Any] | bytes,
        secret: str | None = None,
        timestamp: int | None = None,
        custom_signature: str | None = None,
        headers: dict[str, str] | None = None,
        raw_body: bytes | None = None,
    ) -> ApiResponse:
        """Submit a signed Stripe webhook event with Stripe-Signature (§61)."""
        effective_secret = (
            secret
            if secret is not None
            else (
                getattr(self.app, "stripe_webhook_secret", None)
                or getattr(self.app, "webhook_secret", None)
                or "whsec_test_secret_32bytes_minimum_length"
            )
        )
        body_bytes: bytes
        json_body: Any
        if isinstance(payload, bytes):
            body_bytes = payload
            try:
                json_body = json.loads(payload.decode("utf-8")) if payload else None
            except Exception:
                json_body = None
        else:
            json_body = payload
            body_bytes = (
                raw_body
                if raw_body is not None
                else json.dumps(payload, separators=(",", ":")).encode("utf-8")
            )

        ts_int = timestamp if timestamp is not None else int(datetime.now(UTC).timestamp())
        signed_bytes = f"{ts_int}.".encode() + body_bytes

        hdrs: dict[str, str] = {}
        if custom_signature == "__OMIT__":
            pass
        elif custom_signature is not None:
            hdrs["stripe-signature"] = custom_signature
        else:
            sig = hmac.new(
                effective_secret.encode("utf-8"),
                signed_bytes,
                hashlib.sha256,
            ).hexdigest()
            hdrs["stripe-signature"] = f"t={ts_int},v1={sig}"

        if headers:
            hdrs.update(headers)

        return self.request(
            "POST",
            "/api/v1/webhooks/stripe",
            headers=hdrs,
            json_body=json_body,
            auth=False,
            raw_body=body_bytes,
        )
