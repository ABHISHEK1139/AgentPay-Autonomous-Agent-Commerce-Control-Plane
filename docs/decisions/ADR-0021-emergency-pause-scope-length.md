# ADR-0021: Preserve full tenant IDs in emergency-pause scopes

## Status

Accepted

## Context

Tenant identifiers are stored as `String(64)`, while the emergency-pause primary key prefixes
tenant scopes with `tenant:`. A valid tenant therefore produces a 71-character scope that the
original `String(64)` column cannot represent on PostgreSQL.

## Problem

The kill switch must work for every valid tenant. A database length rejection can prevent an
operator from pausing a tenant and violates the fail-closed emergency-control requirement.

## Options

1. Widen the scope column to 71 characters.
2. Store structured scope type and tenant ID in separate columns.
3. Hash the scope key while retaining the readable scope in a non-key column.

## Decision

Widen `emergency_pause_records.scope` to `String(71)` in migration `0012_emergency_pause_scope`.
Existing rows survive because SQL/PostgreSQL can widen a variable-length character column without
rewriting their values.

## Why

Option 1 is the smallest change and preserves the existing key format and repository contract.
Options 2 and 3 add schema and lookup complexity without a demonstrated storage constraint.

## Consequences

Downgrading to 64 characters is safe only when no row uses the newly supported lengths; operators
must shorten or archive such scopes first. Migration tests verify the round trip with existing
short scopes and the maximum-length tenant scope after upgrade.

## Alternatives Rejected

Structured columns and hashed keys were rejected as unnecessary for a seven-character prefix.

## Security Impact

The emergency kill switch can persist and enforce a pause for every tenant ID accepted by the
tenant registry. No authorization or tenant-scoping behavior changes.

## Revisit When

A different scope format introduces a longer prefix or the pause model becomes multi-dimensional.
