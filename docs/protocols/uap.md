# Universal Agent Protocol (UAP) Adapter Specification

> **Document Status**: Conformance Level: `experimental internal format` (§108, §144)  
> **Target Specification**: AgentPay Internal JSON-RPC Protocol (Not an external standard)  
> **Spec Version**: `agentpay-internal`  
> **Date Checked**: 2026-11-22  
> **Governing ADR**: ADR-0016 (Escalation ESC-06)  
> **Notice**: No external published standard named "Universal Agent Protocol" exists. This adapter is an internal prototype format for AgentPay RPC communication and makes zero external conformance claims.

---

## 1. Conformance Level & Overview

- **Level**: `experimental internal format`
- **Spec Version**: `agentpay-internal`
- **Module**: `apps/api/src/agentpay/adapters/protocols/uap.py`

Under Escalation ESC-06, AgentPay maintains UAP strictly as an internal prototype format while evaluating future alignment with emerging standards like Universal Commerce Protocol (UCP).

---

## 2. Supported Surface

### 2.1 Route
- `POST /api/v1/protocols/uap/rpc` (alias `/uap/messages`): JSON-RPC 2.0 interface.

### 2.2 Wire Format & Methods
- **Format**: JSON-RPC 2.0 object (`jsonrpc: "2.0"`, `method`, `params`, `id`).
- **Method**: `commerce.purchase`:
  - `params`: `{ merchant_id, variant_id, quantity, amount: { minor_units, currency }, buyer: { tenant_id, principal_id, agent_id } }`
  - Maps to canonical `ActionRequest`.
- **Response**: Returns standard JSON-RPC `result` on success or typed `error` on failure.
- **Explicit Currency**: Currencies must be provided explicitly in `amount.currency` or `currency`. Missing currency fails with HTTP 422 `MISSING_CURRENCY` (no default to `"INR"`).

---

## 3. Scope Limits & Unsupported Parts

- Not an external standard or RFC.
- No cryptographic delegation proofs or digital signatures.
- Does not support streaming RPC or WebSockets.
- Labelled `experimental internal format` across all discovery endpoints and OpenAPI specifications.
