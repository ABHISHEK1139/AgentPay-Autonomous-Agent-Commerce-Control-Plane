# AgentPay Quickstart Guide

> **Run a local mock purchase and human approval flow.**

AgentPay is an agent action-control and transaction platform. It allows AI agents to perform real-world actions on behalf of humans and organizations while strictly enforcing identity, authorization, spending policies, evidence verification, human approvals, and cryptographic auditability.

---

## 1. Prerequisites

You only need Python 3.12+ and `uv` (the fast Python package manager).

### Installing `uv` (if not already installed)

- **macOS / Linux:**
  ```bash
  curl -LsSf https://astral.sh/uv/install.sh | sh
  ```
- **Windows (PowerShell):**
  ```powershell
  powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
  ```

---

## 2. Setup Your Environment

Clone the repository and synchronize the environment:

```powershell
# Install the locked dependencies into a virtual environment (.venv)
uv sync --frozen
```

`uv sync --frozen` uses `uv.lock`. You do not need to manually activate the virtual environment; prefix commands with `uv run`. Run all commands below from the repository root.

---

## 3. Launch the Live HTTP Server

AgentPay comes with a developer-preview multi-threaded HTTP server and CLI.
This guide uses the default `local` environment, in-memory repositories, and mock payment and decision providers. Use a clean shell without database or provider configuration overrides (`DATABASE_URL`, `AGENTPAY_DATABASE_URL`, `AGENTPAY_ENVIRONMENT`, `AGENTPAY_PAYMENT_PROVIDER`, or `AGENTPAY_DECISION_ENGINE`), and leave demo seeding enabled. No provider credentials are needed; live-money processing is disabled:

```powershell
# Launch the API server on http://127.0.0.1:8000 with pre-seeded demo data
uv run agentpay serve
```

### CLI Command Options

```text
Usage: agentpay serve [OPTIONS]

Options:
  --host TEXT         Host interface [default: 127.0.0.1]
  --port INTEGER      Port [default: 8000]
  --with-web          Serve pre-built web dashboard SPA from apps/web/dist
  --db TEXT           Optional database URL (defaults to AGENTPAY_DATABASE_URL / in-memory in local)
```

In another terminal, check server health:

```powershell
uv run agentpay health --url http://127.0.0.1:8000
```
Output:
```text
[+] AgentPay is healthy (HTTP 200)
{
  "status": "healthy",
  "emergency_paused": false,
  "version": "1.0.0-mvp",
  "environment": "local",
  "payment_provider": "mock",
  "decision_engine": "mock"
}
```

You can also inspect live readiness, Prometheus metrics (requires operator bearer token by default), and OpenAPI specifications:
- **Readiness Probe**: `http://127.0.0.1:8000/api/v1/ready`
- **Metrics (Authenticated)**: `http://127.0.0.1:8000/api/v1/metrics`
- **OpenAPI Schema**: `http://127.0.0.1:8000/openapi.json`

---

## 4. Optional: Run the Background Outbox Worker

The worker handles outbox delivery, reconciliation sweeps, and approval expiration. Skip it for this in-memory quickstart: a separate worker process has its own in-memory state and cannot process the API process's data. For a persistent setup, point both processes at the same database with `--db` or the database environment configuration:

```powershell
# Run only when configured to share the API's persistent database
uv run agentpay worker --interval 2.0
```

---

## 5. Your First Autonomous Agent Transaction

The pre-seeded demo environment comes with:
- **Tenant ID**: `tenant_01`
- **Agent ID**: `agent_01`, acting for `user_01` (autonomous threshold: ₹2,000 / 200,000 minor units; hard per-transaction ceiling: ₹20,000 / 2,000,000 minor units)
- **Product / variant**: `prod_01` / `var_01` (Pro Laptop, ₹1,299 / 129,900 minor units)
- **Approval product / variant**: `prod_02` / `var_02` (Enterprise Server Rack, ₹5,000 / 500,000 minor units)
- **Agent credential**: `X-API-Key: apk_test_agent_key_tenant_01`
- **Human admin credential**: `Authorization: Bearer test_bearer_admin_token`, authenticated as `usr_admin_01`

These are public local demo credentials, not production credentials. Every tenant-scoped request also needs `X-Tenant-ID: tenant_01`; the SDK supplies it from `tenant_id`.

### Option A: Using the Python Developer SDK

```python
from agentpay_sdk import AgentPay

# Initialize the client pointing to your local mock server
client = AgentPay(
    base_url="http://127.0.0.1:8000",
    tenant_id="tenant_01",
    api_key="apk_test_agent_key_tenant_01",
)

# 1. Discover catalog products
catalog = client.catalog.list_products()
products = catalog["products"]
print(f"Discovered {len(products)} products in catalog:")
for p in products:
    print(f" - {p['product_id']}: {p['name']}")

# 2. Execute an autonomous purchase under the spending limit
response = client.actions.request_purchase(
    principal_id="user_01",
    agent_id="agent_01",
    product_id="prod_01",
    variant_id="var_01",
    amount_minor=129900,
    currency="INR",
    intent_purpose="Autonomous hardware requisition",
)

print(f"Purchase Status: {response['status']}")
print(f"Order ID: {response['order_id']}")
print(f"Action Request ID: {response['action_id']}")
```

### Option B: Using HTTP Directly (PowerShell)

Define the headers in the client terminal, then submit the flat request fields:

```powershell
$agentHeaders = @{
    "X-API-Key" = "apk_test_agent_key_tenant_01"
    "X-Tenant-ID" = "tenant_01"
}
$purchase = @{
    action_id = "act_demo_01"
    principal_id = "user_01"
    agent_id = "agent_01"
    resource_id = "prod_01"
    variant_id = "var_01"
    amount_minor = 129900
    currency = "INR"
    intent_purpose = "Hardware upgrade for CI agent"
} | ConvertTo-Json

Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/v1/actions `
    -Headers $agentHeaders -ContentType "application/json" -Body $purchase
```

Both options return `status: COMPLETED`, `decision: ALLOW`, and non-null `order_id` and `payment_id` with the default mock provider. Option B returns `action_id: act_demo_01`; SDK-generated action IDs vary. This is a simulated payment, not a provider sandbox transaction.

---

## 6. Human Approval Flow (Exceeding Spending Limits)

When an agent attempts a transaction that exceeds its autonomous policy limit (or triggers risk policies), AgentPay **fails closed** and routes the action for human review:

1. **Trigger Human Review**:
   Use `var_02` at its seeded price of ₹5,000 (500,000 minor units), above the ₹2,000 autonomous threshold and below the hard ceiling. Reuse `$agentHeaders` from Option B (define it first if you used the SDK):
   ```powershell
   $highValuePurchase = @{
       action_id = "act_demo_high_value"
       principal_id = "user_01"
       agent_id = "agent_01"
       resource_id = "prod_02"
       variant_id = "var_02"
       amount_minor = 500000
       currency = "INR"
       intent_purpose = "High-value workstation purchase"
   } | ConvertTo-Json
   $review = Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/v1/actions `
       -Headers $agentHeaders -ContentType "application/json" -Body $highValuePurchase
   $review
   ```
   **Response fields** (the approval and trace IDs are generated):
   ```json
   {
     "action_id": "act_demo_high_value",
     "status": "AWAITING_APPROVAL",
     "decision": "REVIEW",
     "order_id": null,
     "payment_id": null,
     "approval_id": "<generated approval ID>",
     "rejection_reason": null,
     "trace_id": "<generated trace ID>"
   }
   ```

   Changing only the amount on `var_01` causes a price conflict; it does not demonstrate human review.

2. **Approve & Execute via Control Plane (Admin Persona)**:
   Inspect the exact 9-field approval binding as the seeded human admin, approve it, then execute as the original agent. The approver ID must match the authenticated admin (`usr_admin_01`):
   ```powershell
   $adminHeaders = @{
       "Authorization" = "Bearer test_bearer_admin_token"
       "X-Tenant-ID" = "tenant_01"
   }
   $approvalUrl = "http://127.0.0.1:8000/api/v1/approvals/$($review.approval_id)"
   Invoke-RestMethod -Method Get -Uri $approvalUrl -Headers $adminHeaders

   Invoke-RestMethod -Method Post -Uri "$approvalUrl/approve" `
       -Headers $adminHeaders -ContentType "application/json" `
       -Body '{"approver_id":"usr_admin_01","reason":"Approved high-priority hardware requisition"}'

   Invoke-RestMethod -Method Post -Uri "$approvalUrl/execute" `
       -Headers $agentHeaders -ContentType "application/json" `
       -Body '{"variant_id":"var_02","idempotency_key":"idem_exec_01"}'
   ```

   Approval returns `status: APPROVED`; execution returns `status: COMPLETED`, `decision: ALLOW`, and non-null order/payment IDs in this mock flow. The execute request supplies `variant_id` because the approval's resource is the product (`prod_02`). For these action endpoints, an explicit `idempotency_key` belongs in the JSON body. Keep the same key and payload on retries; an exact execution retry replays the result without another mock payment.

---

## 7. Emergency Operations: The Kill Switch

The emergency pause uses in-memory state in this quickstart and shared DB-backed state when a database is configured. While paused, purchase requests return HTTP 503 (`EMERGENCY_PAUSE_ACTIVE`); read-only auditing and diagnostics remain accessible. Reuse `$adminHeaders` from the approval flow. The demo admin has tenant-level authority, so use `scope: tenant_01` and the authenticated operator ID:

```powershell
# Activate Emergency Pause
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/v1/emergency/pause `
    -Headers $adminHeaders -ContentType "application/json" `
    -Body '{"operator_id":"usr_admin_01","reason":"Investigating upstream anomaly","scope":"tenant_01"}'

# Test a purchase during pause (fails immediately with 503)
# HTTP/1.1 503 Service Unavailable
# {"error": {"code": "EMERGENCY_PAUSE_ACTIVE", "message": "..."}}

# Resume Normal Operations
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/v1/emergency/resume `
    -Headers $adminHeaders -ContentType "application/json" `
    -Body '{"operator_id":"usr_admin_01","scope":"tenant_01"}'
```

---

## 8. Verifying Quality Gates & Test Suites

For a short reviewer path, run the plain tests of this quickstart's seeded HTTP/SDK purchases and human approval flow. They use the application factory and public demo credentials without a running server or external services:

```powershell
uv run pytest apps/api/tests/unit/test_api.py -k quickstart
```

For the broader quality gates, run:

```powershell
uv run ruff format --check .       # Code style
uv run ruff check .                # Lint, including configured security rules
uv run mypy                        # Strict static type checking
uv run pytest                      # Default suite; inspect skips and failures in this run
node --test tests/web.test.mjs     # Control Center web tests
```

Test counts change with the repository. Use the output from your own run; historical counts are not current verification. Opt-in tests that skip without services or credentials do not prove those integrations.

### Auxiliary Verification Tools

```powershell
# Verify the generated software bill of materials and build provenance
uv run python scripts/generate_sbom.py --verify

# Audit Ledger cryptographic SHA-256 chain verification tool
uv run python scripts/verify_audit_chain.py --help

# Local TCP socket API checks (mock providers) and adversarial harnesses
uv run python scripts/test_api_live.py
uv run python tests/adversarial/stress_test_protocols.py
uv run python tests/adversarial/stress_test_webhooks.py
uv run python tests/adversarial/stress_test_concurrency.py
```

### Real Sandbox Evidence

The local mock flow and TCP checks above are not real-provider proof. For credentialed Razorpay test-mode observations, follow [Minimal credentialed provider observation](../operations/sandbox-runbook.md#minimal-credentialed-provider-observation). Retain the actual test output and redacted provider report from that run. An unpaid provider order in `CREATED` proves order creation only; it does not establish capture, a provider-delivered webhook, or a completed control-plane purchase. No new live-provider result is claimed by this guide.

---

## 9. Next Steps

- Explore the architectural boundaries in [`docs/architecture/architecture.md`](../architecture/architecture.md).
- Review the security model and standards matrix in [`docs/security/standards-matrix.md`](../security/standards-matrix.md).
- Consult the operational runbooks in [`docs/runbooks/`](../runbooks/).
