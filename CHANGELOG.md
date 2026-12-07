# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

Changes below are published on `main` after `v0.1.0`; no new release tag is declared.
The ownership/recovery changes are in `c0197bc`, README diagram corrections in `85e25a9`,
and test portability and reviewer onboarding in `802772b`.

### Added

- Python 3.12/3.13 CI quality-gate matrix with explicit `UV_PYTHON` selection during both
  dependency synchronization and execution.
- Fourteen regression cases covering LF currency-fixture checkout, SQL resource cleanup,
  unpaid Razorpay order observations, and seeded HTTP/SDK purchase and approval examples.
- A short README path through deterministic payment policy, purchase execution and focused tests.

### Changed

- Corrected the quickstart's demo credentials, tenant headers, seeded prices, approval
  requests and states, tenant emergency scope, and guidance for separate worker processes.
- Limited the legacy Razorpay E2E-named report to unpaid order submission/status observations
  and a synthetic local webhook check. Capture, provider-delivered webhooks, timeout recovery,
  provider-side idempotency and completed control-plane purchases remain outside that evidence.

### Fixed

- Durable purchase ownership and recovery guards prevent concurrent requests or uncertain
  provider outcomes from authorizing another submission; SQL-backed worker recovery retains
  bounded reconciliation retries across restarts.
- README diagram text overlap.
- Currency snapshot integrity across Windows and Linux checkouts by enforcing LF bytes and
  recording their strict SHA-256 digest, while retaining the earlier CRLF digest as history.
- Test database resource ownership closes connections and disposes pooled resources at teardown,
  including replaced pools, without suppressing Python 3.13 resource warnings.
- Concurrent replay assertions now verify one provider submission, 19 in-progress responses,
  stable completed replay identities and exactly one inventory reservation.

### Verification — 2026-12-07

Local full-suite results recorded for the implementation in `802772b`:

| Environment | Result |
| --- | --- |
| Windows / Python 3.12.10 / PostgreSQL enabled | **2517 passed, 7 skipped** |
| Clean Linux / Python 3.12.16 / no PostgreSQL service | **2478 passed, 46 skipped** |
| Clean Linux / Python 3.13.18 / no PostgreSQL service | **2478 passed, 46 skipped** |

Ruff formatting/lint and strict mypy passed on all three environments with the existing
warnings-as-errors configuration. The PowerShell quickstart also passed against a running
local mock server, including approval, stable replay and tenant pause/resume.
See the [dated verification record](docs/engineering/current-state.md) for commands,
skip reasons and independent review scope. These are local results; a completed real
sandbox purchase remains unverified because provider credentials were unavailable.

## [0.1.0] - 2026-11-25

> **Release history:** `0.1.0` initial scaffold (`2026-10-11`, preserved below) → public release tag `v0.1.0` (`2026-11-25`).

### Added
- **Gap-Closure Hardening & Accepted Architecture Decisions (`ADR-0008`–`ADR-0018`, `F-01`–`F-38`)**:
  - **OIDC/JWT & DPoP Authentication (`ADR-0010`, `F-10`)**: `JwtTokenValidator` (`PyJWT[crypto]`, SSRF-filtered JWKS, `RS256`/`PS256`/`ES256`/`EdDSA` allowlist), RFC 9449 DPoP sender-constrained proofs (`dpop_proof_jtis` table), `<= 900s` production agent lifetime cap, `<= 5s` cross-replica revocation, and `AGENTPAY_ALLOW_API_KEYS_IN_PRODUCTION` fail-closed guard.
  - **Shared PostgreSQL State & Serving (`ADR-0011`, `ADR-0012`, `F-09`, `F-14`, `F-22`, `F-27`)**: Alembic migrations `0008_webhook_replay_identity` & `0009_shared_state_and_protocol_sessions`, `SqlAlchemyRateLimiter`, DB-backed emergency pause with configurable TTL cache (`SqlAlchemyEmergencyPauseRepository`), atomic `CartRepository.claim_for_checkout`, `AsgiServingApp` (concurrency limit 503, body read timeout 408, `asyncio.to_thread`, graceful lifespan drain), `ReadinessService` (`GET /api/v1/ready`, `GET /ready`), `agentpay migrate`, `FileMountSecretProvider`, `Dockerfile`, and `scripts/restore_drill.py`.
  - **OpenAPI 3.2.0 Contract & Route Table (`ADR-0013`, `F-11`, `F-21`)**: Declarative `ROUTES` table (`apps/api/src/agentpay/api/routes.py`) gating 404/405 dispatch and generating `docs/api/openapi.json` validated against vendored OAS 3.2 schemas; bearer auth enforced on `/api/v1/system/config`, `/api/v1/metrics`, and `/api/v1/security/sbom`.
  - **Observability, Redaction & OTLP Export (`ADR-0014`, `F-13`, `F-26`)**: W3C `traceparent` parser (`parse_traceparent`), 2,048-span `Tracer` ring buffer, `redaction.py`, JSON structured logging, and optional `otel` OTLP HTTP exporter (`otlp_export.py`).
  - **JEV Decision Intelligence & Prompt Injection Corpus (`ADR-0015`, `ADR-0017`, `F-24`, `F-25`)**: `JEVDecisionEngine` + `combine_with_advisory` deterministic policy priority, persistent model-gateway thread pool, hash-only injection audit, and `tests/fixtures/injection/corpus_v1.json`.
  - **Protocol Realignment (`ADR-0016`, `F-05`, `F-12`)**: ACP `2026-04-17` checkout sessions (`/api/v1/acp/checkout_sessions*`), AP2 `v0.2` mandate verification (`Ap2MandateVerifier` using `PyJWT[crypto]` `ES256`/`ES384` + per-tenant `AGENTPAY_AP2_TRUST_ANCHORS` per `BUG-06 Option A`), x402 `v2` codec & SSRF-pinned facilitator (`AGENTPAY_X402_ASSET_MAP={}` fail-closed default `ESC-05`), and UAP labelled `experimental internal format` (`ESC-06`).
  - **Real-World Data, Providers & Supply Chain (`ADR-0017`, `ADR-0018`, `F-18`, `F-34`)**: `StripeTestModeProvider` (live-key rejection, `open_pinned_connection`, derived idempotency keys), SIX ISO 4217 Amendment 180 snapshot (`BGN` removed), provider webhook fixtures, `open_data_loader.py` + synthetic Open Prices fixture, ASVS 5.0.0 mapping (`docs/security/asvs-5.0.0-mapping.md`), CycloneDX 1.7 SBOM (59 components) + SLSA 1.2 provenance, and Properties 1–38 + differential runtime parity (`test_duplicate_runtime_parity.py`).
- **Multi-Item Cart Checkout (ADR-0006, §38, §41, §44)**: `Cart` domain aggregate (single-merchant,
  merge/remove/lifecycle invariants), tenant-scoped `CartRepository` port with in-memory and
  SQLAlchemy 2.0 implementations, and Alembic migration `0005_add_cart_tables` (`carts`, `cart_items`).
- **Agent-Facing Cart API (§38)**: `POST /agent/carts`, `GET /agent/carts/{id}`,
  `POST /agent/carts/{id}/items`, `POST /agent/carts/{id}/items/remove`, and multi-item
  `POST /agent/checkout` with asserted-total verification, per-line price/inventory conflict
  checks, emergency-pause fail-closed behavior, and agent impersonation denial. Cart checkouts
  bind 9-field approvals to the cart (`action="checkout"`, `resource.type="cart"`) and execute
  through `POST /api/v1/approvals/{id}/execute`.
- **Cart Checkout Orchestration**: reserve-all → one payment → N single-variant CONFIRMED orders
  (shared `payment_attempt_id`) → cart `CHECKED_OUT`, with saga compensation (release reservations /
  refund) on partial failure, UNKNOWN-payment reservation retention, and cart-bound idempotency.
- **Task Runner Entry Points (TD-003)**: `Makefile` and `justfile` delegating to the verified
  `uv run` / `node --test` commands (`make all` / `just all` run the full gate battery).
- **CI Security Scanning Job (TD-004)**: `.gitleaks.toml` secret scanning, `scripts/dependency_audit.py`
  (pip-audit against `uv.lock`, fail-closed), and Trivy filesystem vulnerability scanning in
  `.github/workflows/ci.yml`, plus live local PostgreSQL/Redis/Docker validation.
- **Cart Test Coverage**: `test_cart.py` (domain invariants), `test_cart_flow.py` (19 orchestrator
  scenarios incl. approvals, saga compensation, idempotency, cross-tenant denial, and
  per-cart checkout-lock concurrency regressions),
  `test_api_cart.py` (HTTP lifecycle, impersonation, pause, error envelopes, OpenAPI/discovery
  contract), and cart persistence and migration-chain coverage.
- **Agent-Facing Evidence API (§32, §38)**: `GET /agent/products/{id}/evidence` serves the persisted catalog provenance chain (price, inventory, specification, merchant) for a product or variant, with tenant partitioning and fail-closed 404 `PRODUCT_NOT_FOUND`.
- **Executable Read-Only Tools (§26, §27)**: `get_evidence`, `compare_products` (live availability + lowest-price ranking), and `calculate_total` (exact integer minor-unit arithmetic) are now genuinely implemented in `PurchaseOrchestrator.execute_tool`.
- **Domain Error `TOOL_EXECUTION_UNAVAILABLE`**: fail-closed `ToolExecutionUnavailableError` for registered-but-unimplemented tools, mapped to HTTP 501 with guidance to the canonical action/approval endpoints.

### Changed
- Verified gate counts refreshed (2026-11-25, Milestone M2d): **1417 Python tests passing** (8 opt-in skips), **90 Hypothesis property tests passing** (Properties 1–38), `mypy --strict` clean across **374 source files**, `ruff format --check .` & `ruff check .` & `ruff check --select S .` clean across **393 files**, **9 web tests passing**, **27/27 live TCP socket E2E tests passing**, **17/17 adversarial stress suites passing**, and **CycloneDX 1.7 SBOM (59 components) + SLSA 1.2 provenance verified**.
- Approval binding is now 9 fields (`agent_id` added; ADR-0007 supersedes ADR-0004's list).
- Client IP resolution enforced via `ClientIpResolver` and `AGENTPAY_TRUSTED_PROXIES` (`ADR-0009`, `F-04`).
- Webhook replay identity binds strictly to signed content with isolated rotating secrets and `200 DUPLICATE` / `202 QUARANTINED` responses (`ADR-0008`, `F-01`–`F-03`, `F-08`, `F-19`, `F-20`, `F-29`–`F-31`).

### Fixed
- **Full Codebase Security Hardening (2026-11-09)**: protocol handlers no longer auto-provision
  catalog entries at an agent-declared price (unknown variants fail closed); orders require
  a configured payment provider (no provider → `DENY`, never `CONFIRMED`); provider
  idempotency rejects amount/currency mismatch; webhook partial refunds land in
  `PARTIALLY_REFUNDED` without cancelling the order (over-refunds fail closed); approvals are
  revalidated before atomic consumption so transient drift does not burn the single-use grant;
  Razorpay webhooks enforce timestamp freshness when present; the generic webhook handler
  verifies HMAC over raw request bytes only; `SqlAlchemyProductRepository.save_variant`
  requires an explicit tenant; the domain-purity checker closes its dotted-submodule and
  dynamic-import bypasses. Regression tests: `test_security_hardening_regression.py` (8 tests).
- **B-WEB-01 (HIGH)**: Web approval resolution now calls the backend (grant/reject with `res.ok` checks, then chained execution on approval), surfaces execution failures instead of fabricating success, synchronizes live approval data, and keeps the deterministic demo simulation only in demo mode.
- **B-TOOL-01 (MEDIUM)**: `execute_tool` no longer returns fabricated `"status": "executed"` for unimplemented tools — it fails closed with `TOOL_EXECUTION_UNAVAILABLE` (§2.4, §135).
- **B-EVID-01 (MEDIUM)**: Purchases now persist immutable catalog evidence snapshots through `EvidenceRepository`, making recommendation provenance auditable after the fact (§2.3, §32).
- **B-MERGE-01 (HIGH)**: `AgentPayApiApp` now accepts the `refund_repo` argument passed by `create_app()`, wiring it into the `PaymentReconciler` instead of raising `TypeError` on app construction.
- **B-MERGE-02 (HIGH)**: Approval binding verification now compares the resolved merchant identity (variant→product→merchant) on both creation and execution sides, matching the §20 exact-binding contract.
- **B-MERGE-03 (MEDIUM)**: Generic, Razorpay, and Stripe webhook handlers fail closed with `500 WEBHOOK_SECRET_NOT_CONFIGURED` when no signing secret is configured instead of raising `TypeError` → `INTERNAL_ERROR`.
- **B-MERGE-04 (MEDIUM)**: Restored the deleted capability-discovery and catalog-filter tests and corrected wrong OpenAPI/inventory assertions in `test_api.py` (§13, §78).
- **B-MERGE-05 (MEDIUM)**: Restored the provider-neutral `AGENTPAY_MODEL_*` OpenAI-compatible configuration (fields, env parsing, validation rule 5b, factory wiring) that was silently removed while still documented in the sandbox runbook.
- **B-MERGE-06 (LOW)**: Worker approval sweeps use the dedicated `EXPIRED` state; tests and adversarial harnesses updated to the `EXPIRED` semantics.
- **B-MERGE-07 (LOW)**: Resolved the merge's `mypy --strict` and `ruff` regressions (payment attempt annotation, `str | None` webhook secrets, import ordering).
- **B-SRV-01 (LOW)**: The live-server oversized-body rejection test now tolerates the Windows TCP reset race (WinError 10053) while still asserting the 413 `PAYLOAD_TOO_LARGE` envelope on every received response; success responses still hard-fail.
- **B-CART-01 (HIGH)**: Two concurrent checkouts of the same ACTIVE cart with distinct idempotency keys could both pass the ACTIVE-cart check and reach the payment pipeline (duplicate payment, duplicate orders, and a lost inventory reservation update). Cart checkout is now serialized by process-local striped per-`(tenant, cart)` locks spanning decision → reservation → payment → `CHECKED_OUT` in both `execute_cart_purchase` and `execute_approved_cart_purchase`; the loser observes `CHECKED_OUT` and fails closed. Regression tests: deterministic lock-contract test, 3-round barrier race with injected decision latency, and a same-key concurrent replay test that must yield one payment. Multi-process deployments still require a database-level cart claim (recorded in Known Limitations).
- **B-API-03 (LOW)**: `/openapi.json` and `/.well-known/agent-commerce` now publish the cart surface (`POST /agent/carts`, `GET /agent/carts/{cart_id}`, `POST /agent/carts/{cart_id}/items`, `POST /agent/carts/{cart_id}/items/remove`, `POST /agent/checkout`, plus `commerce.carts` / `commerce.cart_checkout` discovery keys), with contract assertions in `test_api_cart.py` (§13, §38).

## [0.1.0] - 2026-10-11 (Initial Scaffold)

### Added
- **Production CLI & Server Runner**:
  - `agentpay` CLI entrypoint (`agentpay serve`, `agentpay worker`, `agentpay health`, `agentpay migrate`, `agentpay version`).
  - Pure standard-library multi-threaded HTTP server (`agentpay.server.ThreadingHTTPServer`) with zero third-party web framework dependencies.
  - Full CORS pre-flight negotiation, security response headers (`X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`), socket draining on close, and optional SPA static file hosting for `apps/web/dist`.
  - Application factory (`create_app()`) supporting hermetic in-memory or SQLAlchemy 2.0 relational SQLite/PostgreSQL repositories with automated baseline demo data seeding.
- **Standalone Packages**:
  - `packages/sdk`: Standalone `agentpay-sdk` providing typed Python client (`from agentpay_sdk import AgentPayClient`) using pure standard library HTTP transport.
  - `packages/protocol-types`: Standalone `agentpay-protocol-types` re-exporting external commerce protocols (ACP, AP2, UAP, x402).
  - `packages/schemas`: Standalone `agentpay-schemas` providing canonical JSON schemas for `ActionRequest` and API error envelopes.
  - `packages/test-utils`: Standalone `agentpay-test-utils` offering in-process client doubles and test fixtures.
- **Live Socket Network E2E Integration Suite**:
  - `apps/api/tests/unit/test_live_server_e2e.py` covering live TCP socket binding, `/api/v1/health`, `/api/v1/openapi.json`, `/api/v1/metrics`, CORS preflight, Python SDK catalog discovery, autonomous purchase execution, human approval threshold gating, emergency pause 503 fail-closed enforcement, and HMAC-SHA256 signed payment webhooks.
- **Dedicated Approved Execution Endpoint**:
  - Added `POST /api/v1/approvals/{id}/execute` endpoint and `approval_id` mapping on `POST /api/v1/actions` and `POST /agent/actions` (B-API-02).
- **Supply Chain & Provenance**:
  - `scripts/generate_sbom.py`: CycloneDX 1.5 JSON SBOM and SLSA 1.2 build provenance attestation CLI with self-verification (`--verify`).
  - `scripts/verify_audit_chain.py`: Command-line verifier for SHA-256 chained audit ledgers.
- **Onboarding & Operations Documentation**:
  - `docs/onboarding/quickstart.md`: 5-minute zero-to-production quickstart guide covering setup, live server launch, outbox worker, Python SDK, human approval, and emergency kill switch operations.
  - `docs/onboarding/developer.md`: Complete developer onboarding guide.

### Changed
- Expanded verified test suite to **748 passing tests** (0 failed, 0 skipped).
- Expanded strict `mypy` type checking across all packages: `apps/api/src`, `apps/api/tests`, `apps/worker/src`, `infrastructure`, `scripts` (167 source files clean).
- Clean code formatting across all 175 source files (`ruff format --check .` and `ruff check .`).
- Updated package version to `0.1.0` in `pyproject.toml` and registered console scripts.
- Added database persistence artifacts (`*.db`, `*.sqlite`, `*.sqlite3`) to `.gitignore`.

### Fixed
- **B-REF-01 (CRITICAL)**: Hardened refund validation across `MockPaymentProvider`, `StripePaymentProvider`, and `RazorpayPaymentProvider` enforcing positive minor units, currency equality, refundable state validation (`CAPTURED` or `PARTIALLY_REFUNDED`), and cumulative refund balance limits. Correctly transitions payment state to `PARTIALLY_REFUNDED` vs `REFUNDED`.
- **B-IDEM-01 (HIGH)**: Re-ordered `PurchaseOrchestrator.execute_approved_purchase` to evaluate the idempotency store before consuming single-use approval tokens, enabling transparent network retries without raising `ApprovalAlreadyConsumedError`.
- **B-IDEM-02 (MEDIUM)**: Added currency verification in `PurchaseOrchestrator` idempotency conflict checks and stored currency code in `IdempotencyRecord.result_data`, preventing cross-currency replay bugs.
- **B-AUTH-02 (CRITICAL)**: Validated agent active status, expiration timestamp, and category permissions in `execute_approved_purchase`.
- **B-DRIFT-01 (HIGH)**: Re-verified live merchant status, catalog pricing drift, inventory availability, and evidence conflicts prior to executing approved purchases.
- **B-REC-01 (MEDIUM)**: Replaced private attribute sniffing in `PaymentReconciler` with formal `find_by_payment_attempt` port protocol method implemented on all order repositories.
- **B-API-01 (MEDIUM)**: Validated JSON request body type on mutating endpoints, returning HTTP 422 `INVALID_REQUEST_BODY` for non-dict payloads instead of raising unhandled `AttributeError`.
- **B-OUT-01 (LOW)**: Implemented atomic distributed outbox worker claiming, 60s lease timeouts, dead-worker lease recovery, and exponential backoff retry scheduling.
- **B-WH-01..04**: Fixed webhook HMAC validation over raw bytes, ±300s timestamp freshness window, explicit tenant resolution, and per-event replay deduplication.
- **B-PAUSE-01**: Enforced scoped tenant-level emergency pause controls.
- **B-RED-01**: Hardened case-insensitive audit redaction across all sensitive PCI/PII field variants.

### Security
- Empirically verified defense against all 14 mandatory attack vectors defined in Blueprint §177.
- Enforced strict least-privilege API client requiring explicit caller personas or bearer tokens, failing closed on unauthenticated or unconfigured requests.
- Enforced HMAC-SHA256 cryptographic webhook verification with timestamp tolerance window and replay locking.
- Guaranteed deterministic policy engine supremacy: AI models and LLM/JEV outputs sit strictly below the authorization boundary.
