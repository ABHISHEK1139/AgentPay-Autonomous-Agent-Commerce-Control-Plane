# ADR-0033: Durable purchase execution ownership and bounded checkout recovery

## Status

Accepted for implementation, 2026-12-06. Extends ADR-0011, ADR-0026 and ADR-0032.

## Context

F-67 permits identical handlers to pass separate idempotency cache reads before either
persists an outcome. F-65 has no scheduled safe stale-cart recovery: absence of a local
payment record cannot prove that a provider did not receive a request before a crash.

## Problem

Serialize execution across handlers and process restarts without authorizing another
financial submission on lease expiry. Recover only checkouts whose durable evidence
proves that resource mutation and provider dispatch have not begun.

## Options

- Process-local locks do not coordinate independent replicas or survive a restart.
- Expiring execution leases permit unsafe takeover after an uncertain provider request.
- Durable operation ownership with explicit irreversible stages provides a bounded,
  fail-closed recovery path alongside existing idempotency result records.

## Decision

Use one tenant/key-scoped durable execution ownership record with a unique owner token,
operation identity and request fingerprint. Acquisition is atomic; identical contenders
receive HTTP 409 `IDEMPOTENCY_IN_PROGRESS` before policy allocation or approval consumption.
Existing request-binding validation still rejects changed requests. All four autonomous
and approved purchase/cart entry points use the same mechanism and keep ownership until
the execution result is persisted. Approved continuation remains explicit and bound to
the stored approval; it does not bypass the existing request fingerprint checks.

Lifecycle: `CLAIMED`, `EFFECTS_STARTED`, `DISPATCH_STARTED`, `FINISHED`, `CANCELLED`.
Record `EFFECTS_STARTED` with an owner-conditioned transition before spend allocation,
inventory reservation or approval consumption, and `DISPATCH_STARTED` before entering
the provider create port. Persist payment correlation as soon as validated evidence is
available. Never reclaim `EFFECTS_STARTED` or `DISPATCH_STARTED` merely because it is old.
Exceptions after effects start remain blocked unless a stored result supports replay;
this deliberately favors safety over automatic retry of ambiguous execution.

Bind cart claims to the execution owner. Acquiring a cart checks tenant, execution key,
owner token, cart identity, `cart_checkout` operation, `CLAIMED` phase and absence of a
payment correlation atomically with the cart transition. SQL holds the execution-row
write lock and performs the cart CAS in the same transaction against the same database;
memory holds the execution lock before the cart lock. A read followed by an independent
cart CAS is insufficient: recovery could retire the execution between those operations,
and a handler crash could then leave an untracked `PROCESSING` cart. Only explicitly
non-durable construction omits the execution guard.

Guarded SQL repositories require the identical Engine object and independently managed
sessions. Check the acquired Connection's effective execution options and raw driver
transaction configuration before taking the execution lock, then verify SQLite's actual
`in_transaction` or PostgreSQL's transaction status after the lock statement and before
cart CAS. AUTOCOMMIT or transaction loss fails closed; SQLAlchemy's logical transaction
object alone does not prove that the database still holds the lock (F-104).

A bounded worker sweep in both runtimes may
cancel only an untouched `CLAIMED` operation using CAS, then conditionally release the
matching cart claim. The original handler must win its stage transition before any
effects, so a recovered handler cannot resume financial execution. Legacy claims without
durable operation evidence remain closed. Existing durable payment polling budgets are
the only automatic provider-observation path; cart recovery adds no independent poll loop.

## Consequences

An additive migration stores execution ownership. Memory and SQL adapters implement the
same atomic transitions; SQL ownership must be validated on PostgreSQL as well as SQLite.
Successful result persistence followed by handler interruption is replayable; missing or
incomplete results after effects begin require reconciliation rather than reexecution.
This change does not promise recovery of arbitrary partially reserved inventory: existing
inventory APIs lack durable reservation ownership. Such cases retain their locks and
resources pending operator review. Provider create and capture semantics are unchanged.

Ownership writes require an engine-bound SQL session factory with independent commits.
A caller-owned session or connection, including a session factory bound to such a
connection, cannot provide durable dispatch evidence and is rejected before effects.
Completed identical retries replay the original payment/order identities; an HTTP 200
replay does not consume approval or inventory again. Changed request fingerprints are
conflicts, while active identical executions receive the documented in-progress response.
Approval binding and caller identity are checked before acquisition so an unauthorized
attempt cannot reserve another principal's execution key.
For fresh unapproved requests this includes registered agent/principal authorization
before acquisition, followed by a second authorization check inside the owned execution
(F-105). Approval-context restoration also checks caller access before reading or comparing
persisted purpose text (F-106).

## Alternatives Rejected

An empty per-cart payment lookup, arbitrary claim TTL, or retrying a charge cannot prove
non-submission. Automatic compensation based on aggregate inventory is also unsafe.

## Security Impact

All access and CAS operations include tenant identity. Owner tokens fence stale writers.
Storage failure prevents execution. No model, clock timeout or caller metadata grants
permission to repeat a payment. Uncertain remote effects retain resource ownership.

## Revisit When

Durable operation-owned inventory reservations and an authoritative provider operation
lookup support broader atomic preparation, compensation and crash recovery.
