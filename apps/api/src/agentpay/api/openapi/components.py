"""OpenAPI 3.2 Component Schemas, Security Schemes, Headers, and Responses (§12, §15, Req 15.1, 15.2, 15.3, 15.4, ADR-0014, F-11)."""

from __future__ import annotations

from typing import Any, Final

# ==============================================================================
# RATE LIMIT HEADERS (§12, Req 15.4)
# ==============================================================================

RATE_LIMIT_HEADERS: Final[dict[str, Any]] = {
    "RateLimit-Limit": {
        "description": "Maximum requests permitted per time window",
        "schema": {"type": "integer"},
    },
    "RateLimit-Remaining": {
        "description": "Remaining requests available in current rate limit window",
        "schema": {"type": "integer"},
    },
    "RateLimit-Reset": {
        "description": "Seconds until rate limit window quota resets",
        "schema": {"type": "integer"},
    },
    "Retry-After": {
        "description": "Seconds to wait before retrying request after receiving HTTP 429",
        "schema": {"type": "integer"},
    },
}

# ==============================================================================
# SECURITY SCHEMES (§14, §15, Req 15.3)
# ==============================================================================

SECURITY_SCHEMES: Final[dict[str, Any]] = {
    "bearerAuth": {
        "type": "http",
        "scheme": "bearer",
        "bearerFormat": "JWT",
        "description": "RFC 6750 / RFC 9068 JWT Bearer token",
    },
    "dpop": {
        "type": "apiKey",
        "name": "DPoP",
        "in": "header",
        "description": "RFC 9449 Demonstrating Proof-of-Possession (DPoP) header",
    },
    "apiKey": {
        "type": "apiKey",
        "name": "X-API-Key",
        "in": "header",
        "description": "Platform API Key (development/testing)",
    },
    "razorpaySignature": {
        "type": "apiKey",
        "name": "X-Razorpay-Signature",
        "in": "header",
        "description": "Razorpay HMAC-SHA256 webhook signature header",
    },
    "stripeSignature": {
        "type": "apiKey",
        "name": "Stripe-Signature",
        "in": "header",
        "description": "Stripe HMAC-SHA256 webhook signature header with timestamp",
    },
}

# ==============================================================================
# COMPONENT SCHEMAS (JSON Schema Draft 2020-12 / OpenAPI 3.2)
# ==============================================================================

COMPONENTS_SCHEMAS: Final[dict[str, Any]] = {
    # 1. Standard Error Envelope (§13)
    "ErrorEnvelope": {
        "type": "object",
        "required": ["error", "code", "request_id"],
        "properties": {
            "error": {"type": "string", "description": "Human-readable error description"},
            "code": {"type": "string", "description": "Machine-readable standard error code"},
            "request_id": {"type": "string", "description": "Unique request correlation ID"},
            "trace_id": {"type": "string", "description": "W3C distributed trace identifier"},
            "details": {
                "type": "object",
                "additionalProperties": True,
                "description": "Optional contextual error parameters",
            },
        },
        "additionalProperties": False,
    },
    # 2. Money Minor Units (§122, §123)
    "Money": {
        "type": "object",
        "required": ["minor_units", "currency"],
        "properties": {
            "minor_units": {
                "type": "integer",
                "description": "Amount in integer minor currency units (e.g. 10000 = ₹100.00)",
            },
            "currency": {
                "type": "string",
                "pattern": "^[A-Z]{3}$",
                "description": "ISO 4217 three-letter currency code",
            },
        },
        "additionalProperties": False,
    },
    # 3. Health & Probes
    "HealthResponse": {
        "type": "object",
        "required": ["status"],
        "properties": {
            "status": {"type": "string", "enum": ["ok", "healthy"]},
            "timestamp": {"type": "string"},
            "version": {"type": "string"},
        },
        "additionalProperties": True,
    },
    "ReadinessSuccessResponse": {
        "type": "object",
        "required": ["status", "ready"],
        "properties": {
            "status": {"type": "string", "enum": ["ready", "ok"]},
            "ready": {"type": "boolean", "enum": [True]},
            "checks": {"type": "object", "additionalProperties": True},
        },
        "additionalProperties": True,
    },
    "ReadinessFailureResponse": {
        "type": "object",
        "required": ["status", "ready"],
        "properties": {
            "status": {"type": "string", "enum": ["not_ready", "error"]},
            "ready": {"type": "boolean", "enum": [False]},
            "reasons": {"type": "array", "items": {"type": "string"}},
        },
        "additionalProperties": True,
    },
    "MetricsResponse": {
        "type": "object",
        "additionalProperties": True,
        "description": "Prometheus or JSON format metrics export",
    },
    "SbomResponse": {
        "type": "object",
        "additionalProperties": True,
        "description": "CycloneDX 1.7 SBOM & SLSA provenance document",
    },
    "OpenApiDocument": {
        "type": "object",
        "additionalProperties": True,
        "description": "OpenAPI 3.2.0 Specification Document",
    },
    # 4. Agent Discovery Documents
    "AgentCommerceDiscoveryResponse": {
        "type": "object",
        "additionalProperties": True,
        "description": "Agent commerce protocol discovery metadata",
    },
    "AgentCapabilityDiscoveryResponse": {
        "type": "object",
        "additionalProperties": True,
        "description": "Agent capability discovery declaration",
    },
    # 5. System & Emergency Controls
    "SystemConfigResponse": {
        "type": "object",
        "required": ["environment", "payment_provider"],
        "properties": {
            "environment": {"type": "string"},
            "payment_provider": {"type": "string"},
            "payment_provider_implementation": {"type": "string"},
            "decision_engine": {"type": "string"},
            "persistence": {"type": "string"},
            "demo_data_seeded": {"type": "boolean"},
            "require_observability_auth": {"type": "boolean"},
            "capabilities": {"type": "object", "additionalProperties": True},
        },
        "additionalProperties": True,
    },
    "EmergencyStatusResponse": {
        "type": "object",
        "required": ["paused", "status"],
        "properties": {
            "paused": {"type": "boolean"},
            "status": {"type": "string"},
            "reason": {"type": "string"},
            "updated_at": {"type": "string"},
        },
        "additionalProperties": True,
    },
    "EmergencyPauseRequest": {
        "type": "object",
        "properties": {
            "reason": {"type": "string", "description": "Operational reason for emergency pause"},
        },
        "additionalProperties": False,
    },
    "EmergencyResumeRequest": {
        "type": "object",
        "properties": {
            "reason": {"type": "string", "description": "Operational reason for resume"},
        },
        "additionalProperties": False,
    },
    # 6. Catalog & Products
    "CatalogSearchResponse": {
        "type": "object",
        "required": ["products"],
        "properties": {
            "products": {
                "type": "array",
                "items": {"type": "object", "additionalProperties": True},
            },
            "count": {"type": "integer"},
        },
        "additionalProperties": True,
    },
    "ProductDetailResponse": {
        "type": "object",
        "required": ["product_id", "title"],
        "properties": {
            "product_id": {"type": "string"},
            "merchant_id": {"type": "string"},
            "title": {"type": "string"},
            "category": {"type": "string"},
            "variants": {
                "type": "array",
                "items": {"type": "object", "additionalProperties": True},
            },
        },
        "additionalProperties": True,
    },
    "ProductInventoryResponse": {
        "type": "object",
        "required": ["variant_id", "available"],
        "properties": {
            "variant_id": {"type": "string"},
            "available": {"type": "integer"},
        },
        "additionalProperties": True,
    },
    "ProductEvidenceResponse": {
        "type": "object",
        "required": ["evidence"],
        "properties": {
            "evidence": {
                "type": "array",
                "items": {"type": "object", "additionalProperties": True},
            },
        },
        "additionalProperties": True,
    },
    # 7. Shopping Carts
    "CartCreateRequest": {
        "type": "object",
        "properties": {
            "merchant_id": {"type": "string"},
            "currency": {"type": "string"},
        },
        "additionalProperties": False,
    },
    "CartResponse": {
        "type": "object",
        "required": ["cart_id", "status", "items"],
        "properties": {
            "cart_id": {"type": "string"},
            "merchant_id": {"type": "string"},
            "status": {"type": "string"},
            "currency": {"type": "string"},
            "items": {"type": "array", "items": {"type": "object", "additionalProperties": True}},
            "total_minor_units": {"type": "integer"},
        },
        "additionalProperties": True,
    },
    "CartAddItemRequest": {
        "type": "object",
        "required": ["variant_id", "quantity"],
        "properties": {
            "variant_id": {"type": "string"},
            "quantity": {"type": "integer", "minimum": 1},
        },
        "additionalProperties": False,
    },
    "CartRemoveItemRequest": {
        "type": "object",
        "required": ["variant_id"],
        "properties": {
            "variant_id": {"type": "string"},
        },
        "additionalProperties": False,
    },
    "CartCheckoutRequest": {
        "type": "object",
        "required": ["cart_id"],
        "properties": {
            "cart_id": {"type": "string"},
            "idempotency_key": {"type": "string"},
            "approval_id": {"type": "string"},
            "intent_purpose": {"type": "string"},
        },
        "additionalProperties": True,
    },
    "CartCheckoutResponse": {
        "type": "object",
        "required": ["status"],
        "properties": {
            "status": {"type": "string"},
            "action_id": {"type": "string"},
            "order_id": {"type": "string"},
            "payment_id": {"type": "string"},
            "approval_id": {"type": "string"},
        },
        "additionalProperties": True,
    },
    # 8. Autonomous Actions
    "ActionSubmissionRequest": {
        "type": "object",
        "required": ["action", "resource_id", "amount_minor", "currency"],
        "properties": {
            "domain": {"type": "string", "default": "commerce"},
            "action": {"type": "string"},
            "resource_type": {"type": "string", "default": "product"},
            "resource_id": {"type": "string"},
            "variant_id": {"type": "string"},
            "amount_minor": {"type": "integer", "minimum": 1},
            "currency": {"type": "string", "pattern": "^[A-Z]{3}$"},
            "intent_purpose": {"type": "string"},
            "quantity": {"type": "integer", "default": 1},
            "idempotency_key": {"type": "string"},
            "approval_id": {"type": "string"},
        },
        "additionalProperties": True,
    },
    "ActionSubmissionResponse": {
        "type": "object",
        "required": ["status"],
        "properties": {
            "status": {"type": "string"},
            "action_id": {"type": "string"},
            "order_id": {"type": "string"},
            "payment_id": {"type": "string"},
            "approval_id": {"type": "string"},
        },
        "additionalProperties": True,
    },
    # 9. Tools Execution
    "ToolExecutionRequest": {
        "type": "object",
        "required": ["parameters"],
        "properties": {
            "parameters": {"type": "object", "additionalProperties": True},
        },
        "additionalProperties": True,
    },
    "ToolExecutionResponse": {
        "type": "object",
        "required": ["result"],
        "properties": {
            "result": {"type": "object", "additionalProperties": True},
            "tool_name": {"type": "string"},
        },
        "additionalProperties": True,
    },
    # 10. Approvals
    "ApprovalsListResponse": {
        "type": "object",
        "required": ["approvals"],
        "properties": {
            "approvals": {
                "type": "array",
                "items": {"type": "object", "additionalProperties": True},
            },
            "count": {"type": "integer"},
        },
        "additionalProperties": True,
    },
    "ApprovalDetailResponse": {
        "type": "object",
        "required": ["approval_id", "status"],
        "properties": {
            "approval_id": {"type": "string"},
            "status": {"type": "string"},
            "action": {"type": "object", "additionalProperties": True},
            "amount": {"$ref": "#/components/schemas/Money"},
            "merchant_id": {"type": "string"},
            "intent_purpose": {"type": ["string", "null"]},
            "binding": {"type": "object", "additionalProperties": True},
        },
        "additionalProperties": True,
    },
    "ApprovalDecisionRequest": {
        "type": "object",
        "properties": {
            "approver_id": {"type": "string"},
            "reason": {"type": "string"},
        },
        "additionalProperties": True,
    },
    "ApprovalDecisionResponse": {
        "type": "object",
        "required": ["approval_id", "status"],
        "properties": {
            "approval_id": {"type": "string"},
            "status": {"type": "string"},
        },
        "additionalProperties": True,
    },
    "ApprovalExecuteRequest": {
        "type": "object",
        "properties": {
            "idempotency_key": {"type": "string"},
            "intent_purpose": {"type": "string"},
        },
        "additionalProperties": True,
    },
    "ApprovalExecuteResponse": {
        "type": "object",
        "required": ["status"],
        "properties": {
            "status": {"type": "string"},
            "order_id": {"type": "string"},
            "payment_id": {"type": "string"},
        },
        "additionalProperties": True,
    },
    # 11. Webhooks Payloads
    "GenericWebhookPayload": {
        "type": "object",
        "required": ["event", "transaction_id"],
        "properties": {
            "event": {"type": "string"},
            "transaction_id": {"type": "string"},
            "amount_minor": {"type": "integer"},
            "currency": {"type": "string"},
            "timestamp": {"type": "string"},
        },
        "additionalProperties": True,
    },
    "RazorpayWebhookPayload": {
        "type": "object",
        "required": ["event", "payload"],
        "properties": {
            "event": {"type": "string"},
            "payload": {"type": "object", "additionalProperties": True},
            "created_at": {"type": "integer"},
        },
        "additionalProperties": True,
    },
    "StripeWebhookPayload": {
        "type": "object",
        "required": ["type", "data"],
        "properties": {
            "id": {"type": "string"},
            "type": {"type": "string"},
            "data": {"type": "object", "additionalProperties": True},
            "created": {"type": "integer"},
        },
        "additionalProperties": True,
    },
    "WebhookSuccessResponse": {
        "type": "object",
        "required": ["status"],
        "properties": {
            "status": {"type": "string", "enum": ["processed", "success"]},
            "event_id": {"type": "string"},
        },
        "additionalProperties": True,
    },
    "WebhookQuarantinedResponse": {
        "type": "object",
        "required": ["status", "quarantined"],
        "properties": {
            "status": {"type": "string", "enum": ["quarantined"]},
            "quarantined": {"type": "boolean", "enum": [True]},
            "reason": {"type": "string"},
        },
        "additionalProperties": True,
    },
    # 12. Protocol Payloads
    "AcpCheckoutRequest": {
        "type": "object",
        "required": ["acp_version"],
        "properties": {
            "acp_version": {"type": "string"},
            "action": {"type": "object", "additionalProperties": True},
        },
        "additionalProperties": True,
    },
    "AcpCheckoutResponse": {
        "type": "object",
        "required": ["acp_version", "status"],
        "properties": {
            "acp_version": {"type": "string"},
            "status": {"type": "string"},
        },
        "additionalProperties": True,
    },
    "AcpCheckoutSessionCreateRequest": {
        "type": "object",
        "required": ["items"],
        "properties": {
            "items": {"type": "array", "items": {"type": "object", "additionalProperties": True}},
            "ttl_seconds": {"type": "integer"},
        },
        "additionalProperties": True,
    },
    "AcpCheckoutSessionUpdateRequest": {
        "type": "object",
        "properties": {
            "items": {"type": "array", "items": {"type": "object", "additionalProperties": True}},
        },
        "additionalProperties": True,
    },
    "AcpCheckoutSessionCompleteRequest": {
        "type": "object",
        "properties": {
            "payment_data": {"type": "object", "additionalProperties": True},
        },
        "additionalProperties": True,
    },
    "AcpCheckoutSessionResponse": {
        "type": "object",
        "required": ["id", "status", "cart"],
        "properties": {
            "id": {"type": "string"},
            "object": {"type": "string"},
            "status": {"type": "string"},
            "api_version": {"type": "string"},
            "created_at": {"type": "integer"},
            "updated_at": {"type": "integer"},
            "expires_at": {"type": "integer"},
            "cart": {"type": "object", "additionalProperties": True},
            "buyer": {"type": "object", "additionalProperties": True},
            "merchant_id": {"type": "string"},
        },
        "additionalProperties": True,
    },
    "AcpCheckoutSessionCompleteResponse": {
        "type": "object",
        "required": ["session", "result"],
        "properties": {
            "session": {"type": "object", "additionalProperties": True},
            "result": {"type": "object", "additionalProperties": True},
        },
        "additionalProperties": True,
    },
    "Ap2V02MandateRequest": {
        "type": "object",
        "required": ["checkout_jwt", "checkout_mandate_sd_jwt", "payment_mandate_sd_jwt"],
        "properties": {
            "checkout_jwt": {"type": "string"},
            "checkout_mandate_sd_jwt": {"type": "string"},
            "payment_mandate_sd_jwt": {"type": "string"},
            "expected_merchant_id": {"type": "string"},
            "expected_amount_minor": {"type": "integer"},
            "expected_currency": {"type": "string"},
        },
        "additionalProperties": False,
    },
    "Ap2MandateRequest": {
        "type": "object",
        "required": ["ap2_mandate"],
        "properties": {
            "ap2_mandate": {"type": "object", "additionalProperties": True},
        },
        "additionalProperties": True,
    },
    "Ap2MandateResponse": {
        "type": "object",
        "required": ["mandate_id", "status"],
        "properties": {
            "mandate_id": {"type": "string"},
            "status": {"type": "string"},
        },
        "additionalProperties": True,
    },
    "UapRpcRequest": {
        "type": "object",
        "required": ["jsonrpc", "method"],
        "properties": {
            "jsonrpc": {"type": "string", "enum": ["2.0"]},
            "method": {"type": "string"},
            "params": {"type": "object", "additionalProperties": True},
            "id": {"type": "string"},
        },
        "additionalProperties": True,
    },
    "UapRpcResponse": {
        "type": "object",
        "required": ["jsonrpc"],
        "properties": {
            "jsonrpc": {"type": "string", "enum": ["2.0"]},
            "result": {"type": "object", "additionalProperties": True},
            "error": {"type": "object", "additionalProperties": True},
            "id": {"type": "string"},
        },
        "additionalProperties": True,
    },
    "X402PaymentRequest": {
        "type": "object",
        "required": ["x402_token"],
        "properties": {
            "x402_token": {"type": "string"},
            "proof": {"type": "string"},
        },
        "additionalProperties": True,
    },
    "X402PaymentResponse": {
        "type": "object",
        "required": ["status"],
        "properties": {
            "status": {"type": "string"},
            "receipt": {"type": "string"},
        },
        "additionalProperties": True,
    },
}

# ==============================================================================
# STANDARD RESPONSES (§12, Req 15.4)
# ==============================================================================

RESPONSES: Final[dict[str, Any]] = {
    "429": {
        "description": "Too Many Requests - Rate limit exceeded (§12, Req 15.4)",
        "headers": {
            "RateLimit-Limit": {"$ref": "#/components/headers/RateLimit-Limit"},
            "RateLimit-Remaining": {"$ref": "#/components/headers/RateLimit-Remaining"},
            "RateLimit-Reset": {"$ref": "#/components/headers/RateLimit-Reset"},
            "Retry-After": {"$ref": "#/components/headers/Retry-After"},
        },
        "content": {
            "application/json": {
                "schema": {"$ref": "#/components/schemas/ErrorEnvelope"},
            },
        },
    },
}

__all__ = [
    "COMPONENTS_SCHEMAS",
    "RATE_LIMIT_HEADERS",
    "RESPONSES",
    "SECURITY_SCHEMES",
]
