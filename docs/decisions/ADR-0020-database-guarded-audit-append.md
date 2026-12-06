# ADR-0020: Database-Guarded Audit Chain Append

## Status

Accepted (2026-11-30). Reproduced by F-51 before implementation.

## Context

`SqlAlchemyAuditRepository` serializes appends with a process-local tenant lock. Two API
processes can read the same latest event, derive different successors from it, and commit
both. The rows remain present, but the tamper-evident chain forks and verification fails.

## Problem

How should independent processes append to one tenant's audit chain without losing events or
silently creating multiple successors for the same predecessor?

## Options

1. Rely on the process-local lock. Rejected: it does not cross process boundaries.
2. Lock a tenant row in PostgreSQL. Viable, but SQLite has no row-level `FOR UPDATE`, and the
   project supports SQLite for local and test deployments.
3. Enforce unique `(tenant_id, previous_event_hash)` and retry conflicted appends. Selected.
4. Assign sequence numbers under a separate counter row. Rejected for this change: it expands
   the persistent model and requires a wider event-format migration.

## Decision

Add a unique index on `(tenant_id, previous_event_hash)`. `record_event` inserts its candidate
successor with `ON CONFLICT DO NOTHING`; a conflict rolls back and re-reads the authoritative
latest event. Retries are bounded, with a sanitized dependency-unavailable error on exhaustion.
Direct `append` remains an exact-event insertion and cannot overwrite or fork an existing link.

## Why

The uniqueness constraint makes the invariant database-enforced across every writer. Optimistic
retry preserves all events and works on both PostgreSQL and SQLite without distributed locks.

## Consequences

- Existing databases with a forked chain must be investigated before migration; the migration
  deliberately fails rather than deleting audit evidence.
- Audit inserts may retry under contention; a hard bound prevents infinite loops.
- The process-local lock remains a fast-path optimization, not the correctness boundary.
- Alembic revision `0011_audit_chain_append_unique` adds the constraint.

## Alternatives Rejected

Application-only locking is insufficient. Timestamp ordering alone cannot identify a unique
successor because clocks and concurrent commits can tie or move backwards.

## Security Impact

Prevents silent audit-chain fork creation and preserves one verifiable successor per event.
The change does not claim external anchoring, WORM storage, or certification.

## Revisit When

Audit volume requires partitioning or an externally anchored append-only ledger.
