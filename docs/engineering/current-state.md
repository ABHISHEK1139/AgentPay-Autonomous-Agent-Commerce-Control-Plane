# Current State

> **Evidence refresh:** 2026-11-25 (Milestone G4). Counts and status below reflect commands
> actually run in this workspace, not historical README claims.

Verified on this machine (Windows, PowerShell 5.1) with Python 3.12.10, Node v24.14.0, npm 11.9.0, uv 0.12.22,
ruff 0.16.10, mypy 2.4.0, pytest 9.1.1, hypothesis 6.168.5.

## What exists

| Component | State | Scope & Verification |
| --- | --- | --- |
| `pyproject.toml`, `uv.lock` | locked | Dependencies locked (including `sqlalchemy>=2.0.0`, `pyjwt[crypto]`), zero forbidden imports in domain |
| Monorepo layout (§9) | verified | `apps/api`, `apps/web`, `apps/worker`, `packages/*`, `scripts/`, `security/`, `tests/`, `docs/*`. |
| Version Control | active | Git initialized, provenance tracked |
| Domain: `Money` & ISO 4217 `currencies` | implemented | 57 ISO 4217 registry codes aligned with SIX Amendment 180 (`BGN` removed; `XTS` documented test-only exception `ESC-07`; 121 unsupported active codes documented in `gap-register.md`), integer decimal parsing (`from_decimal`), rational `ExchangeRate` (§122, §123, TD-002 resolved) |
| Domain: `ActionRequest` | implemented | Canonical lifecycle abstraction (§6, §7) |
| Domain: `Identity & Tenancy` | implemented | Tenant, User, Agent, AgentPermissions, Credential, TokenClaims, `JwtTokenValidator` (JWKS via SSRF filter, `RS256`/`PS256`/`ES256`/`EdDSA` allowlist, RFC 9449 DPoP with `dpop_proof_jtis`, 900s production agent lifetime cap), cross-replica revocation <= 5s, >= 128-bit dev API keys (§14, §15, §16, §49) |
| Domain: `Commerce & Evidence` | implemented | Merchant, Product, Variant, Inventory, Conflict Detector, persisted catalog evidence snapshots via `EvidenceRepository`, Open Prices catalog loader (`open_data_loader.py` + `synthetic_open_prices.json`, §30, §32) |
| Domain: `Cart` | implemented | `Cart`, `CartItem`, `CartStatus` single-merchant aggregate (ADR-0006); merge/remove/lifecycle invariants; atomic DB-level checkout claims (`CartRepository.claim_for_checkout`); pure domain (no imports beyond `errors`) |
| Domain: `Decision & Approval` | implemented | `JEVDecisionEngine` + `combine_with_advisory` deterministic policy priority (§2, §18, §29, §118), 9-field `ApprovalBinding` (ADR-0007), single-use atomic consumption (§20) |
| Domain: `Payments & Orders` | implemented | PaymentAttempt, Order (with persisted `cancellation_reason`), Idempotency, Saga compensation (§39, §41, §42) |
| Domain: `Audit Ledger` | implemented | SHA-256 hash chaining (`scripts/verify_audit_chain.py`), recursive sensitive field redaction (§29, §45) |
| Domain: `Safety & Protection` | implemented | Loop tracker, tool call budget, financial safety budget, `SqlAlchemyRateLimiter` (Migration `0009`) + in-memory `RateLimiter`, DB-backed emergency pause with 1s TTL and fail-closed shared-store outage handling (§52, §62, §64, §65) |
| Domain: `Tool Registry` | implemented | Fixed tool registry, ToolSpec/ToolDefinition, capability gating, risk classification; implemented tools execute against real data and unbuilt ones fail closed with `TOOL_EXECUTION_UNAVAILABLE` (§26, §27) |
| Domain: `Outbox & SecurityEvent` | implemented | `OutboxEvent` transactional lifecycle (§106), `SecurityEvent` abuse detection models, `ClientIpResolver` trusted proxy boundary (ADR-0009, §62, §63) |
| Application Layer | implemented | `AgentAuthorizationService`, `ApprovalService`, `PaymentReconciler`, `PurchaseOrchestrator`, `EventBus`, `AbuseDetector` |
| Resilience & SSRF Filter | implemented | `CircuitBreaker` (3-state machine), `RetryPolicy` (financial non-retryability), Outbound SSRF validator + `open_pinned_connection` (§60, §102, §103) |
| AI Model Gateway & Evaluation | implemented | `ModelGateway` with persistent thread pool (`F-24`), `TokenBudgetTracker`, fail-closed fallback, `corpus_v1.json` prompt-injection corpus (hash-only audit `F-25`), and versioned evaluation dataset (`dataset_v1.json`, §23, §117) |
| Background Worker Runtime | implemented | `OutboxDispatcher`, `BackgroundWorker` single-tick and loop execution with exponential backoff & max-retry quarantine in `apps/worker` and `apps/api/workers` (§104, §106) |
| Observability Subsystem | implemented | Zero-dependency OpenTelemetry-aligned `Tracer` (2,048-span ring buffer, W3C `trace_context.py`), `Meter`, structured JSON logs (`json_log_formatter.py`), `redaction.py`, OTLP HTTP exporter (`otlp_export.py`), and `GET /api/v1/metrics` (§47) |
| Supply Chain & Provenance | implemented | CycloneDX 1.7 JSON SBOM (59 components) & SLSA v1.2 Build Track provenance CLI generator (`scripts/generate_sbom.py --verify`), `.github/workflows/release.yml`, CI gitleaks / `pip-audit` / Trivy / CodeQL (§57, §130) |
| Protocol Adapters | implemented | ACP (`2026-04-17` checkout sessions), AP2 (`v0.2` PyJWT `ES256`/`ES384` mandate verification against per-tenant `AGENTPAY_AP2_TRUST_ANCHORS` per `BUG-06 Option A`), x402 (`v2` header codec + SSRF-pinned facilitator + fail-closed empty asset map `ESC-05`), UAP (`experimental internal format` `ESC-06`) mapping to canonical `ActionRequest` (§107, §108) |
| Developer SDK | implemented | Thin typed Python client (`from agentpay import AgentPay`, §109) |
| Web Control Center | implemented | `apps/web/`: 10-step inspectable pipeline, live API client integration (§14, §21, §66, §67), fail-closed approval grant→execute round-trip (§66), kill switch UI (§67), ARIA accessibility & keyboard navigation (§121) |
| Ports & Adapters | implemented | Thread-safe in-memory repositories, `StripeTestModeProvider`, `RazorpaySandboxProvider`, `MockPaymentProvider`, `WebhookIngestionService` with raw-byte HMAC-SHA256 & replay locks, `JEVDecisionEngine`, `MockDecisionEngine` |
| Relational Persistence (§49) | implemented | SQLAlchemy 2.0 models and tenant-scoped repositories (`infrastructure/database/`), Alembic migrations `0001_initial_schema` … `0009_shared_state_and_protocol_sessions`, verified on SQLite and offline SQL DDL generation (opt-in PostgreSQL round-trip in `test_round_trip_with_data.py`) |
| HTTP API, Webhooks & Serving | implemented | `RouteTable` + complete OpenAPI 3.2.0 (`docs/api/openapi.json`), `AsgiServingApp` (concurrency limit 503, read timeout 408, graceful lifespan), `ReadinessService` (`GET /api/v1/ready` and `GET /ready`), `Dockerfile`, `agentpay migrate`, `FileMountSecretProvider`, agent cart & checkout endpoints, HMAC-SHA256 webhooks (`POST /api/v1/webhooks/{generic,razorpay,stripe}`), Kill switch (`POST /api/v1/emergency/pause`), least-privilege `ApiTestClient` |
| Operational Runbooks | implemented | All named runbooks in `docs/runbooks/` plus `docs/operations/production-serving.md` and `scripts/restore_drill.py` (§133) |
| Engineering Journal | implemented | `docs/engineering/experiments.md`, `gap-register.md`, `gap-closure-report.md` (§87) |
| Security Assurance | implemented | OWASP ASVS 5.0.0 verification matrix (`docs/security/asvs-5.0.0-mapping.md`, `security/asvs/{asvs-v4-mapping.md,verification.yaml,exceptions.md}`), `standards-matrix.md` (with ASI01–ASI10), `threat-model.md` (§53) |
| Live Opt-In Suite | implemented | `apps/api/tests/live/` (`test_razorpay_live.py`, `test_stripe_live.py`, `test_models_live.py`) gated on `AGENTPAY_RUN_LIVE=1` + live-credential abort guard (`test_property_38_live_credential_guard.py`) |
| Standalone Packages | implemented | `packages/sdk`, `packages/protocol-types`, `packages/schemas`, `packages/test-utils` per §9 |
| Architecture Boundary Guard | verified | 15 tests enforce domain & application purity (§10) with zero external imports |

Verified command results (2026-11-25, Milestone M2d):

```text
uv run ruff format --check .                                               393 files already formatted (exit 0)
uv run ruff check .                                                        All checks passed! (exit 0)
uv run ruff check --select S .                                             All checks passed! (exit 0)
uv run mypy                                                                Success: no issues found in 374 source files (exit 0)
uv run pytest                                                              1417 passed, 8 skipped in 50.19s (exit 0)
uv run pytest --hypothesis-show-statistics apps/api/tests/unit/properties    90 passed in 14.95s (exit 0)
node --test tests/web.test.mjs                                             9 passed, 0 failed in 261.72ms (exit 0)
uv run python scripts/test_api_live.py                                     27 passed, 0 failed (exit 0)
uv run python scripts/verify_audit_chain.py --help                         Verified working (exit 0)
uv run python scripts/generate_sbom.py --verify                             CycloneDX 1.7 SBOM (59 components) & SLSA 1.2 Build Provenance verified (exit 0)
uv run python tests/adversarial/stress_test_client_privilege.py             passed (exit 0)
uv run python tests/adversarial/stress_test_concurrency.py                  passed (exit 0)
uv run python tests/adversarial/stress_test_m1_tenant_isolation.py          4/4 passed (exit 0)
uv run python tests/adversarial/stress_test_m2_durable_webhooks.py          passed (exit 0)
uv run python tests/adversarial/stress_test_m2_saga_concurrency.py          8/8 passed (exit 0)
uv run python tests/adversarial/stress_test_m3_sandbox_config.py            104/104 checks passed (exit 0)
uv run python tests/adversarial/stress_test_m4_approval_binding.py          passed (exit 0)
uv run python tests/adversarial/stress_test_m4_challenger_edge_cases.py     passed (exit 0)
uv run python tests/adversarial/stress_test_m6_shared_operational_controls.py passed (exit 0)
uv run python tests/adversarial/stress_test_m7_auth_deployment_profile.py   5/5 passed (exit 0)
uv run python tests/adversarial/stress_test_m8_sandbox_e2e_reconciliation.py passed (exit 0)
uv run python tests/adversarial/stress_test_model_gateway_resilience.py     6/6 passed (exit 0)
uv run python tests/adversarial/stress_test_money.py                        passed (exit 0)
uv run python tests/adversarial/stress_test_protocols.py                    70/70 passed (exit 0)
uv run python tests/adversarial/stress_test_ssrf_resilience.py              9/9 passed (exit 0)
uv run python tests/adversarial/stress_test_webhook_crypto.py               54 probes passed (exit 0)
uv run python tests/adversarial/stress_test_webhooks.py                     passed (exit 0)
```

Note on Docker:
- All **17/17 adversarial scripts** in `Makefile`/`.github/workflows/ci.yml` pass (`exit 0`).
- Docker Desktop Linux Engine daemon was stopped on this host during verification (`docker info` exited 1: `failed to connect to the docker API at npipe:////./pipe/dockerDesktopLinuxEngine`), so live `docker build` and PostgreSQL container restore drills were not re-executed in this pass (`docker compose config --quiet` exited 0).

The skipped tests in the default `uv run pytest` run are explicitly opt-in checks:
1 contract skip (`test_payment_provider_contract.py:380` — `MockPaymentProvider` does not validate positive minor units),
6 live opt-in skips (`apps/api/tests/live/` when `AGENTPAY_RUN_LIVE=1` is unset), and
1 PostgreSQL opt-in skip (`test_round_trip_with_data.py` when `AGENTPAY_TEST_POSTGRES_URL` is unavailable).

## Environment constraints

- `make` and `just` are **installed via winget but not on the default PATH**; prepend
  `C:\Users\ak612\AppData\Local\Microsoft\WinGet\Packages\ezwinports.make_Microsoft.Winget.Source_8wekyb3d8bbwe\bin`
  and the `Casey.Just` package bin directory, or use the `uv run` / `node --test` commands directly.
  `Makefile` and `justfile` exist and delegate to the verified commands (TD-003 resolved).
- `psql` is **not installed**; use `docker exec` into a Postgres container for live PostgreSQL validation.
- The default domain, application, API, protocol adapter, chaos, contract, data, and security suites remain hermetic with zero outbound network calls.
- The project directory is named `platfrom` (one `a`). That is the intended path.
- Shell is PowerShell 5.1: no `&&`, no heredocs.
