# Known Limitations

Things a future engineer will otherwise discover the hard way.

## Operational & Environment Limitations

- **External Services Are Not Required by the Hermetic Test Suite**: The default `uv run pytest`
  suite and `node --test tests/web.test.mjs` run hermetically against thread-safe in-memory
  repository adapters, in-memory/file-backed SQLite (for SQLAlchemy 2.0 relational repositories,
  Alembic migrations `0001`–`0009`, and shared-state concurrency tests), and `MockPaymentProvider`.
  Opt-in live tests (`apps/api/tests/live/` and `AGENTPAY_TEST_POSTGRES_URL` in
  `test_round_trip_with_data.py`) remain skipped unless explicitly enabled. Postgres and Redis are
  declared in `docker-compose.yml` / `.env.example`; see `docs/engineering/current-state.md` for
  verified local results.
- **Task Runner Tools**: `make` and `just` are installed via winget but are **not on the default
  PATH**; prepend the winget package bin directories (see `docs/engineering/current-state.md`) or
  use the `uv run` / `node --test` commands directly. `Makefile` and `justfile` exist and delegate
  to the verified commands (TD-003 resolved).
- **Production Hosting, TLS & Secret Manager Selection (`ESC-01`, `ESC-02`)**: `AsgiServingApp`,
  `ReadinessService`, `Dockerfile`, and `FileMountSecretProvider` are implemented, while cloud
  platform/Kubernetes selection, DNS, reverse-proxy TLS certificate management (`ADR-0012`), and
  centralized KMS/Vault secret backend selection remain escalated operator decisions.

## Domain & Commerce Limitations

- **ISO 4217 Currency Registry (`TD-002` Resolved; `ESC-07`)**: `Money` enforces an explicit
  ISO 4217 exponent table (`domain/currencies.py`) synchronized with SIX Amendment 180
  (`BGN` withdrawn -> 57 supported codes across 0/2/3/4 decimals; 121 unsupported active codes
  documented in `docs/engineering/gap-register.md`). `XTS` retains synthetic exponent `2` as an
  explicit test-only exception pending human decision under `ESC-07`.
- **Multi-Item Cart Checkout & Multi-Replica Exclusivity (Resolved — ADR-0006, ADR-0010)**:
  Single-merchant `Cart`, `CartRepository` (in-memory + SQLAlchemy migrations `0005`/`0009`),
  atomic DB-level checkout claims (`claim_for_checkout`), `SqlAlchemyRateLimiter`, and DB-backed
  emergency pause with fail-closed shared-store outage handling are implemented and tested under
  concurrent multi-instance contention (`test_property_18_checkout_exclusivity.py`).
- **Mock, Sandbox & Test-Mode Payment Providers (No Live Money, §151, `ESC-03`)**: In addition to
  `MockPaymentProvider`, `RazorpaySandboxProvider` and `StripeTestModeProvider` implement provider
  contracts, authoritative status queries, SAGA inventory rollback, raw-byte HMAC-SHA256 webhook
  verification, and durable webhook deduplication. Live-money credentials and production autonomous
  payments remain disabled by default (`§151`, `ESC-03`).
- **Protocol Adapter Boundaries (`ESC-05`, `ESC-06`, `BUG-06 Option A`)**: ACP (`2026-04-17`), AP2 (`v0.2` `Ap2MandateVerifier` using `PyJWT[crypto]` `ES256`/`ES384` against per-tenant `AGENTPAY_AP2_TRUST_ANCHORS`, rejecting `verify_signature=False` and body `public_key`),
  and x402 (`v2`) are `adapter prototype` implementations; UAP is an `experimental internal format`
  (`ESC-06`). Unmapped on-chain x402 assets fail closed with HTTP 422 `UNSUPPORTED_PAYMENT_ASSET`
  (`AGENTPAY_X402_ASSET_MAP={}`, `ESC-05`).
- **Open Prices Dataset Redistribution (`ESC-08`)**: Only the `open_data_loader.py` importer,
  download script, and 30-record synthetic fixture are committed; raw ODbL 1.0 Open Prices extracts
  are not committed to this Apache-2.0 repository (`ESC-08`).

## AI & Intelligence Boundaries

- **Advisory AI Integration Evidence (`ESC-04`)**: Hermetic tests use `MockDecisionEngine` and
  mocked HTTP transports for `JEVDecisionEngine` (`test_decision_engine_contract.py`,
  `test_property_02_decision_engine_failures.py`). Live external JEV production access remains
  escalated (`ESC-04`). Opt-in live model evaluation lives in `apps/api/tests/live/test_models_live.py`.
- **Control Center Live Reads and Identity**: Live mutations fail loudly on network/HTTP errors,
  while several read methods retain explicitly labeled local fallback data when the API cannot be
  reached. The Control Center (`apps/web/`) has no operator OIDC sign-in UI flow; authenticated
  backend endpoints support OIDC/OAuth 2.0 JWT (`JwtTokenValidator` + DPoP RFC 9449 + 900s agent
  cap), with local/dev API keys gated in production by `AGENTPAY_ALLOW_API_KEYS_IN_PRODUCTION`.
- **Deterministic Policy Priority (§2.2, §134)**: `combine_with_advisory` strictly prevents any
  model recommendation from loosening deterministic policy thresholds (`test_property_01_advisory_combination.py`).

## Security, Scanning & Technical Debt

- **CI Scanning & Supply Chain Coverage (`TD-004` Resolved)**: CI runs `gitleaks`, `pip-audit`
  (`scripts/dependency_audit.py`), `Trivy`, and `CodeQL`, alongside CycloneDX 1.7 SBOM (59
  components) and SLSA v1.2 Build Track provenance (`scripts/generate_sbom.py --verify`). SLSA
  Source Track remains a tracked gap (`designed for` only).
- **External Programmes & Assessment (`ESC-09`)**: No external penetration test, QSA PCI DSS
  audit, formal protocol conformance programme, card-network agent enrolment (Visa TAP /
  Mastercard Agent Pay), or external certification has been performed (`ESC-09`).
- **Modularization Debt (`TD-006` Open)**: `apps/api/src/agentpay/api/app.py` and
  `apps/api/src/agentpay/application/use_cases/purchase_flow.py` remain oversized, and duplicate
  worker (`apps/api/.../workers` vs `apps/worker/agentpay_worker`) and SDK (`apps/api/.../client.py`
  vs `packages/sdk`) copies remain structurally separate pending mechanical extraction (`TD-006`).
- **ASVS 5.0.0 Mapping Reconciled**: All 17 ASVS 5.0.0 chapters are mapped and verified against
  local automated tests in `docs/security/asvs-5.0.0-mapping.md`, `security/asvs/verification.yaml`,
  and `security/asvs/exceptions.md`.

## Blueprint Status Matrix

| § | Requirement | Status |
| --- | --- | --- |
| 14, 15 | Standards-based OIDC/JWT + DPoP auth & short-lived agent tokens | **Implemented** — `JwtTokenValidator` (JWKS + SSRF filter + `RS256`/`PS256`/`ES256`/`EdDSA`), RFC 9449 DPoP (`dpop_proof_jtis`), 900s agent cap, 5s revocation |
| 23 | Model gateway: timeout, retry, fallback, token budget, injection corpus | **Implemented** — `ModelGateway` with persistent pool (`F-24`), hash-only injection audit (`F-25`), `corpus_v1.json`, `JEVDecisionEngine` + `combine_with_advisory` |
| 47 | Observability: OpenTelemetry traces, metrics, redaction, OTLP | **Implemented** — `Tracer` (2,048 ring buffer), W3C `trace_context.py`, `Meter`, `redaction.py`, JSON logs, `otlp_export.py`, `GET /api/v1/metrics` |
| 49 | PostgreSQL persistence, shared state, migrations | **Implemented** — SQLAlchemy 2.0 models, Alembic `0001`–`0009` (`SqlAlchemyRateLimiter`, DB emergency pause, cart checkout claims, webhook replay table) |
| 53 | OWASP ASVS 5.0.0 mapping & verification index | **Implemented** — `docs/security/asvs-5.0.0-mapping.md`, `security/asvs/{verification.yaml,exceptions.md,asvs-v4-mapping.md}` |
| 60 | SSRF protection (scheme/host allowlists, DNS rebinding pin) | **Implemented** — `security/ssrf.py` + `open_pinned_connection` across JWKS, JEV, x402, webhooks |
| 61 | Payment webhooks with raw-byte HMAC, replay protection, tenant mapping | **Implemented** — `WebhookIngestionService`, `WebhookTenantResolver`, `ProviderTransactionMapping`, durable replay DB table + `BoundedRecentKeys` |
| 62, 63 | Abuse detection, trusted proxy IP resolution | **Implemented** — `AbuseDetector`, `ClientIpResolver` (ADR-0009), `SYSTEM` tenant attribution for failed auth |
| 107, 108 | Protocol adapters (ACP, AP2, x402, UAP) | **Implemented** — ACP `2026-04-17` sessions, AP2 `v0.2` SD-JWT mandates, x402 `v2` codec/facilitator, UAP internal format (`ESC-05`, `ESC-06`) |
| 121 | Accessibility: keyboard navigation, ARIA roles, screen-reader support | **Implemented** — ARIA dialog roles, live regions, tablist/tabs/tabpanel bindings, keyboard Escape dismissal (`apps/web/src`, `tests/web.test.mjs`) |
| 130, 57 | SBOM generation, build provenance, SLSA Build Track | **Implemented** — `scripts/generate_sbom.py` CycloneDX 1.7 SBOM (59 components) + SLSA v1.2 Build Track provenance |

### Test Client Privilege Model

`ApiTestClient.request()` defaults to `auth=True` with **least-privilege `UserRole.BUYER`**. Administrative
endpoints reject default `ApiTestClient` requests with `403 UNAUTHORIZED_OPERATOR` unless invoked via
`.as_admin()`. Unauthenticated checks use `.as_unauthenticated()` or `auth=False`.

## Can this platform move real money yet?

**No.** What exists is verified domain logic, OIDC/JWT + DPoP authentication, HMAC-verified webhook
ingestion, SQLAlchemy 2.0 relational repositories and migrations `0001`–`0009`, OpenAPI 3.2.0
contracts, and sandbox/test-mode adapters (`RazorpaySandboxProvider`, `StripeTestModeProvider`).
Cleared-for-live-money prerequisites remain escalated (`ESC-01`–`ESC-09`): production hosting/HA
PostgreSQL, centralized secret manager/KMS, authorized live merchant credentials (§151 default
review), external penetration testing, QSA/legal sign-off, and DR drills against production-like
infrastructure.
