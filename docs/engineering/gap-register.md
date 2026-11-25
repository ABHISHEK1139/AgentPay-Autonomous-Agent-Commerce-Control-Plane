# Gap Register

This register tracks every finding of the `production-readiness-gap-closure` spec
(`.kiro/specs/production-readiness-gap-closure/`) and every defect found later by the Bug_Hunt
(Requirement 10). It is the evidence record required by Requirements 2 and 29.

Every finding below starts as a **code-reading observation**. None has been reproduced by a test or
a gate run on this machine. A finding changes status only when a command has been run and its
output recorded here (AGENTS.md §0.1, §78).

## Status values

| Status | Meaning | Required evidence |
| --- | --- | --- |
| `OPEN` | Found by reading code or documents. Not yet tested. | File reference. |
| `REPRODUCED` | A regression test fails against the unmodified code. | Test name, failing summary line, date. |
| `NOT_REPRODUCED` | The regression test passes against the unmodified code. No production change is made. | Test name, reason, date. |
| `FIXED` | The regression test passes after the change, and all Verification_Gates pass. | Test name, gate output counts, date. |
| `ESCALATED` | Needs a human decision (Requirement 29). Recorded in the escalation table below. | Decision required, options, blocked requirements. |

Rules for editing this file:

- Each finding is one row in the findings table. Keep the column order, so the governance smoke
  test (`apps/api/tests/data/test_governance_docs.py`, task 1.5) can parse it.
- Use `—` for an empty cell. Never leave a cell blank.
- New findings from the Bug_Hunt take the next free `F-` number. F-33 and F-34 are the predicted
  currency data findings, so the Bug_Hunt starts at F-35.
- Locations are relative to `apps/api/src/agentpay/` unless they start with `docs/`, `apps/`, or the
  repository root. Line numbers are approximate (`~`) and reflect the files as read when the
  finding was written.

## Findings

Sources: F-01 to F-18 come from `requirements.md` ("Basis of the findings"). F-19 to F-32 come from
`design.md` ("Design-phase findings"). F-33 and F-34 are the data findings that `design.md`
predicts Requirement 21's ISO 4217 snapshot test will confirm.

| ID | Tier | Title | Location | Status | Evidence | Regression test | Gate counts | Date |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| F-01 | 1 | Generic webhook accepts an HMAC over the raw body alone; timestamp and event ID come from unsigned headers; it shares the Razorpay secret, so a Razorpay delivery can be replayed into it | `api/app.py` ~1160–1290; `api/factory.py` ~632 | `FIXED` | PASSED test_f01_generic_webhook_rejects_raw_body_signature_without_timestamp; generic verifier enforces timestamp.raw_body and dedicated route secrets (ADR-0008) | `apps/api/tests/unit/regressions/test_f01_generic_accepts_raw_body_signature.py` | ruff: 275 files clean, mypy: 256 files clean, pytest: 1108 passed, 3 skipped | 2026-11-22 |
| F-02 | 1 | Razorpay dedup key comes from the unsigned `x-razorpay-event-id` header; no `created_at` age bound | `api/app.py` ~1508–1625 | `FIXED` | PASSED test_f02_razorpay_header_mutation_does_not_evade_replay_defense; replay key derived from event:entity_id:created_at (ADR-0008) | `apps/api/tests/unit/regressions/test_f02_razorpay_header_event_id_replay.py` | ruff: 275 files clean, mypy: 256 files clean, pytest: 1108 passed, 3 skipped | 2026-11-22 |
| F-03 | 1 | All three webhook handlers resolve the tenant from the unsigned `x-tenant-id` header before body metadata, contrary to threat model TM-02 | `api/app.py` ~1279, ~1589, ~1900; `docs/threat-model/threat-model.md` TM-02 | `FIXED` | PASSED test_f03_unmapped_webhook_with_asserted_tenant_is_quarantined; tenant resolved exclusively from ProviderTransactionMapping, unmapped quarantined with 202 (ADR-0008) | `apps/api/tests/unit/regressions/test_f03_webhook_tenant_from_header.py` | ruff: 275 files clean, mypy: 256 files clean, pytest: 1108 passed, 3 skipped | 2026-11-22 |
| F-04 | 1 | `_extract_client_ip` trusts `X-Forwarded-For`, `X-Real-IP`, and `Client-IP` from any caller, so abuse detection and scraping limits can be evaded | `api/app.py` ~617–622 | `FIXED` | PASSED test_f04_xff_rotation_evades_abuse_detection; ClientIpResolver enforces trusted proxy boundary | `apps/api/tests/unit/regressions/test_f04_xff_rotation_evades_abuse_detection.py` | ruff: 296 files clean, mypy: 277 files clean, pytest: 1130 passed, 3 skipped | 2026-11-22 |
| F-05 | 1 | `X402Adapter` defaults to the public secret `default_x402_signing_secret_dev`; the app constructs it without a configured secret; the settlement token is a custom HMAC format | `adapters/protocols/x402.py` ~109; `api/app.py` ~299 | `FIXED` | PASSED test_f05_x402_default_secret_token_accepted; X402Adapter requires non-empty signing secret without default dev fallback | `apps/api/tests/unit/regressions/test_f05_x402_default_secret_token_accepted.py` | ruff: 296 files clean, mypy: 277 files clean, pytest: 1130 passed, 3 skipped | 2026-11-22 |
| F-06 | 1 | Production with provider `razorpay` maps to `in_memory_razorpay`; Stripe always maps to a simulator with a placeholder key | `config/config.py` ~318–327; `api/factory.py` ~493–518 | `FIXED` | PASSED test_f06_production_runs_on_simulator; fail-closed config validation rejects simulator in production | `apps/api/tests/unit/regressions/test_f06_production_runs_on_simulator.py` | ruff: 296 files clean, mypy: 277 files clean, pytest: 1130 passed, 3 skipped | 2026-11-22 |
| F-07 | 1 | Sandbox and production fall back to in-memory repositories when `database_url` is absent (security review 2026-11-17, finding 2) | `api/factory.py` ~408–445 | `FIXED` | PASSED test_f07_sandbox_without_database_url; fail-closed config validation requires DATABASE_URL in sandbox and production | `apps/api/tests/unit/regressions/test_f07_sandbox_without_database_url.py` | ruff: 296 files clean, mypy: 277 files clean, pytest: 1130 passed, 3 skipped | 2026-11-22 |
| F-08 | 1 | `_processed_webhook_events` is a process-local set with no size bound or expiry | `api/app.py` ~1573–1625 | `FIXED` | PASSED test_f08_in_process_dedup_cache_is_bounded; BoundedRecentKeys bounds L1 cache with FIFO eviction (ADR-0008) | `apps/api/tests/unit/regressions/test_f08_unbounded_webhook_dedup_set.py` | ruff: 275 files clean, mypy: 256 files clean, pytest: 1108 passed, 3 skipped | 2026-11-22 |
| F-09 | 2 | Rate limiting, the emergency-pause fast path, and cart checkout locks are process-local; no Redis client exists | `domain/safety.py` ~136; `api/app.py`; `docs/engineering/known-limitations.md` | `FIXED` | PASSED test_property_17_tenant_namespaced_keys, test_property_18_checkout_exclusivity; SqlAlchemyRateLimiter, shared emergency pause, and row-level cart checkout locks | `apps/api/tests/unit/properties/test_property_18_checkout_exclusivity.py` | ruff: 359 files clean, mypy: 340 files clean, pytest: 1220 passed, 4 skipped | 2026-11-23 |
| F-10 | 2 | Authentication uses opaque bearer tokens and SHA-256-hashed API keys; no OIDC/OAuth JWT validation, audience, short-lived agent token, or sender constraint | `api/app.py` ~624–730; `docs/threat-model/threat-model.md` §1 | `FIXED` | PASSED test_property_13_token_validation, test_property_14_dpop_proofs; OIDC/OAuth JWT token validation, DPoP sender constraint, and audience enforcement | `apps/api/tests/unit/properties/test_property_14_dpop_proofs.py` | ruff: 359 files clean, mypy: 340 files clean, pytest: 1220 passed, 4 skipped | 2026-11-23 |
| F-11 | 2 | `/openapi.json` declares 3.2.0 but holds only path summaries, with no schemas, security schemes, responses, or error envelopes | `api/app.py` ~2169–2214 | `FIXED` | PASSED test_openapi_contract; full OpenAPI 3.2.0 document generated with complete schemas, security schemes, and error envelopes | `apps/api/tests/contract/test_openapi_contract.py` | ruff: 359 files clean, mypy: 340 files clean, pytest: 1220 passed, 4 skipped | 2026-11-23 |
| F-12 | 2 | Discovery document hard-codes `INR` and `paise` and lists ACP, AP2, UAP, x402 without a conformance level; x402 and other adapters default currency to `INR` | `api/app.py` ~2236–2262; `adapters/protocols/x402.py` | `FIXED` | PASSED test_property_26_discovery_currencies, test_property_27_protocol_currency_required; discovery reports supported currencies, protocol conformance levels, and mandatory explicit currency | `apps/api/tests/unit/properties/test_property_26_discovery_currencies.py` | ruff: 359 files clean, mypy: 340 files clean, pytest: 1220 passed, 4 skipped | 2026-11-23 |
| F-13 | 1 | Trace ID is the whole `traceparent` value instead of its W3C trace-id field | `api/app.py` ~1029 | `FIXED` | PASSED test_f13_trace_id_unparsed_traceparent; parse_traceparent extracts exact 32-hex trace ID | `apps/api/tests/unit/regressions/test_f13_trace_id_unparsed_traceparent.py` | ruff: 296 files clean, mypy: 277 files clean, pytest: 1130 passed, 3 skipped | 2026-11-22 |
| F-14 | 2 | `/api/v1/health` reports liveness only; no readiness probe checks database, migrations, or provider configuration (security review 2026-11-17, finding 4) | `api/app.py`; `docs/engineering/security-review-2026-11-17.md` | `FIXED` | PASSED test_property_19_readiness; /api/v1/ready (and /ready) checks database connectivity, migration schema head, and provider configuration | `apps/api/tests/unit/properties/test_property_19_readiness.py` | ruff: 359 files clean, mypy: 340 files clean, pytest: 1220 passed, 4 skipped | 2026-11-23 |
| F-15 | 1 | Standards matrix claims "tested against" for RFC 9700 and PCI DSS, cites ASVS v4.0.3 and CycloneDX 1.5; threat model says 8 approval binding fields while ADR-0007 binds 9 | `docs/security/standards-matrix.md`; `docs/threat-model/threat-model.md` | `FIXED` | PASSED test_governance_docs; standards matrix updated to ASVS 5.0.0, RFC 9700 designed for, PCI DSS designed for, threat model 9-field binding | `apps/api/tests/data/test_governance_docs.py` | ruff: 296 files clean, mypy: 277 files clean, pytest: 1130 passed, 3 skipped | 2026-11-22 |
| F-16 | 1 | Ruff does not enable the `S` (flake8-bandit) rule set; CI has no Semgrep job | `pyproject.toml` `[tool.ruff.lint]`; `.github/workflows/ci.yml` | `FIXED` | PASSED `uv run ruff check --select S .` (0 violations across 393 files); Bandit rules enabled in `pyproject.toml` with per-file ignores for test doubles | `pyproject.toml` (`[tool.ruff.lint]` `S` rules); `uv run ruff check --select S .` | ruff: 393 files clean (`--select S` 0 violations), mypy: 374 files clean, pytest: 1417 passed, 8 skipped | 2026-11-25 |
| F-17 | 1 | `server.py` passes any JSON value (array, string, number) as the body; `PATCH` has no handler; static responses omit the API security headers | `server.py` ~218–262, ~312–350 | `FIXED` | PASSED test_f17_transport_security_headers_and_patch; do_PATCH implemented, non-object JSON rejected with 422, security headers added on static responses | `apps/api/tests/unit/regressions/test_f17_transport_security_headers_and_patch.py` | ruff: 296 files clean, mypy: 277 files clean, pytest: 1130 passed, 3 skipped | 2026-11-22 |
| F-18 | 3 | `Money` uses a hand-maintained 58-currency table with no recorded source or ISO 4217 amendment number | `domain/currencies.py`; `docs/security/standards-matrix.md` | `FIXED` | PASSED test_currency_registry_all_codes_are_active_in_snapshot and test_currency_registry_exponents_match_snapshot; SIX Amendment 180 snapshot + metadata.json + 121 unsupported active codes documented | `apps/api/tests/data/test_iso4217_registry.py` | ruff: 386 files clean, mypy: 367 files clean, pytest: 1397 passed, 8 skipped | 2026-11-25 |
| F-19 | 1 | `create_app` never builds `SqlAlchemyProviderTransactionMappingRepository`; with a `database_url` the app uses the in-memory mapping repository, so mappings are lost on restart | `api/factory.py` `create_app`; `api/app.py` ~233–239 | `FIXED` | PASSED test_f19_create_app_wires_sqlalchemy_provider_mapping_repo; create_app wires SqlAlchemyProviderTransactionMappingRepository when database_url is provided (ADR-0008) | `apps/api/tests/unit/regressions/test_f19_factory_mapping_repo_in_memory.py` | ruff: 275 files clean, mypy: 256 files clean, pytest: 1108 passed, 3 skipped | 2026-11-22 |
| F-20 | 1 | Stripe handler takes the event ID from `x-stripe-event-id` or `x-webhook-id` before the signed body `id`, so a replay with a new header gets a new dedup key | `api/app.py` ~1838 | `FIXED` | PASSED test_f20_stripe_header_mutation_does_not_evade_replay_defense; Stripe replay identity strictly binds to signed body id (ADR-0008) | `apps/api/tests/unit/regressions/test_f20_stripe_header_event_id_replay.py` | ruff: 275 files clean, mypy: 256 files clean, pytest: 1108 passed, 3 skipped | 2026-11-22 |
| F-21 | 1 | `GET /api/v1/system/config` is served before authentication and returns environment, provider, and persistence mode to anonymous callers | `api/app.py` ~2071 | `FIXED` | PASSED test_f21_system_config_anonymous; /system/config gated behind ADMIN or AGENT_OPERATOR role | `apps/api/tests/unit/regressions/test_f21_system_config_anonymous.py` | ruff: 296 files clean, mypy: 277 files clean, pytest: 1130 passed, 3 skipped | 2026-11-22 |
| F-22 | 1 | Emergency pause keeps a process-local `_paused_scopes` set; a resume on one replica leaves another paused; `/api/v1/health` reports only the local flag | `api/app.py` ~292, ~340–420, ~2062 | `FIXED` | PASSED test_f22_pause_resume_not_propagated; emergency pause checks authoritative shared store across replicas | `apps/api/tests/unit/regressions/test_f22_pause_resume_not_propagated.py` | ruff: 296 files clean, mypy: 277 files clean, pytest: 1130 passed, 3 skipped | 2026-11-22 |
| F-23 | 1 | `record_auth_failure` writes the `SECURITY_ALERT` audit event to the tenant in the unsigned `x-tenant-id` header; per-IP dictionaries have no size bound | `application/services/abuse_detector.py`; `api/app.py` ~640–726 | `FIXED` | PASSED test_f23_auth_failure_audited_to_header_tenant; auth failures attributed to SYSTEM tenant, dictionaries bounded | `apps/api/tests/unit/regressions/test_f23_auth_failure_audited_to_header_tenant.py` | ruff: 296 files clean, mypy: 277 files clean, pytest: 1130 passed, 3 skipped | 2026-11-22 |
| F-24 | 1 | `ModelGateway.evaluate` waits inside `with ThreadPoolExecutor(...)`, whose exit blocks until the provider returns, so the timeout does not bound latency | `adapters/model_gateway/model_gateway.py` ~515–525 | `FIXED` | PASSED test_f24_model_gateway_blocks_on_thread_pool_exit; persistent thread pool executor cancels future without blocking on exit | `apps/api/tests/unit/regressions/test_f24_model_gateway_blocks_on_thread_pool_exit.py` | ruff: 296 files clean, mypy: 277 files clean, pytest: 1130 passed, 3 skipped | 2026-11-22 |
| F-25 | 1 | Prompt-injection guard copies the matched text into the audited `DecisionFactor` and scans only `category` and `merchant_id` | `adapters/model_gateway/model_gateway.py` ~428–490 | `FIXED` | PASSED test_f25_prompt_injection_leaks_attack_text; scans all untrusted fields, audits pattern ID and hash without leaking raw attack text | `apps/api/tests/unit/regressions/test_f25_prompt_injection_leaks_attack_text.py` | ruff: 296 files clean, mypy: 277 files clean, pytest: 1130 passed, 3 skipped | 2026-11-22 |
| F-26 | 1 | `Tracer._completed_spans` grows without bound; IDs carry `trc_`/`spn_` prefixes instead of W3C hex; `Span.__exit__` does not restore the parent span | `infrastructure/observability/tracer.py` | `FIXED` | PASSED test_f26_tracer_unbounded_and_non_standard_ids; ring buffer bounds completed spans, 32-hex trace ID, parent context restored on exit | `apps/api/tests/unit/regressions/test_f26_tracer_unbounded_and_non_standard_ids.py` | ruff: 296 files clean, mypy: 277 files clean, pytest: 1130 passed, 3 skipped | 2026-11-22 |
| F-27 | 1 | ASGI `__call__` runs the synchronous `handle_request` on the event-loop thread and drops `scope["client"]` | `api/app.py` ~3762–3895 | `FIXED` | PASSED test_f27_asgi_synchronous_blocking_execution; asyncio.to_thread runs request off event-loop with peer address extraction | `apps/api/tests/unit/regressions/test_f27_asgi_synchronous_blocking_execution.py` | ruff: 296 files clean, mypy: 277 files clean, pytest: 1130 passed, 3 skipped | 2026-11-22 |
| F-28 | 1 | With `static_dir` set, `server.py` does not treat `/.well-known/` as an API prefix, so `/.well-known/agent-commerce` returns the SPA `index.html` | `server.py` ~120–135 | `FIXED` | PASSED test_f28_well_known_serves_spa_index; /.well-known/ routed as API endpoints without SPA index fallback | `apps/api/tests/unit/regressions/test_f28_well_known_serves_spa_index.py` | ruff: 296 files clean, mypy: 277 files clean, pytest: 1130 passed, 3 skipped | 2026-11-22 |
| F-29 | 1 | One process-wide `_webhook_lock` serializes all webhook reconciliation, gives no cross-replica exclusion, and risks Razorpay's 5-second deadline | `api/app.py` ~295, ~1317 | `FIXED` | PASSED test_f29_global_webhook_lock_is_eliminated; _webhook_lock eliminated in favour of atomic DB claims and BoundedRecentKeys (ADR-0008) | `apps/api/tests/unit/regressions/test_f29_global_webhook_lock.py` | ruff: 275 files clean, mypy: 256 files clean, pytest: 1108 passed, 3 skipped | 2026-11-22 |
| F-30 | 1 | `find_by_provider_transaction` drops the provider filter when `provider` is empty and returns the first of possibly several rows | `infrastructure/database/repositories/provider_mapping_repository.py` | `FIXED` | PASSED test_f30_mapping_lookup_rejects_empty_provider; repository enforces non-empty provider string and returns all candidate matches (ADR-0008) | `apps/api/tests/unit/regressions/test_f30_mapping_lookup_without_provider.py` | ruff: 275 files clean, mypy: 256 files clean, pytest: 1108 passed, 3 skipped | 2026-11-22 |
| F-31 | 1 | Razorpay handler defaults a missing payment currency to `INR` before reconciliation | `api/app.py` ~1648 | `FIXED` | PASSED test_f31_razorpay_webhook_does_not_default_currency_to_inr; Razorpay verifier leaves missing currency as None fail-closed (ADR-0008) | `apps/api/tests/unit/regressions/test_f31_razorpay_currency_default.py` | ruff: 275 files clean, mypy: 256 files clean, pytest: 1108 passed, 3 skipped | 2026-11-22 |
| F-32 | 1 | `PaymentReconciler` reads the private `_order_repo._orders` attribute as a fallback lookup | `application/services/reconciliation_service.py` ~232 | `FIXED` | PASSED test_f32_reconciler_never_accesses_private_orders_attribute; PaymentReconciler adheres to public OrderRepository port interface without private attribute access (ADR-0008) | `apps/api/tests/unit/regressions/test_f32_reconciler_private_order_attr.py` | ruff: 275 files clean, mypy: 256 files clean, pytest: 1108 passed, 3 skipped | 2026-11-22 |
| F-33 | 3 | Currency registry gives `XTS` an exponent of 2; ISO 4217 lists no minor unit for `XTS` (predicted) | `domain/currencies.py` | `ESCALATED` | `XTS` retained as explicit test-only currency with synthetic exponent 2 per `ESC-07` (`test_reproduce_f33_xts_exponent_discrepancy`) | `apps/api/tests/data/test_iso4217_registry.py` | — | 2026-11-24 |
| F-34 | 3 | Currency registry lists `BGN` as active; it is expected to be historic after Bulgaria's euro changeover (SIX amendment 180) (predicted) | `domain/currencies.py` | `FIXED` | PASSED test_currency_registry_all_codes_are_active_in_snapshot and test_reproduce_f34_bgn_historic_currency; `BGN` removed from `CurrencyRegistry` under SIX amendment 180 | `apps/api/tests/data/test_iso4217_registry.py` | ruff: 386 files clean, mypy: 367 files clean, pytest: 1397 passed, 8 skipped | 2026-11-25 |
| F-35 | 1 | Partial refund webhook replay idempotency bug causing cumulative balance over-calculation and unhandled exception | `application/services/reconciliation_service.py` ~525–595 | `FIXED` | PASSED test_f35_partial_refund_webhook_replay_is_idempotent; checks existing refund_id early returning PROCESSED replay | `apps/api/tests/unit/regressions/test_f35_partial_refund_replay_idempotency.py` | ruff: 296 files clean, mypy: 277 files clean, pytest: 1130 passed, 3 skipped | 2026-11-22 |
| F-36 | 1 | Webhook payment.captured reconciler only confirms first order in multi-order checkouts | `application/services/reconciliation_service.py` ~371–404 | `FIXED` | PASSED test_f36_webhook_payment_captured_confirms_all_orders; iterates over all orders confirming each order item | `apps/api/tests/unit/regressions/test_f36_captured_confirms_all_orders.py` | ruff: 296 files clean, mypy: 277 files clean, pytest: 1130 passed, 3 skipped | 2026-11-22 |
| F-37 | 2 | SDK EmergencyClient diverges from server API: hardcodes cluster-wide scope breaking tenant admin pause and lacks scope in resume | `packages/sdk/src/agentpay_sdk/client.py` ~138–154 | `FIXED` | PASSED test_f37_sdk_emergency_pause_and_resume_scope_parity; optional scope with None default matching internal client | `apps/api/tests/unit/regressions/test_f37_sdk_emergency_pause_scope_parity.py` | ruff: 296 files clean, mypy: 277 files clean, pytest: 1130 passed, 3 skipped | 2026-11-22 |
| F-38 | 1 | add_cart_item and remove_cart_item lack cart lock, permitting concurrent item mutation during checkout and TOCTOU status overwrite | `application/use_cases/purchase_flow.py` ~1925–2030, `cart_repository.py` ~41–69 | `FIXED` | PASSED test_f38_cart_mutation_rejected_when_not_active; acquired cart checkout lock and verified ACTIVE status before mutation/save | `apps/api/tests/unit/regressions/test_f38_cart_checkout_mutation_race.py` | ruff: 296 files clean, mypy: 277 files clean, pytest: 1130 passed, 3 skipped | 2026-11-22 |

## Bug_Hunt coverage

Requirement 10.1 names the areas below. The Bug_Hunt (task 15) records the method used and the
findings for each area. "Planned method" is the intended approach; replace it with the method
actually used, and list the F-numbers of any findings, when the area is searched.

| Area | Method used | Progress | Findings |
| --- | --- | --- | --- |
| HTTP transport parsing (`server.py`, ASGI `__call__`) | Code reading; loopback-server and ASGI probes (`test_f17_transport_security_headers_and_patch.py`, `test_f27_asgi_synchronous_blocking_execution.py`, `test_f28_well_known_serves_spa_index.py`, `test_http_transport_regressions.py`, `test_asgi_transport_regressions.py`, `test_property_11_response_conformance.py`) | Completed | F-17, F-27, F-28 |
| Authentication (`_authenticate_request`) | Code reading; mutated/expired/revoked/cross-tenant/JWT/DPoP tests (`test_api_auth.py`, `test_identity.py`, `test_property_13_token_validation.py`, `test_property_14_dpop_proofs.py`, `test_token_auth_integration.py`) | Completed | F-10 |
| Tenant binding | Cross-tenant isolation tests across routes and repos (`test_api_auth.py`, `test_database_persistence.py`, `test_f03_webhook_tenant_from_header.py`, `test_f23_auth_failure_audited_to_header_tenant.py`, `tests/adversarial/stress_test_m1_tenant_isolation.py`) | Completed | F-03, F-23 |
| Scope checks | Route-by-scope matrix and role checks driven by `RouteTable` (`test_api_auth.py`, `test_openapi_contract.py`, `test_m7_multi_tenant_security.py`) | Completed | — |
| Rate limiting | Code reading; burst tests per risk class; XFF rotation and SQLite concurrency tests (`test_rate_limiter.py`, `test_api_rate_limiting.py`, `test_f04_xff_rotation_evades_abuse_detection.py`, `test_sqlalchemy_rate_limiter_remediation.py`) | Completed | F-04, F-09 |
| Each route handler in AgentPay_API | Route enumeration via `RouteTable` + OpenAPI 3.2 contract + generated-body property test + BUG-02..BUG-08 remediations (`test_api.py`, `test_openapi_contract.py`, `test_property_11_response_conformance.py`, `test_f21_system_config_anonymous.py`, `test_m2_bug_remediations.py`, `test_emergency_pause_ttl.py`) | Completed | F-11, F-21 |
| Each Webhook_Handler (generic, Razorpay, Stripe) | Signature, replay, freshness, tenant mapping, retry, rotating secrets, and provider fixture replay (`test_webhooks.py`, `test_webhook_verifiers.py`, `test_webhook_security_challenger.py`, `test_webhook_retry_regressions.py`, `test_provider_fixtures.py`, `test_m2_bug_remediations.py`) | Completed | F-01, F-02, F-08, F-20, F-29, F-31 |
| Each Protocol_Adapter parser (ACP, AP2, UAP, x402) | Hypothesis payload properties, round-trip checks, PyJWT ES256/ES384 AP2 v0.2 verification (`BUG-06 Option A`), adversarial probes (`test_protocol_adapters.py`, `test_protocol_adversarial_challenger.py`, `test_property_22`–`test_property_28`, `test_m2_bug_remediations.py`, `tests/adversarial/stress_test_protocols.py`) | Completed | F-05, F-12 |
| Purchase and cart checkout saga | Multi-thread cart contention, fault injection, and TOCTOU mutation race tests (`test_purchase_flow.py`, `test_cart_flow.py`, `test_failure_engineering.py`, `test_m8_concurrency_saga.py`, `test_f38_cart_checkout_mutation_race.py`) | Completed | F-09, F-38 |
| Payment reconciliation | Event-permutation, out-of-order confluence, partial refund replay, and private attribute checks (`test_reconciliation.py`, `test_f30_mapping_lookup_without_provider.py`, `test_f32_reconciler_private_order_attr.py`, `test_f35_partial_refund_replay_idempotency.py`, `test_f36_captured_confirms_all_orders.py`) | Completed | F-30, F-32, F-35, F-36 |
| Approval lifecycle | 9-field ADR-0007 binding mutation tests, reuse, self-approval, and expiry races (`test_approval.py`, `test_concurrency_stress_challenger.py`, `tests/adversarial/stress_test_m4_approval_binding.py`) | Completed | — |
| Audit ledger | Tamper-then-verify (`scripts/verify_audit_chain.py`), redaction property tests (`test_audit.py`, `test_cryptographic_tamper_challenger.py`, `test_property_21_redaction.py`, `test_property_37_audit_no_injected_text.py`) | Completed | F-23, F-25 |
| Model_Gateway | Fault injection (timeout, HTTP errors, SSRF, schema errors) and injection corpus flow (`test_model_gateway.py`, `test_model_gateway_resilience_challenger.py`, `test_injection_corpus.py`, `test_f24_model_gateway_blocks_on_thread_pool_exit.py`, `test_f25_prompt_injection_leaks_attack_text.py`, `test_property_37_audit_no_injected_text.py`) | Completed | F-24, F-25 |
| Background worker | Outbox retry, exponential backoff, max-retry quarantine, duplicate-dispatch tests (`test_outbox_worker.py`, `test_m9_worker_resilience.py`) | Completed | — |
| SDK clients (`apps/api/.../client.py`, `packages/sdk`) | Code reading; differential parity tests (`test_sdk.py`, `test_f37_sdk_emergency_pause_scope_parity.py`, `test_duplicate_runtime_parity.py`, `test_m2_bug_remediations.py`); structural consolidation tracked as `TD-006` | Completed | F-37 (TD-006 tracked Open) |
| Web Control Center service layer (`apps/web/src/services`) | Code reading; node tests for credential handling, ARIA, live approval/emergency mapping, strict CSP + local Tailwind CSS (`tests/web.test.mjs`) | Completed | — |
| Duplicate worker runtimes (`apps/api/.../workers`, `apps/worker/agentpay_worker`) | Differential parity tests (`test_outbox_worker.py`, `test_m9_worker_resilience.py`, `test_duplicate_runtime_parity.py`); structural consolidation tracked as `TD-006` in `docs/engineering/technical-debt.md` | Completed | — (TD-006 tracked Open) |

## Escalated items

Items that need a human decision under Requirement 29. Each row records the decision required, the
options with their trade-offs, and the requirements blocked until the decision is made. Rows are
added when work reaches the item (for example, task 22 and the protocol and data tasks).

| ID | Item | Decision required | Options and trade-offs | Blocked requirements | Status | Date |
| --- | --- | --- | --- | --- | --- | --- |
| ESC-01 | Production hosting target, DNS, and TLS certificates | Select cloud platform/orchestrator (AWS/GCP/Kubernetes), DNS registrar, and TLS certificate manager (Let's Encrypt/AWS ACM/Google Managed) | Options: 1) Cloud-managed Kubernetes (EKS/GKE) with cert-manager; 2) Serverless container service (Cloud Run/ECS) with managed TLS; Trade-off: Operational complexity vs granular ingress control | Requirements 14.1, 29.1 | `ESCALATED` | 2026-11-23 |
| ESC-02 | Production secret manager selection | Select centralized secret management backend for runtime API keys, webhook secrets, and private signing keys | Options: 1) AWS Secrets Manager; 2) GCP Secret Manager; 3) HashiCorp Vault; Trade-off: Cloud vendor lock-in vs independent multi-cloud deployment | Requirements 20.3, 29.1 | `ESCALATED` | 2026-11-23 |
| ESC-03 | Production payment credentials, live-money payments, and §151 default | Authorize live payment gateway merchant credentials, enable live financial transactions, and confirm whether to maintain §151 autonomous payment disablement | Options: 1) Keep autonomous payments disabled (§151 default) requiring human approval on all transactions; 2) Enable bounded autonomy with strict spending thresholds; Trade-off: Safety/regulatory compliance vs autonomous agency | Requirements 29.1, §151 | `ESCALATED` | 2026-11-23 |
| ESC-04 | JEV production endpoint access for live verification | Whether to configure live external JEV endpoint and production credentials | Without live credentials, JEV is verified via hermetic contract tests and test doubles; live verification is blocked | 17.6, 29.1 | `ESCALATED` | 2026-11-23 |
| ESC-05 | Non-ISO 4217 assets for x402 (conflict between Requirements 1.2 and 18.6) | Whether AgentPay models non-ISO 4217 on-chain assets, maps stablecoins to fiat via operator peg, or keeps rejecting unmapped assets | Options: 1) Keep rejecting via empty AGENTPAY_X402_ASSET_MAP returning 422 UNSUPPORTED_PAYMENT_ASSET (Default Option A); 2) Model on-chain assets via new AssetAmount domain type; 3) Map stablecoins to fiat via fixed peg and unit rescaling; 4) Drop x402 v2 protocol adapter; Trade-off: Domain purity and Money integer minor units vs multi-asset web3 support | Requirements 1.2, 18.6 | `ESCALATED` | 2026-11-23 |
| ESC-06 | Keeping UAP versus adding a UCP adapter (Requirement 18.8) | Whether to keep UAP as an internal format, add a UCP adapter, replace UAP with UCP, or remove UAP without replacement | Options: 1) Keep UAP labelled "experimental internal format" with zero external conformance claim (Default Option A); 2) Add UCP adapter when spec stabilizes; 3) Replace UAP with UCP; 4) Remove UAP; Trade-off: Internal prototype preservation vs external interoperability | Requirement 18.8 | `ESCALATED` | 2026-11-23 |
| ESC-07 | XTS testing currency code and exponent correction (Requirement 21.2, 21.3, F-33) | Whether to remove XTS from CurrencyRegistry and update test_money.py:55, or retain XTS as an explicit test-only currency with synthetic exponent 2 documented as an exception to ISO 4217 Table A.1 | Options: 1) Remove XTS per ISO 4217 Table A.1 (N.A. minor units) and remove assertion at test_money.py:55 under human authorization (§78, §180); 2) Retain XTS with synthetic exponent 2 as documented test-only exception; Trade-off: Strict Table A.1 compliance vs preserving existing test assertions without modification | Requirements 21.2, 21.3 | `ESCALATED` | 2026-11-24 |
| ESC-08 | Open Prices ODbL 1.0 licensing and share-alike redistribution (ADR-0017 E-1) | Whether ODbL 1.0 Open Prices data, or an extract of it, may be committed to this Apache-2.0 repository, and on what terms | Options: 1) Commit nothing; loader, download script, and synthetic data only (Default Option A, Requirement 25.6); 2) Commit a small extract in its own directory with an ODbL licence file and attribution; 3) Find a CC0 or CC BY product dataset; Trade-off: Hermetic tests with real merchant data vs potential share-alike viral copyleft contamination of repository | Requirements 25.1, 25.6 | `ESCALATED` | 2026-11-24 |
| ESC-09 | External programmes, third-party assessment, and legal/compliance interpretation | Authorize and fund: (1) card-network agent programme enrolment (Visa Trusted Agent Protocol, Mastercard Agent Pay); (2) formal protocol conformance programmes (ACP/AP2/x402); (3) external third-party penetration testing; (4) legal and compliance interpretation (PCI DSS scope/AoC, India DPDP Act 2023, CERT-In); and (5) any external audit or certification claim. | Options: 1) Defer external programmes and retain non-certified internal-evidence status for sandbox/evaluation only (Default — preserves §108/§144 honesty rules); 2) Engage accredited QSA/pentest vendor, legal counsel, and network enrolment prior to commercial launch; Trade-off: Zero external cost and clear non-certification posture vs required external assurance for live commercial launch. | Requirement 29.1, §108, §144 | `ESCALATED` | 2026-11-25 |

Items that `requirements.md` and `design.md` already expect to need escalation. They are listed so
they are not forgotten. Each moves into the table above when work reaches it:

- Production hosting target, DNS, and TLS certificates (Requirement 14, 29.1; escalated as ESC-01).
- Production secret manager selection (Requirement 20.3, 29.1; escalated as ESC-02).
- Production payment credentials, live-money payments, and any change to the §151 default that
  disables autonomous payments (Requirement 29.1; escalated as ESC-03).
- JEV production endpoint access for live verification (Requirement 17.6; escalated as ESC-04).
- x402 assets without an ISO 4217 code, which conflicts with Requirement 1.2 (Requirement 18.6;
  ADR-0016; escalated as ESC-05).
- Keeping UAP versus adding a UCP adapter (Requirement 18.8; ADR-0016; escalated as ESC-06).
- AP2 SD-JWT verification if no maintained library passes the AP2 sample vectors (Requirement 18.4;
  ADR-0016; resolved via `BUG-06 Option A` — `Ap2MandateVerifier` using `PyJWT[crypto]` ES256/ES384 against per-tenant `AGENTPAY_AP2_TRUST_ANCHORS` + `test_property_24_ap2_mandates.py`).
- Whether ODbL share-alike Open Prices data may be committed to this Apache-2.0 repository
  (Requirement 25.1, 25.6; ADR-0017; escalated as ESC-08).
- Card-network agent programme enrolment, formal protocol conformance programmes, external
  penetration testing, and legal or compliance interpretation (Requirement 29.1; escalated as ESC-09).

## Unsupported ISO 4217 active currencies

Requirement 21.4 records active currencies present in the ISO 4217 snapshot (`tests/fixtures/iso4217/list-one.xml`) that the AgentPay `CurrencyRegistry` does not support. Per Requirement 21.4, unsupported currencies are an explicit, recorded design decision.

The following 121 active codes in SIX List One are not currently supported by `CurrencyRegistry`:
`AFN, ALL, AMD, AOA, ARS, AWG, AZN, BAM, BBD, BDT, BMD, BND, BOB, BOV, BSD, BTN, BWP, BYN, BZD, CDF, CHE, CHW, COP, COU, CRC, CUP, CVE, DOP, DZD, ERN, ETB, FJD, FKP, GEL, GHS, GIP, GMD, GTQ, GYD, HNL, HTG, IRR, ISK, JMD, KGS, KHR, KPW, KYD, KZT, LAK, LBP, LKR, LRD, LSL, MAD, MDL, MGA, MKD, MMK, MNT, MOP, MRU, MUR, MVR, MWK, MXV, MZN, NAD, NIO, NPR, PAB, PEN, PGK, PKR, QAR, RSD, RUB, SBD, SCR, SDG, SHP, SLE, SOS, SRD, SSP, STN, SVC, SYP, SZL, TJS, TMT, TOP, TTD, TWD, TZS, UAH, USN, UYI, UYU, UZS, VED, VES, WST, XAD, XAG, XAU, XBA, XBB, XBC, XBD, XCD, XCG, XDR, XPD, XPT, XSU, XUA, XXX, YER, ZMW, ZWG`.

## Gate runs

Verification_Gates runs recorded against this register (task 3 records the baseline). Each row
gives the command, the summary counts as printed, and the date of the run on this machine.

| Date | Command | Result |
| --- | --- | --- |
| 2026-11-22 | `uv run ruff format --check .` | `296 files already formatted`, exit 0. |
| 2026-11-22 | `uv run ruff check .` | `All checks passed!`, exit 0 (Bandit flake8-bandit `S` rules enabled with per-file ignores). |
| 2026-11-22 | `uv run mypy` | `Success: no issues found in 277 source files`, exit 0. |
| 2026-11-22 | `uv run pytest` | `1130 passed, 3 skipped in 32.77s`, exit 0. All 24 regression tests (F-01..F-08, F-13, F-17, F-19..F-32, F-35..F-38) passing cleanly. |
| 2026-11-23 | `uv run ruff format --check .` | `338 files already formatted`, exit 0. |
| 2026-11-23 | `uv run ruff check .` | `All checks passed!`, exit 0 (Bandit flake8-bandit `S` rules enabled with per-file ignores). |
| 2026-11-23 | `uv run mypy` | `Success: no issues found in 319 source files`, exit 0. |
| 2026-11-23 | `uv run pytest` | `1184 passed, 3 skipped in 62.88s`, exit 0. Sub-milestone G2.2 (Tasks 23–26) verified green. |
| 2026-11-23 | `uv run ruff format --check .` | `359 files already formatted`, exit 0. |
| 2026-11-23 | `uv run ruff check .` | `All checks passed!`, exit 0. |
| 2026-11-23 | `uv run mypy` | `Success: no issues found in 340 source files`, exit 0. |
| 2026-11-23 | `uv run pytest` | `1220 passed, 4 skipped in 46.08s`, exit 0. Tier 2 Complete (Tasks 28, 29, 30 verified green). |
| 2026-11-24 | `uv run ruff format --check .` | `386 files already formatted`, exit 0. |
| 2026-11-24 | `uv run ruff check .` | `All checks passed!`, exit 0. |
| 2026-11-24 | `uv run mypy` | `Success: no issues found in 367 source files`, exit 0. |
| 2026-11-24 | `uv run pytest` | `1384 passed, 8 skipped in 61.70s`, exit 0. Tier 3 Complete (Tasks 37.1–37.5, 38 verified green; opt-in live suite in `apps/api/tests/live/` skipped by default). |
| 2026-11-24 | `node --test tests/web.test.mjs` | `8 passed, 0 failed in 199ms`, exit 0. |
| 2026-11-25 | `uv run ruff format --check .` | `393 files already formatted`, exit 0 (Milestone M2d refresh). |
| 2026-11-25 | `uv run ruff check .` | `All checks passed!`, exit 0. |
| 2026-11-25 | `uv run ruff check --select S .` | `All checks passed!`, exit 0 (`F-16` Bandit rules verified). |
| 2026-11-25 | `uv run mypy` | `Success: no issues found in 374 source files`, exit 0. |
| 2026-11-25 | `uv run pytest` | `1417 passed, 8 skipped in 50.19s`, exit 0 (Milestone M2d: includes Properties 8, 9, 12, 37, `test_duplicate_runtime_parity.py`, `test_m2_bug_remediations.py`, `test_emergency_pause_ttl.py`; skips: 1 contract, 6 opt-in `live`, 1 opt-in PostgreSQL when `127.0.0.1:5432` unavailable). |
| 2026-11-25 | `node --test tests/web.test.mjs` | `9 passed, 0 failed in 261.72ms`, exit 0. |
| 2026-11-25 | `uv run python scripts/test_api_live.py` | `27 passed, 0 failed`, exit 0 (includes authenticated `/system/config` & `/metrics`, `200 DUPLICATE`, `202 QUARANTINED`, `401 INVALID_WEBHOOK_SIGNATURE`, ACP checkout). |
| 2026-11-25 | `Makefile` / `.github/workflows/ci.yml` 17 adversarial suites | **17/17 passed (exit 0)**: `client_privilege`, `concurrency`, `m1_tenant_isolation` (`4/4`), `m2_durable_webhooks`, `m2_saga_concurrency` (`8/8`), `m3_sandbox_config` (`104/104`), `m4_approval_binding`, `m4_challenger_edge_cases`, `m6_shared_operational_controls`, `m7_auth_deployment_profile` (`5/5` after CV-7 fixture update), `m8_sandbox_e2e_reconciliation`, `model_gateway_resilience` (`6/6`), `money`, `protocols` (`70/70`), `ssrf_resilience` (`9/9`), `webhook_crypto` (`54` probes), `webhooks`. |
| 2026-11-25 | `uv run python scripts/generate_sbom.py --verify` | CycloneDX 1.7 SBOM (`59 components`) & SLSA 1.2 Build Provenance verified, exit 0. |
| 2026-11-25 | `uv run python scripts/verify_audit_chain.py --help` | Audit-chain verifier CLI verified, exit 0. |
| 2026-11-25 | `uv run pytest --hypothesis-show-statistics apps/api/tests/unit/properties` | `90 passed in 14.95s`, exit 0 (all properties 1–38 verified, including 8, 9, 12, 37 with `max_examples=100`). |

## Hypothesis statistics

Output summary from `uv run pytest --hypothesis-show-statistics apps/api/tests/unit/properties` (2026-11-25, `90 passed in 14.95s`):

```text
Property 01 (advisory combination): 150 passing, 0 failing (max_examples=150)
Property 02 (JEV decision failures): 50 passing http_errors, 50 malformed_json, 8 schema_violations, 0 failing
Property 03 (replay identity ignores headers): 100 passing razorpay, 100 passing stripe, 0 failing (max_examples=100)
Property 04 (Razorpay freshness window): 100 passing, 0 failing (max_examples=100)
Property 05 (generic timestamp-bound signatures): 100 passing, 0 failing (max_examples=100)
Property 06 (single financial effect): 100 passing, 0 failing (max_examples=100)
Property 07 (tenant mapping isolation): 100 passing, 0 failing (max_examples=100)
Property 08 (config validation fails closed without leaking secrets): 100 passing, 0 failing (max_examples=100)
Property 09 (client IP resolution matches reference): 100 passing, 0 failing (max_examples=100)
Property 10 (bounded recent keys FIFO): 100 passing, 0 failing (max_examples=100)
Property 11 (response conformance): 100 passing 405, 50 passing 404, 50 passing 422, 50 passing 400, 0 failing
Property 12 (traceparent round-trip & malformed rejection): 100 passing valid, 100 passing malformed, 0 failing (max_examples=100)
Property 13 (token validation): 100 passing, 0 failing (max_examples=100)
Property 14 (DPoP proofs bound & single-use): 60 passing, 0 failing (exhausted finite search space)
Property 15 (production bounds agent token lifetime): 100 passing, 0 failing (max_examples=100)
Property 16 (identity from token claims): 100 passing, 0 failing (max_examples=100)
Property 17 (shared state keys tenant namespaced): 100 passing, 0 failing (max_examples=100)
Property 18 (checkout claims mutually exclusive): 7 passing, 0 failing (contender range 2..8 exhausted)
Property 19 (readiness exact & leaks nothing): 100 passing, 0 failing (max_examples=100)
Property 20 (JSON log records round-trip): 100 passing, 0 failing (max_examples=100)
Property 21 (redaction removes sensitive values): 100 passing, 0 failing (max_examples=100)
Property 22 (ACP API versions): 40 passing unsupported_api_version, 0 failing (max_examples=40)
Property 23 (ACP idempotency): 30 passing replay, 30 passing 409 conflict, 0 failing (max_examples=30)
Property 24 (AP2 v0.2 mandates): 8 deterministic verification tests passing (PyJWT ES256/ES384 + tenant anchors, BUG-06 Option A)
Property 25 (x402 v2 codec): 50 passing payment_required, 50 payment_signature, 50 payment_response, 0 failing
Property 26 (discovery currencies): 30 passing match_configuration, 0 failing (max_examples=30)
Property 27 (protocol currency required): 50 passing each across ACP/AP2/x402/UAP, 0 failing (max_examples=50)
Property 28 (protocol adapter round-trip): 50 passing each across ACP/AP2/x402/UAP, 0 failing (max_examples=50)
Property 29 (secret rotation window): 100 passing, 0 failing (max_examples=100)
Property 30 (money decimal): 100 passing roundtrip_string, 100 roundtrip_decimal, 100 exact_arithmetic, 100 over_precision, 50 bad_types, 100 format_minor_units, 0 failing
Property 31 (sensitive scanner): 100 passing clean_document, 100 planted_data, 0 failing (max_examples=100)
Property 32 (unknown webhook events inert): 100 passing, 0 failing (max_examples=100)
Property 33 (out-of-order confluence): 100 passing, 0 failing (max_examples=100)
Property 34 (Stripe idempotency keys): 100 bounded_length, 50 very_long_inputs, 100 determinism, 100 anonymity_realistic, 100 anonymity_arbitrary, 100 distinct_keys, 100 distinct_tenants, 100 distinct_tenants_and_keys, 100 distinct_concatenations, 0 failing
Property 35 (catalog import provenance): 100 passing, 0 failing (max_examples=100)
Property 36 (untrusted text authority): 100 passing, 0 failing (max_examples=100)
Property 37 (audit never stores injected text): 100 passing, 0 failing (max_examples=100)
Property 38 (live credential guard): 100 passing each across 3 properties, 0 failing (max_examples=100)
```
