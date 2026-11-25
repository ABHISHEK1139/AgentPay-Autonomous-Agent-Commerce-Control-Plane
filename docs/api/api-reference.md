# AgentPay API Reference & Contract Specification (§13, §38)

> **Document Status**: Production API Reference (Synchronized with OpenAPI 3.2.0 / `ROUTES`, Milestone M2d)  
> **Governing Specifications**: `AGENTS.md` (§13 API Design & Envelopes, §14 Authentication, §21 Kill Switch, §38 Agent Commerce API, §47 Tracing), `ADR-0013`  
> **Authoritative Machine Contract**: [`docs/api/openapi.json`](openapi.json) (`57` operations across `55` path templates, `OpenAPI 3.2.0`)  
> **Last Updated**: 2026-11-25

---

## 1. Global Conventions & Protocols

### 1.1 Base URL & Content Negotiation
- **Base URL**: `http://127.0.0.1:8000` (local) or operator reverse-proxy HTTPS URL (`ADR-0012`)
- **Headers**:
  - `Content-Type: application/json`
  - `Accept: application/json`
  - `X-Tenant-ID: <tenant_id>` (Required on tenant-bound routes; verified against credential tenant)
  - `X-Request-ID: <req_id>` (Optional; generated if omitted)
  - `traceparent: 00-<32-hex-trace-id>-<16-hex-span-id>-01` (W3C Trace Context, `ADR-0014`; `x-trace-id` also supported)
  - `Idempotency-Key: <key>` (Required on `/agent/checkout`, `/api/v1/actions`, `/api/v1/approvals/{id}/execute`, and ACP checkout-session POSTs)

### 1.2 Authentication (`ADR-0010`, §14)
- **Public routes** (no credential required): `GET /api/v1/health`, `GET /api/v1/ready`, `GET /ready`, `GET /openapi.json`, and `GET /.well-known/{agent-commerce,agent-capability.json,agent-configuration}`.
- **Signature-verified routes**: `POST /api/v1/webhooks/razorpay`, `POST /api/v1/webhooks/stripe`, and `POST /api/v1/webhooks/payments` (disabled `404` in `production`).
- **Bearer-authenticated routes**:
  - **OIDC / OAuth 2.0 JWT**: `Authorization: Bearer <jwt>` validated by `JwtTokenValidator` (`RS256`/`PS256`/`ES256`/`EdDSA`, `iss`/`aud`/`exp`/`nbf` and tenant claim checks), with optional RFC 9449 `DPoP` sender-constrained proofs (`dpop_proof_jtis` single-use table). Production agent tokens are capped at `<= 900s`.
  - **API Key (Development / Opt-In Only)**: `X-API-Key: <api_key>` or opaque bearer secret. Rejected in `production` unless `AGENTPAY_ALLOW_API_KEYS_IN_PRODUCTION=true` (`ADR-0010`).
  - Operator/diagnostics routes (`/api/v1/system/config`, `/api/v1/metrics`, `/api/v1/security/sbom`, `/api/v1/emergency/*`) require `ADMIN` or `AGENT_OPERATOR` role (note: `/metrics` and `/security/sbom` require bearer auth by default via `require_observability_auth=True`).
- The credential's bound `tenant_id` must match `X-Tenant-ID` and body `tenant_id` on tenant-bound routes; mismatches return HTTP `403 CROSS_TENANT_ACCESS_DENIED` or `IDENTITY_MISMATCH`.

---

## 2. Standardized Error Envelopes (§13, §47)

All non-2xx responses adhere to the standard error envelope:

```json
{
  "error": {
    "code": "POLICY_DENIED",
    "message": "Transaction amount exceeds daily agent spending limit",
    "request_id": "req_8819a001",
    "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
    "details": {
      "limit_minor_units": 500000,
      "requested_minor_units": 750000
    }
  }
}
```

### Common Error Codes
| HTTP Status | Error Code | Description |
|---|---|---|
| **400** | `MISSING_TENANT_HEADER` / `INVALID_PAYLOAD` / `UNSUPPORTED_PROTOCOL_VERSION` / `IDEMPOTENCY_KEY_REQUIRED` | Missing required header, malformed JSON, invalid `API-Version`, or missing `Idempotency-Key`. |
| **401** | `UNAUTHENTICATED` / `INVALID_WEBHOOK_SIGNATURE` / `STALE_WEBHOOK_TIMESTAMP` | Missing/expired/revoked credentials, invalid DPoP proof, or invalid/stale webhook HMAC signature. |
| **403** | `CROSS_TENANT_ACCESS_DENIED` / `IDENTITY_MISMATCH` / `UNAUTHORIZED_OPERATOR` / `UNAUTHORIZED_OBSERVABILITY_ACCESS` | Cross-tenant access, claim/body mismatch, or insufficient operator role. |
| **404** | `ENDPOINT_NOT_FOUND` / `PRODUCT_NOT_FOUND` / `CART_NOT_FOUND` / `APPROVAL_NOT_FOUND` | Undeclared route (`RouteTable` gate) or missing resource. |
| **405** | `METHOD_NOT_ALLOWED` | Undeclared HTTP method on a known route (includes `Allow` header). |
| **409** | `IDEMPOTENCY_CONFLICT` / `IDEMPOTENCY_KEY_REUSED` / `CHECKOUT_IN_PROGRESS` / `APPROVAL_ALREADY_CONSUMED` | Reused idempotency key with modified payload, concurrent cart checkout claim, or single-use approval replay. |
| **422** | `INVALID_REQUEST_BODY` / `INSUFFICIENT_INVENTORY` / `MISSING_CURRENCY` / `MANDATE_VERIFICATION_FAILED` / `UNSUPPORTED_PAYMENT_ASSET` | Schema violation, insufficient stock, missing ISO 4217 currency, failed AP2 mandate signature/binding, or unmapped x402 asset. |
| **429** | `RATE_LIMIT_EXCEEDED` | Shared sliding-window / bucket rate limit tripped (`Retry-After` returned). |
| **501** | `TOOL_EXECUTION_UNAVAILABLE` | Registered tool without runtime implementation (`B-TOOL-01`). |
| **503** | `EMERGENCY_PAUSE_ACTIVE` / `DEPENDENCY_UNAVAILABLE` / `SERVER_BUSY` | Emergency kill switch active, shared state store unreachable, or `AsgiServingApp` concurrency limit reached. |

---

## 3. Core API Endpoints (`ROUTES`)

### 3.1 Health, Readiness, Diagnostics & Discovery
- `GET /api/v1/health`: Liveness probe and emergency pause flag (Public).
- `GET /api/v1/ready`, `GET /ready`: Readiness probe checking `database`, `migrations`, `shared_state`, and `payment_provider` (`200 READY` / `503 NOT_READY`, Public).
- `GET /openapi.json`: Machine-validated OpenAPI 3.2.0 specification (Public).
- `GET /.well-known/agent-commerce`, `GET /.well-known/agent-capability.json`, `GET /.well-known/agent-configuration`: Machine-readable commerce, currency, and protocol conformance discovery (Public).
- `GET /api/v1/system/config`: Safe runtime configuration summary (`ADMIN` / `AGENT_OPERATOR` bearer auth).
- `GET /api/v1/metrics`: Prometheus counters and histograms (`ADMIN` / `AGENT_OPERATOR` bearer auth by default).
- `GET /api/v1/security/sbom`: CycloneDX 1.7 SBOM & SLSA 1.2 provenance metadata (`ADMIN` / `AGENT_OPERATOR` bearer auth by default).

### 3.2 Agent Commerce, Catalog & Multi-Item Carts (§38, ADR-0006)
- `GET /agent/catalog`: Search and list tenant catalog products/variants (`commerce:read`).
- `GET /agent/products/{product_id}`: Retrieve product details and merchant metadata (`commerce:read`).
- `GET /agent/products/{product_id}/inventory`: Real-time stock availability (`commerce:read`).
- `GET /agent/products/{product_id}/evidence`: Persisted catalog provenance & evidence chain (`commerce:read`).
- `POST /agent/carts`: Create a single-merchant shopping cart (`commerce:write`).
- `GET /agent/carts/{cart_id}`: Retrieve cart items and resolved totals (`commerce:read`).
- `POST /agent/carts/{cart_id}/items`: Add/update item quantity (`commerce:write`).
- `POST /agent/carts/{cart_id}/items/remove`: Remove item from cart (`commerce:write`).
- `POST /agent/checkout`, `POST /api/v1/agent/checkout`: Execute multi-item single-merchant cart checkout (`commerce:write`, `Idempotency-Key` required).

### 3.3 Actions & Fixed Tool Registry (§6, §26, §38)
- `POST /api/v1/actions`, `POST /agent/actions`: Submit an `ActionRequest` for policy evaluation, advisory scoring, and execution (`commerce:write`).
- `POST /api/v1/tools/{tool_name}/invoke`, `POST /agent/tools/{tool_name}/execute`: Invoke a fixed-registry platform tool (`commerce:write`).

### 3.4 Human Approval Management (§20, §66, ADR-0007)
- `GET /api/v1/approvals`: List pending approvals for tenant (`commerce:read`).
- `GET /api/v1/approvals/{approval_id}`: Inspect full 9-field binding and decision context (`commerce:read`).
- `POST /api/v1/approvals/{approval_id}/approve`, `POST /api/v1/approvals/{approval_id}/grant`: Grant human approval (`commerce:write`).
- `POST /api/v1/approvals/{approval_id}/reject`: Reject pending approval with reason (`commerce:write`).
- `POST /api/v1/approvals/{approval_id}/execute`: Execute an approved action presenting a valid single-use approval token (`commerce:write`).

### 3.5 Webhooks (`ADR-0008`)
- `POST /api/v1/webhooks/razorpay`: Razorpay HMAC-SHA256 webhook (`X-Razorpay-Signature`, signed `created_at` 86,400s/300s, `200 PROCESSED`/`DUPLICATE`, `202 QUARANTINED`).
- `POST /api/v1/webhooks/stripe`: Stripe HMAC-SHA256 webhook (`Stripe-Signature`, `t=` 300s/30s, `200 PROCESSED`/`DUPLICATE`, `202 QUARANTINED`).
- `POST /api/v1/webhooks/payments`: Generic HMAC-SHA256 webhook for local/sandbox only (disabled `404 ENDPOINT_NOT_FOUND` in `production`).

### 3.6 Emergency Kill Switch (§21, §67, ADR-0011)
- `GET /api/v1/emergency/status`: Query shared DB-backed pause state (`ADMIN` / `AGENT_OPERATOR`).
- `POST /api/v1/emergency/pause`: Engage global or tenant-scoped emergency pause (`ADMIN` / `AGENT_OPERATOR`).
- `POST /api/v1/emergency/resume`: Resume normal operations (`ADMIN` / `AGENT_OPERATOR`).

### 3.7 Protocol Gateways (§107, §108, ADR-0016)
- **ACP `2026-04-17` Checkout Sessions (`adapter prototype`)**:
  - `POST /api/v1/acp/checkout_sessions` (and `/api/v1/protocols/acp/checkout_sessions`)
  - `GET /api/v1/acp/checkout_sessions/{session_id}` (and `/api/v1/protocols/acp/checkout_sessions/{session_id}`)
  - `POST /api/v1/acp/checkout_sessions/{session_id}` (and `/api/v1/protocols/acp/checkout_sessions/{session_id}`)
  - `POST /api/v1/acp/checkout_sessions/{session_id}/complete` (and `/api/v1/protocols/acp/checkout_sessions/{session_id}/complete`)
  - `POST /api/v1/acp/checkout_sessions/{session_id}/cancel` (and `/api/v1/protocols/acp/checkout_sessions/{session_id}/cancel`)
  - `POST /api/v1/acp/checkout_sessions/{session_id}/expire` (and `/api/v1/protocols/acp/checkout_sessions/{session_id}/expire`)
- **AP2 `v0.2` Mandates (`adapter prototype`, `BUG-06 Option A`)**:
  - `POST /api/v1/protocols/ap2/v0.2/checkouts/{session_id}/mandates`: Verifies checkout and SD-JWT mandates using `PyJWT[crypto]` (`ES256`/`ES384`) against per-tenant `AGENTPAY_AP2_TRUST_ANCHORS` (rejects `verify_signature=False` and body `public_key`).
- **Legacy Protocol Bridges (`experimental internal format`)**:
  - `POST /api/v1/protocols/acp/checkout`, `POST /api/v1/protocols/acp/actions`
  - `POST /api/v1/protocols/ap2/mandates`, `POST /api/v1/protocols/ap2/payments`
  - `POST /api/v1/protocols/uap/rpc`, `POST /api/v1/protocols/uap/messages`
  - `POST /api/v1/protocols/x402/pay`, `POST /api/v1/protocols/x402/challenge`
