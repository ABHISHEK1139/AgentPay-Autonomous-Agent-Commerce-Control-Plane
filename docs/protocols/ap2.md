# Agent Payments Protocol (AP2) Adapter Specification

> **Document Status**: Conformance Level: `adapter prototype` (§108, §144)  
> **Target Specification**: [Google Agent Payments Protocol (AP2)](https://github.com/google-agentic-commerce/AP2)  
> **Target Spec Release**: Version `v0.2`, commit `e1ea56d` (2026-04-29, Apache-2.0)  
> **Date Checked**: 2026-11-22  
> **Governing ADR**: ADR-0016  
> **Notice**: No formal certification or compliance is claimed. AgentPay provides an adapter prototype for mandate verification as a Merchant role.

---

## 1. Conformance Level & Overview

- **Level**: `adapter prototype`
- **Supported Spec Version**: `v0.2`
- **Module**: `apps/api/src/agentpay/adapters/protocols/ap2.py`, `apps/api/src/agentpay/adapters/protocols/ap2_mandates.py`

AgentPay acts in the **Merchant** role: it verifies the closed Checkout Mandate (`mandate.checkout.1`) and Payment Mandate (`mandate.payment.1`) before creating a payment. It does not act as Credential Provider, Trusted Surface, or Shopping Agent.

---

## 2. Supported Surface

### 2.1 Mandate Verification Route
- `POST /api/v1/protocols/ap2/v0.2/checkouts/{session_id}/mandates`: Verifies SD-JWT mandate chains and merchant checkout JWT.

### 2.2 Verification Rules (`Ap2MandateVerifier`)
1. **SD-JWT Structure**: Validates RFC 9901 SD-JWT format and disclosure arrays `[salt, name, value]`. Computes SHA-256 base64url digests and verifies every disclosure digest against `_sd` in the issuer JWT. Any unmatched disclosure fails with HTTP 422 `MANDATE_VERIFICATION_FAILED` (`invalid_mandate`), mitigating CVE-2026-62374.
2. **VCT Matching**: Requires exact terminal `vct` values: `mandate.checkout.1` and `mandate.payment.1`. Reject open mandates (`mandate.checkout.open.1`, `mandate.payment.open.1`) at terminal hops.
3. **Cryptographic Signatures (`BUG-06 Option A`)**: Verifies both `checkout_jwt` and `co_sd_jwt`/`pm_sd_jwt` issuer JWTs via **`PyJWT[crypto]` (`ES256`/`ES384` only)** against per-tenant `AGENTPAY_AP2_TRUST_ANCHORS` (`untrusted_mandate` fail-closed when no tenant anchor exists; zero global fallback). Ed25519 (`EdDSA`), `verify_signature=False`, and request-body `public_key` overrides (HTTP `422`) are strictly rejected.
4. **Checkout Binding**: Recomputes `checkout_hash` (SHA-256 base64url digest of `checkout_jwt`) and verifies it equals the Payment Mandate's `transaction_id`.
5. **Constraints Evaluation**: Evaluates constraints:
   - `checkout.allowed_merchants`: must match merchant ID.
   - `checkout.line_items`: items and quantities must match cart.
   - `payment.amount_range`: payment amount must fall within range.
   - `payment.allowed_payees`: payee must match merchant payee.
   - `payment.reference`: reference must match session ID.
   Unknown constraints fail closed with `unresolved_constraint`.
6. **Time Validity**: Checks `iat` and `exp` with at most 60 seconds clock skew.
7. **Single Use Tracking**: Claims SHA-256 hash of the leaf JWT in the idempotency store under `(tenant_id, "ap2_mandate", leaf_hash)`. Replay attempts fail immediately with `mandate_already_used`.
8. **Explicit Currency**: Payment mandate amounts require integer minor units and ISO 4217 currency. Missing currency returns HTTP 422 `MISSING_CURRENCY`.

### 2.3 Legacy Route
- `POST /api/v1/protocols/ap2/mandates` (alias `/ap2/payments`): Unsigned JSON payload parsing for backwards compatibility. Labelled `experimental internal format` in discovery.

---

## 3. Unsupported Parts & Boundaries

- **Signed Receipts**: AgentPay does not issue cryptographically signed Checkout and Payment Receipts.
- **User Credential Model**: Does not support x5c certificate chains or OpenID4VP presentations (uses Trusted Agent Provider model).
- **Advanced Constraints**: Recurrence schedules, periodic budgets, and future execution date constraints are not evaluated.
- **Credential Provider & Merchant Payment Processor Roles**: Roles other than Merchant verification are not implemented.
