"""Declarative Route Specification and Route Table Registry (§12, §15, Req 10.2, 10.3, 15.1, 15.5, ADR-0014, F-11).

Defines:
- RouteSpec: immutable declarative endpoint definition.
- RouteMatch & RouteMatchStatus: match results with extracted path parameters and allowed methods.
- RouteTable: regex-compiled path matching with deterministic 404/405 resolution.
- ROUTES: canonical registry mapping all 57 operations across 55 path templates.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final, Literal


class RouteMatchStatus(StrEnum):
    MATCHED = "MATCHED"
    METHOD_NOT_ALLOWED = "METHOD_NOT_ALLOWED"
    NOT_FOUND = "NOT_FOUND"


AuthMode = Literal["public", "signature", "bearer"]
IdempotencyMode = Literal["none", "header", "body"]


@dataclass(frozen=True, slots=True)
class RouteSpec:
    """Immutable specification for an API endpoint operation."""

    route_id: str
    method: str
    path_template: str
    auth: AuthMode = "bearer"
    required_scopes: frozenset[str] = field(default_factory=frozenset)
    request_schema: str | None = None
    responses: Mapping[int, str] = field(default_factory=dict)
    rate_limit_class: str | None = None
    idempotency: IdempotencyMode = "none"
    summary: str = ""
    description: str = ""
    tags: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RouteMatch:
    """Result of matching a request method and path against the RouteTable."""

    status: RouteMatchStatus
    route: RouteSpec | None = None
    path_params: Mapping[str, str] = field(default_factory=dict)
    allowed_methods: frozenset[str] = field(default_factory=frozenset)


class RouteTable:
    """Compiled route table for fast deterministic dispatch gating and OpenAPI document generation."""

    def __init__(self, routes: Sequence[RouteSpec]) -> None:
        self._routes = tuple(routes)
        # Group routes by path template
        self._routes_by_template: dict[str, list[RouteSpec]] = {}
        for r in self._routes:
            self._routes_by_template.setdefault(r.path_template, []).append(r)

        # Compile regex for each path template
        # e.g. "/agent/products/{product_id}" -> "^/agent/products/(?P<product_id>[^/]+)$"
        self._compiled_patterns: list[tuple[str, re.Pattern[str], list[str]]] = []
        for template in self._routes_by_template:
            param_names: list[str] = re.findall(r"\{([a-zA-Z0-9_]+)\}", template)
            pattern_str = "^" + re.sub(r"\{([a-zA-Z0-9_]+)\}", r"(?P<\1>[^/]+)", template) + "$"
            self._compiled_patterns.append((template, re.compile(pattern_str), param_names))

    def match(self, method: str, path: str) -> RouteMatch:
        """Matches method and path, returning MATCHED, METHOD_NOT_ALLOWED, or NOT_FOUND."""
        clean_path = path.partition("?")[0].rstrip("/") or "/"
        method_upper = method.upper()

        matching_templates: list[tuple[str, dict[str, str]]] = []
        for template, pattern, _params in self._compiled_patterns:
            m = pattern.match(clean_path)
            if m:
                matching_templates.append((template, m.groupdict()))

        if not matching_templates:
            return RouteMatch(status=RouteMatchStatus.NOT_FOUND)

        # Collect allowed methods across all matching templates
        allowed = set()
        for template, _ in matching_templates:
            for r in self._routes_by_template[template]:
                allowed.add(r.method.upper())
        allowed_methods = frozenset(allowed)

        if method_upper not in allowed_methods:
            return RouteMatch(
                status=RouteMatchStatus.METHOD_NOT_ALLOWED,
                allowed_methods=allowed_methods,
            )

        # Find matching route spec
        for template, path_params in matching_templates:
            for r in self._routes_by_template[template]:
                if r.method.upper() == method_upper:
                    return RouteMatch(
                        status=RouteMatchStatus.MATCHED,
                        route=r,
                        path_params=path_params,
                        allowed_methods=allowed_methods,
                    )

        return RouteMatch(status=RouteMatchStatus.NOT_FOUND)

    def all_routes(self) -> tuple[RouteSpec, ...]:
        return self._routes

    def routes_by_path(self) -> Mapping[str, list[RouteSpec]]:
        return dict(self._routes_by_template)


# ==============================================================================
# CANONICAL ROUTE REGISTRY (57 operations across 55 path templates)
# ==============================================================================

ROUTES: Final[RouteTable] = RouteTable(
    [
        # Public Probes & Discovery
        RouteSpec(
            route_id="readiness_probe_ready",
            method="GET",
            path_template="/ready",
            auth="public",
            responses={200: "ReadinessSuccessResponse", 503: "ReadinessFailureResponse"},
            summary="Kubernetes readiness probe",
            tags=("Health & Readiness",),
        ),
        RouteSpec(
            route_id="readiness_probe_v1",
            method="GET",
            path_template="/api/v1/ready",
            auth="public",
            responses={200: "ReadinessSuccessResponse", 503: "ReadinessFailureResponse"},
            summary="API v1 readiness probe",
            tags=("Health & Readiness",),
        ),
        RouteSpec(
            route_id="health_check",
            method="GET",
            path_template="/api/v1/health",
            auth="public",
            responses={200: "HealthResponse"},
            summary="Service liveness and health probe",
            tags=("Health & Readiness",),
        ),
        RouteSpec(
            route_id="observability_metrics",
            method="GET",
            path_template="/api/v1/metrics",
            auth="bearer",
            responses={200: "MetricsResponse", 401: "ErrorEnvelope", 403: "ErrorEnvelope"},
            summary="Prometheus metrics export",
            tags=("Observability",),
        ),
        RouteSpec(
            route_id="security_sbom",
            method="GET",
            path_template="/api/v1/security/sbom",
            auth="bearer",
            responses={200: "SbomResponse", 401: "ErrorEnvelope", 403: "ErrorEnvelope"},
            summary="CycloneDX 1.7 SBOM & SLSA provenance",
            tags=("Security",),
        ),
        RouteSpec(
            route_id="openapi_spec",
            method="GET",
            path_template="/openapi.json",
            auth="public",
            responses={200: "OpenApiDocument"},
            summary="OpenAPI 3.2 specification document",
            tags=("Documentation",),
        ),
        RouteSpec(
            route_id="well_known_commerce",
            method="GET",
            path_template="/.well-known/agent-commerce",
            auth="public",
            responses={200: "AgentCommerceDiscoveryResponse"},
            summary="Agent commerce capability discovery",
            tags=("Discovery",),
        ),
        RouteSpec(
            route_id="well_known_capability",
            method="GET",
            path_template="/.well-known/agent-capability.json",
            auth="public",
            responses={200: "AgentCapabilityDiscoveryResponse"},
            summary="Agent capability discovery document",
            tags=("Discovery",),
        ),
        RouteSpec(
            route_id="well_known_configuration",
            method="GET",
            path_template="/.well-known/agent-configuration",
            auth="public",
            responses={200: "AgentCapabilityDiscoveryResponse"},
            summary="Agent configuration discovery document",
            tags=("Discovery",),
        ),
        # Signed Webhooks
        RouteSpec(
            route_id="webhook_generic",
            method="POST",
            path_template="/api/v1/webhooks/payments",
            auth="signature",
            request_schema="GenericWebhookPayload",
            responses={
                200: "WebhookSuccessResponse",
                202: "WebhookQuarantinedResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                404: "ErrorEnvelope",
                429: "ErrorEnvelope",
            },
            rate_limit_class="mutating",
            idempotency="body",
            summary="Generic payment gateway webhook",
            tags=("Webhooks",),
        ),
        RouteSpec(
            route_id="webhook_razorpay",
            method="POST",
            path_template="/api/v1/webhooks/razorpay",
            auth="signature",
            request_schema="RazorpayWebhookPayload",
            responses={
                200: "WebhookSuccessResponse",
                202: "WebhookQuarantinedResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                429: "ErrorEnvelope",
            },
            rate_limit_class="mutating",
            idempotency="body",
            summary="Razorpay HMAC-signed webhook",
            tags=("Webhooks",),
        ),
        RouteSpec(
            route_id="webhook_stripe",
            method="POST",
            path_template="/api/v1/webhooks/stripe",
            auth="signature",
            request_schema="StripeWebhookPayload",
            responses={
                200: "WebhookSuccessResponse",
                202: "WebhookQuarantinedResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                429: "ErrorEnvelope",
            },
            rate_limit_class="mutating",
            idempotency="body",
            summary="Stripe HMAC-signed webhook",
            tags=("Webhooks",),
        ),
        # Operator & Emergency Controls
        RouteSpec(
            route_id="system_config",
            method="GET",
            path_template="/api/v1/system/config",
            auth="bearer",
            responses={200: "SystemConfigResponse", 401: "ErrorEnvelope", 403: "ErrorEnvelope"},
            summary="Safe runtime system configuration summary",
            tags=("System",),
        ),
        RouteSpec(
            route_id="emergency_status",
            method="GET",
            path_template="/api/v1/emergency/status",
            auth="bearer",
            responses={200: "EmergencyStatusResponse", 401: "ErrorEnvelope", 403: "ErrorEnvelope"},
            summary="Emergency pause kill-switch status",
            tags=("Emergency",),
        ),
        RouteSpec(
            route_id="emergency_pause",
            method="POST",
            path_template="/api/v1/emergency/pause",
            auth="bearer",
            request_schema="EmergencyPauseRequest",
            responses={
                200: "EmergencyStatusResponse",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                422: "ErrorEnvelope",
            },
            rate_limit_class="mutating",
            summary="Activate emergency pause kill switch",
            tags=("Emergency",),
        ),
        RouteSpec(
            route_id="emergency_resume",
            method="POST",
            path_template="/api/v1/emergency/resume",
            auth="bearer",
            request_schema="EmergencyResumeRequest",
            responses={
                200: "EmergencyStatusResponse",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                422: "ErrorEnvelope",
            },
            rate_limit_class="mutating",
            summary="Deactivate emergency pause kill switch",
            tags=("Emergency",),
        ),
        # Catalog & Products
        RouteSpec(
            route_id="catalog_search",
            method="GET",
            path_template="/agent/catalog",
            auth="bearer",
            required_scopes=frozenset({"commerce:read"}),
            responses={
                200: "CatalogSearchResponse",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                429: "ErrorEnvelope",
            },
            rate_limit_class="read",
            summary="Search product catalog",
            tags=("Catalog",),
        ),
        RouteSpec(
            route_id="product_detail",
            method="GET",
            path_template="/agent/products/{product_id}",
            auth="bearer",
            required_scopes=frozenset({"commerce:read"}),
            responses={
                200: "ProductDetailResponse",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                404: "ErrorEnvelope",
                429: "ErrorEnvelope",
            },
            rate_limit_class="read",
            summary="Get product details",
            tags=("Catalog",),
        ),
        RouteSpec(
            route_id="product_inventory",
            method="GET",
            path_template="/agent/products/{product_id}/inventory",
            auth="bearer",
            required_scopes=frozenset({"commerce:read"}),
            responses={
                200: "ProductInventoryResponse",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                404: "ErrorEnvelope",
                429: "ErrorEnvelope",
            },
            rate_limit_class="read",
            summary="Get product inventory levels",
            tags=("Catalog",),
        ),
        RouteSpec(
            route_id="product_evidence",
            method="GET",
            path_template="/agent/products/{product_id}/evidence",
            auth="bearer",
            required_scopes=frozenset({"commerce:read"}),
            responses={
                200: "ProductEvidenceResponse",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                404: "ErrorEnvelope",
                429: "ErrorEnvelope",
            },
            rate_limit_class="read",
            summary="Get product evidence provenance",
            tags=("Catalog",),
        ),
        # Shopping Carts
        RouteSpec(
            route_id="cart_create",
            method="POST",
            path_template="/agent/carts",
            auth="bearer",
            required_scopes=frozenset({"commerce:write"}),
            request_schema="CartCreateRequest",
            responses={
                201: "CartResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                404: "ErrorEnvelope",
                422: "ErrorEnvelope",
                429: "ErrorEnvelope",
            },
            rate_limit_class="mutating",
            summary="Create shopping cart",
            tags=("Cart",),
        ),
        RouteSpec(
            route_id="cart_get",
            method="GET",
            path_template="/agent/carts/{cart_id}",
            auth="bearer",
            required_scopes=frozenset({"commerce:read"}),
            responses={
                200: "CartResponse",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                404: "ErrorEnvelope",
                429: "ErrorEnvelope",
            },
            rate_limit_class="read",
            summary="Get cart by ID",
            tags=("Cart",),
        ),
        RouteSpec(
            route_id="cart_add_item",
            method="POST",
            path_template="/agent/carts/{cart_id}/items",
            auth="bearer",
            required_scopes=frozenset({"commerce:write"}),
            request_schema="CartAddItemRequest",
            responses={
                200: "CartResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                404: "ErrorEnvelope",
                409: "ErrorEnvelope",
                422: "ErrorEnvelope",
                429: "ErrorEnvelope",
            },
            rate_limit_class="mutating",
            summary="Add item to shopping cart",
            tags=("Cart",),
        ),
        RouteSpec(
            route_id="cart_remove_item",
            method="POST",
            path_template="/agent/carts/{cart_id}/items/remove",
            auth="bearer",
            required_scopes=frozenset({"commerce:write"}),
            request_schema="CartRemoveItemRequest",
            responses={
                200: "CartResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                404: "ErrorEnvelope",
                422: "ErrorEnvelope",
                429: "ErrorEnvelope",
            },
            rate_limit_class="mutating",
            summary="Remove item from shopping cart",
            tags=("Cart",),
        ),
        RouteSpec(
            route_id="cart_checkout",
            method="POST",
            path_template="/agent/checkout",
            auth="bearer",
            required_scopes=frozenset({"commerce:write"}),
            request_schema="CartCheckoutRequest",
            responses={
                200: "CartCheckoutResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                404: "ErrorEnvelope",
                409: "ErrorEnvelope",
                422: "ErrorEnvelope",
                429: "ErrorEnvelope",
                503: "ErrorEnvelope",
            },
            rate_limit_class="financial",
            idempotency="header",
            summary="Checkout shopping cart",
            tags=("Checkout",),
        ),
        RouteSpec(
            route_id="cart_checkout_v1",
            method="POST",
            path_template="/api/v1/agent/checkout",
            auth="bearer",
            required_scopes=frozenset({"commerce:write"}),
            request_schema="CartCheckoutRequest",
            responses={
                200: "CartCheckoutResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                404: "ErrorEnvelope",
                409: "ErrorEnvelope",
                422: "ErrorEnvelope",
                429: "ErrorEnvelope",
                503: "ErrorEnvelope",
            },
            rate_limit_class="financial",
            idempotency="header",
            summary="Checkout shopping cart (API v1)",
            tags=("Checkout",),
        ),
        # Actions
        RouteSpec(
            route_id="action_submit_v1",
            method="POST",
            path_template="/api/v1/actions",
            auth="bearer",
            required_scopes=frozenset({"commerce:write"}),
            request_schema="ActionSubmissionRequest",
            responses={
                200: "ActionSubmissionResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                404: "ErrorEnvelope",
                409: "ErrorEnvelope",
                422: "ErrorEnvelope",
                429: "ErrorEnvelope",
                503: "ErrorEnvelope",
            },
            rate_limit_class="financial",
            idempotency="header",
            summary="Submit autonomous ActionRequest purchase (API v1)",
            tags=("Actions",),
        ),
        RouteSpec(
            route_id="action_submit_agent",
            method="POST",
            path_template="/agent/actions",
            auth="bearer",
            required_scopes=frozenset({"commerce:write"}),
            request_schema="ActionSubmissionRequest",
            responses={
                200: "ActionSubmissionResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                404: "ErrorEnvelope",
                409: "ErrorEnvelope",
                422: "ErrorEnvelope",
                429: "ErrorEnvelope",
                503: "ErrorEnvelope",
            },
            rate_limit_class="financial",
            idempotency="header",
            summary="Submit autonomous ActionRequest purchase (Agent)",
            tags=("Actions",),
        ),
        # Tools
        RouteSpec(
            route_id="tool_invoke_v1",
            method="POST",
            path_template="/api/v1/tools/{tool_name}/invoke",
            auth="bearer",
            required_scopes=frozenset({"commerce:write"}),
            request_schema="ToolExecutionRequest",
            responses={
                200: "ToolExecutionResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                422: "ErrorEnvelope",
                429: "ErrorEnvelope",
                501: "ErrorEnvelope",
            },
            rate_limit_class="mutating",
            summary="Invoke permissioned platform tool (API v1)",
            tags=("Tools",),
        ),
        RouteSpec(
            route_id="tool_execute_agent",
            method="POST",
            path_template="/agent/tools/{tool_name}/execute",
            auth="bearer",
            required_scopes=frozenset({"commerce:write"}),
            request_schema="ToolExecutionRequest",
            responses={
                200: "ToolExecutionResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                422: "ErrorEnvelope",
                429: "ErrorEnvelope",
                501: "ErrorEnvelope",
            },
            rate_limit_class="mutating",
            summary="Execute permissioned platform tool (Agent)",
            tags=("Tools",),
        ),
        # Approvals
        RouteSpec(
            route_id="approvals_list",
            method="GET",
            path_template="/api/v1/approvals",
            auth="bearer",
            required_scopes=frozenset({"commerce:read"}),
            responses={
                200: "ApprovalsListResponse",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                429: "ErrorEnvelope",
            },
            rate_limit_class="read",
            summary="List pending human approvals",
            tags=("Approvals",),
        ),
        RouteSpec(
            route_id="approval_get",
            method="GET",
            path_template="/api/v1/approvals/{approval_id}",
            auth="bearer",
            required_scopes=frozenset({"commerce:read"}),
            responses={
                200: "ApprovalDetailResponse",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                404: "ErrorEnvelope",
                429: "ErrorEnvelope",
            },
            rate_limit_class="read",
            summary="Get approval details",
            tags=("Approvals",),
        ),
        RouteSpec(
            route_id="approval_approve",
            method="POST",
            path_template="/api/v1/approvals/{approval_id}/approve",
            auth="bearer",
            required_scopes=frozenset({"commerce:write"}),
            request_schema="ApprovalDecisionRequest",
            responses={
                200: "ApprovalDecisionResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                404: "ErrorEnvelope",
                409: "ErrorEnvelope",
                422: "ErrorEnvelope",
                429: "ErrorEnvelope",
            },
            rate_limit_class="mutating",
            summary="Approve pending human approval request",
            tags=("Approvals",),
        ),
        RouteSpec(
            route_id="approval_grant",
            method="POST",
            path_template="/api/v1/approvals/{approval_id}/grant",
            auth="bearer",
            required_scopes=frozenset({"commerce:write"}),
            request_schema="ApprovalDecisionRequest",
            responses={
                200: "ApprovalDecisionResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                404: "ErrorEnvelope",
                409: "ErrorEnvelope",
                422: "ErrorEnvelope",
                429: "ErrorEnvelope",
            },
            rate_limit_class="mutating",
            summary="Grant pending human approval request (alias)",
            tags=("Approvals",),
        ),
        RouteSpec(
            route_id="approval_reject",
            method="POST",
            path_template="/api/v1/approvals/{approval_id}/reject",
            auth="bearer",
            required_scopes=frozenset({"commerce:write"}),
            request_schema="ApprovalDecisionRequest",
            responses={
                200: "ApprovalDecisionResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                404: "ErrorEnvelope",
                409: "ErrorEnvelope",
                422: "ErrorEnvelope",
                429: "ErrorEnvelope",
            },
            rate_limit_class="mutating",
            summary="Reject pending human approval request",
            tags=("Approvals",),
        ),
        RouteSpec(
            route_id="approval_execute",
            method="POST",
            path_template="/api/v1/approvals/{approval_id}/execute",
            auth="bearer",
            required_scopes=frozenset({"commerce:write"}),
            request_schema="ApprovalExecuteRequest",
            responses={
                200: "ApprovalExecuteResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                404: "ErrorEnvelope",
                409: "ErrorEnvelope",
                422: "ErrorEnvelope",
                429: "ErrorEnvelope",
                503: "ErrorEnvelope",
            },
            rate_limit_class="financial",
            idempotency="header",
            summary="Execute approved action",
            tags=("Approvals",),
        ),
        # Protocol Adapters
        RouteSpec(
            route_id="protocol_acp_checkout",
            method="POST",
            path_template="/api/v1/protocols/acp/checkout",
            auth="bearer",
            required_scopes=frozenset({"commerce:write"}),
            request_schema="AcpCheckoutRequest",
            responses={
                200: "AcpCheckoutResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                409: "ErrorEnvelope",
                422: "ErrorEnvelope",
                429: "ErrorEnvelope",
                503: "ErrorEnvelope",
            },
            rate_limit_class="financial",
            idempotency="body",
            summary="Agent Communication Protocol (ACP) Checkout",
            tags=("Protocols",),
        ),
        RouteSpec(
            route_id="protocol_acp_actions",
            method="POST",
            path_template="/api/v1/protocols/acp/actions",
            auth="bearer",
            required_scopes=frozenset({"commerce:write"}),
            request_schema="AcpCheckoutRequest",
            responses={
                200: "AcpCheckoutResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                409: "ErrorEnvelope",
                422: "ErrorEnvelope",
                429: "ErrorEnvelope",
                503: "ErrorEnvelope",
            },
            rate_limit_class="financial",
            idempotency="body",
            summary="Agent Communication Protocol (ACP) Action Submission",
            tags=("Protocols",),
        ),
        # ACP 2026-04-17 Checkout Sessions (§18.2, §18.3, ADR-0016)
        RouteSpec(
            route_id="acp_checkout_session_create",
            method="POST",
            path_template="/api/v1/acp/checkout_sessions",
            auth="bearer",
            required_scopes=frozenset({"commerce:write"}),
            request_schema="AcpCheckoutSessionCreateRequest",
            responses={
                201: "AcpCheckoutSessionResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                409: "ErrorEnvelope",
                422: "ErrorEnvelope",
                429: "ErrorEnvelope",
                503: "ErrorEnvelope",
            },
            rate_limit_class="financial",
            idempotency="header",
            summary="Create an ACP Checkout Session",
            tags=("Protocols",),
        ),
        RouteSpec(
            route_id="acp_checkout_session_get",
            method="GET",
            path_template="/api/v1/acp/checkout_sessions/{session_id}",
            auth="bearer",
            required_scopes=frozenset({"commerce:read"}),
            responses={
                200: "AcpCheckoutSessionResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                404: "ErrorEnvelope",
                429: "ErrorEnvelope",
            },
            rate_limit_class="read",
            idempotency="none",
            summary="Retrieve an ACP Checkout Session",
            tags=("Protocols",),
        ),
        RouteSpec(
            route_id="acp_checkout_session_update",
            method="POST",
            path_template="/api/v1/acp/checkout_sessions/{session_id}",
            auth="bearer",
            required_scopes=frozenset({"commerce:write"}),
            request_schema="AcpCheckoutSessionUpdateRequest",
            responses={
                200: "AcpCheckoutSessionResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                404: "ErrorEnvelope",
                409: "ErrorEnvelope",
                422: "ErrorEnvelope",
                429: "ErrorEnvelope",
                503: "ErrorEnvelope",
            },
            rate_limit_class="financial",
            idempotency="header",
            summary="Update an ACP Checkout Session",
            tags=("Protocols",),
        ),
        RouteSpec(
            route_id="acp_checkout_session_complete",
            method="POST",
            path_template="/api/v1/acp/checkout_sessions/{session_id}/complete",
            auth="bearer",
            required_scopes=frozenset({"commerce:write"}),
            request_schema="AcpCheckoutSessionCompleteRequest",
            responses={
                200: "AcpCheckoutSessionCompleteResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                404: "ErrorEnvelope",
                409: "ErrorEnvelope",
                422: "ErrorEnvelope",
                429: "ErrorEnvelope",
                503: "ErrorEnvelope",
            },
            rate_limit_class="financial",
            idempotency="header",
            summary="Complete an ACP Checkout Session",
            tags=("Protocols",),
        ),
        RouteSpec(
            route_id="acp_checkout_session_cancel",
            method="POST",
            path_template="/api/v1/acp/checkout_sessions/{session_id}/cancel",
            auth="bearer",
            required_scopes=frozenset({"commerce:write"}),
            responses={
                200: "AcpCheckoutSessionResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                404: "ErrorEnvelope",
                409: "ErrorEnvelope",
                429: "ErrorEnvelope",
                503: "ErrorEnvelope",
            },
            rate_limit_class="financial",
            idempotency="header",
            summary="Cancel an ACP Checkout Session",
            tags=("Protocols",),
        ),
        RouteSpec(
            route_id="acp_checkout_session_expire",
            method="POST",
            path_template="/api/v1/acp/checkout_sessions/{session_id}/expire",
            auth="bearer",
            required_scopes=frozenset({"commerce:write"}),
            responses={
                200: "AcpCheckoutSessionResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                404: "ErrorEnvelope",
                409: "ErrorEnvelope",
                429: "ErrorEnvelope",
                503: "ErrorEnvelope",
            },
            rate_limit_class="financial",
            idempotency="header",
            summary="Expire an ACP Checkout Session",
            tags=("Protocols",),
        ),
        # Protocol Aliases for ACP Checkout Sessions
        RouteSpec(
            route_id="proto_acp_checkout_session_create",
            method="POST",
            path_template="/api/v1/protocols/acp/checkout_sessions",
            auth="bearer",
            required_scopes=frozenset({"commerce:write"}),
            request_schema="AcpCheckoutSessionCreateRequest",
            responses={
                201: "AcpCheckoutSessionResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                409: "ErrorEnvelope",
                422: "ErrorEnvelope",
                429: "ErrorEnvelope",
                503: "ErrorEnvelope",
            },
            rate_limit_class="financial",
            idempotency="header",
            summary="Create an ACP Checkout Session (Alias)",
            tags=("Protocols",),
        ),
        RouteSpec(
            route_id="proto_acp_checkout_session_get",
            method="GET",
            path_template="/api/v1/protocols/acp/checkout_sessions/{session_id}",
            auth="bearer",
            required_scopes=frozenset({"commerce:read"}),
            responses={
                200: "AcpCheckoutSessionResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                404: "ErrorEnvelope",
                429: "ErrorEnvelope",
            },
            rate_limit_class="read",
            idempotency="none",
            summary="Retrieve an ACP Checkout Session (Alias)",
            tags=("Protocols",),
        ),
        RouteSpec(
            route_id="proto_acp_checkout_session_update",
            method="POST",
            path_template="/api/v1/protocols/acp/checkout_sessions/{session_id}",
            auth="bearer",
            required_scopes=frozenset({"commerce:write"}),
            request_schema="AcpCheckoutSessionUpdateRequest",
            responses={
                200: "AcpCheckoutSessionResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                404: "ErrorEnvelope",
                409: "ErrorEnvelope",
                422: "ErrorEnvelope",
                429: "ErrorEnvelope",
                503: "ErrorEnvelope",
            },
            rate_limit_class="financial",
            idempotency="header",
            summary="Update an ACP Checkout Session (Alias)",
            tags=("Protocols",),
        ),
        RouteSpec(
            route_id="proto_acp_checkout_session_complete",
            method="POST",
            path_template="/api/v1/protocols/acp/checkout_sessions/{session_id}/complete",
            auth="bearer",
            required_scopes=frozenset({"commerce:write"}),
            request_schema="AcpCheckoutSessionCompleteRequest",
            responses={
                200: "AcpCheckoutSessionCompleteResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                404: "ErrorEnvelope",
                409: "ErrorEnvelope",
                422: "ErrorEnvelope",
                429: "ErrorEnvelope",
                503: "ErrorEnvelope",
            },
            rate_limit_class="financial",
            idempotency="header",
            summary="Complete an ACP Checkout Session (Alias)",
            tags=("Protocols",),
        ),
        RouteSpec(
            route_id="proto_acp_checkout_session_cancel",
            method="POST",
            path_template="/api/v1/protocols/acp/checkout_sessions/{session_id}/cancel",
            auth="bearer",
            required_scopes=frozenset({"commerce:write"}),
            responses={
                200: "AcpCheckoutSessionResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                404: "ErrorEnvelope",
                409: "ErrorEnvelope",
                429: "ErrorEnvelope",
                503: "ErrorEnvelope",
            },
            rate_limit_class="financial",
            idempotency="header",
            summary="Cancel an ACP Checkout Session (Alias)",
            tags=("Protocols",),
        ),
        RouteSpec(
            route_id="proto_acp_checkout_session_expire",
            method="POST",
            path_template="/api/v1/protocols/acp/checkout_sessions/{session_id}/expire",
            auth="bearer",
            required_scopes=frozenset({"commerce:write"}),
            responses={
                200: "AcpCheckoutSessionResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                404: "ErrorEnvelope",
                409: "ErrorEnvelope",
                429: "ErrorEnvelope",
                503: "ErrorEnvelope",
            },
            rate_limit_class="financial",
            idempotency="header",
            summary="Expire an ACP Checkout Session (Alias)",
            tags=("Protocols",),
        ),
        RouteSpec(
            route_id="protocol_ap2_v02_checkouts_mandates",
            method="POST",
            path_template="/api/v1/protocols/ap2/v0.2/checkouts/{session_id}/mandates",
            auth="bearer",
            required_scopes=frozenset({"commerce:write"}),
            request_schema="Ap2V02MandateRequest",
            responses={
                200: "Ap2MandateResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                422: "ErrorEnvelope",
                429: "ErrorEnvelope",
                503: "ErrorEnvelope",
            },
            rate_limit_class="financial",
            idempotency="body",
            summary="AP2 v0.2 Mandate Verification",
            tags=("Protocols",),
        ),
        RouteSpec(
            route_id="protocol_ap2_mandates",
            method="POST",
            path_template="/api/v1/protocols/ap2/mandates",
            auth="bearer",
            required_scopes=frozenset({"commerce:write"}),
            request_schema="Ap2MandateRequest",
            responses={
                200: "Ap2MandateResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                409: "ErrorEnvelope",
                422: "ErrorEnvelope",
                429: "ErrorEnvelope",
                503: "ErrorEnvelope",
            },
            rate_limit_class="financial",
            idempotency="body",
            summary="Agent Payment Protocol (AP2) Mandate Management",
            tags=("Protocols",),
        ),
        RouteSpec(
            route_id="protocol_ap2_payments",
            method="POST",
            path_template="/api/v1/protocols/ap2/payments",
            auth="bearer",
            required_scopes=frozenset({"commerce:write"}),
            request_schema="Ap2MandateRequest",
            responses={
                200: "Ap2MandateResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                409: "ErrorEnvelope",
                422: "ErrorEnvelope",
                429: "ErrorEnvelope",
                503: "ErrorEnvelope",
            },
            rate_limit_class="financial",
            idempotency="body",
            summary="Agent Payment Protocol (AP2) Payment Execution",
            tags=("Protocols",),
        ),
        RouteSpec(
            route_id="protocol_uap_rpc",
            method="POST",
            path_template="/api/v1/protocols/uap/rpc",
            auth="bearer",
            required_scopes=frozenset({"commerce:write"}),
            request_schema="UapRpcRequest",
            responses={
                200: "UapRpcResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                409: "ErrorEnvelope",
                422: "ErrorEnvelope",
                429: "ErrorEnvelope",
                503: "ErrorEnvelope",
            },
            rate_limit_class="financial",
            idempotency="body",
            summary="Universal Agent Protocol (UAP) RPC invocation",
            tags=("Protocols",),
        ),
        RouteSpec(
            route_id="protocol_uap_messages",
            method="POST",
            path_template="/api/v1/protocols/uap/messages",
            auth="bearer",
            required_scopes=frozenset({"commerce:write"}),
            request_schema="UapRpcRequest",
            responses={
                200: "UapRpcResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                409: "ErrorEnvelope",
                422: "ErrorEnvelope",
                429: "ErrorEnvelope",
                503: "ErrorEnvelope",
            },
            rate_limit_class="financial",
            idempotency="body",
            summary="Universal Agent Protocol (UAP) Message dispatch",
            tags=("Protocols",),
        ),
        RouteSpec(
            route_id="protocol_x402_pay",
            method="POST",
            path_template="/api/v1/protocols/x402/pay",
            auth="bearer",
            required_scopes=frozenset({"commerce:write"}),
            request_schema="X402PaymentRequest",
            responses={
                200: "X402PaymentResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                409: "ErrorEnvelope",
                422: "ErrorEnvelope",
                429: "ErrorEnvelope",
                503: "ErrorEnvelope",
            },
            rate_limit_class="financial",
            idempotency="body",
            summary="x402 Protocol Payment fulfillment",
            tags=("Protocols",),
        ),
        RouteSpec(
            route_id="protocol_x402_challenge",
            method="POST",
            path_template="/api/v1/protocols/x402/challenge",
            auth="bearer",
            required_scopes=frozenset({"commerce:write"}),
            request_schema="X402PaymentRequest",
            responses={
                200: "X402PaymentResponse",
                400: "ErrorEnvelope",
                401: "ErrorEnvelope",
                403: "ErrorEnvelope",
                409: "ErrorEnvelope",
                422: "ErrorEnvelope",
                429: "ErrorEnvelope",
                503: "ErrorEnvelope",
            },
            rate_limit_class="financial",
            idempotency="body",
            summary="x402 Protocol Challenge settlement",
            tags=("Protocols",),
        ),
    ]
)

__all__ = [
    "ROUTES",
    "AuthMode",
    "IdempotencyMode",
    "RouteMatch",
    "RouteMatchStatus",
    "RouteSpec",
    "RouteTable",
]
