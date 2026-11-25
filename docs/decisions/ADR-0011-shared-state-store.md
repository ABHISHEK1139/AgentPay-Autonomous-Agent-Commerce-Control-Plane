# ADR-0011: PostgreSQL as the Shared State Store, with a Redis Upgrade Path for Rate Limits

## Status

Accepted (2026-11-25, confirmed via Sentinel). Originally proposed under the `production-readiness-gap-closure` spec (task 2.4; Requirement 13.1, Requirement 1.6, design component C8). Implemented and verified via Alembic migration `0009_shared_state_and_protocol_sessions`, `SqlAlchemyRateLimiter`, `SqlAlchemyEmergencyPauseRepository` (with TTL cache), `CartRepository.claim_for_checkout`, and `SqlAlchemyDpopReplayRepository`.

Covers findings F-09 (requirements.md) and F-22 (design.md), and the storage choice for the DPoP `jti` replay table that ADR-0010 depends on.

## Context

### Current state (code reading)

| Concern | Where it lives today | Visible to other replicas? |
| --- | --- | --- |
| Rate limits | `adapters/in_memory/rate_limiter.py` `InMemoryRateLimiter`, a token bucket in a dict under a `threading.Lock` | No |
| Emergency pause | `SqlAlchemyEmergencyPauseRepository` (table `emergency_pause_records`), plus process-local `_emergency_paused` and `_paused_scopes` in `api/app.py` | The table yes, the local flags no |
| Checkout exclusivity | 64 striped `threading.RLock`s in `PurchaseOrchestrator`, plus a conditional `UPDATE` on `carts.status` | The `UPDATE` yes, the locks no |
| DPoP `jti` replay | Does not exist. ADR-0010 specifies a shared `dpop_proof_jtis` table | Not applicable |

**Rate limits.** `AgentPayApiApp.__init__` (`api/app.py` ~154–199) falls back to the in-memory
token-bucket limiter when no `rate_limiter` is passed, and `api/factory.py` never passes one, so
every deployment uses the process-local limiter, including those with a `database_url`.
`_check_rate_limits` (`api/app.py` ~511–614) checks two buckets on every authenticated read or
mutating request: `agent:{tenant_id}:{principal_id}` and `tenant:{tenant_id}` for mutating routes,
and `agent:read:{tenant_id}:{principal_id}` and `tenant:read:{tenant_id}` for reads. It is called at
~2473 with the tenant already checked against the credential's tenant (~2445–2460) and with
`cred.principal_id` as the principal. With N replicas behind a load balancer, a caller gets up to N
times the configured budget.

Two corrections to the finding text follow from this reading:

- F-09 names `domain/safety.py` ~136 `InMemoryRateLimiter` (a sliding-window limiter). A search of
  `apps/api/src/` and the test trees found no import of that class. The limiter actually wired is
  the token-bucket adapter above. The domain class is unused code that still breaks the location
  rule of Requirement 13.6; task 20.1 relocates it. The last paragraph of design C8 should be read
  with this in mind.
- The current keys join raw IDs with `:`. Tenant `t` with principal `a:b` and tenant `t:a` with
  principal `b` both produce `agent:t:a:b`. The mutating key for tenant `read` and principal `t:p`
  equals the read key for tenant `t` and principal `p`. A search of the domain identity, tenant,
  and action modules found no character restriction on IDs, so whether this collision is reachable
  through real credentials is unverified.

**Emergency pause.** The port is `application/ports/emergency_pause_port.py`. The SQL adapter is
`infrastructure/database/repositories/emergency_pause_repository.py`, wired by `api/factory.py`
when a database is configured (~467) and replaced by `InMemoryEmergencyPauseStore` otherwise
(~486). Rows are keyed by `scope` (`ALL` or `tenant:{tenant_id}`). The app also keeps
`_emergency_paused` and `_paused_scopes` (`api/app.py` ~291–292), written by `pause_emergency` and
`resume_emergency` (~356–410) and OR-ed into `is_emergency_paused` (~336–343) and
`is_emergency_paused_for` (~345–355). This produces F-22:

- A pause on replica A followed by a resume on replica B clears the table, but A's local flags
  stay set, so A keeps rejecting mutating requests until it restarts. The failure is closed, but
  resume does not propagate.
- `is_emergency_paused` returns `True` when any local scope is set, so a tenant pause on A makes A
  report a global pause.
- `/api/v1/health` reports only `self._emergency_paused` (~2063), and
  `/api/v1/emergency/status` reports the local `_paused_scopes` (~2293), so replicas report
  different states.
- `is_paused_for` runs up to two `SELECT`s on every mutating request, with no caching.
- On a database error, `is_globally_paused` and `is_paused_for` return `True` (fail closed), so the
  caller sees `EMERGENCY_PAUSE_ACTIVE` and an outage is reported as a pause. `get_status`, `pause`,
  and `resume` do not catch errors.
- `tests/adversarial/stress_test_m6_shared_operational_controls.py` checks multi-replica pause,
  but probes 1 and 2 share one store object between two apps and probe 5 drives two repositories
  directly. No probe resumes on one app and checks the other app.

**Checkout exclusivity.** `PurchaseOrchestrator` holds 64 striped `RLock`s chosen by
`hash(f"{tenant_id}:{cart_id}")` (`application/use_cases/purchase_flow.py` ~201–214), taken in
`execute_cart_purchase` (~2223–2247). Inside the lock, the orchestrator calls
`_cart_repo.mark_processing(tenant_id, cart_id)` (~2336, and ~2814 on the approved-checkout path).
The SQL version (`infrastructure/database/repositories/cart_repository.py` ~82–99) is
`UPDATE carts SET status='PROCESSING' WHERE tenant_id=? AND cart_id=? AND status='ACTIVE'` and
returns whether a row changed. So a SQL-backed deployment probably already has status-level
exclusion across replicas, although no test runs two app instances against one database. The gaps
are:

- The loser gets a `FAILED`/`DENY` result with the reason "already being processed or checked out"
  (~2336–2346), not HTTP 409 `CHECKOUT_IN_PROGRESS` (Requirement 13.3). The HTTP status this
  result maps to was not traced.
- The claim has no owner and no timestamp. If a replica dies after `mark_processing` and before
  the cart is released or checked out, the cart stays `PROCESSING` and nothing recovers it.
- The comment at `purchase_flow.py` ~203–206 and `docs/engineering/known-limitations.md` ~31–35
  say a database-level claim is missing. That is partly out of date.

**DPoP.** No DPoP code exists. `domain/identity_token.py` has a `jti` field on the internal token
type only. ADR-0010 requires a replay table shared by all replicas.

**Redis.** `docker-compose.yml` declares `redis:8-alpine` and `.env.example` declares
`REDIS_HOST` and `REDIS_PORT`. No Redis client appears in `pyproject.toml` or under
`apps/api/src/`.

## Problem

Which store holds rate-limit buckets, emergency pause state, checkout claims, and DPoP `jti`
records, so that each protection holds across replicas, every key or row is tenant-scoped
(§49–§51), and an unreachable store fails closed for money-moving requests (§2.4)?

## Options

1. **PostgreSQL for all four (selected).** No new runtime dependency. The checkout claim is a column
   on the cart row.
2. **Redis for everything.** Lower latency for counters and native key expiry. Adds a dependency
   to readiness and operations from day one. The checkout claim would live outside the cart row,
   so claim and cart status could disagree after a partial failure. Pause and `jti` state would
   depend on Redis persistence settings.
3. **Mixed: PostgreSQL for claims and pause, Redis for counters and `jti`.** Best counter
   performance, but two stores to run, secure, back up, and check for readiness before any
   measurement shows the need.
4. **Keep process-local state and rely on sticky sessions.** Rejected: stickiness binds a client
   connection to a replica, not a tenant. A tenant bucket covers many agents, and an operator
   pause must reach every replica.

## Decision

PostgreSQL is the Shared_State_Store for all four concerns. Each sits behind a port, so the store
can change per concern without touching the application layer. Local, development, and test
environments keep the in-memory adapters as defaults. Production-like environments wire the SQL
adapters in `api/factory.py` (task 20.4).

### Rate limits

- `SqlAlchemyRateLimiter` in `infrastructure/database/repositories/rate_limit_repository.py`
  implements the existing `RateLimiter` port (`application/ports/rate_limit_port.py`) unchanged.
- Table `rate_limit_buckets`: `bucket_key VARCHAR(255)` primary key, `tokens_milli BIGINT`,
  `capacity_milli BIGINT`, `updated_at TIMESTAMPTZ` (migration `0009`, task 18.2).
- One transaction per check. First `INSERT ... ON CONFLICT (bucket_key) DO NOTHING` with a full
  bucket, so two replicas creating the same bucket do not race. Then `SELECT ... FOR UPDATE`,
  refill as `min(capacity_milli, tokens_milli + refill)`, subtract `cost * 1000` if enough tokens
  remain, and write back. A single-statement upsert with `RETURNING` is an allowed optimisation if
  it gives the same results.
- Integer milli-tokens, no floating point in storage. The port passes `refill_rate_per_sec` as a
  float. The adapter converts it once to integer milli-tokens per second
  (`round(rate * 1000)`) and computes `refill = elapsed_ms * refill_milli_per_sec // 1000`. Rounding
  goes toward fewer tokens, never more.
- Elapsed time comes from the database clock (`clock_timestamp()` on PostgreSQL), so clock skew
  between replicas cannot add tokens. Negative elapsed time counts as zero. On SQLite in tests, the
  adapter uses an injected clock.
- Keys come from one key builder, never from string formatting at call sites. The format follows
  design C8, `tenant:{tenant_id}:agent:{agent_id}:{risk_class}` and `tenant:{tenant_id}:{risk_class}`,
  with each ID component length-prefixed (`{len}.{value}`, for example `tenant:8.tenant_a:...`).
  Length prefixes make the mapping injective and prefix-free for any characters, including `:`, and
  keep the worst case near 170 characters for 64-character IDs. Percent-encoding `:` and `%` is also
  injective but can triple the length and overflow 255. The identity component is the authenticated
  caller (today `cred.principal_id`, `api/app.py` ~2470; the token's agent ID once ADR-0010 lands).
  `risk_class` comes from a fixed enum (`read`, `mutating`, and later §62 classes), never from
  request text.
- A worker job deletes buckets idle longer than `max(1 hour, longest configured time-to-full)`.
  A deleted bucket comes back full, which is equivalent only after it would have refilled anyway.
  With today's defaults the longest time-to-full is 5 seconds (capacity 10 at 2 per second,
  `api/app.py` ~155–162).

### Emergency pause

- `emergency_pause_records` stays the only authority. `_emergency_paused` and `_paused_scopes`
  stop being authorities (task 11.2).
- Each replica reads the store through a read-through cache with a 1-second TTL per scope (`ALL`,
  `tenant:{tenant_id}`), so a pause or resume on any replica takes effect everywhere within about
  2 seconds (Requirement 13.4). A replica that writes a pause or resume invalidates its own cache
  entry immediately.
- A failed refresh never reuses a cached "not paused" value. The cache uses a store read that
  raises on error, and the app turns that into 503 `DEPENDENCY_UNAVAILABLE` on mutating and
  financial routes. The existing boolean methods `is_globally_paused` and `is_paused_for` keep
  returning `True` on error, so probe 3 of the M6 harness stays valid unchanged.
- `/api/v1/health` and `/api/v1/emergency/status` report the store-derived state.

### Checkout claims

- `CartRepository.claim_for_checkout(tenant_id, cart_id, claim_id, now) -> bool` replaces the
  `mark_processing` call at checkout entry. It runs
  `UPDATE carts SET status='PROCESSING', checkout_claim_id=?, checkout_claimed_at=? WHERE tenant_id=? AND cart_id=? AND status='ACTIVE'`.
  One changed row wins. `claim_id` is random (`secrets.token_hex(16)`).
- Releasing the cart back to `ACTIVE` and marking it `CHECKED_OUT` also match `checkout_claim_id`,
  so the original owner and a stale-claim handler can never both act on one claim.
- A loser that finds the cart `PROCESSING` gets 409 `CHECKOUT_IN_PROGRESS` (Requirement 13.3).
  Other non-`ACTIVE` states keep their current responses.
- A claim older than `AGENTPAY_CHECKOUT_CLAIM_TTL_SECONDS` (default 300) is not released
  automatically. It goes to the reconciler, which queries the provider by idempotency key first
  (§43), because a payment may exist.
- The striped in-process locks stay as a cheap first filter. The in-memory cart repository gets the
  same method under its existing lock.
- Because the claim is a column on the cart row, claim and cart status change in one statement and
  cannot disagree.

### DPoP `jti` replay

- Table `dpop_proof_jtis`: `tenant_id VARCHAR(64)`, `jti_hash CHAR(64)`, `expires_at TIMESTAMPTZ`.
  Primary key `(tenant_id, jti_hash)`, index on `expires_at`. `jti_hash` is the SHA-256 hex of the
  proof's `jti`, so the column length does not depend on attacker-chosen input.
- `INSERT ... ON CONFLICT DO NOTHING`; zero rows inserted means replay. `tenant_id` comes from the
  validated access token, never from a header. The insert runs last, after every other proof check,
  as ADR-0010 requires.
- A worker deletes expired rows. If the store is unreachable the proof is rejected with 503
  `DEPENDENCY_UNAVAILABLE`. A proof is never accepted without being recorded.

### Outage behaviour

Any `OperationalError` from these components raises `DependencyUnavailableError`. Mutating and
financial routes return 503 `DEPENDENCY_UNAVAILABLE`. Read-only catalog routes fall back to the
per-process in-memory limiter and keep serving (Requirement 13.5). During an outage the read budget
is therefore per replica, which is accepted because reads move no money.

### Redis upgrade path and trigger

Rate limits are the concern most likely to outgrow PostgreSQL, because every authenticated request
writes two bucket rows. Revisit with a Redis `RateLimiter` adapter when either holds, measured on
the target deployment:

- the rate-limit check (both buckets together) adds more than 5 ms at p95 per request, or
- writes to `rate_limit_buckets` plus `dpop_proof_jtis` exceed an agreed rate.

Measurement: the limiter records a `rate_limit_check_seconds` histogram, labelled by risk class
only, through `infrastructure/observability/meter.py`. Its default buckets start at 0.005 s, so the
5 ms condition reads directly from `GET /api/v1/metrics`: p95 is at most 5 ms when the 0.005 bucket
holds at least 95% of the count. The write-rate number is not set here (see Open Points).

The first pressure point is expected to be the tenant bucket, which is one row per tenant and risk
class updated by every request of that tenant on every replica. Concurrent requests for one tenant
queue on that row lock. Lock wait time on `rate_limit_buckets` is the early signal.

The upgrade, when triggered:

- `RedisRateLimiter` implements the same port. Refill and consume run atomically in one server-side
  Lua script with the same integer milli-token arithmetic and the Redis server clock.
- Keys are the same strings from the same key builder, so tenant namespacing (§51) carries over.
  `PEXPIRE` replaces the cleanup job.
- The Redis client is a new runtime dependency and goes through ADR-0018 (§147). Redis requires
  AUTH and TLS outside local, joins the `shared_state` readiness check, and keeps the outage
  behaviour above.
- Losing Redis state only refills buckets, which errs permissive for a short time. That is
  acceptable for rate limits. It is not acceptable for `jti` replay, where lost entries would
  accept replays inside the 120-second window, so `jti` records move to Redis only with persistence
  and replication configured, and otherwise stay in PostgreSQL.
- Checkout claims and emergency pause stay in PostgreSQL in every case. The claim belongs on the
  cart row, and pause is low-write.

## Tenant Scoping (§49–§51)

| Store | Tenant boundary |
| --- | --- |
| `rate_limit_buckets` | Platform table. Every key begins with the length-prefixed tenant namespace from the key builder. Design Property 17 tests distinct, non-colliding keys for IDs containing separators |
| `emergency_pause_records` | Platform table. Tenant scope is the row key `tenant:{tenant_id}`; `ALL` is the only cross-tenant row and only platform operators may write it (existing checks, `test_m7_multi_tenant_security.py`) |
| `carts.checkout_claim_*` | Tenant-owned table. Every claim, release, and checkout statement has `tenant_id` in its `WHERE` clause |
| `dpop_proof_jtis` | Platform table with `tenant_id` in the primary key, taken from the validated token |
| Pause read cache | Per-replica memory, keyed by the same scope strings as the table |

## Why

- No new runtime dependency. Production-like environments must use PostgreSQL once F-07 is fixed,
  pause already lives there, and the planned `database` readiness check (design C9) covers it.
- The checkout claim sits on the row it protects, so there is no window where claim and cart
  status disagree.
- One store to secure, back up, restore, and fail over until a measurement says otherwise.
- Each concern sits behind a port, so moving rate limits to Redis later changes one adapter and the
  factory wiring.

## Consequences

- **Database load.** Each authenticated read or mutating request runs two bucket transactions.
  Each DPoP request adds one insert. Pause reads drop from up to two `SELECT`s per mutating request
  to at most one per scope per second per replica. Connection pool size must cover the extra
  short transactions.
- **Budgets become cluster-wide.** The configured capacities now apply across all replicas.
  Deployments running several replicas today effectively had N times the budget and may see more
  429 responses after the change.
- **Error codes.** New 503 `DEPENDENCY_UNAVAILABLE` on mutating and financial routes when the store
  is unreachable. A pause-store outage now reports `DEPENDENCY_UNAVAILABLE` instead of
  `EMERGENCY_PAUSE_ACTIVE`; requests are still rejected. Concurrent checkout of one cart returns
  409 `CHECKOUT_IN_PROGRESS`.
- **Data model.** Migration `0009_shared_state_and_protocol_sessions` (task 18.2) adds
  `rate_limit_buckets`, `dpop_proof_jtis`, and `carts.checkout_claim_id` / `checkout_claimed_at`.
  It is additive and reversible.
- **Key format.** Rate-limit key strings change. They are in memory today, so nothing migrates.
- **Domain purity.** `RateLimitConfig` stays in `domain/safety.py`. The unused
  `InMemoryRateLimiter` moves out of the domain (task 20.1).
- **Docs.** `known-limitations.md` ~31–35 and the comment at `purchase_flow.py` ~203–206 are updated
  when task 20.3 lands.

## Affected Tests

Found by searching `apps/api/tests/` and `tests/` for `_paused_scopes`, `_emergency_paused`,
`is_emergency_paused`, `_cart_checkout_lock`, rate-limit key literals, `get_bucket_count`, and the
checkout loser message. None were run for this ADR, and none are modified by it.

- `apps/api/tests/unit/test_api_client_privilege_challenger.py` ~207 asserts
  `app._emergency_paused is False`, a private flag task 11.2 removes. Task 11.2 must assert through
  `is_emergency_paused` or the status endpoint instead, with a docstring citing ADR-0011 and F-22.
- `apps/api/tests/unit/test_api_auth.py` ~814 asserts `"tenant_01" in pause_body["scopes"]`. Today
  the response lists the local set, which holds both `tenant_01` and `tenant:tenant_01`. The table
  holds only `tenant:tenant_01`. If the response becomes store-derived, this assertion fails. See
  Open Points.
- Tests that pause and then check `is_emergency_paused` or `is_emergency_paused_for` on the same
  app (`test_api.py` ~302–314, `test_api_auth.py` ~506–895, `test_m7_multi_tenant_security.py`
  ~80–227, `tests/adversarial/stress_test_client_privilege.py` ~117–332) keep working because a
  write invalidates the writer's cache entry.
- `tests/adversarial/stress_test_m6_shared_operational_controls.py` probe 3 asserts the boolean
  methods return `True` on outage. Unchanged by the decision above. Task 11.1 adds the missing
  resume-on-the-other-app case as `test_f22_pause_resume_not_propagated.py`.
- `apps/api/tests/unit/test_cart_flow.py` ~867 uses `_cart_checkout_lock`, which stays.
- No test asserts the current checkout loser message or any rate-limit key string. The limiter
  tests (`test_rate_limiter.py`, `test_api_rate_limiting.py`) construct the in-memory adapter
  directly and are unaffected.

## Alternatives Rejected

- **Redis for everything** and **mixed**: see Options 2 and 3. Both stay available through the
  ports once a measurement justifies them.
- **Process-local state with sticky sessions**: see Option 4.
- **Advisory locks (`pg_advisory_xact_lock`) for checkout**: they give exclusion but leave no
  durable owner or age for a crashed claim, which the reconciler needs.

## Security Impact

- Closes the multi-replica part of F-09: rate limits, pause, and checkout exclusion hold under load
  balancing (§21, §48, §62; OWASP API4:2023 and API6:2023).
- Closes F-22: resume and pause propagate within about 2 seconds, and health reports one state.
- Removes the key collision between IDs containing `:`, which today could merge one tenant's bucket
  with another's.
- DPoP proofs become single-use across replicas (ADR-0010).
- Fails closed: an unreachable store blocks money-moving and mutating requests and never grants
  extra budget, accepts an unrecorded proof, or reads a stale "not paused".
- No new dependency and no new cryptography. SHA-256 is used only to fix the `jti` column length.

## Open Points for Checkpoint 3

1. **Write-rate ceiling.** The Redis trigger's write-rate number is not set, and no task in
   `tasks.md` measures it or the 5 ms p95 condition. Proposal: set the number from a load
   measurement on the target PostgreSQL before the first multi-replica deployment, and record it
   in this ADR.
2. **`dpop_proof_jtis` key.** design.md "Data Models" lists primary key `jti_hash` alone and calls
   the table tenant-neutral. ADR-0010 specifies uniqueness on `(tenant_id, jti)`. This ADR uses
   `(tenant_id, jti_hash)`, and the design row needs amending to match.
3. **Pause `scopes` response shape.** Decide whether pause, resume, and status responses keep
   listing both `tenant_01` and `tenant:tenant_01`, or list only the stored form and
   `test_api_auth.py` ~814 is updated citing this ADR. This is a public response change.
4. **Pause scope length.** `emergency_pause_records.scope` is `String(64)`
   (`infrastructure/database/models/emergency_pause.py` ~19), and tenant IDs are `String(64)`
   elsewhere (for example `models/tenant.py` ~19). `tenant:` plus a 64-character ID is 71
   characters. On PostgreSQL that insert would likely be rejected. Unverified; task 18.2 could
   widen the column.
5. **Process-local state this ADR does not cover.** Code reading found more per-replica state:
   - `PurchaseOrchestrator._daily_spend` (`purchase_flow.py` ~199–200, ~215–260) is the only
     ledger behind the per-agent daily spending limit. With N replicas an agent can spend up to N
     times its daily cap, and a restart resets the day to zero. This weakens a financial control
     (§18, §65), and no finding in the Gap_Register covers it. It should be recorded as a new
     finding and given a decision; a SQL ledger in this store is the natural fit.
   - `_loop_trackers` (`purchase_flow.py` ~195), the `AbuseDetector` per-IP dictionaries (F-23,
     ADR-0009), the webhook lock and processed-event set (F-29, F-08, ADR-0008) are handled by
     their own findings or ADRs.

## Revisit When

- Either Redis trigger condition above is met.
- Lock wait on `rate_limit_buckets` shows up in database metrics before the p95 trigger.
- A deployment spans regions, where PostgreSQL round trips for every request become too slow.
- Per-IP limits move to shared state (ADR-0009 "Revisit When"); they would reuse the key builder
  with a tenant-neutral namespace.
- The daily-spend ledger (Open Point 5) is decided, if it adds write load to this store.
