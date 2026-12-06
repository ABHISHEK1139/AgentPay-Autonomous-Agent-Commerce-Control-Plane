# AgentPay Threat Model & Security Architecture

> **Document Status**: Production Security Standard (Updated for Milestone G4)  
> **Governing Specifications**: `AGENTS.md` (§52–§65 Threat Model & Security Controls), `.kiro/specs/production-readiness-gap-closure/requirements.md` (Requirement 11.4, 11.6)  
> **Methodology**: STRIDE (Spoofing, Tampering, Repudiation, Information Disclosure, Denial of Service, Elevation of Privilege) + Agentic AI Threat Modeling  
> **Last Updated**: 2026-12-06 (approval-context disclosure regression)

---

## 1. Scope, Actors, and Trust Boundaries

AgentPay is the control plane between autonomous AI agents and financial execution rails. The system operates on a zero-trust model regarding external inputs and AI model outputs.

```text
       UNTRUSTED DOMAIN                      TRUST BOUNDARY                 DETERMINISTIC CONTROL PLANE
┌──────────────────────────────┐                                      ┌─────────────────────────────────┐
│ External AI Agents           │ ─── (ActionRequest + JWT/DPoP) ────► │ OIDC/DPoP AuthN & Rate Limiter  │
│ Webhook Event Senders        │ ─── (Raw Signed Wire Bytes) ───────► │ HMAC-SHA256 Signature Verifier  │
│ Merchant Catalogs & Reviews  │ ─── (Product Claims / Prices) ─────► │ Evidence & Conflict Detector    │
│ External LLM / JEV Models    │ ─── (Advisory Risk Assessment) ───► │ Deterministic Policy Engine     │
└──────────────────────────────┘                                      └─────────────────────────────────┘
                                                                                      │
                                                                                      ▼
                                                                      ┌─────────────────────────────────┐
                                                                      │ Human-in-the-Loop Approvals     │
                                                                      │ (Exact 9-Field Bound Tokens)    │
                                                                      ├─────────────────────────────────┤
                                                                      │ Idempotent SAGA Orchestrator    │
                                                                      ├─────────────────────────────────┤
                                                                      │ SHA-256 Tamper-Evident Ledger   │
                                                                      └─────────────────────────────────┘
```

### Actors & Trust Classification

| Actor | Trust Level | Governing Boundary |
|---|---|---|
| **Human Principal / Approver** | Partially Trusted | Identity verified via OIDC/OAuth 2.0 JWTs (`JwtTokenValidator` with PyJWT, SSRF-filtered JWKS fetch, explicit `RS256`/`PS256`/`ES256`/`EdDSA` allowlist, `iss`/`aud`/`exp`/`nbf`/tenant enforcement, and optional RFC 9449 DPoP sender-constrained proofs backed by `dpop_proof_jtis` replay table) or local/dev SHA-256 hashed API keys (>= 128-bit randomness, strictly gated in production by `AGENTPAY_ALLOW_API_KEYS_IN_PRODUCTION`). Action approvals bind strictly to **9 fields** per ADR-0007 (`action_id`, `amount`, `currency`, `merchant_id`, `resource_id`, `action_version`, `principal_id`, `tenant_id`, `agent_id`). |
| **AI Agent** | **Untrusted** | Authenticated via short-lived OAuth 2.0 / OIDC JWTs (enforced `<= 900s` remaining lifetime cap in production) + DPoP sender constraints or dev API keys; identity/tenant/scopes resolved from validated token claims and stored agent record (body-supplied identity fields ignored); revocation enforced across replicas within 5s; cannot modify own permissions, spend limits, or tool scopes. |
| **LLM / Decision Intelligence (JEV)** | **Untrusted Output** | Advisory only (`JEVDecisionEngine` + `combine_with_advisory`); cannot grant financial authority or loosen deterministic policy decisions (§2, §18). |
| **Merchant / Catalog Provider** | **Untrusted Data Source** | External product descriptions, claims, Open Prices records, and prices are treated as unverified claims stored as evidence content, never instructions (§25). |
| **Payment Provider (Razorpay/Stripe)** | Partially Trusted | Authoritative for payment state (`StripeTestModeProvider`, `RazorpaySandboxProvider`), but signatures, timestamps, and callbacks must be cryptographically verified against raw wire bytes. |
| **System Operator** | Trusted | Role-gated (`ADMIN`/`AGENT_OPERATOR`), subject to least privilege, shared DB-backed emergency controls, and tamper-evident audit logging. |

---

## 2. Master Threat Register & Implemented Mitigations

### TM-01 — Floating-Point Monetary Arithmetic Drift
- **Threat (STRIDE: T/E)**: Precision loss in IEEE 754 floating-point operations causes budget rounding errors, enabling unauthorized spending ceiling breach.
- **Mitigation (§122)**: Complete eradication of binary floating-point numbers in domain models. All money is represented as integer minor units (`Money(minor_units=int, currency=...)`) backed by an ISO 4217 SIX Amendment 180 exponent registry (`domain/currencies.py`, 57 supported codes, `BGN` removed, `XTS` synthetic-exponent exception in `ESC-07`), strict `Money.from_decimal` parsing, and rational `ExchangeRate` conversions.
- **Verification Evidence (`tested against`)**: `apps/api/tests/unit/test_money.py::test_currency_registry_resolves_standard_exponents`, `apps/api/tests/data/test_iso4217_registry.py::test_currency_registry_exponents_match_snapshot`, `apps/api/tests/unit/properties/test_property_30_money_decimal.py::test_money_decimal_roundtrip_string`.

### TM-02 — Webhook Account Mapping & Tenant Misattribution (F-03, AP-001)
- **Threat (STRIDE: S/E)**: Attackers forge webhooks or inject `x-tenant-id` headers / payload metadata to redirect payment confirmations into victim tenant ledgers.
- **Mitigation (AP-001, ADR-0008)**: Zero fallback heuristics. `WebhookTenantResolver` resolves tenant association exclusively from pre-persisted `ProviderTransactionMapping` (`provider_mappings` table) linking `(provider, provider_payment_id)` to the authentic `PaymentAttempt` and `tenant_id`. Unmapped events are quarantined (`QUARANTINED`) without state mutation, and header/payload tenant mismatches record a `SecurityEvent`.
- **Verification Evidence (`tested against`)**: `apps/api/tests/unit/regressions/test_f03_webhook_tenant_from_header.py::test_f03_unmapped_webhook_with_asserted_tenant_is_quarantined`, `apps/api/tests/unit/properties/test_property_07_tenant_mapping_isolation.py::test_property_07_tenant_mapping_isolation`, `apps/api/tests/unit/test_webhooks.py::test_ap001_mapping_resolution_without_tenant_header`.

### TM-03 — Webhook Wire-Byte Tampering & Cross-Endpoint Replay (F-01, F-31, AP-002)
- **Threat (STRIDE: T/S)**: Heuristic webhook handlers accepting canonicalized JSON or sharing secrets across endpoints allow attackers to replay Razorpay deliveries into the generic endpoint or spoof signatures.
- **Mitigation (AP-002, ADR-0008)**: Strict, provider-specific raw-byte verification using dedicated per-provider rotating secrets (`SecretProvider`):
  - Razorpay (`RazorpayWebhookVerifier`): Raw body bytes signed via HMAC-SHA256 (`X-Razorpay-Signature`) with 86,400s `created_at` freshness enforcement and fail-closed currency handling (`None` if omitted, never defaulting to `INR`).
  - Stripe (`StripeWebhookVerifier`): Exact `<timestamp>.<raw_bytes>` signed via HMAC-SHA256 (`Stripe-Signature`) with ±300s freshness window.
  - Generic (`GenericWebhookVerifier`): Enforces `<timestamp>.<raw_bytes>` signature, dedicated secret distinct from provider secrets, and HTTP 404 disabled in `production`.
  - Constant-time comparison (`hmac.compare_digest`).
- **Verification Evidence (`tested against`)**: `apps/api/tests/unit/regressions/test_f01_generic_accepts_raw_body_signature.py::test_f01_generic_webhook_rejects_raw_body_signature_without_timestamp`, `apps/api/tests/unit/regressions/test_f31_razorpay_currency_default.py::test_f31_razorpay_webhook_does_not_default_currency_to_inr`, `apps/api/tests/unit/properties/test_property_04_razorpay_freshness.py::test_property_04_razorpay_freshness_window`, `apps/api/tests/unit/properties/test_property_05_generic_timestamp_bound.py::test_property_05_generic_timestamp_bound_signatures`.

### TM-04 — Webhook Replay, Memory Exhaustion & Partial Refund Races (F-02, F-08, F-20, F-29, F-35, F-36, AP-003)
- **Threat (STRIDE: R/D)**: Payment webhooks replayed with mutated unsigned headers (`x-razorpay-event-id`, `x-stripe-event-id`), unbounded in-process dedup sets, process-wide `_webhook_lock` bottlenecks, or duplicate partial-refund deliveries cause double order confirmations, OOM, or inventory corruption.
- **Mitigation (AP-003, ADR-0008)**: Replay identity derived strictly from signed content (`event:entity_id:created_at` for Razorpay; signed body `id` for Stripe), bounded L1 cache (`BoundedRecentKeys`, default 100,000 FIFO eviction), elimination of global `_webhook_lock` in favor of durable database uniqueness (`provider_webhook_events`, Migration `0008_webhook_replay_identity`), and idempotent multi-order capture / partial-refund reconciliation.
- **Verification Evidence (`tested against`)**: `apps/api/tests/unit/regressions/test_f02_razorpay_header_event_id_replay.py::test_f02_razorpay_header_mutation_does_not_evade_replay_defense`, `apps/api/tests/unit/regressions/test_f08_unbounded_webhook_dedup_set.py::test_f08_in_process_dedup_cache_is_bounded`, `apps/api/tests/unit/regressions/test_f20_stripe_header_event_id_replay.py::test_f20_stripe_header_mutation_does_not_evade_replay_defense`, `apps/api/tests/unit/regressions/test_f35_partial_refund_replay_idempotency.py::test_f35_partial_refund_webhook_replay_is_idempotent`, `apps/api/tests/unit/test_webhooks.py::test_ap003_durable_deduplication_restart_resilience_sqlite`.

### TM-05 — Approval Replay, Widening & Intra-Tenant Substitution (AP-006)
- **Threat (STRIDE: S/E)**: An agent reuses an approved token for a different purchase, self-approves, or consumes an approval granted to another principal.
- **Mitigation (AP-006, ADR-0004, ADR-0007)**: Exact server-side **9-field binding** (`action_id`, `amount`, `currency`, `merchant_id`, `resource_id`, `action_version`, `principal_id`, `tenant_id`, `agent_id`), anti-self-approval checks, and single-use atomic consumption (`atomic_consume` with optimistic concurrency / DB locking). These comparisons do not constitute a cryptographically signed approval credential.
- **Verification Evidence (`tested against`)**: `apps/api/tests/unit/test_approval.py::test_approval_binding_exact_9_field_matching`, `apps/api/tests/unit/test_approval.py::test_approval_self_approval_denied`, `apps/api/tests/unit/test_concurrency_stress_challenger.py::test_vector_10_concurrent_multithreaded_approval_consumption_single_winner`.

### TM-06 — Prompt Injection & Advisory AI Privilege Escalation (F-24, F-25, §25, §134)
- **Threat (STRIDE: E/I)**: Adversarial text embedded in merchant descriptions, reviews, protocol free text, or model responses instructs the LLM/JEV model to bypass budget limits, leak raw attack text into audit logs, or hang the gateway thread pool.
- **Mitigation (§2, §18, §25)**: `JEVDecisionEngine` and LLM gateways sit strictly below the authorization boundary; `combine_with_advisory` ensures advisory outputs can never loosen deterministic policy decisions; prompt-injection scanner scans all untrusted text fields (`tests/fixtures/injection/corpus_v1.json`) and logs pattern ID + SHA-256 hash only without leaking raw injected instructions (`F-25`); persistent `ThreadPoolExecutor` cancels timed-out futures without blocking caller exit (`F-24`).
- **Verification Evidence (`tested against`)**: `apps/api/tests/unit/properties/test_property_01_advisory_combination.py::test_property_01_advisory_never_loosens_policy`, `apps/api/tests/data/test_injection_corpus.py::test_corpus_flow_invariants_across_all_cases`, `apps/api/tests/unit/regressions/test_f25_prompt_injection_leaks_attack_text.py::test_f25_prompt_injection_does_not_audit_raw_injected_text`, `apps/api/tests/unit/regressions/test_f24_model_gateway_blocks_on_thread_pool_exit.py::test_f24_gateway_timeout_does_not_block_on_shutdown`.

### TM-07 — Provider Timeout Ambiguity, Cart Races & Double Charging (F-38, §43, AP-017)
- **Threat (STRIDE: D/T)**: Network timeouts during payment capture cause blind retries (double charges), or concurrent cart mutations / checkouts execute duplicate payments against one cart.
- **Mitigation (§43, AP-017, ADR-0010)**: Blind charge retries are prohibited (`StripeTestModeProvider`, `RazorpaySandboxProvider`). Timeouts transition `PaymentAttempt` to `UNKNOWN`, triggering read-only `PaymentReconciler` queries (`find_by_payment_attempt`, never accessing private attributes `F-32`). Multi-replica checkout exclusivity is enforced via DB-backed `CartRepository.claim_for_checkout` (Migration `0009_shared_state_and_protocol_sessions`) and cart-lock checks on mutations (`F-38`).
- **Verification Evidence (`tested against`)**: `apps/api/tests/unit/test_failure_engineering.py::test_payment_gateway_timeout_triggers_reconciliation_without_duplicate_charge`, `apps/api/tests/unit/properties/test_property_18_checkout_exclusivity.py::test_property_18_checkout_claims_are_mutually_exclusive`, `apps/api/tests/unit/regressions/test_f38_cart_checkout_mutation_race.py::test_f38_cart_mutation_rejected_when_not_active`.

### TM-08 — Outbound SSRF & Cloud Metadata Exploitation (§60)
- **Threat (STRIDE: I/E)**: Malicious merchant, JWKS, JEV, or x402 facilitator URLs cause the backend to query internal infrastructure (AWS/GCP metadata services, Redis, internal databases) or perform DNS rebinding.
- **Mitigation (§60)**: Pre-flight outbound SSRF validator (`security/ssrf.py`) + `open_pinned_connection` validating HTTPS schemes, checking host allowlists, pinning resolved IPs to prevent DNS rebinding, and blocking loopback, RFC 1918, IMDS `169.254.169.254`, link-local, and IPv4-mapped IPv6 ranges across JWKS, JEV, payment providers, and x402 facilitators.
- **Verification Evidence (`tested against`)**: `apps/api/tests/unit/test_ssrf.py::test_validator_blocks_cloud_metadata_and_link_local`, `apps/api/tests/unit/test_ssrf.py::test_dns_resolution_detects_rebinding_to_private_ip`, `apps/api/tests/unit/properties/test_property_02_decision_engine_failures.py::test_jev_fails_closed_on_ssrf_disallowed_urls`.

### TM-09 — Privileged Audit Ledger Rewriting, Log Secret Leakage & Trace Spoofing (F-13, F-26, §45)
- **Threat (STRIDE: R/I/T)**: Tampering with historical audit records, leaking secrets/PII into JSON logs/OTLP exports, unbounded span buffers, or malformed `traceparent` headers corrupting trace correlation.
- **Mitigation (§45, §47)**: Tamper-evident SHA-256 hash chaining (`AuditHasher`); `redaction.py` recursive scrubbing applied to audit records, structured JSON logs, OTLP exports, and live-results writers; W3C Trace Context 32-hex `parse_traceparent` with bounded 2,048-span ring buffer and parent span restoration (`F-13`, `F-26`).
- **Verification Evidence (`tested against`)**: `apps/api/tests/unit/test_audit.py::test_tamper_detection_in_audit_chain`, `apps/api/tests/unit/properties/test_property_21_redaction.py::test_property_21_redaction_removes_every_sensitive_value`, `apps/api/tests/unit/regressions/test_f13_trace_id_unparsed_traceparent.py::test_f13_traceparent_extracts_32_hex_trace_id`, `apps/api/tests/unit/regressions/test_f26_tracer_unbounded_and_non_standard_ids.py::test_f26_tracer_completed_spans_are_bounded_to_2048`.

### TM-10 — Malicious Agent Recursion, Distributed Rate-Limit Bypass & Financial Exhaustion (F-09, §64, §65)
- **Threat (STRIDE: D)**: A defective or compromised agent enters an infinite retry loop or distributes burst traffic across multiple API replicas to bypass process-local rate limits and exhaust daily budgets.
- **Mitigation (§64, §65, ADR-0010)**: `SqlAlchemyRateLimiter` (Migration `0009`) with tenant-namespaced keys enforcing atomic multi-replica sliding-window/token-bucket limits, `AgentLoopTracker` (`<= 5` tool calls, depth `<= 3`), and atomic daily spend pre-allocation (`daily_spend`).
- **Verification Evidence (`tested against`)**: `apps/api/tests/unit/test_sqlalchemy_rate_limiter_remediation.py::test_sqlite_concurrency_no_token_inflation`, `apps/api/tests/unit/properties/test_property_17_tenant_namespaced_keys.py::test_property_17_shared_state_keys_tenant_namespaced`, `apps/api/tests/unit/test_m8_concurrency_saga.py::test_daily_spend_pre_allocation_prevents_concurrent_limit_bypass`.

### TM-11 — Multi-Instance Emergency Pause Desynchronization (F-09, F-22, AP-008)
- **Threat (STRIDE: D)**: An operator triggers the emergency kill switch on node A, but nodes B and C continue processing transactions due to process-local pause state or store outage fallback.
- **Mitigation (AP-008, ADR-0010)**: Database-backed emergency pause records (`emergency_pause_records` table, Migration `0004`) queried with a 1-second TTL cache and immediate invalidation; shared-store outages fail closed (HTTP 503 `EMERGENCY_PAUSE_ACTIVE` / `DEPENDENCY_UNAVAILABLE`) on all mutating routes while preserving read-only health/status diagnostics.
- **Verification Evidence (`tested against`)**: `apps/api/tests/unit/regressions/test_f22_pause_resume_not_propagated.py::test_f22_pause_resume_propagates_across_replicas`, `apps/api/tests/unit/test_shared_store_outage.py::test_shared_store_outage_fails_closed_on_mutating_and_serves_read_only`, `apps/api/tests/unit/test_m7_multi_tenant_security.py::test_tenant_admin_cannot_pause_all`.

### TM-12 — Client IP Spoofing & Abuse Audit Poisoning (F-04, F-23)
- **Threat (STRIDE: S/R)**: Untrusted callers rotate `X-Forwarded-For`, `X-Real-IP`, or `Client-IP` headers to evade per-IP abuse limits, or supply a spoofed `x-tenant-id` header during failed auth attempts to poison a victim tenant's `SECURITY_ALERT` audit log.
- **Mitigation (ADR-0009)**: `ClientIpResolver` ignores forwarding headers unless the peer transport address belongs to `Trusted_Proxy_List` (returning the rightmost untrusted `XFF` hop); `AbuseDetector.record_auth_failure` attributes unauthenticated/failed auth events strictly to `SYSTEM` tenant rather than header-asserted tenants, using bounded tracking structures.
- **Verification Evidence (`tested against`)**: `apps/api/tests/unit/regressions/test_f04_xff_rotation_evades_abuse_detection.py::test_f04_xff_rotation_does_not_evade_abuse_detection`, `apps/api/tests/unit/regressions/test_f23_auth_failure_audited_to_header_tenant.py::test_f23_auth_failure_does_not_audit_to_header_tenant`.

### TM-13 — Protocol Mandate Forgery, Hard-Coded Secrets & Unmapped Asset Exposure (F-05, F-12)
- **Threat (STRIDE: S/T)**: Forged x402 settlement tokens using a default dev secret, forged AP2 SD-JWT disclosures (CVE-2026-62374), missing `API-Version` / idempotency on ACP sessions, or implicit default `INR` / unmapped crypto asset acceptance.
- **Mitigation (ADR-0016, ESC-05, ESC-06)**: `X402Adapter` requires a non-empty `>= 32`-byte secret without default fallback (`F-05`); `x402_v2` rejects unmapped assets fail-closed (`AGENTPAY_X402_ASSET_MAP` default `{}` -> HTTP 422 `UNSUPPORTED_PAYMENT_ASSET`) and bounds decoded headers to 8 KiB; `Ap2MandateVerifier` validates RFC 9901 SD-JWT digests, rejects `EdDSA`, verifies `checkout_hash`, and claims leaf JWT hashes for single-use; `AcpCheckoutSessionService` enforces `API-Version: 2026-04-17`, idempotency, catalog pricing, and explicit ISO 4217 currency.
- **Verification Evidence (`tested against`)**: `apps/api/tests/unit/regressions/test_f05_x402_default_secret_token_accepted.py::test_f05_x402_rejects_default_dev_secret_tokens`, `apps/api/tests/unit/properties/test_property_24_ap2_mandates.py::test_ap2_mandate_unmatched_disclosure_fails_cve_2026_62374`, `apps/api/tests/unit/properties/test_property_22_acp_api_versions.py::test_acp_rejects_unsupported_api_version`, `apps/api/tests/unit/properties/test_property_25_x402_v2_codec.py::test_payload_exceeding_8kib_raises_malformed_payload_error`.

### TM-14 — Insecure Serving, Anonymous Config Disclosure & Production Simulator/Live-Key Misconfiguration (F-06, F-07, F-17, F-21, F-27, F-28)
- **Threat (STRIDE: I/E/D)**: Production/sandbox starts on in-memory stores or payment simulators (`F-06`, `F-07`), `/api/v1/system/config` leaks environment metadata anonymously (`F-21`), ASGI blocks the event loop (`F-27`), `/.well-known/` returns SPA HTML (`F-28`), or live-mode credentials leak into test runs.
- **Mitigation (ADR-0012, ADR-0014)**: `AppConfig` enforces fail-closed invariants CV-1..CV-9 (requiring `DATABASE_URL` in sandbox/production, rejecting simulators in production, rejecting live credentials in test-mode guards); `AsgiServingApp` enforces bounded in-flight concurrency (HTTP 503), body-read timeouts (HTTP 408), graceful lifespan draining, and offloads sync handling via `asyncio.to_thread`; `/api/v1/system/config` requires `ADMIN`/`AGENT_OPERATOR`; `ReadinessService` (`GET /api/v1/ready` and `GET /ready`) probes DB connectivity, Alembic head, and provider config without leaking secrets.
- **Verification Evidence (`tested against`)**: `apps/api/tests/unit/regressions/test_f06_production_runs_on_simulator.py::test_f06_production_rejects_simulator_payment_provider`, `apps/api/tests/unit/regressions/test_f07_sandbox_without_database_url.py::test_f07_sandbox_rejects_missing_database_url`, `apps/api/tests/unit/regressions/test_f21_system_config_anonymous.py::test_f21_system_config_requires_authentication`, `apps/api/tests/unit/test_production_serving.py::test_inflight_concurrency_limit_returns_503_server_busy`, `apps/api/tests/unit/properties/test_property_38_live_credential_guard.py::test_any_live_credential_aborts_naming_variables_not_values`.

---

### TM-15 — Approval Context Disclosure Through Resume Validation (F-106)

- **Threat (STRIDE: I)**: An authenticated caller supplies another principal's approval ID on an action or cart-checkout request. Validation can disclose that approval's persisted purpose in a mismatch error before execution authorization runs.
- **Mitigation**: `_approval_intent_purpose` checks caller authorization against the tenant-scoped approval before restoring its purpose or returning any bound-purpose mismatch. The check applies to both action and cart resume handlers and their aliases; supplying an approval ID does not grant access to its context.
- **Verification evidence**: `apps/api/tests/unit/regressions/test_approval_intent_visibility.py` covers buyer and agent credentials, both handlers, and supplied or omitted purpose. All eight cases failed before the change; the API regression selection passed 139 tests after the correction. Independent local ASGI reproduction established the original disclosure on all four route aliases with memory and SQLite stores. No unauthorized payment or cross-tenant disclosure was demonstrated.

## 3. Residual Risks & Future Hardening

1. **Production Hosting, TLS Termination & PostgreSQL HA (`ESC-01`)**: SQLAlchemy 2.0 repositories and Alembic migrations `0001`–`0009` are implemented and verified against in-memory SQLite (and separate live PostgreSQL 17 container runs); multi-node production PostgreSQL HA clustering, reverse-proxy TLS 1.3 termination (`ADR-0012`), and production DR drills require selecting the target cloud/Kubernetes platform (`ESC-01`).
2. **Centralized Secret Manager / KMS (`ESC-02`)**: `FileMountSecretProvider` supports mounted rotating secrets with POSIX permission checks, while cloud KMS / HashiCorp Vault / HSM selection for production webhook secrets and JWT signing keys remains escalated (`ESC-02`).
3. **Live Payment Credentials, JEV Endpoint & External Programmes (`ESC-03`, `ESC-04`, `ESC-09`)**: Production autonomous payments remain disabled by default (§151, `ESC-03`); live external JEV endpoint validation (`ESC-04`), non-ISO on-chain x402 asset modeling (`ESC-05`), UAP/UCP direction (`ESC-06`), `XTS` Table A.1 disposition (`ESC-07`), ODbL dataset redistribution (`ESC-08`), and card-network enrolment / external penetration testing / PCI DSS QSA & DPDP legal interpretation (`ESC-09`) remain escalated human decisions.
4. **External Audit Checkpoint Notarization**: While the SHA-256 audit ledger is cryptographically chained (`scripts/verify_audit_chain.py`), external timestamping (e.g., RFC 3161 or WORM/public ledger anchoring) is a future hardening step against adversaries with full database replacement privileges.
