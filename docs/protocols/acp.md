# Agentic Commerce Protocol (ACP) Adapter Specification

> **Document Status**: Conformance Level: `adapter prototype` (§108, §144)  
> **Target Specification**: [agentic-commerce-protocol repository](https://github.com/agentic-commerce-protocol/agentic-commerce-protocol)  
> **Target Spec Release**: `2026-04-17` (latest stable beta release maintained by OpenAI and Stripe, Apache-2.0)  
> **Date Checked**: 2026-11-22  
> **Governing ADR**: ADR-0016  
> **Notice**: No formal certification or compliance is claimed. AgentPay provides an adapter prototype for checkout session translation and execution against internal canonical domain models.

---

## 1. Conformance Level & Overview

- **Level**: `adapter prototype`
- **Supported API Version**: `2026-04-17`
- **Module**: `apps/api/src/agentpay/adapters/protocols/acp.py`, `apps/api/src/agentpay/adapters/protocols/acp_checkout_sessions.py`

AgentPay implements an adapter prototype conforming to the checkout-session resource model of ACP `2026-04-17`. Requests are validated, authenticated against tenant credentials, priced from the internal catalog (§48), and orchestrated through `PurchaseOrchestrator`.

---

## 2. Supported Surface

### 2.1 Checkout Session Operations
- `POST /api/v1/acp/checkout_sessions` (and alias `/api/v1/protocols/acp/checkout_sessions`): Creates a checkout session with backing `Cart`. Returns HTTP 201 Created.
- `GET /api/v1/acp/checkout_sessions/{session_id}`: Retrieves the session state and backing cart details. Returns HTTP 200 OK.
- `POST /api/v1/acp/checkout_sessions/{session_id}`: Updates line items or buyer info in an active session. Returns HTTP 200 OK.
- `POST /api/v1/acp/checkout_sessions/{session_id}/complete`: Completes checkout via `PurchaseOrchestrator.checkout_cart`. Returns HTTP 200 OK.
- `POST /api/v1/acp/checkout_sessions/{session_id}/cancel`: Cancels an open session. Returns HTTP 200 OK.
- `POST /api/v1/acp/checkout_sessions/{session_id}/expire`: Expires an open session. Returns HTTP 200 OK.

### 2.2 Headers & Validation
- **`API-Version`**: Strictly enforced. Must equal `2026-04-17` (`SUPPORTED_ACP_VERSIONS`). Mismatches return HTTP 400 `UNSUPPORTED_PROTOCOL_VERSION`.
- **`Idempotency-Key`**: Strictly required on all POST mutating requests. Scoped to `(tenant_id, "acp", principal_id, operation, key)`. Replays return the stored result with header `Idempotent-Replayed: true`. Payload conflicts return HTTP 409 `IDEMPOTENCY_KEY_REUSED`.
- **Explicit Currency**: Currencies (e.g., lowercase `usd` normalized to `USD`) must exist in ISO 4217 `Currency_Registry`. Missing currency fails with HTTP 422 `MISSING_CURRENCY`.
- **Catalog Pricing**: All line-item prices are resolved from the internal AgentPay catalog. Client-provided prices in the request payload are ignored (§48).

### 2.3 Legacy Route
- `POST /api/v1/protocols/acp/checkout` (alias `/acp/actions`): Maintained for backwards compatibility. Labelled `experimental internal format` in discovery.

---

## 3. Unsupported Parts & Boundaries

The following features of ACP `2026-04-17` are **not** supported by this adapter prototype:
- **Delegate Payment API**: Handling or tokenizing raw cardholder PAN/CVV data is out of scope to avoid card data storage (§40).
- **External Delegated Payment Token Redemption**: `payment_data` tokens are verified by reference (SHA-256 digest recorded in evidence) rather than being directly dispatched to third-party card token vaults.
- **Request `Signature` and `Timestamp` Verification**: ACP HTTP request signature headers are not verified.
- **ACP Webhooks**: Inbound ACP asynchronous webhooks are not implemented.
- **Fulfillment & Shipping Calculations**: Dynamic shipping rate lookups and fulfillment selection are omitted.
- **Discounts, Coupons, and Promotions**: Promo codes and discount adjustments are not supported.
- **3D-Secure `authentication_result` Handling**: Browser-redirect 3DS handshakes are not mediated.
- **Affiliate & Feed Integrations**: Merchant catalog feeds and affiliate attribution are not supported.
