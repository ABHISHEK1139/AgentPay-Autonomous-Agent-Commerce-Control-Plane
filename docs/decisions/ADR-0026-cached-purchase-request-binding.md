# ADR-0026: Bind cached purchase results to execution semantics

## Status

Accepted for the focused purchase idempotency binding correction.

## Context

Purchase and cart replay currently compare action ID, amount, and currency. They return
cached financial results before validating caller ownership, execution parameters, operation
type, or approval identity. A changed request can therefore receive another operation's result.
The entry points already normalize omitted idempotency keys to the action-derived default.

## Problem

Reject changed execution requests before returning a cached result, while preserving identical
retries, useful money-conflict diagnostics, and safe replay of historical records.

## Options

1. Add individual comparisons to each replay branch and keep extending them independently.
2. Store a versioned canonical request fingerprint in the existing result_data JSON and share
   replay validation, with explicit persisted-evidence checks for legacy records.
3. Add a new table or change the idempotency key namespace.

## Decision

Use option 2. New records add `request_fingerprint` to result_data without a schema migration.
The fingerprint hashes deterministic JSON containing the action's tenant, principal, agent,
ID, domain, action, resource type/ID, version, amount (including absence), authorization mode,
intent purpose/budget, execution operation, variant/quantity or explicit cart ID, and approval
ID (including absence). The hash format is versioned. Exclude requested_at and trace metadata:
the API recreates timestamps on an otherwise identical retry. Retain the existing action-ID
request_hash for historical compatibility. Validate operation type and existing money/action-ID
diagnostics before comparing the fingerprint. Approved and autonomous calls bind different
approval identities even when their storage operation type is the same.

Records without a fingerprint use tenant-scoped persisted evidence. A single purchase requires
its stored order, matching buyer/agent, amount, variant, quantity, and a product/variant resource
that resolves to that order. A cart checkout requires the exact persisted cart, matching
buyer/agent and resource, and matching persisted order lines when orders exist. Declined cart
records may establish ownership from the cart without orders. Missing or inconsistent evidence
fails closed with an idempotency conflict; do not infer ownership from a caller-supplied action
ID. Legacy approved replay also requires an explicitly stored matching approval ID and exact
approval binding: old records that never retained approval identity cannot prove which approval
was executed and fail closed. Legacy records cannot prove historical intent or action version;
this bounded compatibility path does not claim full historical request reconstruction.

## Why

One canonical fingerprint covers request semantics consistently across all four entry points.
The additive JSON field keeps storage compatible and avoids inventing unavailable historical
identity. Comparing persisted ownership preserves safe legacy autonomous replay.

## Consequences

Changed payloads and operation collisions return IDEMPOTENCY_CONFLICT. Identical requests with
new timestamps replay normally. Legacy records with insufficient evidence require investigation
instead of receiving a potentially foreign cached result. Default key normalization remains.
Approval creation deduplication, concurrent claims, and exception compensation are separate work.

## Alternatives Rejected

Independent field lists drift between branches. New persistent schema and key namespaces are
unnecessary for this correction and could orphan existing cached results.

## Security Impact

Strengthens the public request and cached-storage boundary without changing payment execution,
policy, tenant partitioning, approval authority, or production credentials. Rejected replay must
cause no payment, inventory, spend, cart, or approval mutation.

## Revisit When

Action execution gains additional semantic fields, historical requests become durably stored,
or idempotency claims acquire an atomic execution lifecycle.
