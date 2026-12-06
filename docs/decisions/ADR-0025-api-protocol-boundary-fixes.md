# ADR-0025: Bind ACP, AP2, and DPoP request boundaries to authenticated server state

## Status

Accepted for the launch readiness fixes coordinated as F-60 to F-63
(`.kiro/specs/launch-readiness-bug-fixes/`).

## Context

The Part B regressions in `apps/api/tests/unit/regressions/test_part_b_*.py` reproduced four
defects at the public API boundary:

- **F-60.** The ACP checkout-session idempotency key was `acp_{path}_{Idempotency-Key}` per tenant.
  A second agent in the same tenant that reused a key with the same body received the first
  agent's stored session. ADR-0016 section 2 already says the key is scoped to tenant,
  authenticated principal, and endpoint.
- **F-61.** An ACP update removed every cart line before it validated the new lines, so a rejected
  update emptied the cart. A cancel that arrived while `complete` held the cart checkout claim
  saved the session as `canceled`, and then `complete` charged the cart and overwrote the session
  with `completed`.
- **F-62.** `POST /api/v1/protocols/ap2/v0.2/checkouts/{session_id}/mandates` never loaded the
  checkout named in the path. Amount, currency, and merchant expectations came from the request
  body, line items were never compared, the caller's ownership and role were not checked before
  the single-use mandate was consumed, the Checkout Mandate `checkout_hash` was not compared with
  the supplied `checkout_jwt`, and Payment Mandate constraints replaced Checkout Mandate
  constraints with the same key. ADR-0016 section 3 step 8 requires binding to the AgentPay-priced
  cart.
- **F-63.** A DPoP-authenticated request was validated twice (early authentication and the main
  authentication gate), so the first valid request was rejected as a `jti` replay. The `htu`
  claim was resolved against the server's base URL, so relative and scheme-relative values were
  accepted, and comparison did not apply RFC 3986 section 6.2.2 and 6.2.3 normalization, which
  RFC 9449 section 4.3 says servers SHOULD use.

## Problem

Each route trusted a value the caller controls (an unscoped key, the request body, or the order of
concurrent requests) where it should have used authenticated identity or server-side state.

## Options

1. Document the gaps and leave behaviour unchanged.
2. Fix each boundary in the adapter and route that owns it, with no schema change.
3. Move ACP sessions and AP2 mandates into a new application service with its own persistence.

## Decision

Option 2.

- **ACP idempotency (F-60).** The stored key becomes
  `acp:{actor_kind}:{principal_id}:{endpoint}:{Idempotency-Key}`, where `actor_kind` is `agent`
  for agent credentials and the role value otherwise, and `principal_id` is the authenticated
  credential's principal. Same caller, same body: replay. Same caller, different body: 409
  `IDEMPOTENCY_KEY_REUSED` (unchanged). Different caller: independent request.
- **ACP update (F-61).** Lines are validated before any mutation. The replace runs while holding
  the orchestrator's per-cart lock; if any add fails, the original cart is restored before the
  error is returned.
- **ACP cancel and expire (F-61).** Both take the cart out of `ACTIVE` with the repository's
  atomic `claim_for_checkout` before the session status changes, then save the cart as
  `ABANDONED`. If the cart is `PROCESSING` the request fails with 409 `CHECKOUT_IN_PROGRESS`; if it
  is `CHECKED_OUT` it fails with 400 `CANNOT_CANCEL_COMPLETED` / `CANNOT_EXPIRE_COMPLETED`. A
  `complete` that lost the race sees a non-`ACTIVE` cart and fails without payment. Expire now
  abandons the backing cart, which it previously left `ACTIVE`.
- **AP2 binding (F-62).** Order of checks on the v0.2 route: emergency pause, body shape, tenant
  trust anchors configured (422 `untrusted_mandate`, as before), checkout exists (404
  `CHECKOUT_NOT_FOUND`), caller owns the checkout and has a commerce role (403, via
  `_check_actor_identity`), checkout is `open` (409 `CHECKOUT_NOT_OPEN`), then verification.
  Expected amount, currency, merchant, and line items come from the server-side cart. Optional
  body `expected_*` fields remain in the schema but must equal the server values, otherwise 422
  `AP2_BINDING_MISMATCH`. The verifier checks line items and `payee.id` before it consumes the
  mandate, so a mismatched mandate is not burned.
- **AP2 verifier (F-62).** A Checkout Mandate `checkout_hash` (and embedded `checkout_jwt`, if
  present) must match the supplied `checkout_jwt`. The merchant is read from the merchant-signed
  `checkout_jwt`; a Checkout Mandate `merchant_id` that differs is rejected. Each mandate's
  constraints are evaluated separately, so neither can replace the other's.
- **AP2 exact checkout identity (F-62 follow-up, 2026-12-02).** A signed mandate for one
  checkout must not verify against an identically priced second checkout. A new regression
  returned 200 VERIFIED for this substitution before the correction (1 failed, 10 deselected).
  The route passes its server-side checkout ID into verification; the signed checkout JWT must
  bind that ID through `session_id`/`checkout_id`, or `order_id` for the existing closed fixture
  shape. Check the identity before recording single-use consumption, so a rejected presentation
  leaves the intended checkout's mandate usable. Direct verifier callers that do not supply a
  server checkout expectation retain their existing signature/hash contract.
- **DPoP (F-63).** The main authentication gate reuses the credential from early authentication
  within the same request instead of validating the proof again. `htu` must be an absolute `http`
  or `https` URI with a host and no userinfo. Both `htu` and the request URI are compared after
  RFC 3986 normalization: lower-case scheme and host, default port removed, percent-encoded
  unreserved characters decoded, other percent-encodings upper-cased, dot segments removed, empty
  path as `/`, query and fragment dropped. Path case is kept.

## Why

Each fix uses identity or state that AgentPay already holds and already trusts, and none needs a
migration. Fail-closed ordering means a rejected AP2 request does not consume a mandate.

## Consequences

- **Public API changes.** ACP cancel and expire can return 409 `CHECKOUT_IN_PROGRESS`. Expire
  abandons the cart. The AP2 v0.2 route now returns 404 for unknown checkouts, 403 for foreign
  checkouts or non-commerce roles, 409 for closed checkouts, and 422 when the mandate or body
  disagrees with the cart. A caller that relied on body `expected_*` to pick the bound values
  must instead create the checkout first. DPoP clients must send an absolute `htu`.
- **Tests.** `test_property_24_ap2_mandates.py` step 5 posted a mandate to a checkout that was
  never created and expected 200; that expectation encodes F-62 and needs a real session.
- **Not changed.** A Checkout Mandate without `checkout_hash` is still accepted when the Payment
  Mandate `transaction_id` binds the checkout; requiring it would break existing fixtures and is
  left for a follow-up. Delegate SD-JWT hop verification, `aud`, and signed receipts remain as
  listed in ADR-0016. The update restore is in-process; a multi-process deployment relies on the
  checkout claim to keep payment single.

## Alternatives Rejected

- Option 1 leaves a cross-agent replay and a charge after a reported cancel.
- Option 3 is a larger refactor than the defects require.
- A blocking per-session lock for cancel was rejected: it waits behind a slow checkout instead of
  answering, and it is process-local.

## Security Impact

Closes a cross-agent response replay (OWASP API1), a reported-cancel-but-charged race, mandate
consumption without object or function level authorization (API1, API5), mandate binding to
caller-supplied values, and a DPoP `htu` check that accepted proofs not bound to this server.

## Revisit When

ACP or AP2 publish a new version, AgentPay adopts the AP2 SDK chain verifier, or ACP session
state moves to a shared store with compare-and-set updates.
