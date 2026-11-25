# ADR-0016: Protocol Adapter Realignment

## Status

Accepted (2026-11-25, confirmed via Sentinel; amended for BUG-06 Option A). Originally proposed under spec `production-readiness-gap-closure` (task 2.9, Requirements 1.6, 18.1, 18.6, and 18.8). Implemented and verified via ACP `2026-04-17` checkout sessions, AP2 `v0.2` mandate verification, x402 `v2` header codec + facilitator client, and UAP `experimental internal format`.

**Amendment (2026-11-25, BUG-06 Option A):** Per `E3` / supply-chain review, AgentPay did **not** adopt the unpinned Git `ap2.sdk` dependency. Instead, `Ap2MandateVerifier` verifies both the checkout mandate JWT and `co_sd_jwt`/`pm_sd_jwt` issuer JWTs using **`PyJWT[crypto]` (`ES256`/`ES384` only)** against per-tenant `AGENTPAY_AP2_TRUST_ANCHORS` (`AppConfig.ap2_trust_anchors`), failing closed (`untrusted_mandate`) when no tenant anchor exists, disallowing `verify_signature=False`, and rejecting any request-body `public_key` with HTTP `422` (`Ap2V02MandateRequest` `additionalProperties: False`).

Two questions in this ADR remain **open escalations, not decisions**: whether AgentPay models x402
assets that have no ISO 4217 code (`ESC-05` / E1), and whether AgentPay keeps UAP or adds a UCP
adapter (`ESC-06` / E2). Both are recorded as `ESCALATED` in `docs/engineering/gap-register.md`.
Active defaults apply until a human decides: unmapped x402 assets are rejected with HTTP `422`
`UNSUPPORTED_PAYMENT_ASSET` (`AGENTPAY_X402_ASSET_MAP={}`), and UAP is labelled
`experimental internal format`.

Every protocol in this ADR is described with the Conformance_Level vocabulary of Requirement 18 and
§108/§144: `adapter prototype`, `aligned with <spec version>`, or `tested against <spec version>`.
Nothing here claims compliance with, or certification by, any protocol owner.

## Specifications Re-checked

All sources were fetched on **2026-11-22** in this session (AGENTS.md §0.5). Content was rephrased
for compliance with licensing restrictions; only short identifiers (header names, `vct` values,
field names) are reproduced. Implementers re-check each source when they start the matching task.

| Protocol | Source | Version or commit checked | What was confirmed |
| --- | --- | --- | --- |
| ACP | [agentic-commerce-protocol repository](https://github.com/agentic-commerce-protocol/agentic-commerce-protocol), [checkout OpenAPI 2026-04-17](https://github.com/agentic-commerce-protocol/agentic-commerce-protocol/blob/main/spec/2026-04-17/openapi/openapi.agentic_checkout.yaml), [delegate payment OpenAPI 2026-04-17](https://github.com/agentic-commerce-protocol/agentic-commerce-protocol/blob/main/spec/2026-04-17/openapi/openapi.delegate_payment.yaml) | `2026-04-17`, listed as latest stable in the repository README. Earlier releases: `2025-09-29`, `2025-12-12`, `2026-01-16`, `2026-01-30`. The README describes the spec as beta, maintained by OpenAI and Stripe, Apache-2.0. | Five checkout-session operations: create (`POST /checkout_sessions`, 201), update (`POST /checkout_sessions/{id}`), retrieve (`GET`), complete, and cancel. `API-Version` is a required header. `Idempotency-Key` must be present on every POST (max 255 characters, scoped to the authenticated identity and endpoint). A missing key is 400 `idempotency_key_required`, an in-flight duplicate is 409 `idempotency_in_flight` with `Retry-After`, and a key reused with a different body is **422** `idempotency_conflict`. Amounts are integers in minor units. Errors use an object with `type`, `code`, `message`, and optional `param`. Complete requires `payment_data` (for example a vault token). The delegate payment API tokenizes a card credential. |
| AP2 | [AP2 specification](https://github.com/google-agentic-commerce/AP2/blob/main/docs/ap2/specification.md), [Checkout Mandate](https://github.com/google-agentic-commerce/AP2/blob/main/docs/ap2/checkout_mandate.md), [Payment Mandate](https://github.com/google-agentic-commerce/AP2/blob/main/docs/ap2/payment_mandate.md), [Agent Authorization](https://github.com/google-agentic-commerce/AP2/blob/main/docs/ap2/agent_authorization.md), [AP2 Python SDK](https://github.com/google-agentic-commerce/AP2/tree/main/code/sdk/python/ap2/sdk) | Specification titled **v0.2**, `main` at commit `e1ea56d` (2026-04-29). Apache-2.0. | Two mandate types. A verifier always receives **closed** mandates. Closed `vct` values are `mandate.checkout.1` and `mandate.payment.1`; open ones are `mandate.checkout.open.1` and `mandate.payment.open.1`. The `vct` must match exactly, including the suffix. The closed Checkout Mandate carries `checkout_jwt` (merchant-signed) and `checkout_hash` (base64url hash of that JWT, using `_sd_alg` or SHA-256). The checkout JWT must use a non-deterministic signature such as ECDSA, not Ed25519. The Payment Mandate carries `transaction_id`, `payee`, `payment_amount` (integer `amount` plus `currency` in the examples), and `payment_instrument`. Mandates are SD-JWTs ([RFC 9901](https://datatracker.ietf.org/doc/rfc9901/)) chained with **Delegate SD-JWT** key-binding hops ([IETF OAuth WG draft](https://github.com/oauth-wg/oauth-delegate-sd-jwt)). Unknown constraints must fail. Verifiers must return a signed receipt. Defined errors: `invalid_credential`, `unresolved_constraint`, `invalid_mandate`, `mandates_not_supported`. |
| x402 | [x402 v2 specification](https://github.com/x402-foundation/x402/blob/main/specs/x402-specification-v2.md), [HTTP transport v2](https://github.com/x402-foundation/x402/blob/main/specs/transports-v2/http.md) | `x402Version` 2; the spec file was last changed in commit `51a0664` (2026-10-26). | 402 with a base64 JSON `PAYMENT-REQUIRED` header; retry with base64 JSON `PAYMENT-SIGNATURE`; result in base64 JSON `PAYMENT-RESPONSE`. An `accepts[]` entry has `scheme`, `network` (CAIP-2, for example `eip155:84532`), `amount` (a string of atomic units), `asset` (a token contract address), `payTo`, `maxTimeoutSeconds`, and `extra`. Facilitator `POST /verify` is read-only; `POST /settle` commits payment state and may return `errorReason: settlement_pending` with a non-empty transaction hash. Payment flows are `authorization` (default), `upfront`, and `escrow`. Schemes include `exact`, `upto`, `batch-settlement`, and `auth-capture`. |
| UCP | [ucp.dev](https://ucp.dev/), [UCP repository](https://github.com/Universal-Commerce-Protocol/ucp), [releases](https://github.com/Universal-Commerce-Protocol/ucp/releases) | Latest release `v2026-08-25` (published 2026-08-25). Apache-2.0. | Covers catalog, cart, identity linking, checkout, and orders, and uses AP2 for payment mandates. The AP2 spec says that with UCP the `checkout_jwt` holds the UCP Checkout object. No published "Universal Agent Protocol" was found, which matches the requirements' research. |

Corrections to the design that follow from this check:

- **AP2 `vct` set.** Design C13 lists `{"mandate.checkout.open.1", "mandate.payment.1"}`. A verifier
  receives closed mandates, so the terminal values to match are `mandate.checkout.1` and
  `mandate.payment.1`. The open values appear only on earlier hops of a chain.
- **AP2 is more than plain SD-JWT.** Verification needs RFC 9901 plus the Delegate SD-JWT draft
  (chains joined by `~~`, intermediate hops typed `kb+sd-jwt+kb`, terminal hops typed
  `kb+sd-jwt`). This narrows the library choice (Decision 3).
- **ACP idempotency status codes.** ACP 2026-04-17 returns 422 for a reused key with a different
  body and 409 for an in-flight duplicate. Requirement 18.3 and design C13 say 409 for the
  mismatch. See Open Question 1.

## Context

Requirement 18 asks each adapter to match the current published version of its protocol and to
state its real Conformance_Level (F-05, F-12; §107, §108). Requirement 1.2 requires every amount
added or changed under the spec to be integer minor units with an ISO 4217 code.

Current state, from code reading:

- **Adapters share one shape.** `BaseProtocolAdapter` (`adapters/protocols/base.py`, ~87–106)
  defines `parse_payload`, `to_action_request`, and `from_execution_result`. There is no
  serializer back to the protocol format.
- **Version sets do not match any published version.** `SUPPORTED_ACP_VERSIONS` is `{"1.0",
  "acp/1.0", "2026-03"}` (`acp.py` ~30); ACP has no `2026-03` release. `SUPPORTED_AP2_VERSIONS` is
  `{"1.0", "ap2/1.0", "2026-01"}` (`ap2.py` ~30); the AP2 spec is v0.2. `SUPPORTED_X402_VERSIONS`
  is `{"1.0", "x402/1.0", "rfc-draft-402"}` (`x402.py` ~34); x402 v2 uses the integer
  `x402Version: 2`. `SUPPORTED_UAP_VERSIONS` is `{"1.0", "uap/1.0", "2.0"}` (`uap.py` ~31).
- **ACP.** `AcpAdapter.parse_payload` (`acp.py` ~108–250) reads a custom body with `acp_version`,
  `buyer`, and `cart.items`, not the checkout-session resource. `delegation_token` is parsed and
  never used.
- **AP2.** `Ap2Adapter.parse_payload` (`ap2.py` ~106–228) reads `payer`, `payee`, and an amount from
  a plain JSON body. Nothing is signed or verified. Expiry is the payload's own `valid_until`
  (~174–190). A missing merchant becomes `"merchant_default"` (~139).
- **x402.** `X402Adapter.__init__` defaults `signing_secret` to the public string
  `default_x402_signing_secret_dev` (`x402.py` ~109), and the API app constructs it with no
  argument (`api/app.py` ~299). `from_execution_result` issues a custom HMAC token (~228–268,
  HMAC at ~253) that conflicts with §14. `verify_settlement_token` (~270) is called only by tests;
  no AgentPay route consumes the token. `X402Challenge` defaults `currency` to `"INR"` and
  `payee_id` to `"merchant_payee"` (~44–45); `parse_payload` does the same (~149, ~158).
- **UAP.** `uap.py` describes a JSON-RPC style message. `docs/protocols/protocol-adapters.md` already
  calls it an AgentPay internal prototype; no external specification exists.
- **Currency defaults (F-12).** Missing currencies default to `"INR"` in `acp.py` ~183,
  `ap2.py` ~157 and ~167, `uap.py` ~275, and `x402.py` ~44 and ~149.
- **Tenant from the body.** Each adapter prefers the tenant in the payload over the caller's
  (`acp.py` ~263, `ap2.py` ~236, `uap.py` ~225, `x402.py` ~189). When `X-Tenant-ID` is absent,
  `_extract_protocol_tenant` (`api/app.py` ~312–333) takes the tenant from the body. Each route then
  rejects a header/body mismatch with 403 and calls `_check_actor_identity` before execution
  (`api/app.py` ~3466–3755).
- **Routes.** `POST /api/v1/protocols/acp/checkout` (alias `/acp/actions`),
  `/ap2/mandates` (alias `/ap2/payments`), `/uap/rpc` (alias `/uap/messages`), and `/x402/pay`
  (alias `/x402/challenge`), all at `api/app.py` ~3466–3755. All four call
  `PurchaseOrchestrator.execute_purchase`, so policy, approval, and catalog variant checks apply.
- **Discovery (F-12).** `/.well-known/agent-commerce` and `/.well-known/agent-capability.json`
  (`api/app.py` ~2232–2261) are public. They hard-code `"currency": "INR"` and
  `"minor_unit": "paise"`, list `["ACP", "AP2", "UAP", "x402"]` with no qualification, and report
  `payments.mode` as `"mock"` for every non-sandbox environment.

## Problem

1. How does AgentPay implement the published ACP, AP2, and x402 formats without breaking callers of
   the existing routes?
2. Which SD-JWT implementation verifies AP2 mandates, given that §59 forbids hand-written
   cryptography?
3. How does x402 v2, which is denominated in on-chain assets, coexist with Requirement 1.2?
4. How does AgentPay describe each adapter honestly in discovery and documentation?

## Options Considered

### Route strategy

1. **Replace the legacy routes.** *Rejected.* Breaks existing SDK callers and the live script
   (`scripts/test_api_live.py` ~544) for no security gain; the legacy routes already go through
   policy and approval.
2. **New routes for the published formats; legacy routes stay and are relabelled.** *Selected.*
3. **Content negotiation on the legacy paths.** *Rejected.* One path with two wire formats makes
   the OpenAPI contract (ADR-0013) and the error mapping ambiguous.

### SD-JWT implementation for AP2

| Candidate | Licence | Maintenance evidence | Delegate SD-JWT chains | Assessment |
| --- | --- | --- | --- | --- |
| Official AP2 SDK (`ap2.sdk` in `google-agentic-commerce/AP2`) | Apache-2.0 | Repository pushed 2026-06-17; `main` at `e1ea56d` (2026-04-29); 3,000+ stars. Package version `0.1`. **Not published to PyPI.** | Yes: `sdjwt/sd_jwt.py` (RFC 9901 root), `sdjwt/kb_sd_jwt.py` (hops), `sdjwt/chain.py` (`verify_chain`), plus typed mandate chains and constraint checks. Its README lists deviations from the Delegate SD-JWT draft. | The only candidate that implements the AP2 chain format. Selected, **subject to confirmation** (Decision 3). |
| `sd-jwt` (OpenWallet Foundation Labs reference implementation) | Apache-2.0 (GitHub) | Latest PyPI release `0.10.4` on 2024-02-16, before RFC 9901 was published; the repository was still pushed in 2026-08. Depends on `jwcrypto` and `pyyaml`. | No. Root SD-JWT and KB-JWT only. | Chain hops would need hand-written code, which §59 forbids. Rejected as the primary verifier. The AP2 SDK lists it as a dependency. |
| `pyeudiw` (Italian EUDI wallet toolchain) | per project | Active | No | A full SATOSA relying-party toolchain; far more than a verifier needs. Rejected. |
| Hand-written verifier | n/a | n/a | n/a | Rejected by §59 and task 28.8. |
| PyPI package named `ap2` | MIT | Version `0.1.1` (2025-10-03), owned by an unrelated account; it mirrors an older AP2 with no SD-JWT code | No | **Must not be installed.** The name collides with the official SDK's import name, which is a supply-chain risk (§57). |

## Decision

### 1. Rules shared by every adapter

- **Conformance levels.** Every adapter starts at `adapter prototype`. An adapter moves to
  `aligned with <spec version>` only when `docs/protocols/<protocol>.md` (task 28.1) names the
  specification URL, version or commit, date checked, and every unsupported part, and the
  implemented resource matches the published schema for the supported parts. It moves to
  `tested against <spec version>` only when the published examples or sample vectors for that
  version run in the default suite and pass, with the run recorded in the Gap_Register. No
  adapter claims compliance or certification.
- **Explicit currency (Req 18.11).** Every `"INR"` default listed in Context is removed. A payload
  without a currency is rejected with 422 `MISSING_CURRENCY`. Currency codes are upper-cased at
  the boundary and must exist in the Currency_Registry. ACP sends lower-case codes (`usd` in its
  examples); the ACP adapter converts in both directions.
- **Tenant from the credential.** The new routes take the tenant only from the authenticated
  credential (ADR-0010). A tenant field in a protocol body is compared with it and a mismatch is
  403 `CROSS_TENANT_ACCESS_DENIED`; the body never supplies the tenant. `_extract_protocol_tenant`
  keeps serving the legacy routes only.
- **Round trip (Req 18.12).** Each adapter gains `to_protocol_payload(action_request)`. Property 28
  checks parse, serialize, and parse again yield an equal `ActionRequest`.
- **Untrusted text (§25).** Titles, descriptions, merchant names, `intent_trace` text, and any other
  protocol free text are data. They reach the model gateway only through the injection guard
  (design F-25) and never select tools, limits, or approval rules.
- **Outbound calls (§60).** JWKS fetches and facilitator calls use `validate_outbound_url` and
  `open_pinned_connection` (`security/ssrf.py` ~316, ~346), HTTPS only outside `local`, no
  redirects, a capped body, and a timeout.
- **Errors.** New routes use the AgentPay error envelope (§13) by default. Whether ACP routes
  should return the ACP error object instead is Open Question 2.

### 2. ACP checkout sessions (`adapter prototype`, target ACP `2026-04-17`)

- **Routes**, next to the legacy route and labelled `adapter prototype`:
  `POST /api/v1/protocols/acp/checkout_sessions` (201),
  `POST /api/v1/protocols/acp/checkout_sessions/{id}`,
  `GET /api/v1/protocols/acp/checkout_sessions/{id}`,
  `POST /api/v1/protocols/acp/checkout_sessions/{id}/complete`, and
  `POST /api/v1/protocols/acp/checkout_sessions/{id}/cancel`.
- **Version.** `SUPPORTED_ACP_VERSIONS` for the new routes is `{"2026-04-17"}`. A missing or other
  `API-Version` is 400 `UNSUPPORTED_PROTOCOL_VERSION` (Req 18.2). The legacy route keeps its
  current version set, which does not correspond to any ACP release, and is labelled
  `experimental internal format` in discovery.
- **Idempotency.** `Idempotency-Key` is required on every POST, as the spec requires; a missing key
  is 400 `IDEMPOTENCY_KEY_REQUIRED`. This is stricter than Requirement 18.3 ("when a request
  carries a key") and consistent with §42. The key is scoped to tenant, authenticated principal,
  and endpoint, `(tenant_id, "acp", principal_id, operation, key)`, which refines design C13's
  `(tenant_id, "acp", key)` to match the spec's identity-plus-endpoint scope. The request hash
  covers method, path, and canonical JSON body. Same hash returns the stored response with
  `Idempotent-Replayed: true`. A different hash returns **409 `IDEMPOTENCY_KEY_REUSED`**, as
  Requirement 18.3 and design C13 state, until Open Question 1 is decided.
- **State.** Table `acp_checkout_sessions` in migration `0009` (design Data Models), primary key
  `(tenant_id, session_id)`, mapped to an AgentPay cart. Amounts stay integer minor units.
  Line-item prices come from the AgentPay catalog, never from the request body (§48).
- **Completion.** `complete` runs `PurchaseOrchestrator` cart checkout, so policy, approval, the
  checkout claim (ADR-0011), and payment idempotency apply unchanged. The spec requires
  `payment_data`. AgentPay does not redeem delegated payment tokens: the token is treated as a
  secret, never logged or stored, and only its `type` and a SHA-256 reference are kept as
  evidence. Payment runs through the configured AgentPay `PaymentProvider`.
- **Not implemented, listed in `docs/protocols/acp.md`:** the delegate payment API (it handles card
  credentials, which §40 keeps out of AgentPay), redemption of `payment_data` tokens, request
  `Signature` and `Timestamp` verification, ACP webhooks, fulfillment options, discounts,
  extensions and capability negotiation, 3DS `authentication_result`, affiliate attribution, and
  the 2026-04-17 cart, feed, orders, authentication, and MCP additions.

### 3. AP2 v0.2 mandate verification (`adapter prototype`)

- **Role.** AgentPay verifies as the **Merchant** (closed Checkout Mandate) and checks the closed
  Payment Mandate before it creates a payment. It does not act as Credential Provider, Trusted
  Surface, or Shopping Agent.
- **Module and route.** `adapters/protocols/ap2_mandates.py` (`Ap2MandateVerifier`), exposed on
  `POST /api/v1/protocols/ap2/v0.2/checkouts/{session_id}/mandates`. The path is a proposal for the
  route table (ADR-0013) and may change there.
- **Verification order.** Any failure stops processing, returns 422 `MANDATE_VERIFICATION_FAILED`
  with `details.reason` set to the AP2 error code, and creates no payment (Req 18.5).
  1. Split the chain and verify the root SD-JWT against a key from the tenant's trust anchors.
  2. Verify each hop per Delegate SD-JWT: holder key from the previous hop's `cnf`, `sd_hash` or
     `issuer_jwt_hash` binding, and the expected `typ` for intermediate and terminal hops.
  3. Verify that every disclosure digest is present in the signed payload. An unmatched disclosure
     fails the whole mandate rather than being dropped; a JavaScript SD-JWT library recently had
     exactly this bug ([CVE-2026-62374](https://advisories.gitlab.com/npm/@sd-jwt/core/CVE-2026-62374/)),
     and Property 24 must include the case.
  4. Check the terminal hop's `aud` against the tenant's configured merchant audience, and `iat`
     and `exp` with at most 60 seconds of clock skew.
  5. Match `vct` exactly: terminal `mandate.checkout.1` and `mandate.payment.1`; earlier hops
     `mandate.checkout.open.1` and `mandate.payment.open.1`. Anything else is `invalid_mandate`.
  6. Evaluate constraints. AgentPay supports `checkout.allowed_merchants`, `checkout.line_items`,
     `payment.amount_range`, `payment.allowed_payees`, and `payment.reference`. Any other
     constraint fails with `unresolved_constraint`, as the spec requires.
  7. Verify `checkout_jwt` against the tenant's merchant trust anchor, require an ECDSA algorithm
     (`ES256` or `ES384`; `EdDSA` is rejected for this JWT as the spec requires), recompute
     `checkout_hash`, and require the Payment Mandate `transaction_id` to equal it (as in the
     spec's examples).
  8. Bind to the `ActionRequest` (Req 18.5). Amount and currency come from the Payment Mandate
     `payment_amount`, which must be an integer and an ISO 4217 code, and must equal the
     AgentPay-priced cart total. `payee.id` must equal the cart's merchant. Line-item IDs and
     quantities in `checkout_jwt` must equal the cart. Prices inside `checkout_jwt` are not
     converted into `Money`; the spec leaves that payload's format open and its examples use
     decimal prices, so AgentPay prices from its own catalog.
  9. Single use. The SHA-256 of the closed leaf JWT (the spec's receipt reference) is claimed in
     the idempotency store under `(tenant_id, "ap2_mandate", reference)`. A second presentation is
     rejected, the same way a reused approval is a security bug (§20).
- **Trust anchors.** New setting `AGENTPAY_AP2_TRUST_ANCHORS`, a JSON object keyed by `tenant_id`
  whose values list `{issuer, jwks_uri, role}` with `role` either `agent_provider` or `merchant`.
  A tenant with no anchors rejects every mandate; there is no global fallback. JWKS documents are
  fetched through the SSRF filter and cached by the JWKS cache of ADR-0010. Only the Trusted Agent
  Provider model (key by `kid`) is supported. The User Credential model (x5c chains, OpenID4VP
  presentations) is not.
- **Library choice (Updated 2026-11-25, BUG-06 Option A):** Rather than adding the unpinned Git
  `ap2.sdk` dependency, `Ap2MandateVerifier` verifies both `checkout_jwt` and `co_sd_jwt`/
  `pm_sd_jwt` issuer JWTs via **`PyJWT[crypto]` (`ES256`/`ES384` only)** against per-tenant
  `AGENTPAY_AP2_TRUST_ANCHORS` alongside SHA-256 SD-JWT disclosure digest validation. It rejects
  `verify_signature=False`, fails closed (`untrusted_mandate`) if no tenant anchor is configured
  (zero global fallback), and rejects any request-body `public_key` with HTTP `422`
  (`Ap2V02MandateRequest` `additionalProperties: False`).
- **Not implemented, listed in `docs/protocols/ap2.md`:** signed Checkout and Payment Receipts
  (AgentPay would need a receipt signing key under §58), the User Credential and OpenID4VP model,
  x5c validation, AgentPay-issued nonces (single use is enforced through the leaf hash instead),
  recurrence, budget, and execution-date constraints, and the Credential Provider and Merchant
  Payment Processor roles.
- **Legacy route.** `POST /api/v1/protocols/ap2/mandates` keeps working unchanged. It verifies no
  signature, so it is not AP2. Discovery labels it `experimental internal format`. Whether it
  stays enabled in production-like environments is Open Question 4.

### 4. x402 v2 wire format (`adapter prototype`)

- **Codec.** `adapters/protocols/x402_v2.py` encodes and decodes `PAYMENT-REQUIRED`,
  `PAYMENT-SIGNATURE`, and `PAYMENT-RESPONSE` as strict base64 JSON objects, each decoded header
  capped at 8 KiB. `x402Version` must be the integer 2. Only the `exact` scheme and the
  `authorization` flow are accepted; `upfront`, `escrow`, and other schemes are rejected with
  `UNSUPPORTED_PAYMENT_SCHEME`. Property 25 checks the codec round trip.
- **Assets and Money.** An `accepts[]` entry becomes `Money` only through the explicit table
  `AGENTPAY_X402_ASSET_MAP`, mapping `(network, asset)` to an ISO 4217 code. The table is empty by
  default, so every on-chain asset is rejected with 422 `UNSUPPORTED_PAYMENT_ASSET`. `amount` is
  parsed as a base-10 integer string, never through `float`. A mapping is valid only if the
  asset's atomic unit equals the ISO minor unit; the configured exponent must equal the
  Currency_Registry exponent, otherwise configuration fails. This means a table entry cannot turn
  USDC (six decimals on EVM networks) into USD (two decimals); see Escalation E1.
- **Facilitator.** `FacilitatorClient.verify()` and `settle()` call `AGENTPAY_X402_FACILITATOR_URL`
  through the SSRF filter (Req 18.7). Each response body is stored as `Evidence` with source type
  `x402_facilitator` and a SHA-256 reference. `/verify` is read-only and may be retried once.
  `/settle` is a financial call and is **never** retried blindly (§43): a timeout, a transport
  error, or `errorReason: settlement_pending` sets the payment to `UNKNOWN` and hands it to
  reconciliation.
- **No new x402 v2 HTTP route in this ADR.** With an empty asset map, a route could only reject
  requests. The role AgentPay plays (resource server receiving `PAYMENT-SIGNATURE`, or payer
  governance over a `PAYMENT-REQUIRED` an agent received) and the route that exposes it are
  decided with Escalation E1. AgentPay never signs a `PAYMENT-SIGNATURE`, because that needs
  wallet keys and custody.
- **Legacy route.** `/api/v1/protocols/x402/pay` and `/x402/challenge` keep their JSON body and HMAC
  token. The signing secret becomes mandatory (`AGENTPAY_X402_SIGNING_SECRET`, Requirement 7). The
  route is labelled `experimental internal format`, not x402. The token still conflicts with §14;
  it is kept only for compatibility and has no consumer inside AgentPay.
- **Not implemented, listed in `docs/protocols/x402.md`:** every scheme other than `exact`, the
  `upfront` and `escrow` flows, `GET /supported`, extensions and the `EXTENSION-RESPONSES`
  sidechannel, MCP and A2A transports, and payer-side signing.

### 5. UAP (`experimental internal format`)

No code change. Discovery reports UAP with conformance level `experimental internal format`,
`spec_version` `agentpay-internal`, and `spec_url` pointing at `docs/protocols/uap.md` (Req 18.8).
No published "Universal Agent Protocol" was found. Keeping UAP or adding UCP is Escalation E2.

### 6. Discovery endpoints (Req 18.9, 18.10)

- `protocols` becomes a list of objects with `name`, `conformance_level`, `spec_version`, and
  `spec_url`. Proposed initial values:

  | `name` | `conformance_level` | `spec_version` | `spec_url` |
  | --- | --- | --- | --- |
  | `ACP` | `adapter prototype` | `2026-04-17` | ACP checkout OpenAPI 2026-04-17 |
  | `AP2` | `adapter prototype` | `v0.2` | AP2 specification |
  | `x402` | `adapter prototype` | `2` | x402 v2 specification |
  | `UAP` | `experimental internal format` | `agentpay-internal` | `docs/protocols/uap.md` |

- The legacy routes are listed separately under `legacy_routes`, each with
  `conformance_level: "experimental internal format"`, so no legacy path is presented as ACP, AP2,
  or x402.
- `currencies` comes from `AGENTPAY_SUPPORTED_CURRENCIES`, validated against the Currency_Registry;
  `"currency": "INR"` and `"minor_unit": "paise"` are removed. `payments.mode` reports the real
  provider implementation.
- F-28 (the SPA answering `/.well-known/agent-commerce` when `static_dir` is set) is fixed
  separately; this ADR only changes the document's content.

## Why

- §108 and §144 forbid claiming more than was tested. Starting every adapter at `adapter prototype`
  and naming the evidence for each step up makes the discovery document truthful.
- Requirement 18.4 asks for real signature verification, and §59 forbids writing it by hand. The
  only code that implements the AP2 chain is the protocol owner's SDK, so the choice is that SDK or
  no verification; this ADR makes the first explicit and keeps the second as the fallback.
- New routes next to old ones keep existing callers working while the published formats get their
  own contracts in the OpenAPI document (ADR-0013).
- Rejecting unmapped x402 assets keeps Requirement 1.2 true today and fails closed on the
  uncertain case (§2.4) without deciding a payment-semantics question that belongs to a human
  (§139).

## Consequences

- **Public API changes.** Five ACP routes and one AP2 route are added. The discovery document
  changes shape: `protocols` becomes a list of objects, `legacy_routes` is new, and
  `payments.currency` and `payments.minor_unit` are removed. External readers of the old fields
  break.
- **Behaviour changes on legacy routes.** A payload without a currency now fails with 422
  `MISSING_CURRENCY` on all four legacy routes. Under Requirement 7, `X402Adapter` can no longer be
  constructed without a secret.
- **Data model.** `acp_checkout_sessions` in migration `0009` (already in the design). AP2
  single-use references reuse the idempotency store; no new table.
- **Configuration.** `AGENTPAY_AP2_TRUST_ANCHORS` and `AGENTPAY_X402_FACILITATOR_URL` are new here;
  `AGENTPAY_SUPPORTED_CURRENCIES`, `AGENTPAY_X402_ASSET_MAP`, and `AGENTPAY_X402_SIGNING_SECRET`
  are already in the design. Each gets a placeholder in `.env.example`.
- **Dependencies.** The AP2 SDK as a pinned Git dependency, pending ADR-0018. Response validation
  against ACP's published JSON Schemas uses `jsonschema` (already a planned dev dependency).
- **Documentation.** `docs/protocols/acp.md`, `ap2.md`, `x402.md`, and `uap.md` (task 28.1) replace
  the protocol sections of `docs/protocols/protocol-adapters.md`, whose "Specification Alignment"
  wording for AP2 and Coinbase link for x402 are out of date. `docs/engineering/integration-matrix.md`
  (~36) needs the new levels.
- **Real x402 traffic is rejected** until Escalation E1 is decided.

## Affected Tests and Probes

Found by searching `apps/api/tests/`, `tests/`, `scripts/`, and `packages/` for the protocol
modules, routes, and discovery paths. None is modified by this ADR. No test was run.

| File and test (line) | Expected effect |
| --- | --- |
| `apps/api/tests/unit/test_api.py` :: `test_external_agent_commerce_capability_discovery` (~70–87) | Asserts `body["protocols"] == ["ACP", "AP2", "UAP", "x402"]` (~83). Breaks with the new shape; task 28.12 updates the assertion and cites this ADR. The alias-equality check (~84–87) should still hold. |
| `apps/api/tests/unit/test_api.py` (~591–594, trailing-slash discovery) | Checks only `commerce`; expected unchanged. |
| `apps/api/tests/unit/test_api_cart.py` :: `test_cart_openapi_and_discovery_contract_include_cart_surface` (~364–390) | Reads `commerce`; expected unchanged. |
| `apps/api/tests/unit/test_protocol_adapters.py` (x402 tests ~392–489, `test_api_x402_pay_endpoint` ~728, `test_malformed_protocol_input_raises_malformed_payload_error` ~892–) | Bare `X402Adapter()` fails once the secret is mandatory (Requirement 7). Any payload relying on the currency default now gets `MISSING_CURRENCY`. |
| `apps/api/tests/unit/test_protocols.py` (x402 fixture and `test_x402_cryptographic_token_signing_and_verification` ~490) | Same constructor effect. |
| `apps/api/tests/unit/test_protocol_adversarial_challenger.py` (`X402Adapter()` at ~385, ~433, ~469; `test_x402_challenge_header_formatting_and_escaping` ~358 relies on `X402Challenge` defaults) | Constructor and default-currency effects. |
| `apps/api/tests/unit/test_m6_security_hardening.py` :: `test_f16_x402_cryptographic_token_signing_and_verification` (~59) | Passes an explicit secret; expected unchanged. |
| `apps/api/tests/unit/test_api_auth.py` (~107–113 unauthenticated protocol endpoints; ~360–410 tenant mismatch on ACP and AP2) | Expected unchanged; the new routes should be added to the unauthenticated list (additive). |
| `apps/api/tests/unit/test_api_rate_limiting.py` :: `test_protocol_adapters_rate_limiting` (~380–423) | Uses the legacy ACP route with an explicit currency; expected unchanged. |
| `tests/adversarial/stress_test_protocols.py` (70 probes; `X402Adapter()` at ~52; HTTP probes ~1948–2290) | The bare constructor fails once the secret is mandatory. The probes found send an explicit currency, so the currency change should not alter their outcome; to be confirmed by running the suite. |
| `scripts/test_api_live.py` (~544) | Uses the legacy ACP route; expected unchanged. |
| `packages/protocol-types/src/agentpay_protocol_types/__init__.py` | Re-exports the current adapters; new types are additive. |

## Alternatives Rejected

- **Remove the legacy routes now**: breaks existing callers (see Options).
- **Claim `aligned with` for the existing adapters after relabelling**: their wire formats match no
  published version.
- **Hand-written SD-JWT or Delegate SD-JWT verification**: §59.
- **The `sd-jwt` reference implementation plus hand-written chain hops**: still hand-written
  cryptography for the part that matters.
- **Map USDC to USD at a fixed rate in configuration**: a peg assumption and a rescaling rule are
  payment-semantics decisions, not configuration (Escalation E1).

## Security Impact

Intended effects, none of them tested yet:

- AP2 requests stop being trusted on their face. Mandates are verified against per-tenant anchors,
  bound to the cart, and single-use, which addresses agent impersonation and goal hijacking in the
  OWASP agentic guidance cited by §54 (alignment with that guidance, not compliance).
- The new routes never take the tenant from the body, which removes a cross-tenant input on those
  paths.
- No hard-coded currency or public signing secret remains in the adapters (F-05, F-12).
- New outbound requests (JWKS, facilitator) are limited by the SSRF filter. A tenant's JWKS host
  is still attacker-influenced if an operator configures a bad anchor; anchors are operator
  configuration, never agent input.
- New risks: a Git dependency outside PyPI (pin by commit, review on update), a pre-1.0 SDK that
  tracks a draft, and facilitator responses that carry wallet addresses (stored by reference only).

Tests required before this can be called done: Properties 22 to 25, 27, and 28 (tasks 28.3–28.11),
including an unmatched-disclosure case and a reused closed mandate for Property 24, and a test
that a `/settle` timeout yields `UNKNOWN` without a second call.

## Open Escalations (decisions for a human, not taken here)

### E1. Non-ISO 4217 assets for x402 (Requirements 1.2 and 18.6 conflict)

x402 v2 prices in token atomic units on a named network. Requirement 1.2 requires ISO 4217
minor-unit `Money`. USDC has no ISO 4217 code and six decimals on EVM networks.

| Option | What it means | Trade-offs |
| --- | --- | --- |
| A. Keep rejecting (default) | Empty asset map; every real x402 request fails with `UNSUPPORTED_PAYMENT_ASSET` | Keeps Requirement 1.2 and the domain unchanged. The x402 adapter carries no real traffic. |
| B. Model on-chain assets | New value type such as `AssetAmount(network, asset, atomic_units, decimals)` next to `Money`, with per-asset policy limits and ledger columns | Correct representation. Changes the domain, policy engine, approval binding (ADR-0007), audit, and data model. Requires revising Requirement 1.2 and new ADRs. Brings custody, wallet-key, and regulatory questions. |
| C. Map stablecoins to fiat | Operator-declared peg (for example USDC to USD 1:1) with an exact rescaling rule (six to two decimals, rejecting amounts not divisible by 10,000) | Fits the existing `Money` type. Embeds a peg that can break, and treats a token as fiat for limits and refunds. A financial and possibly legal judgement (§139). |
| D. Drop x402 | Remove the v2 codec and relabel the legacy route only | Least work. Requirement 18.6 must be withdrawn. |

The role AgentPay plays in x402 (resource server or payer governance) and the route that exposes it
are decided together with this escalation.

### E2. Keep UAP or add a UCP adapter (Requirement 18.8)

| Option | What it means | Trade-offs |
| --- | --- | --- |
| A. Keep UAP as an internal format (default) | No code change; label `experimental internal format` | No interoperability claim and no cost. UAP has no external users or specification. |
| B. Add a UCP adapter, keep UAP | New adapter for UCP `v2026-08-25` checkout (and later catalog and cart) | UCP is the commerce protocol AP2 is designed to sit inside, so AP2 verification would gain a real checkout format for `checkout_jwt`. UCP releases often and restructures between releases (at least `v2026-01-11`, `v2026-01-23`, and `v2026-08-25` in 2026), which raises maintenance. |
| C. Replace UAP with UCP | Deprecate and later remove `/api/v1/protocols/uap/*` | One fewer custom format. Breaks any UAP caller. |
| D. Remove UAP without replacement | Delete the route | Simplest. Breaks callers, gives nothing in return. |

### E3. AP2 verification (resolved via BUG-06 Option A)

Resolved via `PyJWT[crypto]` (`ES256`/`ES384` verification against per-tenant
`AGENTPAY_AP2_TRUST_ANCHORS`, rejecting `verify_signature=False` and body `public_key`),
avoiding the unpinned Git `ap2.sdk` dependency (`ADR-0018`).

## Open Questions for Checkpoint 3

1. **ACP idempotency codes.** ACP 2026-04-17 uses 422 `idempotency_conflict` for a reused key with
   a different body and 409 `idempotency_in_flight` for a concurrent duplicate. Requirement 18.3
   says 409 for the mismatch. This ADR follows Requirement 18.3, which keeps ACP at
   `adapter prototype`. Should Requirement 18.3 be revised to follow the spec?
2. **ACP error body.** Keep the AgentPay error envelope (§13) on ACP routes, or return the ACP
   `Error` object (`type`, `code`, `message`, `param`) there and document the exception to §13?
3. **AP2 SDK.** Resolved (2026-11-25, BUG-06 Option A): `ap2.sdk` was not added; `Ap2MandateVerifier`
   uses `PyJWT[crypto]` (`ES256`/`ES384`) against per-tenant `AGENTPAY_AP2_TRUST_ANCHORS`.
4. **Legacy AP2 route.** Keep the unsigned `/api/v1/protocols/ap2/mandates` enabled in
   production-like environments, or disable it there once the verified route exists?
5. **Legacy merchant defaults.** Remove `"merchant_default"` (`ap2.py` ~139) and
   `"merchant_payee"` (`x402.py` ~45, ~158) so a missing merchant fails closed? This changes legacy
   behaviour beyond Requirement 18.
6. **ACP payment tokens.** Is completing an ACP session through AgentPay's own payment provider,
   without redeeming the buyer's `payment_data` token, acceptable for the prototype? Redeeming
   tokens needs a PSP integration (for example Stripe's shared payment tokens) and a separate ADR.
7. **AP2 receipts.** AP2 requires signed receipts. Provide a per-tenant receipt signing key
   (§58 ownership, rotation, revocation), or leave receipts unsupported?

## Revisit When

- ACP publishes a release after `2026-04-17`, AP2 publishes a version after v0.2, the Delegate
  SD-JWT draft changes its token format, or x402 changes `x402Version`.
- The AP2 SDK is published to PyPI under the official name or reaches 1.0.
- A human decides Escalation E1 or E2.
- An adapter's published examples pass in the default suite, which allows moving it to
  `tested against <spec version>`.
