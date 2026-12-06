# ADR-0023: Provider evidence and pending payment settlement

## Status

Accepted, 2026-12-01, for launch-readiness F-39/F-49 (coupled release).

## Context

A Razorpay order is not an authorized or captured payment. Correcting its mapping exposes
checkout paths that currently confirm orders without successful payment evidence. Delayed
settlement must preserve inventory and spend allocations and safely settle every linked order.

## Problem

Represent pending payments honestly without losing durable safety allocations or allowing
webhook replay, polling, or restarts to duplicate financial effects.

## Options

1. Keep treating order creation as successful payment: violates §41 and F-39.
2. Reject every pending response and release resources: risks overselling/overspending when
   a provider later captures the original payment.
3. Persist pending orders and allocations; settle only on verified provider evidence.

## Decision

Use option 3. CREATED and PENDING create PENDING_PAYMENT orders and EXECUTING results;
cart claims stay PROCESSING. Retain inventory and the original day's daily-spend allocation.
CAPTURED/AUTHORIZED immediate results preserve existing confirmed behavior. UNKNOWN stays
fail closed with no blind charge retry. Verified webhook or polling settlement confirms all
linked orders after identity, amount, currency, and state-machine validation. A verified
failure cancels orders and releases retained allocations once, including after UTC midnight.
Use a durable allocation identity where needed to make release idempotent across replicas.

Razorpay created/attempted/unknown statuses never become payment authorization, including
in polling; auto_capture is not evidence. Timeouts never replace stored monetary identity
with fabricated defaults. Missing currency is quarantined or a typed unverifiable error.

## Why

This preserves the payment/order distinction and the existing no-blind-retry policy while
allowing asynchronous providers to work. F-39 and F-49 cannot be released independently.

## Consequences

Pending actions remain in progress until provider evidence resolves them. Resource capacity
stays reserved during that interval. Settlement paths must share lifecycle logic and retain
tenant scope and idempotency. The application depends on ports, never concrete outer adapters.
Regression evidence and existing-test corrections are documented in the spec design.

## Alternatives Rejected

Inferring success from configuration, a redirect, or order creation is unsafe. Releasing a
potentially captured payment's financial allocation permits later purchases to exceed the cap.

## Security Impact

Strengthens payment truth without weakening signature, replay, terminal state, approval,
tenant, policy, or money controls. No live-money credentials or production settings change.

## Revisit When

Provider-hosted checkout completion is added or inventory reservations acquire an explicit
provider-aware expiry policy.
