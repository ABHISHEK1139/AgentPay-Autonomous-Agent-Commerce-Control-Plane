# Agent Protocol Adapters Specification (§107, §108)

> **Document Status**: Prototype / Internal Translation Reference (`ADR-0016`, Milestone M2d)  
> **Governing Specifications**: `AGENTS.md` (§10 Layering, §107 Protocol Overview, §108 Adapter Design Rules), `ADR-0016`  
> **Protocols Supported**: ACP (`2026-04-17` — `adapter prototype`), AP2 (`v0.2` — `adapter prototype`), x402 (`v2` — `adapter prototype`), UAP (`agentpay-internal` — `experimental internal format`)  
> **Last Updated**: 2026-11-25  
> **Interoperability Notice**: Protocol adapters provide internal translation to canonical `ActionRequest` domain objects and are verified against local schema, property, and adversarial stress probes; formal third-party protocol conformance or certification has not been performed (`§108`, `§144`, `ESC-09`).

---

## 1. Architectural Philosophy & Isolation Invariants (§10, §108)

External AI agent protocols are evolving across the agentic commerce ecosystem. AgentPay bridges external protocol payloads without compromising core domain integrity:

1. **Zero Domain Pollution (§10)**:  
   Protocol-specific message structures, headers, and serialization formats reside strictly inside `apps/api/src/agentpay/adapters/protocols/`. They are NEVER imported into `agentpay.domain`.
2. **Canonical Translation to `ActionRequest` (§6)**:  
   Every external message is validated, sanitized, and translated into the canonical internal `ActionRequest` object before entering the application orchestrator.
3. **Explicit Currency & Tenant Binding (`ADR-0016`, `F-12`)**:  
   Missing currencies fail closed with HTTP `422 MISSING_CURRENCY` (zero `"INR"` default). New protocol routes resolve `tenant_id` strictly from authenticated credentials (`ADR-0010`), rejecting header/body mismatches with HTTP `403 CROSS_TENANT_ACCESS_DENIED`.
4. **Strict Validation & Fail-Closed**:  
   Malformed payloads, unsupported protocol versions, unmapped on-chain assets, and invalid mandate signatures immediately fail closed.
5. **Advisory AI Boundaries (§2, §18, §134)**:  
   No external protocol payload or AI agent instruction may bypass deterministic policy limits or widen authorization boundaries.

---

## 2. Protocol Master Specification & Register

Individual protocol specifications (including `Target Specification`, `Date Checked`, `Conformance Level`, and `Unsupported Parts & Boundaries`) live in dedicated companion documents:

- **ACP (`adapter prototype`, target `2026-04-17`)** → [`docs/protocols/acp.md`](acp.md)
  - Checkout sessions: `POST /api/v1/acp/checkout_sessions`, `GET /api/v1/acp/checkout_sessions/{session_id}`, `POST .../checkout_sessions/{session_id}`, `.../complete`, `.../cancel`, `.../expire` (plus `/api/v1/protocols/acp/checkout_sessions*` aliases).
  - Enforces `API-Version: 2026-04-17`, scoped `Idempotency-Key` (`409 IDEMPOTENCY_KEY_REUSED`), and internal catalog pricing.
  - Legacy `POST /api/v1/protocols/acp/checkout` (and `/acp/actions`) is labelled `experimental internal format`.
- **AP2 (`adapter prototype`, target `v0.2`)** → [`docs/protocols/ap2.md`](ap2.md)
  - Route: `POST /api/v1/protocols/ap2/v0.2/checkouts/{session_id}/mandates`.
  - Per `ADR-0016` (`BUG-06 Option A`), `Ap2MandateVerifier` verifies both `checkout_jwt` and `co_sd_jwt`/`pm_sd_jwt` issuer JWTs via **`PyJWT[crypto]` (`ES256`/`ES384`)** against per-tenant `AGENTPAY_AP2_TRUST_ANCHORS` alongside SHA-256 SD-JWT disclosure verification, disallowing `verify_signature=False` and rejecting any request-body `public_key` with HTTP `422`.
  - Legacy `POST /api/v1/protocols/ap2/mandates` (and `/ap2/payments`) is labelled `experimental internal format`.
- **x402 (`adapter prototype`, target `v2`)** → [`docs/protocols/x402.md`](x402.md)
  - Wire codec (`x402_v2.py`) for `PAYMENT-REQUIRED`, `PAYMENT-SIGNATURE`, and `PAYMENT-RESPONSE` (8 KiB decoded cap, `exact` scheme, `authorization` flow) + SSRF-pinned `FacilitatorClient` (`/verify` and non-retryable `/settle`).
  - Under `ESC-05`, `AGENTPAY_X402_ASSET_MAP` defaults to `{}` (unmapped on-chain assets fail closed with HTTP `422 UNSUPPORTED_PAYMENT_ASSET`).
  - Legacy `POST /api/v1/protocols/x402/pay` (and `/x402/challenge`) requires `AGENTPAY_X402_SIGNING_SECRET` (`>= 32` bytes in `sandbox`/`production`, `F-05`, CV-7) and is labelled `experimental internal format`.
- **UAP (`experimental internal format`, `agentpay-internal`)** → [`docs/protocols/uap.md`](uap.md)
  - Route: `POST /api/v1/protocols/uap/rpc` (and `/uap/messages`). Internal JSON-RPC 2.0 prototype (`ESC-06`), making zero external industry-standard claims.

---

## 3. Test & Verification Matrix

| Protocol | Adapter Modules | Unit, Property & Contract Tests | Adversarial Stress Suite |
|---|---|---|---|
| **ACP** | `acp.py`, `acp_checkout_sessions.py` | `test_protocol_adapters.py`, `test_property_22_acp_api_versions.py`, `test_property_23_acp_idempotency.py`, `test_property_27_protocol_currency_required.py`, `test_property_28_protocol_adapter_round_trip.py` | `tests/adversarial/stress_test_protocols.py` |
| **AP2** | `ap2.py`, `ap2_mandates.py` | `test_protocol_adapters.py`, `test_property_24_ap2_mandates.py`, `test_property_27_protocol_currency_required.py`, `test_property_28_protocol_adapter_round_trip.py` | `tests/adversarial/stress_test_protocols.py` |
| **x402** | `x402.py`, `x402_v2.py` | `test_protocol_adapters.py`, `test_property_25_x402_v2_codec.py`, `test_property_27_protocol_currency_required.py`, `test_property_28_protocol_adapter_round_trip.py` | `tests/adversarial/stress_test_protocols.py` |
| **UAP** | `uap.py` | `test_protocol_adapters.py`, `test_property_27_protocol_currency_required.py`, `test_property_28_protocol_adapter_round_trip.py` | `tests/adversarial/stress_test_protocols.py` |
