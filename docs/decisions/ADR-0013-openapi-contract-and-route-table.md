# ADR-0013: OpenAPI 3.2 Contract Generated from One Declarative Route Table

## Status

Accepted (2026-11-25, confirmed via Sentinel; amended for BUG-05). Originally proposed under spec `production-readiness-gap-closure` (task 2.6; Requirements 1.6, 15.1, 15.5; design component C10). Implemented and verified via `ROUTES` (`apps/api/src/agentpay/api/routes.py`), `apps/api/src/agentpay/api/openapi/`, and `docs/api/openapi.json` (`test_openapi_contract.py`).

Covers findings F-11 (requirements.md) and F-21 (design.md).

**Amendment (2026-11-25, BUG-05):** `GET /api/v1/metrics` and `GET /api/v1/security/sbom` declare `auth="bearer"` in `ROUTES` (`routes.py:160, 169`) and OpenAPI 3.2.0 security metadata, matching the default `require_observability_auth=True` posture (`app.py:1835–1915`) and avoiding double `_authenticate_request` execution on DPoP JTIs.

## Context

Blueprint §13 requires OpenAPI as the contract, with authentication, authorization, request and
response schemas, errors, rate limits, idempotency, and audit behaviour defined for every
endpoint, using the current supported OpenAPI 3.2.x specification.

Current state, from code reading of `apps/api/src/agentpay/api/app.py`:

- **Routing is an if-chain.** `AgentPayApiApp._dispatch` (~2026–3760) strips the query string and
  trailing slashes (~2038–2039), then tests `path == ...`, `path in (...)`, and
  `path.startswith(...)` conditions in sequence. There is no route registry. Three different
  places return 404 `ENDPOINT_NOT_FOUND` for unmatched requests: inside the emergency subtree
  (~2436), inside the cart subtree (~2797), and at the end of the chain (~3755). Two of those
  three sit after authentication, so an anonymous request to an unknown path gets 401, not 404.
- **Wrong methods are not distinguished from unknown paths.** A wrong method on a known path
  falls through to one of the 404s. No code path returns 405. `PATCH` is not handled by the
  stdlib transport at all (`server.py` defines `do_GET`, `do_POST`, `do_PUT`, `do_DELETE`, and
  `do_OPTIONS` only, ~86–110), which is Requirement 10.3.
- **The discovery routes ignore the method.** `/.well-known/agent-commerce` and
  `/.well-known/agent-capability.json` match on path alone (~2233), so `POST`, `PUT`, or `DELETE`
  get 200.
- **Prefix matches accept extra segments.** The tool routes accept any path that starts with
  `/api/v1/tools/` or `/agent/tools/` and take the tool name from a fixed segment (~2946–2958), so
  `/api/v1/tools/x`, `/api/v1/tools/x/invoke`, and `/api/v1/tools/x/a/b` all dispatch.
- **The OpenAPI document is a hand-written dict (F-11).** `GET /openapi.json` (~2168–2214) returns
  `"openapi": "3.2.0"` and 20 paths, each with only a `summary`. It has no schemas, security
  schemes, responses, parameters, or error envelope. It omits 20 of the 40 dispatched
  method-and-path pairs (see the inventory below).
- **`GET /api/v1/system/config` is public (F-21).** It is served before the authentication gate
  (~2073–2090, gate at ~2263) and returns `AppConfig.safe_summary()` (`config/config.py`
  ~445–473): environment, payment provider, decision engine, persistence mode, whether demo data
  is seeded, whether observability auth is required, and which provider and model credentials are
  configured. No secret values are returned, and two tests assert that (`test_app_config.py`
  ~422–465). The values still describe the deployment's attack surface to any anonymous caller.

### Current route inventory

Read from `_dispatch`. "Auth today" is what the code does now. "In doc" says whether the
current `/openapi.json` lists the path with this method. Rate class comes from
`_is_mutating_route` and `_is_read_route` (~448–475); scope comes from `_required_scope` (~476–482).

| # | Method | Path | app.py | Auth today | Scope / rate class | In doc |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | GET | `/api/v1/health` | ~2060 | public | none | no |
| 2 | GET | `/api/v1/system/config` | ~2073 | public (F-21) | none | no |
| 3 | GET | `/api/v1/metrics` | ~2092 | public, or ADMIN/AGENT_OPERATOR when `require_observability_auth` | none | no |
| 4 | GET | `/api/v1/security/sbom` | ~2132 | same as row 3 | none | yes |
| 5 | GET | `/openapi.json` | ~2168 | public | none | no |
| 6 | POST | `/api/v1/webhooks/payments` | ~2217 | HMAC signature | none | yes |
| 7 | POST | `/api/v1/webhooks/razorpay` | ~2222 | HMAC signature | none | yes |
| 8 | POST | `/api/v1/webhooks/stripe` | ~2227 | HMAC signature | none | yes |
| 9 | any | `/.well-known/agent-commerce` | ~2233 | public | none | GET |
| 10 | any | `/.well-known/agent-capability.json` | ~2233 | public | none | GET |
| 11 | GET | `/api/v1/emergency/status` | ~2289 | bearer, ADMIN/AGENT_OPERATOR, not tenant-bound | none | no |
| 12 | POST | `/api/v1/emergency/pause` | ~2297 | same as row 11 | none | yes |
| 13 | POST | `/api/v1/emergency/resume` | ~2366 | same as row 11 | none | no |
| 14 | GET | `/agent/catalog` | ~2485 | bearer, tenant-bound | `commerce:read`, read | yes |
| 15 | GET | `/agent/products/{product_id}` | ~2557 | bearer, tenant-bound | `commerce:read`, read | no |
| 16 | GET | `/agent/products/{product_id}/inventory` | ~2572 | bearer, tenant-bound | `commerce:read`, read | no |
| 17 | GET | `/agent/products/{product_id}/evidence` | ~2584 | bearer, tenant-bound | `commerce:read`, read | no |
| 18 | POST | `/agent/carts` | ~2601 | bearer, tenant-bound | `commerce:write`, mutating | yes |
| 19 | GET | `/agent/carts/{cart_id}` | ~2653 | bearer, tenant-bound | `commerce:read`, read | yes |
| 20 | POST | `/agent/carts/{cart_id}/items` | ~2673 | bearer, tenant-bound | `commerce:write`, mutating | yes |
| 21 | POST | `/agent/carts/{cart_id}/items/remove` | ~2741 | bearer, tenant-bound | `commerce:write`, mutating | yes |
| 22 | POST | `/agent/checkout` | ~2800 | bearer, tenant-bound | `commerce:write`, mutating | yes |
| 23 | POST | `/api/v1/tools/{tool_name}/invoke` | ~2946 | bearer, tenant-bound | `commerce:write`, mutating | yes |
| 24 | POST | `/agent/tools/{tool_name}/execute` | ~2947 | bearer, tenant-bound | `commerce:write`, mutating | yes |
| 25 | POST | `/api/v1/actions` | ~2993 | bearer, tenant-bound | `commerce:write`, mutating | yes |
| 26 | POST | `/agent/actions` | ~2993 | bearer, tenant-bound | `commerce:write`, mutating | no |
| 27 | GET | `/api/v1/approvals` | ~3135 | bearer, tenant-bound | `commerce:read`, read | no |
| 28 | GET | `/api/v1/approvals/{approval_id}` | ~3163 | bearer, tenant-bound | `commerce:read`, read | no |
| 29 | POST | `/api/v1/approvals/{approval_id}/approve` | ~3201, ~3431 | bearer, tenant-bound | `commerce:write`, mutating | no |
| 30 | POST | `/api/v1/approvals/{approval_id}/grant` | ~3201, ~3431 | bearer, tenant-bound | `commerce:write`, mutating | no |
| 31 | POST | `/api/v1/approvals/{approval_id}/reject` | ~3201, ~3441 | bearer, tenant-bound | `commerce:write`, mutating | no |
| 32 | POST | `/api/v1/approvals/{approval_id}/execute` | ~3208 | bearer, tenant-bound | `commerce:write`, mutating | no |
| 33 | POST | `/api/v1/protocols/acp/checkout` | ~3467 | bearer, tenant-bound | `commerce:write`, mutating | yes |
| 34 | POST | `/api/v1/protocols/acp/actions` | ~3467 | bearer, tenant-bound | `commerce:write`, mutating | no |
| 35 | POST | `/api/v1/protocols/ap2/mandates` | ~3538 | bearer, tenant-bound | `commerce:write`, mutating | yes |
| 36 | POST | `/api/v1/protocols/ap2/payments` | ~3538 | bearer, tenant-bound | `commerce:write`, mutating | no |
| 37 | POST | `/api/v1/protocols/uap/rpc` | ~3611 | bearer, tenant-bound | `commerce:write`, mutating | yes |
| 38 | POST | `/api/v1/protocols/uap/messages` | ~3611 | bearer, tenant-bound | `commerce:write`, mutating | no |
| 39 | POST | `/api/v1/protocols/x402/pay` | ~3684 | bearer, tenant-bound | `commerce:write`, mutating | yes |
| 40 | POST | `/api/v1/protocols/x402/challenge` | ~3684 | bearer, tenant-bound | `commerce:write`, mutating | no |

"Bearer" here means any credential `_authenticate_request` accepts today (opaque bearer token or
API key). ADR-0010 replaces that with JWT validation; this ADR does not change which credential
types a route accepts.

Two things in the blueprint are not in this inventory: `GET /agent/products` (§38) is not
implemented, and `GET /api/v1/ready` (design C9) and the ACP checkout-session routes (task 28.5)
are planned. Each is added to the route table by the task that implements it. The stdlib server
also answers `OPTIONS` itself for CORS (`server.py` ~86–98) and serves static files outside the
API prefixes (~129–144); both stay outside the route table.

### Standards check

Re-checked against the OpenAPI Initiative's published pages during task 2.6:

- The [specification index on spec.openapis.org](https://spec.openapis.org/oas/) lists v3.2.1 and
  v3.2.0 as the 3.2 releases. 3.2.0 was released on 19 September 2025, and 3.2.1 is a patch
  release that corrects and clarifies text without changing the feature set
  ([Treblle summary](https://treblle.com/blog/openapi-3-2-is-here-what-actually-changes-for-api-developers)).
- The same index says each minor release has dated schema iterations, all iterations apply to
  every patch release of that minor version, and the latest date is the most correct. For 3.2 the
  latest iterations listed are `schema/2026-11-12` and `schema-base/2026-11-12`, with
  `dialect/2026-02-26` and `meta/2026-02-26`.
- The `schema/` variant does not validate Schema Objects, because it assumes no JSON Schema
  dialect. The `schema-base/` variant does validate them against the OAS base dialect.
- The [3.2 schema](https://spec.openapis.org/oas/3.2/schema/2026-11-12.html) is written in JSON
  Schema Draft 2020-12 and constrains the `openapi` field to the pattern `3.2.<patch>`, so a
  document declaring `3.2.0` validates against it.
- The [3.2.1 specification text](https://spec.openapis.org/oas/v3.2.1.html) states that the
  hosted JSON Schema is informational and that the specification text wins where they disagree.

Content from these sources was rephrased for compliance with licensing restrictions.

## Problem

How does AgentPay get a complete, machine-validated OpenAPI 3.2 document that cannot drift from
what `_dispatch` actually serves, and how does a route that is not in the contract get refused
before any handler runs?

## Options

1. **Hand-maintained YAML or JSON file.** Write `docs/api/openapi.yaml` by hand and serve it.
   *Rejected*: it is the current approach in a different file. Nothing ties it to the dispatch
   code, so it drifts the same way the current dict has (20 of 40 routes missing). A drift test
   would have to parse the if-chain anyway.

2. **Introspect the `_dispatch` if-chain.** Derive paths from string literals and `startswith`
   checks in `app.py`, by AST walk or regex.
   *Rejected*: fragile. Prefix checks (`/agent/tools/`), `len(parts)` checks (~2557, ~2653), and
   sub-action branches (~3431) do not map to one template each. Introspection can find literals
   but cannot recover schemas, auth class, or idempotency behaviour, so a second source would
   still be needed for those.

3. **One declarative route table that drives both dispatch gating and document generation
   (selected).** Every dispatchable route is one entry. Dispatch refuses anything not in the
   table. The document is built from the table and committed, and tests check the committed copy
   against the generated one.

## Decision

### Route table

`apps/api/src/agentpay/api/routes.py` defines the routes as data, following design C10:

```python
@dataclass(frozen=True, slots=True)
class RouteSpec:
    route_id: str                          # stable operationId, e.g. "carts.add_item"
    method: str                            # "GET" or "POST" today
    path_template: str                     # "/agent/carts/{cart_id}/items"
    auth: Literal["public", "signature", "bearer"]
    required_scopes: frozenset[str]        # e.g. {"commerce:write"}
    required_roles: frozenset[UserRole]    # empty, or e.g. {ADMIN, AGENT_OPERATOR}
    tenant_bound: bool                     # X-Tenant-ID checked against the credential
    request_schema: str | None             # component name
    responses: Mapping[int, str]           # status -> component name
    rate_limit_class: str | None           # "read", "mutating", "financial"
    idempotency: Literal["none", "header", "body", "signed_event"]

ROUTES: Final[RouteTable]
```

`required_roles`, `tenant_bound`, and the `signed_event` idempotency value are additions to the
C10 sketch. The emergency routes and `system/config` are gated by role, not scope, and run before
tenant binding (~2275, ~2440), so the table needs both facts to document them correctly.
`signed_event` records that webhook deduplication uses the replay identity from signed content
(ADR-0008), not a client key.

`RouteTable.match(method, path)` returns one of three results: a matched `RouteSpec` with its path
parameters, `PathKnownMethodNot(allowed: tuple[str, ...])`, or `NoMatch`. Matching rules:

- The path is normalised the way `_dispatch` does it now (query string removed, trailing slash
  stripped), so `/.well-known/agent-commerce/` keeps working (`test_api.py` ~591).
- A template parameter matches exactly one non-empty path segment. Literal segments match
  exactly. There are no prefix or wildcard routes. `/api/v1/tools/x` and `/api/v1/tools/x/a/b`
  therefore stop dispatching; only the documented `/invoke` and `/execute` forms remain. A search
  of tests, the SDKs, the web client, and `scripts/` found only the documented forms in use.
- When a literal route and a parameter route could both match, the literal wins. No such overlap
  exists in the inventory today; the route-table test asserts that none is added.
- Methods are compared case-sensitively, as HTTP defines them. `HEAD` is not implied by `GET`;
  no route declares `HEAD`, so it gets 405.
- The table is built once at import and is immutable. Duplicate `(method, path_template)` pairs or
  duplicate `route_id` values fail at import.

### Dispatch gating: 404 and 405

`_dispatch` calls `ROUTES.match` immediately after path normalisation and before anything else
it does today, including the non-object body guard (~2042), authentication, tenant binding,
scope checks, rate limiting, and every handler:

| Match result | Response |
| --- | --- |
| `NoMatch` | 404, error code `ENDPOINT_NOT_FOUND`, standard error envelope |
| `PathKnownMethodNot` | 405, error code `METHOD_NOT_ALLOWED`, standard error envelope, `Allow` header listing the declared methods for that path |
| matched | continue into the existing chain unchanged |

[RFC 9110 §15.5.6](https://www.rfc-editor.org/rfc/rfc9110#section-15.5.6) requires an origin
server to send `Allow` with a 405. `_error_response` already accepts response headers (~424–446),
so no new plumbing is needed for it. The 404 and 405 messages do not echo the request path, so
caller-supplied text is not reflected into the body.

The request-size check (413) and the `Content-Type` check (415) in `handle_request` (~1043–1084)
run before `_dispatch` and stay there. They protect the process before any parsing, and moving
them is not needed for Requirement 15. An unknown path sent with a non-JSON body therefore still
gets 415, not 404.

Inside the matched chain, the three existing 404 fall-throughs (~2436, ~2797, ~3755) become
unreachable for well-formed requests. They stay as defensive defaults and are not removed in task
23.1, so a mismatch between the table and a handler fails closed with 404 rather than running the
wrong handler. A guard test also scans `app.py` for route path literals and fails if any is
missing from `ROUTES` (design C10), which catches a handler that the gate has made unreachable.

**Requirement 10.3 (`PATCH`).** No route declares `PATCH`. A `PATCH` to a known path gets 405
with the envelope and `Allow`. A `PATCH` to an unknown path gets 404 `ENDPOINT_NOT_FOUND`, which
is also a standard error envelope. This reads Requirement 10.3 as "never an unenveloped
response". If the requirement means 405 for every `PATCH`, the gate needs a method-level check
before path matching; this is listed under open points. The stdlib transport must also forward
`PATCH` (and any other method) to `handle_request` instead of letting `BaseHTTPRequestHandler`
answer 501 itself. That is a transport change for task 23.1, and the ASGI wrapper (ADR-0012)
already receives every method.

### F-21: auth class of `GET /api/v1/system/config`

`GET /api/v1/system/config` becomes:

- `auth="bearer"`, `required_roles={ADMIN, AGENT_OPERATOR}`, `required_scopes` empty,
  `tenant_bound=False`.
- Always authenticated. Unlike `/metrics` and `/security/sbom`, it does not depend on
  `require_observability_auth`.
- Checked before tenant binding, like the emergency routes, because the summary describes the
  platform, not a tenant. A missing `X-Tenant-ID` does not cause a 400.
- Errors: 401 `UNAUTHENTICATED` with no or an invalid credential; 403
  `UNAUTHORIZED_OBSERVABILITY_ACCESS` with `required_roles` in `details` for an authenticated
  caller without the role. This is the code `/metrics` and `/security/sbom` already use (~2107,
  ~2147) for the same kind of diagnostic read.
- Not rate-limited (`rate_limit_class=None`), matching the other operator diagnostics today.
- The response body is unchanged: `safe_summary()` stays the single source and keeps its
  no-secrets tests.

Task 11.3 refers to "the scope recorded in ADR-0013". The requirement recorded here is the role
set above, with no OAuth scope; task 11.3 should implement that.

Why this class: the endpoint is an operator diagnostic. The roles that may pause the platform
(ADMIN, AGENT_OPERATOR) are the roles that need to see how it is configured. A scope such as
`system:read` would need a new credential grant for every operator and has no stored record
behind it today. Role checks come from the stored credential record (`Credential.role`,
`domain/identity.py` ~611–613). Under ADR-0010, effective authority still comes from stored
records, never from token claims alone.

**Callers affected by F-21:**

- `apps/web/src/services`: no call. `api.ts` calls `emergency/status`, `emergency/pause`,
  `emergency/resume`, `approvals`, `approvals/{id}/{action}`, `metrics`, `actions`, and
  `agent/catalog` (~66–361), but not `system/config`. The web client needs no change.
- `packages/sdk` and `apps/api/src/agentpay/client.py`: no call.
- `scripts/test_api_live.py` ~118 calls it anonymously and expects 200. It must send its existing
  admin bearer token (`self.admin_token`, ~47).
- `apps/api/tests/unit/test_app_config.py::test_system_config_safe_summary` (~422–432) and the
  no-leak test at ~456 call it with `headers={}`. They must authenticate as an operator, and keep
  their no-secret assertions. Task 11.3 adds the finding ID to their docstrings.
- `tests/adversarial/stress_test_m3_sandbox_config.py` probe 6 (~628–631) calls it with
  `headers={}`. It needs the same change.
- The F-21 regression test (`test_f21_system_config_anonymous.py`, task 11.1) asserts 401 for an
  anonymous call and 403 for a buyer or agent credential.

### OpenAPI generation

- `apps/api/src/agentpay/api/openapi/components.py` holds the JSON Schemas: `ErrorEnvelope`
  (matching `ApiErrorResponse` and `ApiErrorDetail`: `error.code`, `message`, `request_id`,
  `details`, `trace_id`), every request and response body, the security schemes, the rate-limit
  response headers, and the 429 response.
- Security schemes: `bearerAuth` (HTTP bearer, JWT per ADR-0010), `dpop` (the `DPoP` header),
  `apiKey` (described as local and development only, per ADR-0010), and one scheme per webhook
  signature header. Each operation's `security` list comes from its `auth`, scopes, and roles.
  Roles have no OpenAPI field, so they are stated in the operation description and in an
  `x-agentpay-required-roles` extension.
- `X-Tenant-ID` is a header parameter on every `tenant_bound` route.
- Every operation lists the error responses its chain can produce, each with `ErrorEnvelope`.
  Every route with a `rate_limit_class` has a 429 response and the rate-limit headers (Req 15.3).
  Idempotency is described per operation and carried in an `x-agentpay-idempotency` extension.
- `apps/api/src/agentpay/api/openapi/builder.py` builds the document from `ROUTES` plus the
  components. The `openapi` field is `3.2.0`, as Requirement 15.1 states. The builder output is
  deterministic: sorted keys and stable ordering, so a byte comparison is meaningful.
- `GET /openapi.json` serves the built document, replacing the dict at ~2168–2214.
- `docs/api/openapi.json` is the committed copy, regenerated by a script, never edited by hand.

### Validation

- `apps/api/tests/contract/test_openapi_contract.py` (task 23.3) validates the generated document
  with the `jsonschema` package (Draft 2020-12 validator) against the official 3.2 schema,
  vendored under `apps/api/tests/contract/schemas/`. The vendored file name keeps the iteration
  date (for example `oas-3.2-schema-base-2026-11-12.json`), and a header comment records the
  source URL.
- The test uses the `schema-base` iteration, so Schema Objects are also checked against the OAS
  base dialect. If `schema-base` rejects something only because of dialect handling in the
  validator, the test falls back to the `schema` iteration for that check and records why. Both
  files are vendored.
- `jsonschema` is a new dev-only dependency, locked in `uv.lock` by task 23.2. No network access
  happens at test time; the hermetic suite stays hermetic.
- The same test file checks: the served and committed documents are equal; every route in
  `ROUTES` has request, response, security, error, and idempotency entries (Req 15.2); every
  rate-limited route has 429 and rate-limit headers (Req 15.3); and any dispatched route absent
  from the document fails the test by name (Req 15.5).
- Response-shape conformance (Req 15.4) is checked by sending requests through `ApiTestClient`
  and validating each response body against the schema declared for its route and status code.
- For each `bearer` route, the contract test sends one anonymous request and expects 401. This
  turns a route's declared auth class into something tested, which is the check that would have
  caught F-21.

## Why

- One source of truth. The table is what dispatch accepts and what the document describes, so
  the two cannot disagree without a test failing.
- Fail closed. A handler added to the if-chain without a table entry is unreachable, and the
  guard test names it. Before this change, an undocumented route was reachable and invisible.
- Prefix and wildcard matching go away, so the set of reachable URLs is exactly the documented
  set.
- Committing `docs/api/openapi.json` gives integrators and reviewers a diffable contract. A
  change to the public API shows up in review as a change to that file.
- Validation against the official schema uses the published artefact instead of a home-grown
  checker, and the vendored file plus its date make the check reproducible offline.
- It is reversible. The table is plain data in one module; the existing handler chain is
  untouched beyond the gate.

## Consequences

- **Anonymous callers see 404 and 405 before 401.** An anonymous request to an unknown path now
  gets 404 instead of 401, and a wrong method on a known path gets 405 instead of 401 or 403.
  This reveals which paths exist, which the published `/openapi.json` already does. No handler,
  authentication side effect, or audit write runs for refused requests.
- **Emergency subtree.** Today a non-operator gets 403 `UNAUTHORIZED_OPERATOR` for any method on
  any path under `/api/v1/emergency/` (~2275–2288). After the gate, undeclared methods get 405
  and unknown sub-paths get 404, before authentication. Declared routes keep their 401 and 403
  behaviour. The pause state cannot change in either case.
- **Discovery routes.** `POST`, `PUT`, and `DELETE` on `/.well-known/*` change from 200 to 405.
- **Tool routes.** Paths other than `/api/v1/tools/{tool_name}/invoke` and
  `/agent/tools/{tool_name}/execute` change from dispatching to 404.
- **Non-object bodies on unknown paths.** These get 404 instead of 422, because routing runs
  before the body guard. On known routes the 422 `INVALID_REQUEST_BODY` (and 400
  `INVALID_PAYLOAD` on webhook routes) is unchanged.
- **New routes cost one table entry and their schemas.** Tasks that add routes (C9 readiness,
  task 28.5 ACP checkout sessions) add entries and regenerate `docs/api/openapi.json`.
- **New dev dependency.** `jsonschema`, test-only.
- **Domain purity.** Unchanged. `routes.py` and `openapi/` live in the API layer.

## Affected Tests

Found by searching `apps/api/tests/`, `tests/`, and `apps/web/tests/` for `ENDPOINT_NOT_FOUND`,
`METHOD_NOT_ALLOWED`, `== 405`, non-GET/POST method literals, `well-known`, tool paths, and
`system/config`. None were run for this ADR, and none are modified by it.

Tests whose expected status changes because of the gate. Each change replaces one refusal code
with another; it does not remove a refusal or a state assertion. Under §78 and §0.5 these edits
need the justification above and acceptance at checkpoint 3, and each edited assertion must cite
this ADR:

- `apps/api/tests/unit/test_api_client_privilege_challenger.py` ~92–95: as a buyer, loops
  `GET`, `POST`, `PUT`, `DELETE`, `PATCH` over `/api/v1/emergency/status` and expects 403
  `UNAUTHORIZED_OPERATOR` for all. After the gate, `GET` stays 403; the other four get 405
  `METHOD_NOT_ALLOWED` with `Allow: GET`. The test should also keep asserting that the pause
  state is unchanged.
- `tests/adversarial/stress_test_client_privilege.py` probe 1, step 5 (~131–147): same pattern
  for `GET /emergency/pause`, `GET /emergency/resume`, `POST /emergency/status`,
  `DELETE /emergency/pause`, `PUT /emergency/status`, `PATCH /emergency/resume` (all become 405)
  and `GET /emergency/subpath_unknown` (becomes 404). The suite's "6/6 probes" claim in AGENTS.md
  §0.1 stays true only after this probe is updated.

Tests that keep passing as written, checked by reading:

- `test_api.py` ~76–87, ~591–594 (`GET` on `/.well-known/*`, including the trailing slash).
- `test_api.py` ~597–600: `GET /agent/products/` normalises to `/agent/products`, which is not
  declared, so it still gets 404 (now `ENDPOINT_NOT_FOUND` from the gate rather than the end of
  the chain). The test asserts only the status and the presence of `error`.
- `test_api.py` ~62–64, `test_tool_registry.py` ~816–818, `test_api_cart.py` ~278–288: 404s with
  resource codes (`PRODUCT_NOT_FOUND`, `CART_NOT_FOUND`) come from handlers on matched routes and
  do not change.
- `test_api_cart.py` ~383 reads `paths["/agent/checkout"]["post"]["summary"]` from
  `/openapi.json`. The generated document must keep a `summary` on every operation.
- All tool-route tests use the documented `/invoke` and `/execute` forms (`test_api.py` ~438,
  `test_api_rate_limiting.py` ~438–448, `test_trace_correlation.py` ~129, `test_tool_registry.py`
  ~822–928).

F-21 callers are listed in the Decision section above.

## Alternatives Rejected

- **Hand-maintained YAML**: see Option 1.
- **Introspecting the `_dispatch` if-chain**: see Option 2.
- **A web framework router (FastAPI or Starlette) that generates OpenAPI.** It would replace the
  in-process `AgentPayApiApp` and `ApiTestClient` that the whole suite is built on, and FastAPI's
  own documentation still describes its generated documents as OpenAPI 3.1
  ([FastAPI: Generating SDKs](https://fastapi.tiangolo.com/advanced/generate-clients)), not 3.2.
  That is a larger change than Requirement 15 needs.
- **Authenticate first, then route**, so anonymous callers always see 401. It hides nothing the
  published document does not already reveal, and it would run authentication (and its abuse
  accounting) for requests that cannot reach any handler.
- **Declaring `system/config` public and trimming its fields.** The remaining fields would still
  describe the deployment to anonymous callers, and the endpoint has no consumer that needs
  anonymous access.

## Security Impact

- Closes the reachability half of F-11: no request reaches a handler unless its method and path
  are declared and documented (Req 15.5).
- Closes F-21 once task 11.3 lands: deployment configuration is visible only to ADMIN and
  AGENT_OPERATOR credentials.
- Removes prefix-matched dispatch on the tool routes, which shrinks the reachable URL set to the
  documented one.
- The 404 and 405 responses are produced before authentication and do not write audit or abuse
  events, so they cannot be used to append to any tenant's audit chain (compare F-23).
- No new cryptography. One new test-only dependency.

## Open Points for Checkpoint 3

- **`/api/v1/health` exposes some of the same fields.** It returns `environment`,
  `payment_provider`, and `decision_engine` to anonymous callers (~2060–2071). Proposal: keep
  `/health` public for load balancers, drop those three fields from it, and leave them in
  `system/config`. A search found no test or client reading them from `/health`. Task 11.2
  (F-22) already changes this handler.
- **Requirement 10.3 wording.** Confirm that 404 with the standard envelope is acceptable for
  `PATCH` to an unknown path, or require 405 for every `PATCH`.
- **The two emergency-subtree probes** listed under Affected Tests need explicit acceptance of the
  403 → 405/404 change.

## Revisit When

- AgentPay needs streaming responses, a `QUERY` method, or another OpenAPI 3.2 feature the
  builder does not emit.
- The OpenAPI Initiative publishes a newer 3.2 schema iteration (re-vendor it, keep the date in
  the file name) or a 3.3 release.
- A web framework replaces the in-process app; its router would then need to read `ROUTES` or
  replace it, keeping one source.
- The number of routes or their parameter shapes outgrow single-segment templates.
