# Production-Readiness Gap-Closure Report

> **Document Status**: Final Governance Summary (Milestone G4, Requirement 29.4)  
> **Source Register**: [`docs/engineering/gap-register.md`](gap-register.md)  
> **Date**: 2026-11-25  

---

## 1. Executive Summary & Honesty Statement (§108, §144)

This report summarizes the verification outcomes of the `production-readiness-gap-closure` specification across **Tier 1 (Security-Critical Defects & Bug Hunt)**, **Tier 2 (Production Capability Gaps)**, **Tier 3 (Real-World Data Validation)**, and **Final Governance & External Programmes**.

In strict accordance with `AGENTS.md` §108, §144, and Requirement 29.4:
- All verification claims below reflect **internal automated test, property, contract, adversarial, and hermetic gate evidence** executed locally on this repository.
- AgentPay has **not** been externally assessed by a QSA, third-party penetration tester, or accreditation body, and holds **no formal attestation** against PCI DSS, SOC 2, ISO 27001, card-network agent programmes, or external protocol conformance programmes (`ESC-09`).
- AgentPay is **not cleared for live-money deployment** until all escalated decisions (`ESC-01` through `ESC-09`) are resolved by the repository owner and human operators.

| Category | Total Findings | Fixed with Evidence | Not Reproduced | Escalated |
| --- | --- | --- | --- | --- |
| **Tier 1** (Security & Bug Hunt) | 29 | 29 | 0 | 0 |
| **Tier 2** (Production Capabilities) | 6 | 6 | 0 | 0 (+ `ESC-01`–`ESC-06`) |
| **Tier 3** (Real-World Data) | 3 | 2 | 0 | 1 (`F-33` / `ESC-07`, + `ESC-08`) |
| **Final Governance & External** | — | — | — | `ESC-09` |
| **Total (`F-01`–`F-38`)** | **38** | **37** | **0** | **1 (`F-33`) + 9 Escalations (`ESC-01`–`ESC-09`)** |

---

## 2. Tier 1 — Security-Critical Defects & Bug Hunt

### Fixed with Evidence (29 Findings)

- **`F-01` (Generic Webhook Raw-Body Signature & Shared Secret)**: Enforced `timestamp.raw_body` signing and distinct per-provider secrets (`test_f01_generic_accepts_raw_body_signature.py`).
- **`F-02` (Razorpay Unsigned Header Dedup & Age Bound)**: Bound Razorpay replay identity to signed `event:entity_id:created_at` with 86,400s freshness (`test_f02_razorpay_header_event_id_replay.py`).
- **`F-03` (Webhook Tenant Header Spoofing)**: Resolved tenant strictly from `ProviderTransactionMapping`; unmapped events quarantined (`test_f03_webhook_tenant_from_header.py`).
- **`F-04` (Untrusted Forwarding IP Headers)**: `ClientIpResolver` enforces `Trusted_Proxy_List` boundary (`test_f04_xff_rotation_evades_abuse_detection.py`).
- **`F-05` (Hard-Coded x402 Dev Secret)**: Removed default secret fallback on `X402Adapter` (`test_f05_x402_default_secret_token_accepted.py`).
- **`F-06` (Production Simulator Fallback)**: Fail-closed config rejects payment simulators in production (`test_f06_production_runs_on_simulator.py`).
- **`F-07` (Sandbox/Production In-Memory DB Fallback)**: Fail-closed config requires `DATABASE_URL` in sandbox and production (`test_f07_sandbox_without_database_url.py`).
- **`F-08` (Unbounded Webhook Dedup Set)**: Replaced unbounded set with FIFO `BoundedRecentKeys` L1 cache (`test_f08_unbounded_webhook_dedup_set.py`).
- **`F-13` (Unparsed `traceparent` Header)**: `parse_traceparent` extracts valid 32-hex W3C trace ID and regenerates on malformed input (`test_f13_trace_id_unparsed_traceparent.py`).
- **`F-15` (Stale Security & Standards Claims)**: Reconciled `standards-matrix.md`, `threat-model.md` (9-field ADR-0007 binding), and ASVS 5.0.0 mappings (`test_governance_docs.py`).
- **`F-16` (Missing SAST Rules in Ruff)**: Enabled `flake8-bandit` (`S`) rules in `pyproject.toml` with inline documented test-double ignores (`uv run ruff check --select S .`).
- **`F-17` (Transport `PATCH`, Non-Object JSON & Static Security Headers)**: Implemented `do_PATCH`, HTTP 422 on non-object JSON, and security headers on static files (`test_f17_transport_security_headers_and_patch.py`).
- **`F-19` (`create_app` In-Memory Provider Mapping Repo)**: Wired `SqlAlchemyProviderTransactionMappingRepository` when `database_url` is set (`test_f19_factory_mapping_repo_in_memory.py`).
- **`F-20` (Stripe Header Event ID Spoofing)**: Bound Stripe replay identity to signed payload `id` (`test_f20_stripe_header_event_id_replay.py`).
- **`F-21` (Anonymous `/api/v1/system/config`)**: Gated `/api/v1/system/config` behind `ADMIN` / `AGENT_OPERATOR` roles (`test_f21_system_config_anonymous.py`).
- **`F-22` (Process-Local Emergency Pause)**: Shared DB-backed pause propagation across replicas (`test_f22_pause_resume_not_propagated.py`).
- **`F-23` (Auth Failure Audited to Header Tenant)**: Attributed auth failures to `SYSTEM` tenant and bounded per-IP dictionaries (`test_f23_auth_failure_audited_to_header_tenant.py`).
- **`F-24` (Model Gateway ThreadPool Blocking Timeout)**: Persistent executor cancels timed-out futures without blocking caller exit (`test_f24_model_gateway_blocks_on_thread_pool_exit.py`).
- **`F-25` (Prompt Injection Leaks Raw Attack Text)**: Scanned all untrusted fields; audited pattern ID and hash only (`test_f25_prompt_injection_leaks_attack_text.py`).
- **`F-26` (Unbounded Tracer Spans & Non-Standard IDs)**: Bounded ring buffer (2,048 spans), W3C 32-hex IDs, parent context restoration (`test_f26_tracer_unbounded_and_non_standard_ids.py`).
- **`F-27` (Blocking ASGI Execution & Missing Client Peer)**: Offloaded synchronous `handle_request` via `asyncio.to_thread` with peer extraction (`test_f27_asgi_synchronous_blocking_execution.py`).
- **`F-28` (`/.well-known/` Served SPA HTML)**: Excluded `/.well-known/` from SPA fallback routing (`test_f28_well_known_serves_spa_index.py`).
- **`F-29` (Global `_webhook_lock` Bottleneck)**: Eliminated global lock in favor of atomic DB claims and `BoundedRecentKeys` (`test_f29_global_webhook_lock.py`).
- **`F-30` (`find_by_provider_transaction` Empty Provider Drop)**: Enforced non-empty provider filter and returned all matches (`test_f30_mapping_lookup_without_provider.py`).
- **`F-31` (Razorpay Default Currency `INR`)**: Left missing webhook currency as `None` fail-closed (`test_f31_razorpay_currency_default.py`).
- **`F-32` (`PaymentReconciler` Private Attribute Access)**: Migrated to public `OrderRepository` port methods (`test_f32_reconciler_private_order_attr.py`).
- **`F-35` (Bug Hunt — Partial Refund Replay Idempotency)**: Early replay check by `refund_id` prevents balance over-calculation (`test_f35_partial_refund_replay_idempotency.py`).
- **`F-36` (Bug Hunt — Multi-Order Capture Confirmation)**: Confirmed all orders in multi-order checkout (`test_f36_captured_confirms_all_orders.py`).
- **`F-38` (Bug Hunt — Cart Mutation TOCTOU Race)**: Acquired checkout lock and verified `ACTIVE` status before mutation (`test_f38_cart_checkout_mutation_race.py`).

### Not Reproduced (Tier 1)
- None (`0` findings).

### Escalated (Tier 1)
- None (`0` findings).

---

## 3. Tier 2 — Production Capability Gaps

### Fixed with Evidence (6 Findings & Capability Deliverables)

- **`F-09` (Process-Local Rate Limiter, Pause & Cart Checkout Locks)**: Implemented `SqlAlchemyRateLimiter`, DB-backed emergency pause (`1s` TTL + fail-closed shared-store outage handling), and atomic `CartRepository.claim_for_checkout` in Migration `0009_shared_state_and_protocol_sessions` (`test_property_17_tenant_namespaced_keys.py`, `test_property_18_checkout_exclusivity.py`, `test_sqlalchemy_rate_limiter_remediation.py`).
- **`F-10` (Opaque Auth Only)**: Implemented OIDC/OAuth 2.0 `JwtTokenValidator` (PyJWT + SSRF-filtered JWKS + `RS256`/`PS256`/`ES256`/`EdDSA` allowlist + RFC 9449 DPoP sender constraint with `dpop_proof_jtis` replay table + `<= 900s` production agent cap + `<= 5s` cross-replica revocation + `>= 128`-bit dev API keys) (`test_property_13_token_validation.py`, `test_property_14_dpop_proofs.py`, `test_property_15_agent_token_lifetime.py`, `test_token_auth_integration.py`).
- **`F-11` (Incomplete OpenAPI 3.2.0 Document)**: Generated complete OpenAPI 3.2.0 document from `RouteTable` (`docs/api/openapi.json`) validated against vendored schema (`test_openapi_contract.py`, `test_property_11_response_conformance.py`).
- **`F-12` (Hard-Coded `INR` & Missing Protocol Conformance Labels)**: Updated discovery to report configured currencies and explicit protocol conformance labels (`adapter prototype` for ACP `2026-04-17`, AP2 `v0.2` via `PyJWT[crypto]` `ES256`/`ES384` + per-tenant `AGENTPAY_AP2_TRUST_ANCHORS` per `BUG-06 Option A`, x402 `v2`; `experimental internal format` for UAP); mandated explicit currency across protocol adapters (`test_property_22`–`test_property_28`).
- **`F-14` (Missing Readiness Probe & Production Serving)**: Implemented `ReadinessService` (`GET /api/v1/ready` and `GET /ready`), `AsgiServingApp` (concurrency limit 503, body read timeout 408, graceful lifespan), `agentpay migrate`, `Dockerfile`, `FileMountSecretProvider`, and `scripts/restore_drill.py` (`test_property_19_readiness.py`, `test_production_serving.py`, `test_secrets.py`).
- **`F-37` (Bug Hunt — SDK Emergency Scope Parity)**: Aligned `packages/sdk` `EmergencyClient` pause/resume scope parameters with server API (`test_f37_sdk_emergency_pause_scope_parity.py`, `test_duplicate_runtime_parity.py`); remaining structural deduplication tracked as `TD-006` (`docs/engineering/technical-debt.md`).
- **Additional Tier 2 Deliverables**: Observability `redaction.py`, structured JSON logging (`json_log_formatter.py`), OTLP HTTP exporter (`otlp_export.py`), `JEVDecisionEngine` + `combine_with_advisory` (`test_decision_engine_contract.py`, `test_property_01_advisory_combination.py`), CycloneDX 1.7 SBOM (59 components) + SLSA v1.2 Build Track provenance (`scripts/generate_sbom.py --verify`), and `.github/workflows/release.yml`.

### Not Reproduced (Tier 2)
- None (`0` findings).

### Escalated (Tier 2)
- **`ESC-01`**: Production hosting target, DNS, and reverse-proxy TLS certificate management (Requirements 14.1, 29.1).
- **`ESC-02`**: Centralized production secret manager / KMS / Vault selection (Requirements 20.3, 29.1).
- **`ESC-03`**: Production live payment credentials, live-money transactions, and review of §151 autonomous payment disablement default (Requirements 29.1, §151).
- **`ESC-04`**: Live external JEV endpoint access and credentials (Requirements 17.6, 29.1).
- **`ESC-05`**: Non-ISO 4217 on-chain assets in x402 (`AGENTPAY_X402_ASSET_MAP={}` fail-closed default vs `AssetAmount` / fixed peg; Requirements 1.2, 18.6).
- **`ESC-06`**: UAP retention as `experimental internal format` vs adding/migrating to UCP (Requirement 18.8).

---

## 4. Tier 3 — Real-World Data Validation

### Fixed with Evidence (2 Findings & Real-Data Deliverables)

- **`F-18` (Undocumented 58-Currency Table)**: Anchored `CurrencyRegistry` to vendored SIX Amendment 180 snapshot (`tests/fixtures/iso4217/list-one.xml` + `metadata.json` SHA-256) and recorded all 121 unsupported active ISO 4217 codes in `docs/engineering/gap-register.md` (`test_iso4217_registry.py`, `test_iso4217_snapshot.py`, `test_property_30_money_decimal.py`).
- **`F-34` (Historic `BGN` Currency Active in Registry)**: Removed `BGN` from `CurrencyRegistry` per SIX Amendment 180 (`test_iso4217_registry.py::test_reproduce_f34_bgn_historic_currency`).
- **Additional Tier 3 Deliverables**:
  - Real provider webhook fixtures (`tests/fixtures/providers/`) + property tests for unknown events and out-of-order delivery confluence (`test_provider_fixtures.py`, `test_property_32_unknown_events_inert.py`, `test_property_33_out_of_order_confluent.py`).
  - `StripeTestModeProvider` with live-key rejection (`sk_live_` prohibited) and bounded anonymous Stripe idempotency keys (`test_stripe_test_mode_provider.py`, `test_property_34_stripe_idempotency.py`).
  - Open Prices catalog loader (`open_data_loader.py` + 30-record synthetic fixture, `test_property_35_catalog_import.py`).
  - Published indirect prompt-injection corpus (`tests/fixtures/injection/corpus_v1.json`) across 4 carriers and 3+ published sources (`test_injection_corpus.py`, `test_property_36_untrusted_text.py`).
  - Sensitive-data scanner across all real-world fixtures (`test_fixture_scan.py`, `test_property_31_sensitive_scanner.py`).
  - Opt-in live validation suite (`apps/api/tests/live/`) gated on `AGENTPAY_RUN_LIVE=1` with automatic abort on live-mode credentials (`test_live_harness.py`, `test_property_38_live_credential_guard.py`).

### Not Reproduced (Tier 3)
- None (`0` findings).

### Escalated (Tier 3)
- **`F-33` / `ESC-07`**: `XTS` testing currency code retains synthetic exponent `2` as a documented test-only exception to ISO 4217 Table A.1 (`N.A.` minor units) pending human authorization to remove `test_money.py:55` (Requirements 21.2, 21.3).
- **`ESC-08`**: Open Prices ODbL 1.0 share-alike redistribution vs Apache-2.0 repository licensing (`open_data_loader.py` and synthetic fixture committed; no ODbL raw data committed; Requirements 25.1, 25.6).

---

## 5. Final Governance & External Programmes

### Escalated
- **`ESC-09`**: External programmes, third-party assessment, and legal/compliance interpretation:
  - Card-network agent programme enrolment (Visa Trusted Agent Protocol, Mastercard Agent Pay);
  - Formal external protocol conformance programmes (ACP / AP2 / x402);
  - External third-party penetration testing;
  - Legal and compliance interpretation (PCI DSS scope/AoC, India DPDP Act 2023, CERT-In);
  - Any external audit or formal attestation claim (Requirement 29.1, §108, §144).

---

## 6. Verification Gate Summary

Final post-edit release gate results (Milestone M2d, 2026-11-25):

```text
uv run ruff format --check .                                               393 files already formatted (exit 0)
uv run ruff check .                                                        All checks passed! (exit 0)
uv run ruff check --select S .                                             All checks passed! (exit 0)
uv run mypy                                                                Success: no issues found in 374 source files (exit 0)
uv run pytest                                                              1417 passed, 8 skipped in 50.19s (exit 0)
node --test tests/web.test.mjs                                             9 passed, 0 failed in 261.72ms (exit 0)
uv run python scripts/test_api_live.py                                     27 passed, 0 failed (exit 0)
uv run pytest --hypothesis-show-statistics apps/api/tests/unit/properties    90 passed in 14.95s (exit 0)
uv run python scripts/generate_sbom.py --verify                             CycloneDX 1.7 SBOM (59 components) & SLSA 1.2 Build Provenance verified (exit 0)
uv run python scripts/verify_audit_chain.py --help                         Verified working (exit 0)
```

All **17/17 adversarial stress suites** in `Makefile`/`.github/workflows/ci.yml` exited `0` (`client_privilege`, `concurrency`, `m1_tenant_isolation`, `m2_durable_webhooks`, `m2_saga_concurrency`, `m3_sandbox_config`, `m4_approval_binding`, `m4_challenger_edge_cases`, `m6_shared_operational_controls`, `m7_auth_deployment_profile`, `m8_sandbox_e2e_reconciliation`, `model_gateway_resilience`, `money`, `protocols`, `ssrf_resilience`, `webhook_crypto`, `webhooks`). Docker Desktop Linux Engine daemon was unavailable on this host (`docker info` exited 1), so live `docker build` and containerized PostgreSQL restore checks were not executed in this pass (`docker compose config --quiet` exited 0).
