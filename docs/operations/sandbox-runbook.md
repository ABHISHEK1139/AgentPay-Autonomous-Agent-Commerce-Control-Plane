# Razorpay Sandbox Integration Runbook

> **Document Status**: Operational Guide & Runbook (`ADR-0008`, Updated Milestone M2d)  
> **Governing Specifications**: `AGENTS.md` (§39, §43, §151), `ADR-0008`  
> **Last Updated**: 2026-12-07

---

## 1. Overview

AgentPay connects to payment gateway sandbox APIs (e.g. Razorpay Sandbox) to execute realistic payment orders, authoritative status queries, refund processing, and webhook reconciliation without exposing real money.

> [!IMPORTANT]
> **Production Financial Invariant (§151)**: AgentPay operates strictly in `mock` or `sandbox` modes. Live-money payment capture is disabled. Never use production credentials (`rzp_live_...`).

---

## 2. Prerequisites & Credentials Setup

1. **Create Razorpay Test Account**:
   - Register at [dashboard.razorpay.com](https://dashboard.razorpay.com).
   - Ensure the account is toggled to **Test Mode** (orange indicator in dashboard).
2. **Generate API Keys**:
   - Navigate to **Settings → API Keys → Generate Test Key**.
   - Copy `Key ID` (prefix `rzp_test_`) and `Key Secret`.
3. **Configure Webhook Endpoint**:
   - Navigate to **Settings → Webhooks → Add New Webhook**.
   - **URL**: `https://<your-ingress-domain>/api/v1/webhooks/razorpay` (dedicated Razorpay route; generic `/api/v1/webhooks/payments` is disabled `404` in `production` per ADR-0008)
   - **Secret**: Enter a cryptographically strong webhook secret.
   - **Active Events**:
     - `payment.authorized`
     - `payment.captured`
     - `payment.failed`
     - `order.paid`
     - `refund.processed`

---

### Minimal credentialed provider observation

For a provider-only check, no database, running AgentPay server, GPU, model key, or
public webhook endpoint is required. Supply `RAZORPAY_KEY_ID` (a test-mode key),
`RAZORPAY_KEY_SECRET`, and `RAZORPAY_WEBHOOK_SECRET` through your shell or secret manager,
then run from the repository root:

```bash
uv sync --frozen
AGENTPAY_RUN_LIVE=1 uv run pytest -rA apps/api/tests/live/test_razorpay_live.py
```

In PowerShell, set `$env:AGENTPAY_RUN_LIVE="1"` before the same `uv run pytest` command.
Missing or placeholder credentials produce **skips**, which are not provider evidence.
These tests create unpaid sandbox orders and query their status. A new order remains
`CREATED`; creating it does not prove payment authorization or capture. The legacy
`test_razorpay_live_e2e_flow` name identifies an **adapter observation**, not a completed
control-plane purchase.

A successful observation writes a redacted `docs/engineering/live-results/razorpay-<date>.json`.
Its scope and unverified steps are explicit: the webhook payload is generated locally,
the repeated status read does not inject a timeout, and no duplicate create is submitted.
Do not cite that report as proof of a provider-delivered webhook, provider-side
idempotency, captured payment, or end-to-end recovery. Record the source commit and
command alongside a real report; do not replace missing provider evidence with mock output.

For a completed control-plane demonstration, additionally seed an authorized agent,
catalog and policy, submit through AgentPay, complete the provider's test checkout,
and observe settlement through the signed provider webhook or authoritative polling.
Retain the action, order, payment, provider and audit correlation IDs with secrets removed.
The application order should become `CONFIRMED` only with the required payment evidence.
No completed credentialed demonstration is established by this runbook itself.

---

## 3. Environment Configuration & Startup

Configure environment variables via shell or secret manager:

```powershell
# Set Sandbox Mode and Razorpay Provider
# (Both "razorpay" and "razorpay_sandbox" are accepted; "razorpay" normalizes to "razorpay_sandbox" in sandbox mode)
$env:AGENTPAY_ENVIRONMENT="sandbox"
$env:AGENTPAY_PAYMENT_PROVIDER="razorpay"

# Razorpay Test Credentials (requires valid test keys from dashboard.razorpay.com)
$env:RAZORPAY_KEY_ID="rzp_test_EXAMPLE12345"
$env:RAZORPAY_KEY_SECRET="your_test_secret_here"

# Dedicated distinct webhook secrets (no shared AGENTPAY_WEBHOOK_SECRET fallback in sandbox/production, CV-5/CV-6)
$env:RAZORPAY_WEBHOOK_SECRET="your_distinct_razorpay_webhook_secret_here"
$env:STRIPE_WEBHOOK_SECRET="your_distinct_stripe_webhook_secret_here"
$env:AGENTPAY_X402_SIGNING_SECRET="your_32_byte_minimum_x402_signing_secret_here"

# Database Connection (SQLite or PostgreSQL — required in sandbox/production, CV-1)
$env:DATABASE_URL="sqlite:///agentpay_sandbox.db"
```

### 3.2 Advisory AI Intelligence Configuration (Any OpenAI-Compatible Provider)

AgentPay supports any OpenAI-compatible advisory endpoint. Model evaluations are
strictly advisory and sit below the deterministic policy boundary (§2.1, §23).
Use the provider-neutral configuration for Ollama, vLLM, LM Studio, or any hosted
endpoint that exposes `/v1/chat/completions`:

```powershell
$env:AGENTPAY_DECISION_ENGINE="openai_compatible"
$env:AGENTPAY_MODEL_API_KEY="ollama-local"
$env:AGENTPAY_MODEL_BASE_URL="http://127.0.0.1:11434/v1"
$env:AGENTPAY_MODEL_NAME="llamacpp:2cf98652fdc60fbb161f69c1c5cd5cca671992211d1214edb11dabeb56434a0d"
$env:AGENTPAY_MODEL_PROVIDER_NAME="ollama"
# Required only for explicitly trusted local/private endpoints:
$env:AGENTPAY_MODEL_ALLOW_PRIVATE_NETWORK="true"
```

For a hosted provider, keep private-network access disabled and replace the
endpoint, model, and API key:

```powershell
# OpenRouter-compatible example
$env:AGENTPAY_DECISION_ENGINE="openai_compatible"
$env:AGENTPAY_MODEL_API_KEY="provider-api-key"
$env:AGENTPAY_MODEL_BASE_URL="https://provider.example/v1"
$env:AGENTPAY_MODEL_NAME="provider/model"
$env:AGENTPAY_MODEL_PROVIDER_NAME="provider"

# Dedicated OpenRouter mode remains supported:
# $env:AGENTPAY_DECISION_ENGINE="openrouter"
# $env:OPENROUTER_API_KEY="sk-or-v1-..."
```

### 3.3 Startup Health Verification

Launch AgentPay with database migrations:

```powershell
# Apply schema migrations
uv run alembic upgrade head

# Launch API server
uv run agentpay serve --port 8000
```

Verify startup diagnostics via the health probe:

```powershell
curl http://127.0.0.1:8000/api/v1/health
```

Expected response confirms sandbox mode:
```json
{
  "status": "healthy",
  "emergency_paused": false,
  "version": "1.0.0-mvp",
  "environment": "sandbox",
  "payment_provider": "razorpay_sandbox",
  "decision_engine": "mock"
}
```

---

## 4. Exercising an End-to-End Sandbox Transaction

### Step 1: Submit Autonomous Purchase

Submit an `ActionRequest` under configured spending limits:

```powershell
curl -X POST http://127.0.0.1:8000/api/v1/actions `
  -H "Authorization: Bearer test_bearer_agent_token" `
  -H "Content-Type: application/json" `
  -d '{
    "tenant_id": "tenant_01",
    "principal_id": "user_01",
    "agent_id": "agent_01",
    "domain": "commerce",
    "action": "purchase",
    "resource": {"type": "product_variant", "id": "var_01"},
    "amount": {"minor_units": 149900, "currency": "INR"},
    "intent": {"purpose": "developer hardware procurement"}
  }'
```

### Step 2: Inspect Provider Mapping

Verify that AgentPay created a Razorpay order and recorded the internal mapping:
- `provider`: `"razorpay"`
- `provider_order_id`: `"order_..."`
- `attempt_id`: Assigned internal UUID

### Step 3: Observe Provider Delivery or Run a Separate Simulation

For real-provider evidence, complete the provider's test checkout and observe its signed
webhook delivery. A locally signed `payment.captured` fixture can exercise the handler,
but must be labelled a simulation:

```powershell
# Compute HMAC-SHA256 signature over raw JSON bytes (including created_at within 86400s past / 300s future)
# Send to /api/v1/webhooks/razorpay with header X-Razorpay-Signature: <hex_digest>
```

Verify that AgentPay:
1. Validates the signature using `hmac.compare_digest` and verifies signed `created_at` freshness.
2. Resolves the transaction exclusively through `provider_mappings` (`F-03`).
3. Derives replay identity `event:entity_id:created_at` and records the event in `provider_webhook_events` (`0008_webhook_replay_identity`) to prevent replay.
4. Settles the action to `COMPLETED` and the order to `CONFIRMED` only after validating
   the payment evidence and its exact amount, currency, tenant and transaction identity.

---

## 5. Failure Injection & SAGA Compensation Testing

### Injected Decline Simulation
1. Transact using a failing card number or simulate a `payment.failed` event from Razorpay.
2. Confirm the SAGA orchestrator:
   - Sets payment attempt status to `PaymentStatus.DECLINED` or `FAILED`.
   - Automatically executes compensating action: releases reserved inventory.
   - Appends a failure event to the SHA-256 audit ledger.

### Timeout & Authoritative Query
1. Inject a network delay during payment capture.
2. Ensure AgentPay does **not** blindly retry the charge.
3. Observe `PaymentReconciler` querying `GET https://api.razorpay.com/v1/payments/<payment_id>` to read authoritative provider state.

---

## 6. Troubleshooting & Common Errors

| Error Code / Symptom | Root Cause | Remediation |
|---|---|---|
| `ConfigValidationError` (`RAZORPAY_KEY_ID` / `AGENTPAY_X402_SIGNING_SECRET`) | Missing, placeholder, or `< 32`-byte secret in `sandbox`/`production` | Set distinct non-placeholder credentials before startup (CV-1..CV-7). |
| `INVALID_WEBHOOK_SIGNATURE` / `STALE_WEBHOOK_TIMESTAMP` (401) | Webhook secret mismatch, out-of-window `created_at`, or body modified by proxy | Verify `RAZORPAY_WEBHOOK_SECRET` (or `_PREVIOUS` rotation window) matches provider dashboard and proxy preserves raw bytes. |
| HTTP `202` `{"status": "QUARANTINED"}` | Webhook arrived for an unmapped order or mismatched tenant hint | Verify order was initiated via AgentPay orchestrator so `provider_mappings` exists (`ADR-0008`). |
| HTTP `200` `{"status": "DUPLICATE"}` | Webhook replayed by provider | Normal operation: durable deduplication prevented duplicate transition (`ADR-0008`). |
