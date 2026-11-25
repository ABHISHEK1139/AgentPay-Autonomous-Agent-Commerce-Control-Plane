# Security Policy

## Current Posture

AgentPay implements a defense-in-depth security model designed specifically for autonomous agent transactions:

- **AI Sits Below the Authorization Boundary (§2, §18, §134)**: LLMs and advisory engines (JEV) can never alter permissions, spending limits, policy rules, or credentials. Deterministic policy engines retain exclusive execution authority.
- **Fail-Closed Financial Guards (§2.4)**: Whenever uncertainty affects pricing, identity, balance, inventory, or policy, execution halts immediately and fails closed.
- **9-Field Bound Approvals (§20, ADR-0007)**: Human approvals are cryptographically bound to 9 exact action parameters: action ID, amount, currency, merchant ID, resource, action version, principal, tenant, and agent identity (`agent_id`). Single-use atomic consumption prevents replay attacks.
- **Section 177 Adversarial Threat Harness**: 14 mandatory attack vectors (prompt injection, SSRF, replay, concurrency race, budget bypass, token forgery, parameter tampering, etc.) are verified across automated stress tests and 17 standalone adversarial scripts.
- **OIDC/JWT & DPoP Authentication (ADR-0010, §14)**: External OIDC/OAuth 2.0 JWT validation (`JwtTokenValidator` via `PyJWT[crypto]`, SSRF-filtered JWKS, `RS256`/`PS256`/`ES256`/`EdDSA` allowlist), RFC 9449 DPoP sender-constrained proofs (`dpop_proof_jtis` replay table), and `<= 900s` production agent token lifetimes; API keys are local/development-only unless explicitly opted in.
- **HMAC-SHA256 Webhook Signatures (ADR-0008)**: Raw request bytes are verified against isolated per-provider rotating secrets with provider-specific timestamp bounds (Razorpay 86,400s/300s `created_at`, Stripe 300s/30s `t=`, generic 300s `timestamp.raw_body`), durable DB-backed `provider_webhook_events` deduplication (`0008_webhook_replay_identity`) paired with bounded L1 `BoundedRecentKeys` (`200 DUPLICATE`, `202 QUARANTINED`), and strict `ProviderTransactionMapping` tenant attribution.
- **Zero Raw Payment Data (§40)**: AgentPay never handles or stores card numbers or CVV.

*Note: While tested against local automated verification suites, OWASP ASVS 5.0.0 (`docs/security/asvs-5.0.0-mapping.md`), and the Section 177 threat harness, AgentPay has not undergone an external third-party SOC 2, PCI DSS, or penetration test (`ESC-09`). See [`docs/security/standards-matrix.md`](docs/security/standards-matrix.md) and [`docs/engineering/gap-closure-report.md`](docs/engineering/gap-closure-report.md) for current alignment mappings (note [`docs/security/autonomous-audit-report.md`](docs/security/autonomous-audit-report.md) is a historical 2026-10-11 snapshot).*

## Reporting Vulnerabilities

We take security vulnerabilities seriously. Please report suspected vulnerabilities privately:

1. **Email**: Send detailed vulnerability disclosures to `security@agentpay.local` (or the repository maintainers directly).
2. **Details**: Include affected components, complete reproduction steps, proof-of-concept payloads, and potential impact.
3. **Coordinated Disclosure**: Do not open public GitHub issues or discussions for unpatched security vulnerabilities. We will acknowledge receipt within 48 hours and coordinate remediation.

## Non-Negotiable Invariants for Contributors

- **Zero Hardcoded Secrets**: Never commit API keys, private certificates, webhook secrets, or customer data. Always use `.env.example` to document environment variable names (§58).
- **No Weakened Assertions**: Never disable authentication, bypass tenant checks, or weaken assertions to make tests pass (§78, §135).
- **Tenant Scope Isolation**: Every data access method must accept and enforce explicit `tenant_id` boundaries (§49–§51).
- **Idempotent Financial Operations**: Payments, refunds, and order state mutations must be idempotent and guarded by payload conflict detection (§42).
