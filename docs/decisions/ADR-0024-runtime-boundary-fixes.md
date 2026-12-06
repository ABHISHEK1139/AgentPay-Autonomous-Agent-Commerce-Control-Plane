# ADR-0024: Fence outbox completion and validate runtime request boundaries

## Status

Accepted for the launch readiness fixes coordinated as F55–F58.

## Context

The Part B local regressions reproduced overlapping in-process event delivery, stale outbox
workers reopening completed events, unsupported or ambiguous HTTP request framing reaching
application dispatch, provider-mapping saves reassigning another tenant's row, and encoded
numeric loopback URLs passing validation when DNS checks are disabled.

## Problem

Runtime coordination must preserve lease ownership and tenant scope. Request parsing must
reject unsupported framing before executing an action. Disabling DNS lookup must not disable
validation of addresses that operating-system resolvers recognize as numeric IP literals.

## Options

1. Add only process-local locks and depend on deployment configuration for the remaining boundaries.
2. Reserve in-flight event delivery, fence durable completion with the existing lease identity,
   reject ambiguous framing and numeric host syntax, and scope mapping writes by tenant.
3. Introduce new queue infrastructure, a new HTTP stack, and a new persistence schema.

## Decision

Use option 2 without a schema migration:

- EventBus reserves `(tenant_id, event_id)` before invoking subscribers. An overlapping delivery
  raises an explicit in-progress error; dispatchers leave it for retry rather than acknowledging
  work that has not completed. Successful deliveries retain the bounded deduplication cache;
  failed deliveries release their reservation.
- Both worker dispatchers pass the claimed worker ID and lease deadline to completion/failure
  updates. Repository updates compare tenant, event, processing status, owner, and deadline and
  reject expired or superseded claims. Legacy unfenced repository calls remain available for
  synchronous maintenance, but cannot reopen terminal events. In-memory claims return snapshots.
  SQL claim updates also compare eligibility atomically, including on SQLite.
- The built-in HTTP handler rejects all unsupported Transfer-Encoding, any combination with
  Content-Length, duplicate/comma-separated lengths, malformed lengths, and EOF before the
  declared body length. It does not read beyond a valid Content-Length. The ASGI wrapper keeps
  its cumulative received-byte cap; framing validation remains the ASGI server's responsibility.
- Provider-mapping saves query and update only their declared tenant and never change tenant
  ownership. A globally colliding mapping ID is rejected by the existing database primary key.
  Provider webhook routing retains its deliberate provider/account lookup before tenant discovery.
- Ambiguous decimal, octal, hexadecimal, and shortened numeric IPv4 spellings are rejected before
  optional DNS lookup. Canonical public IP literals still produce pinned validated targets.

## Why

The existing lease columns provide a compare-and-set fence without changing persisted records.
Rejecting unsupported framing and ambiguous numeric hosts is deterministic across operating
systems and does not require external resolution. Tenant-qualified mapping writes prevent the
verified reassignment while retaining the signed-webhook tenant-discovery path.

## Consequences

- Outbox delivery remains at least once across processes and crashes. External side effects still
  require idempotent subscribers; an in-process cache does not provide distributed exactly-once
  delivery. A skipped overlapping claim may wait until its lease expires before acknowledgement.
- Encoded numeric URLs and ambiguous HTTP requests that previously reached dispatch now fail
  closed. Canonical addresses and complete JSON requests retain their existing behavior.
- Both worker runtimes must use the same lease-fencing protocol.
- The inventory ORM update observation is not classified as a cross-tenant defect: its lookup is
  tenant-qualified and its primary key is globally unique. Its regression verifies actual
  wrong-tenant read/release denial instead of inferring an exploit from SQL text alone.

## Alternatives Rejected

Process-local locking alone cannot fence a replacement worker in another process. New queue,
HTTP, or schema infrastructure is unnecessary for these demonstrated boundary defects.

## Security Impact

Prevents avoidable duplicate local dispatch, stale outbox state rollback, execution of malformed
HTTP bodies, cross-tenant mapping reassignment, and numeric-IP validation bypass in no-DNS mode.
It does not claim that all outbound hostname use is safe when DNS validation is disabled.

## Revisit When

Subscribers require stronger cross-process delivery guarantees, additional transfer encodings
are supported, or tenant-specific provider accounts require a revised transaction identity model.
