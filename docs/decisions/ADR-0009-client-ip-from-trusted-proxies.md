# ADR-0009: Client IP Derived from the Transport Peer and Configured Trusted Proxies

## Status

Accepted (2026-11-25, confirmed via Sentinel). Originally proposed under the `production-readiness-gap-closure` spec (task 2.2; Requirement 6, design component C2). Implemented and verified via `ClientIpResolver` (`apps/api/src/agentpay/security/`) and `apps/api/tests/unit/properties/test_property_09_client_ip_resolution.py`.

Covers findings F-04 (requirements.md) and F-23, plus the peer-address part of F-27 (design.md).

## Context

`AgentPayApiApp._extract_client_ip` (`apps/api/src/agentpay/api/app.py`, ~617–622) returns the
first comma-separated entry of `X-Forwarded-For`, falling back to `X-Real-IP`, then `Client-IP`,
then the constant `127.0.0.1`. It reads these headers from every caller, whether or not the
connection came through a proxy the operator runs.

Two controls key on this value:

- `AbuseDetector.record_auth_failure` (credential stuffing, §63), called from all seven
  authentication-failure branches of `_authenticate_request` (`app.py` ~638–728). Each call passes
  `tenant_id=headers.get("x-tenant-id", "system")`.
- `AbuseDetector.record_catalog_query` (catalog scraping limit, §62, §63) on `GET /agent/catalog`
  (`app.py` ~2486).

This produces two findings recorded in the spec:

- **F-04.** Any caller can set `X-Forwarded-For` to a new value on each request and appear as a
  new client every time. Per-IP abuse thresholds never trip. This is OWASP API4:2023
  (unrestricted resource consumption).
- **F-23.** `record_auth_failure` attributes its `SECURITY_ALERT` audit event to the unsigned
  `x-tenant-id` header, so an unauthenticated caller can append events to any tenant's audit
  chain. The detector's per-IP dictionaries have no size bound, and because of F-04 the key space
  is attacker-controlled, so memory grows with every forged address.

The transports do not pass the peer address today. `server.py` has `self.client_address` but does
not forward it (`server.py` ~274), and the ASGI `__call__` (`app.py` ~3762–3883) drops
`scope["client"]` (F-27). The leftmost `X-Forwarded-For` entry is the one the original client
wrote, so even behind a real proxy it is the least trustworthy entry in the list.

## Problem

Where does the client IP used for abuse detection and per-IP limits come from, so that a caller
cannot choose it, while a deployment behind a reverse proxy still sees real client addresses?

## Options

1. **Keep reading forwarding headers from every caller.**
   *Rejected*: this is F-04. The value is caller-controlled.

2. **Trust the ASGI server's proxy-header handling** (Uvicorn `--proxy-headers` with
   `--forwarded-allow-ips`), and have AgentPay read whatever client address the server reports.
   *Rejected*: the trust rule would live in two places, the server command line and AgentPay
   configuration. The in-process `server.py` transport and the in-process test client would not
   apply it at all, so the behaviour would differ by transport. A misconfigured flag would
   silently reintroduce F-04 with no AgentPay-side check or test.

3. **Resolve the client IP inside AgentPay from the transport peer address and an explicit
   trusted-proxy list (selected).** One resolver, one configuration variable, one property test,
   applied identically to every transport.

## Decision

Add `ClientIpResolver` in `apps/api/src/agentpay/security/client_ip.py`:

```python
@dataclass(frozen=True, slots=True)
class ClientIpResolver:
    trusted_proxies: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]

    def resolve(self, peer_address: str | None, headers: Mapping[str, str]) -> str: ...
```

**Configuration.** `AGENTPAY_TRUSTED_PROXIES` is a comma-separated list of CIDR networks, parsed
in `config/config.py` with `ipaddress.ip_network`. The default is empty. An empty list means no
forwarding header is trusted.

**Resolution rules, applied in order:**

1. Parse `peer_address`. If it is missing or does not parse as an IP address, return the sentinel
   `"unknown"`. All such requests share that one bucket, so a parse failure cannot be used to
   escape per-IP limits.
2. If the trusted-proxy list is empty, or the peer is outside it, return the peer.
   `X-Forwarded-For`, `X-Real-IP`, and `Client-IP` are ignored.
3. Otherwise, split `X-Forwarded-For` on commas and walk the entries from right to left. Return
   the first entry that parses as an IP address and is outside the trusted-proxy list. If no entry
   qualifies, return the peer.

`X-Real-IP` and `Client-IP` are never read, in any configuration. Only `X-Forwarded-For` is
honoured, and only when the immediate peer is a configured proxy. Walking from the right means
each trusted hop vouches only for the address it received the connection from, and the first
address no trusted proxy owns is the client as far as AgentPay can tell.

**Peer address plumbing.**

- `AgentPayApiApp.handle_request` gains a keyword-only `peer_address: str | None = None`
  argument. `None` means "unknown peer" and never matches a trusted proxy, so existing callers,
  including `ApiTestClient`, keep working and land in rule 1.
  `handle_request_with_headers` (`app.py` ~1129) gains the same argument and forwards it.
- `server.py` passes `self.client_address[0]`.
- The ASGI wrapper (`api/serving.py`, design C1 and ADR-0012) passes the host element of
  `scope["client"]`. When `scope["client"]` is absent, the peer is `None`.
- `_extract_client_ip` is removed and every call site uses `ClientIpResolver`.

**Auth-failure attribution (F-23).** `record_auth_failure` no longer takes a tenant from the
caller. It records the `SECURITY_ALERT` audit event under the system tenant, and the
`x-tenant-id` header value, when present, is stored only as an `asserted_tenant_hint` detail
marked untrusted. The hint is truncated to a fixed length before it is stored, because it is
attacker-supplied text. The system tenant is one named constant. Today the detector's default is
the lowercase literal `"system"` (`abuse_detector.py` ~55, asserted by
`test_abuse_observability.py` ~69), while the platform-authority check in `app.py` ~2315 compares
against `"SYSTEM"`. The design writes `SYSTEM`. Which spelling the constant uses is an open point
for checkpoint 3; whichever is chosen, the test at `test_abuse_observability.py` ~69 must keep
asserting that the event lands in the system tenant.

**Production serving.** ADR-0012 (proposed alongside this ADR) runs Uvicorn with its own
proxy-header handling disabled, so `scope["client"]` is the real TCP peer and this ADR is the only
trust rule for forwarding headers.

## Why

- The client IP becomes a value the caller cannot set. A caller can change its address only by
  changing its actual network address, which is the cost per-IP limits are meant to impose.
- An unconfigured deployment fails in the safe direction. Behind a proxy with no
  `AGENTPAY_TRUSTED_PROXIES`, every client resolves to the proxy's address and shares one bucket.
  That over-limits, which an operator notices and fixes. It never under-limits.
- One resolver used by all transports gives one behaviour to test. Property 9 in the design
  compares the resolver against a reference model for any trusted-proxy list, peer, and header
  values.

## Consequences

- **Abuse detection (F-04).** Requests from an untrusted peer that rotate `X-Forwarded-For` all
  count against the peer address (Requirement 6.5). Any test that rotates `X-Forwarded-For` to
  simulate distinct clients must configure a trusted-proxy list explicitly and pass a trusted
  peer, with a docstring citing F-04 (task 8.4). See "Affected tests" below; the search found no
  such test today.
- **Audit attribution and memory (F-23).** `record_auth_failure` records its event under tenant
  `SYSTEM`. The header-asserted tenant is stored only as an untrusted `asserted_tenant_hint`
  detail, so an unauthenticated caller can no longer write into another tenant's audit chain. The
  detector's per-key dictionaries are capped through `BoundedRecentKeys` (design C5, Requirement
  9). With this ADR the key space is limited to real peer addresses, and the cap bounds memory
  even when many real peers connect.
- **Shared `"unknown"` bucket.** Callers without a peer address, including the in-process test
  client unless a test supplies one, share one abuse bucket. Tests that need distinct clients must
  pass distinct `peer_address` values. Today the equivalent fallback is the constant `127.0.0.1`,
  so the shared-bucket behaviour is not new.
- **Operators.** A deployment behind a reverse proxy or load balancer must set
  `AGENTPAY_TRUSTED_PROXIES` to the proxy networks, and the proxy must append the address it
  received the connection from to `X-Forwarded-For`. This belongs in
  `docs/operations/production-serving.md` (task 21.3).
- **Public API.** No route, request schema, or response schema changes. `handle_request` gains an
  optional keyword argument.
- **Domain purity.** Unchanged. The resolver lives in `security/` and uses only the standard
  library (`ipaddress`).

## Affected Tests

Found by searching `apps/api/tests/`, `tests/` (including `tests/adversarial/`), and
`apps/web/tests/` for `x-forwarded-for`, `forwarded`, `x-real-ip`, `client-ip`, `client_ip`,
`record_auth_failure`, and `record_catalog_query`, case-insensitive. None of these tests were
run for this ADR, and none are modified by it.

- **Tests that rotate `X-Forwarded-For` to simulate distinct clients: none.** No test file sets
  `X-Forwarded-For`, `X-Real-IP`, or `Client-IP`. The only occurrence in the repository outside
  Markdown is `_extract_client_ip` itself. Task 8.4's instruction to reconfigure such tests has no
  target today; it applies to any that are added before task 8.4 lands.
- **`apps/api/tests/unit/test_m6_security_hardening.py::test_f25_abuse_detector_auth_failure_and_catalog_query`**
  (~508–540). It goes through `ApiTestClient`, which passes no peer address, and asserts
  `abuse_detector._auth_failures["127.0.0.1"]` has 3 entries (~525). After this change the key is
  `"unknown"`. The test needs an explicit peer address (for example `127.0.0.1`) so the assertion
  keeps its meaning. `ApiTestClient` has no way to pass one today, so task 8.4 must add an
  optional peer-address argument to it. The test also sends `X-Tenant-ID: tenant_01` on failed
  authentication, which is the F-23 attribution path; it does not assert where the audit event
  lands. Its catalog-burst half keys on `(tenant_01, client_ip)` and keeps working because all
  three requests share one bucket.
- **`apps/api/tests/unit/test_abuse_observability.py::test_abuse_detector_credential_stuffing`**
  and **`::test_abuse_detector_scraping_burst`** (~47–90). They call `AbuseDetector` directly with
  explicit IPs, so the resolver does not affect them. The first asserts the audit event is in
  tenant `"system"` (~69), which constrains the system-tenant constant described in the Decision.

## Alternatives Rejected

- **Leftmost `X-Forwarded-For` entry behind a trusted proxy**: the leftmost entry is written by
  the client and is as forgeable as the header was before.
- **Fixed hop count** ("the client is N entries from the right"): breaks silently when the proxy
  chain changes length. A network list states which hops are trusted rather than how many.
- **ASGI server proxy-header handling**: see Option 2.

## Security Impact

- Closes F-04: per-IP abuse detection and the catalog scraping limit key on an address the caller
  does not control (§62, §63; OWASP API4:2023).
- Together with the `SYSTEM` attribution and `BoundedRecentKeys`, closes F-23's cross-tenant audit
  write and unbounded growth.
- An overly broad `AGENTPAY_TRUSTED_PROXIES` value (for example `0.0.0.0/0`) would trust headers
  from any peer and reintroduce F-04. Whether the Config_Validator should reject such values in
  production-like environments is not decided here; it is listed under Revisit When.
- No new cryptography and no new dependency.

## Revisit When

- AgentPay is deployed behind a proxy that emits only the RFC 7239 `Forwarded` header. This ADR
  does not read `Forwarded`.
- A deployment needs per-request proof of the proxy hop (for example PROXY protocol or mTLS
  between proxy and AgentPay) rather than network-range trust.
- Operators ask for startup validation that rejects catch-all ranges in
  `AGENTPAY_TRUSTED_PROXIES` in production-like environments.
- Per-IP limits move to the shared state store (ADR-0011); the resolver output becomes part of a
  shared key and must stay stable across replicas.
