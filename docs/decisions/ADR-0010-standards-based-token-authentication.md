# ADR-0010: Standards-Based Token Authentication for Humans and Agents

## Status

Accepted (2026-11-25, confirmed via Sentinel). Originally proposed under spec `production-readiness-gap-closure` (task 2.3, Requirements 1.6 and 12.1). Implemented and verified via `JwtTokenValidator`, RFC 9449 DPoP verification (`dpop_proof_jtis`), and production API-key gating (`apps/api/src/agentpay/security/tokens/`).

## Context

Blueprint §14 requires OIDC/OAuth-based identity, short-lived tokens, explicit audience, tenant
binding, replay protection, revocation, and the RFC 9700 practices, including sender-constrained
tokens where appropriate. It also says: do not create a custom authentication protocol.

Current state (finding F-10 of the spec), from code reading:

- `AgentPayApiApp._authenticate_request` (`apps/api/src/agentpay/api/app.py`, ~624–734) accepts
  `Authorization: Bearer <secret>`, `Authorization: ApiKey <secret>`, or `X-API-Key: <secret>`.
  Both `Authorization` schemes strip the same 7-character prefix and feed one lookup, so a
  "bearer token" and an "API key" are the same kind of opaque secret. The stored
  `CredentialType` (`BEARER_TOKEN` or `API_KEY`) does not change how a secret is checked.
- The secret is hashed with unsalted SHA-256 (`Credential.hash_secret`,
  `apps/api/src/agentpay/domain/identity.py`, ~595), looked up by hash
  (`get_by_secret_hash`, which is a global lookup, not tenant-scoped, because the tenant is not
  known yet), re-verified with `hmac.compare_digest` (`Credential.verify_secret`, ~574–585), and
  then checked for revoked, expired, and inactive status. Every failure returns 401
  `UNAUTHENTICATED` and records an auth failure with the `AbuseDetector`.
- The credentials created by `seed_initial_demo_data` (`apps/api/src/agentpay/api/factory.py`,
  ~249–296, run only when `seed_demo_data` is set) are fixed literal strings, for example
  `test_bearer_admin_token`, with expiry in 2099. The `ApiTestClient` helpers in `app.py`
  (~4040, ~4087) build secrets from 8 or 12 hex characters of a UUID4, which is 32 or 48 bits.
  Neither path meets the 128-bit floor of Requirement 12.8.
- There is no signed-token validation. No issuer, audience, token lifetime, or sender constraint is
  checked, because none exists. The service descriptor in `app.py` (~2246) advertises the schemes
  `Bearer` and `ApiKey`.
- `docs/threat-model/threat-model.md` (actor table, line 38) says approvers are verified "via
  cryptographically signed JWT". The code does not do this, so the threat model currently
  describes a control that is absent.

Requirement 12.1 asks for an ADR that selects the token format, the validation library, and the
sender-constraint mechanism. This is an authorization-model change, which §82 also gates behind an
ADR.

## Problem

How should AgentPay, acting only as an OAuth 2.0 resource server, validate human and agent access
tokens from an external authorization server, so that:

1. a forged, mis-addressed, expired, or replayed token is rejected,
2. a stolen agent token is of limited use to the thief,
3. no token claim can widen an agent's stored permissions or limits (§2.1, §15, §0.4), and
4. the existing opaque API keys keep working for local development without becoming a production
   back door?

## Options Considered

### Token format

1. **Signed JWT access tokens (JWS), validated locally against the issuer's JWKS.** *Selected.*
   Validation needs no network call per request. The JWT profile for access tokens (RFC 9068) and
   the JWT best current practices (RFC 8725) give a standard claim set and validation rules.
2. **Opaque tokens validated by token introspection (RFC 7662).** *Rejected for now.* Revocation
   takes effect immediately, but every request makes a network call to the authorization server,
   which then becomes a hard dependency of every financial request. Agent-status revocation is
   handled separately (see Decision 6), so the main benefit is small.
3. **Keep the current opaque hashed secrets everywhere.** *Rejected.* Long-lived bearer secrets with
   no audience or sender constraint are the gap §14 and F-10 describe.

### Validation library

1. **PyJWT with the `cryptography` extra (`PyJWT[crypto]`).** *Selected.* MIT licence, widely
   used, focused on JWS/JWT, requires an explicit `algorithms` list on decode, and has an active
   advisory process (see Advisory Re-check). It does not implement DPoP, so DPoP checks are written
   on top of it.
2. **joserfc.** Broader JOSE coverage (JWE, JWK sets). Not selected because AgentPay only needs JWS
   verification, and a smaller feature surface is easier to review. Not ruled out; see Revisit When.
3. **Authlib.** A full OAuth client and server framework. Not selected because a resource server
   needs only token validation, and the rest of the framework would be dependency surface with no
   use.
4. **python-jose.** *Rejected.* See Advisory Re-check: an algorithm-confusion advisory
   (CVE-2024-33663, critical in the GitHub Advisory Database), a JWE decompression-bomb advisory
   (CVE-2024-33664), and an open public report that the 2024 fix is incomplete.

### Sender constraint

1. **DPoP (RFC 9449).** *Selected.* Works at the application layer, so it survives the
   TLS-terminating reverse proxy chosen in ADR-0012. Proofs are JWS objects, so they reuse the same
   library and algorithm allowlist.
2. **Mutual-TLS certificate-bound tokens (RFC 8705).** *Rejected for now.* TLS terminates at the
   reverse proxy (ADR-0012), so the client certificate would have to be forwarded in a header and
   that header trusted, which adds a second proxy-trust rule next to ADR-0009. It also requires
   client certificate provisioning for every agent.
3. **No sender constraint.** Kept as the default only until the authorization server in use is
   confirmed to issue DPoP-bound tokens (see Open Questions).

## Decision

### 1. Token format and required claims

- AgentPay accepts JWS-signed JWT access tokens issued by configured external issuers. AgentPay
  does not issue access tokens.
- Each issuer is configured with its issuer identifier (`AGENTPAY_TOKEN_ISSUER`), its `jwks_uri`,
  and the AgentPay API audience (`AGENTPAY_TOKEN_AUDIENCE`). OIDC discovery is not used in the
  first version; the `jwks_uri` is configured explicitly, which keeps the outbound fetch target
  fixed.
- Required claims: `iss` (exact match), `aud` (must include the configured audience), `exp`,
  `sub`, and the tenant claim (name configurable, default `tenant_id`). `nbf` and `iat` are
  verified when present. Clock leeway is 30 seconds.
- A token whose JOSE `typ` is `dpop+jwt` is rejected as an access token, so a DPoP proof can never
  be presented as a token. Where the issuer emits `typ: at+jwt` (RFC 9068), the validator can be
  configured to require it.
- Every rejection returns HTTP 401 with error code `UNAUTHENTICATED` and a generic message. The
  specific reason goes to the audit and security-event records, not to the caller (§13).

### 2. Library and algorithm allowlist

- Runtime dependency: `PyJWT[crypto]`, minimum version **2.14.0**, because every PyJWT advisory
  listed below is fixed first in 2.14.0. PyPI listed **2.15.1** as the latest release when this
  ADR was written. The exact pin, owner, and update strategy are recorded in ADR-0018.
- Default allowlist: `RS256`, `PS256`, `ES256`, `EdDSA`. The allowlist is configuration, and the
  `Config_Validator` rejects any allowlist that contains `none` or that mixes an `HS*` algorithm
  with an asymmetric one. This ADR does not enable HMAC-signed access tokens at all.
- Validation order: read the header without trusting it (`jwt.get_unverified_header`), reject an
  `alg` outside the allowlist, select the key by `kid`, then call `jwt.decode` with the allowlist,
  `audience`, `issuer`, `leeway`, and `options={"require": [...]}`.
- The key passed to `jwt.decode` is always a parsed key object built from AgentPay's own JWKS
  cache. Raw JWK or JWKS JSON is never passed as `key=`. Each recent PyJWT algorithm-confusion
  advisory requires mixed symmetric and asymmetric algorithms in one verification path, raw JSON as
  the key, or both. This ADR excludes both by construction.
- JWKS entries are filtered before use: `kty: oct` keys are discarded, keys whose `use` is not
  `sig` are discarded, and a key whose declared `alg` differs from the token's `alg` is not used.
  The key type must match the algorithm family (RSA for `RS*`/`PS*`, EC P-256 for `ES256`, OKP
  Ed25519 for `EdDSA`).

### 3. JWKS retrieval through the SSRF filter

- AgentPay fetches the JWKS itself, through `OutboundUrlValidator`
  (`apps/api/src/agentpay/security/ssrf.py`): HTTPS only, the issuer's host on the allowlist,
  private networks blocked, redirects not followed, a fetch timeout, and a response-size cap (§60).
- PyJWT's `PyJWKClient` is not used. It makes its own HTTP requests outside the SSRF filter, and two
  2026 advisories against it (redirect following, and unknown-`kid` fetch amplification) show why
  outbound fetching belongs in one reviewed place. Both are fixed in PyJWT 2.14.0.
- Cache rules: the key set is cached for 5 minutes. An unknown `kid` triggers at most one refetch
  per minute per issuer. A failed fetch keeps the last good key set. If no key set has ever loaded,
  every token from that issuer is rejected (fail closed, §2.4).

### 4. DPoP sender constraint (RFC 9449)

- A token with a `cnf.jkt` claim always requires a valid DPoP proof and the `DPoP` authorization
  scheme. A DPoP-bound token presented under `Bearer` is rejected. RFC 9449 §7.2 requires this of
  any resource server that accepts both schemes, to prevent downgrading a DPoP-bound token to
  plain bearer use.
- When `AGENTPAY_REQUIRE_DPOP=true`, tokens without `cnf.jkt` are rejected.
- Proof checks, all of which must pass: `typ` is `dpop+jwt`; `alg` is in the same asymmetric
  allowlist; the `jwk` header is a public key with no private members; the signature verifies with
  that `jwk`; the RFC 7638 SHA-256 thumbprint of the `jwk` equals `cnf.jkt`; `htm` equals the
  request method; `htu` equals the request URI without query and fragment; `iat` is within ±60
  seconds of server time; `ath` equals the base64url SHA-256 of the access token.
- `htu` is compared against the public URI the client used, built from a configured public base
  URL (`AGENTPAY_PUBLIC_BASE_URL`), and never from forwarded headers. ADR-0009 remains the only
  proxy-header trust rule.
- Replay: after every other check passes, the proof's `jti` is inserted into the shared
  `dpop_proof_jtis` table with `tenant_id` and `expires_at = iat + 120 s`, unique on
  `(tenant_id, jti)`. A duplicate insert rejects the proof. The insert happens last so an
  unauthenticated caller cannot fill the table. The table lives in PostgreSQL per ADR-0011, so
  replay protection holds across replicas. A worker deletes expired rows.
- Server-issued DPoP nonces (RFC 9449 §8 and §9) are not used in the first version.

### 5. Token lifetime

- In `production`, an agent token whose remaining lifetime (`exp - now`) exceeds
  `AGENTPAY_MAX_AGENT_TOKEN_LIFETIME_SECONDS` (default 900) is rejected (Requirement 12.6).
  Outside `production`, lifetime alone does not cause rejection.

### 6. Identity mapping and revocation

- The validator returns a `ValidatedPrincipal` (issuer, subject, tenant, agent, principal, scopes,
  expiry, `cnf.jkt`). Claim names for agent and principal are per-issuer configuration, defaulting
  to `agent_id` and `principal_id`, with `sub` as the principal for human tokens.
- The `Request_Authenticator` loads the stored agent by `(tenant_id, agent_id)` and rejects the
  request if the agent is missing or is `REVOKED`, `SUSPENDED`, `QUARANTINED`, or `EXPIRED`. The
  status lookup is cached for at most 2 seconds, inside the 5-second propagation bound of
  Requirement 12.10, so a revoked agent is refused even while its token is unexpired.
- Effective scopes are the **intersection** of the token's `scope` claim and the stored agent's
  capabilities. A token can narrow an agent's authority but never widen it. Spending limits,
  policy, and approval rules come only from stored records and the deterministic policy engine
  (§2.1, §18).
- Identity fields in request bodies (`tenant_id`, `agent_id`, `principal_id`) that differ from the
  validated principal are rejected with 403 `IDENTITY_MISMATCH` (Requirement 12.7).

### 7. Opaque API keys

- API keys remain available in `local` and `development`.
- In `sandbox` and `production`, the `Config_Validator` raises `ConfigValidationError` at startup if
  API-key authentication is enabled, unless `AGENTPAY_ALLOW_API_KEYS_IN_PRODUCTION=true`
  (Requirement 12.9). The flag name says "production", but it governs both non-development
  environments, so one explicit switch covers every deployed environment.
- Issued keys carry at least 128 bits of randomness (Requirement 12.8). The generator is
  `secrets.token_urlsafe(32)` (256 bits). Code reading shows the seed data uses fixed literal
  strings and the test-client helpers use 32 or 48 bits (see Context), so the task implementing
  Requirement 12.8 must replace both. The seeded admin token is commented as matching the web
  control center's default, so replacing it also changes how the web app gets its token (see
  Open Questions).
- Stored form stays a SHA-256 hash with re-verification, as today.

## Advisory Re-check

The design document asked for the python-jose claim to be re-checked against the advisory database
before it is cited. Results, from the sources listed at the end:

- **CVE-2024-33663 is confirmed.** OSV and the GitHub Advisory Database record it as
  GHSA-6c5p-j8vq-pqhj (also PYSEC-2024-232), published 26 April 2024: python-jose through 3.3.0
  has algorithm confusion with OpenSSH ECDSA keys and other key formats (CWE-327). The
  GitHub-reviewed severity is critical. The affected range ends at 3.4.0, the first fixed
  version. The design document's citation of CVE-2024-33663 is accurate. Its plural
  "algorithm-confusion advisories" is not: the other 2024 advisory, below, is a decompression
  bomb.
- **CVE-2024-33664 is confirmed** in OSV: python-jose through 3.3.0 can be driven to resource
  exhaustion by a crafted, highly compressed JWE token.
- **Possible incomplete fix, not confirmed.** Public issue #414 on the python-jose repository,
  opened 6 July 2026 and still open at the re-check, reports that the CVE-2024-33663 guard
  recognises only PEM and OpenSSH key formats, so a DER-encoded public key still passes as an
  HMAC secret, and says this was reproduced on 3.5.0. The issue says an emailed report got no
  response. This is a third-party report, not an advisory, and it was not reproduced for this
  ADR. It is cited only as a maintenance concern.

PyJWT's own advisory history was also checked, because the selected library must not be assumed
clean. PyPI lists **2.15.1** as the current release, MIT-licensed, with the `crypto` extra
requiring `cryptography>=3.4.0`.

- CVE-2026-102272 (GHSA-r6x4-923q-g947, "BOM bypass"): in 2.13.0, a public JWK prefixed with a
  UTF-8 byte-order mark could be accepted as an HMAC secret in a mixed-algorithm verification path.
  Fixed in 2.14.0.
- CVE-2026-102267 (GHSA-9v7f-9g4p-ffgj): `PyJWKClient` followed redirects when fetching a JWKS.
  Fixed in 2.14.0.
- CVE-2026-101917 (GHSA-2gx3-rcp4-g85q): `PyJWKClient` still re-fetched the JWKS on every unknown
  `kid`. Fixed in 2.14.0 with a refresh cooldown.
- CVE-2026-102273 (GHSA-w2cx-738m-mc7w): in 2.13.0, public JWKs wrapped in a JWKS object, an
  array, or another container could be accepted as HMAC secrets in mixed-algorithm
  configurations. An earlier draft of this ADR could not confirm the patched version. OSV now
  records 2.14.0 as the fix, and the maintainer update says 2.14.0 is the first release with it.
- GHSA-pxh4-856f-4h89 (no CVE alias in OSV): through 2.13.0, an `oct` JWK with an empty `k`
  produced an empty HMAC key that `PyJWK`/`PyJWKSet`/`PyJWKClient` verification accepted, so any
  token signed with an empty key verified. OSV, GitHub-reviewed on 22 October 2026, records 2.14.0
  as the fix.
- PyPI's JSON metadata for PyJWT 2.15.1 reported an empty `vulnerabilities` list at the time of
  writing. That is a snapshot from PyPI's feed, not a security assessment.

Every PyJWT advisory above needs at least one of: HMAC and asymmetric algorithms in the same
allowlist, raw JWK/JWKS JSON passed as the key, `oct` keys accepted from a JWKS, or `PyJWKClient`.
Decisions 2 and 3 exclude all four. OSV records 2.14.0 as the first fixed version for every PyJWT
advisory listed, which is why 2.14.0 is the floor. The dependency scan in CI (§57) must still
track PyJWT, and the advisory list must be re-checked when the dependency is added under
ADR-0018.

## Why

- §14 asks for standard OAuth/OIDC identity and forbids a custom protocol. Locally validated JWTs
  plus DPoP are both IETF standards with maintained libraries.
- An explicit algorithm allowlist, issuer-pinned keys, and no HMAC path remove the
  algorithm-confusion class of attack, which is the main historical failure of JWT libraries,
  including both candidates compared here.
- Fetching keys through the existing SSRF filter keeps one outbound-request rule (§60) instead of
  two.
- Intersecting token scopes with stored capabilities keeps the deterministic records as the only
  authority. A compromised or misconfigured authorization server can at worst narrow an agent, not
  widen it.
- DPoP makes a leaked agent token unusable without the agent's private key, and the shared `jti`
  table makes a captured proof single-use across replicas.

## Consequences

- New package `apps/api/src/agentpay/security/tokens/` (JWT validation, DPoP, JWKS cache) and port
  `application/ports/token_port.py` (`TokenValidator`, `ValidatedPrincipal`), per design C7.
- New runtime dependency `PyJWT[crypto]` (governed by ADR-0018). PyPI metadata shows the `crypto`
  extra pulls in `cryptography>=3.4.0`.
- New table `dpop_proof_jtis` and its migration (ADR-0011).
- New configuration: `AGENTPAY_TOKEN_ISSUER`, `AGENTPAY_TOKEN_JWKS_URI`,
  `AGENTPAY_TOKEN_AUDIENCE`, the tenant/agent/principal claim names, the algorithm allowlist,
  `AGENTPAY_REQUIRE_DPOP`, `AGENTPAY_PUBLIC_BASE_URL`, `AGENTPAY_MAX_AGENT_TOKEN_LIFETIME_SECONDS`,
  and `AGENTPAY_ALLOW_API_KEYS_IN_PRODUCTION`. Each needs a `Config_Validator` rule and an
  `.env.example` entry.
- The OpenAPI document (ADR-0013) gains `bearer` (JWT), `DPoP`, and API-key security schemes, with
  the API-key scheme marked development-only.
- Deployed environments need a working authorization server before the API can authenticate anyone,
  unless the API-key flag is set. Selecting that authorization server is outside this ADR.
- The threat model's statement about signed-JWT approvers stays inaccurate until this is
  implemented and tested. The threat model should say so in the meantime.

## Alternatives Rejected

See Options Considered. In summary: token introspection (per-request network dependency),
mutual-TLS binding (conflicts with TLS termination at the proxy), python-jose (advisory and
maintenance history), and Authlib (more framework than a resource server needs). joserfc is not
rejected on merit; it was not chosen because PyJWT covers the need with a smaller surface.

## Security Impact

Intended effects, none of them tested yet:

- Closes F-10 once implemented: no long-lived bearer secrets in deployed environments without an
  explicit, logged opt-in.
- Addresses the RFC 9700 recommendations on audience restriction and sender-constrained tokens,
  OWASP ASVS 5.0 chapters V9 (self-contained tokens) and V10 (OAuth and OIDC), and OWASP agentic
  risk ASI03 as cited in Requirement 12. This is alignment with those documents, not
  compliance or certification (§108, §144).
- New risks: dependence on authorization-server availability for JWKS (mitigated by the last-good
  cache), clock skew (30 s leeway for tokens, ±60 s for proofs), and the `dpop_proof_jtis` table as
  a write on every DPoP request (load to be measured under ADR-0011).

Tests required before this can be called done (Requirement 12, design Properties 13 to 16):
single-defect token mutations rejected (`iss`, `aud`, `exp`, `nbf`, tenant claim, signature,
`alg: none`, HS256 signed with the public key), DPoP binding and `jti` replay across two
validator instances sharing one store, production lifetime bound, body identity mismatch, and
revocation within 5 seconds.

## Open Questions for Checkpoint 3

1. Should `AGENTPAY_REQUIRE_DPOP` default to `true` in `production`? RFC 9700 favours
   sender-constrained tokens, but a `true` default blocks deployment until the chosen authorization
   server issues DPoP-bound tokens.
2. Should `nbf` be a required claim rather than verified when present? Requiring it rejects tokens
   from issuers that do not emit it.
3. Should `sandbox` keep API keys without the flag, for demo use? This ADR proposes no.
   Requirement 12.9 names only `production`, so applying the flag to `sandbox` goes one step
   further than the requirement.
4. Requirement 12.7 says body identity fields that differ from the token are *ignored*. Design C7
   and this ADR *reject* them with 403 `IDENTITY_MISMATCH`, which is stricter and makes a
   confused or hostile caller visible. The requirement wording should be aligned with whichever
   is accepted.
5. How does the web control center authenticate once the fixed seeded admin token is replaced
   with a random one: printed at startup in `local`, read from `.env`, or obtained from a local
   authorization server?

## Revisit When

- The authorization server is chosen and its token profile (claim names, `typ`, DPoP support,
  nonce support) is known.
- AgentPay needs JWE, nested tokens, or SD-JWT beyond what ADR-0016's AP2 mandate work uses; then
  compare joserfc again.
- Signed-request agent identity (RFC 9421 HTTP Message Signatures, used by Visa TAP and Web Bot
  Auth) becomes a requirement; it may complement or replace DPoP for agents.
- An unpatched advisory affects the pinned PyJWT version.
- `draft-ietf-oauth-rfc8725bis`, the active Internet-Draft revising the JWT Best Current
  Practices, is published as an RFC. RFC 8725 remains the published BCP until then, and the
  validation rules above should be compared with the new text.
- Measured `dpop_proof_jtis` write load exceeds the ADR-0011 threshold, which would move replay
  tracking to the Redis upgrade path.

## Sources

Checked when this ADR was written, and re-checked for task 2.3 against OSV (which imports the
GitHub Advisory Database and PyPA advisory records), PyPI, and the RFC Editor. Advisory text is
paraphrased; content was rephrased for compliance with licensing restrictions. RFC 9700 is a
published Best Current Practice (January 2025), and RFC 9449 is on the Standards Track; neither
has been obsoleted.

- [OSV: GHSA-6c5p-j8vq-pqhj / CVE-2024-33663](https://api.osv.dev/v1/vulns/GHSA-6c5p-j8vq-pqhj),
  [GitHub Advisory Database entry](https://github.com/advisories/GHSA-6c5p-j8vq-pqhj), and
  [NVD entry](https://nvd.nist.gov/vuln/detail/CVE-2024-33663)
- [python-jose issue #346, original report](https://github.com/mpdavis/python-jose/issues/346)
- [python-jose issue #414, reported incomplete fix](https://github.com/mpdavis/python-jose/issues/414)
- [OSV: CVE-2024-33664](https://api.osv.dev/v1/vulns/CVE-2024-33664)
- [OSV: CVE-2026-102272 / GHSA-r6x4-923q-g947](https://api.osv.dev/v1/vulns/CVE-2026-102272)
- [OSV: GHSA-9v7f-9g4p-ffgj / CVE-2026-102267](https://api.osv.dev/v1/vulns/GHSA-9v7f-9g4p-ffgj)
- [OSV: GHSA-2gx3-rcp4-g85q / CVE-2026-101917](https://api.osv.dev/v1/vulns/GHSA-2gx3-rcp4-g85q)
- [OSV: GHSA-w2cx-738m-mc7w / CVE-2026-102273](https://api.osv.dev/v1/vulns/GHSA-w2cx-738m-mc7w)
  and [PyJWT advisory page](https://github.com/jpadilla/pyjwt/security/advisories/GHSA-w2cx-738m-mc7w)
- [OSV: GHSA-pxh4-856f-4h89](https://api.osv.dev/v1/vulns/GHSA-pxh4-856f-4h89)
- [PyJWT 2.14.0 release](https://github.com/jpadilla/pyjwt/releases/tag/2.14.0)
- [PyPI JSON metadata for PyJWT](https://pypi.org/pypi/PyJWT/json)
- [RFC 9700, OAuth 2.0 Security Best Current Practice](https://www.rfc-editor.org/rfc/rfc9700.html)
- [RFC 9449, OAuth 2.0 DPoP](https://www.rfc-editor.org/rfc/rfc9449.html)
- [RFC 9068, JWT Profile for OAuth 2.0 Access Tokens](https://www.rfc-editor.org/rfc/rfc9068.html)
- [RFC 8725, JSON Web Token Best Current Practices](https://www.rfc-editor.org/rfc/rfc8725.html)
  and its revision in progress,
  [draft-ietf-oauth-rfc8725bis](https://datatracker.ietf.org/doc/draft-ietf-oauth-rfc8725bis/)
- [RFC 7638, JWK Thumbprint](https://www.rfc-editor.org/rfc/rfc7638.html)
- [RFC 7662, OAuth 2.0 Token Introspection](https://www.rfc-editor.org/rfc/rfc7662.html)
- [RFC 8705, OAuth 2.0 Mutual-TLS](https://www.rfc-editor.org/rfc/rfc8705.html)
