# ADR-0027: Persist intent context with approval requests

## Status

Accepted.

## Context

Cached execution fingerprints include the original action intent purpose. Human approval
execution reconstructs the action after a separate API round trip. The Approval record kept
only the policy explanation, not the action's original intent purpose, so the API reconstructed
a different purpose and rejected legitimate approved execution as an idempotency conflict.
The live Control Center also could not reliably explain the requester's purpose after refresh.

## Decision

Persist the original intent purpose as nullable, non-binding context on Approval. Preserve it
through approval lifecycle transitions and expose it in approval list/detail results. Approved
execution uses the stored context; a supplied conflicting purpose is rejected. The field is not
part of `ApprovalBinding` and cannot alter who may approve or the action, amount, merchant,
resource, version, tenant, agent, or principal authorized by the approval.

Add the nullable `approvals.intent_purpose` column. Existing approvals migrate with a null value;
legacy execution may use an explicitly supplied purpose or the prior endpoint default, while
fingerprint validation remains fail closed when stored evidence cannot establish a match.

## Consequences

- Approval resumption can reproduce the original idempotency semantics across HTTP requests.
- Approval screens can retain and present the user-provided reason across refreshes.
- The new field contains user-supplied text and must be treated as untrusted data, not authority.
- Existing rows remain readable without backfilling invented intent.

## Alternatives Rejected

- Excluding intent purpose from cached request fingerprints would permit changed user context to
  replay the same result and would weaken the accepted request-binding decision.
- Requiring every caller to retain and resend the exact purpose would break the Control Center's
  refresh/reconnect workflow and make API correctness depend on ephemeral client state.

## Security Impact

This is additive context only. It does not widen the exact approval binding or permit the model
to set policy. User-provided purpose remains untrusted. Conflicting supplied values are rejected.

## Revisit When

Approval UX or action-intent storage receives a versioned evidence/context model.
