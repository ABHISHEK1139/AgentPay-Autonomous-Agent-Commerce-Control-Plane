# AgentPay Quickstart Guide

> **Get from zero to running autonomous agent commerce in 5 minutes.**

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
# Install all dependencies into a hermetic virtual environment (.venv)
uv sync
```

That's it! `uv sync` reads the locked dependencies from `uv.lock`. You never need to manually activate virtual environments; just prefix commands with `uv run`.

---

## 3. Launch the Live HTTP Server

AgentPay comes with a zero-dependency developer-preview multi-threaded HTTP server and CLI.
It is suitable for local and sandbox validation; live-money processing is disabled:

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

## 4. Run the Background Outbox Worker

AgentPay uses a transactional outbox pattern to guarantee at-least-once asynchronous event delivery, reconciliation sweeps, and approval expiration:

```powershell
# Run the background worker in standalone daemon mode
uv run agentpay worker --interval 2.0
```

---

## 5. Your First Autonomous Agent Transaction

The pre-seeded demo environment comes with:
- **Tenant ID**: `tenant_01`
- **Agent ID**: `agent_01` (Autonomous purchase limit: ₹2,000 / 200,000 minor units)
- **Product ID**: `prod_01` (Developer Workstation SSD, ₹1,499 / 149,900 minor units)
- **Variant ID**: `var_01`

### Option A: Using the Python Developer SDK

```python
from agentpay_sdk import AgentPay

# Initialize client pointing to your live server
client = AgentPay(
    base_url="http://127.0.0.1:8000",
    tenant_id="tenant_01",
    api_key="test_bearer_agent_token",
)

# 1. Discover catalog products
catalog = client.catalog.list_products()
products = catalog["products"]
print(f"Discovered {len(products)} products in catalog:")
for p in products:
    print(f" - {p['product_id']}: {p['name']}")

# 2. Execute an autonomous purchase under the spending limit
response = client.actions.request_purchase(
    agent_id="agent_01",
    product_id="prod_01",
    variant_id="var_01",
    amount_minor=149900,
    currency="INR",
    intent_purpose="Autonomous hardware requisition",
)

print(f"Purchase Status: {response['status']}")
print(f"Order ID: {response['order_id']}")
print(f"Action Request ID: {response['action_id']}")
```

### Option B: Using cURL / HTTP Directly

```powershell
curl -X POST http://127.0.0.1:8000/api/v1/actions `
  -H "Authorization: Bearer test_bearer_agent_token" `
  -H "Content-Type: application/json" `
  -d '{
    "action_id": "act_demo_01",
    "principal_id": "user_01",
    "agent_id": "agent_01",
    "resource_id": "prod_01",
    "variant_id": "var_01",
    "amount_minor": 149900,
    "currency": "INR",
    "intent_purpose": "Hardware upgrade for CI agent"
  }'
```

---

## 6. Human Approval Flow (Exceeding Spending Limits)

When an agent attempts a transaction that exceeds its autonomous policy limit (or triggers risk policies), AgentPay **fails closed** and routes the action for human review:

1. **Trigger Human Review**:
   Request a purchase of ₹4,999 (499,900 minor units) — higher than the ₹2,000 autonomous limit:
   ```powershell
   curl -X POST http://127.0.0.1:8000/api/v1/actions `
     -H "Authorization: Bearer test_bearer_agent_token" `
     -H "Content-Type: application/json" `
     -d '{
       "action_id": "act_demo_high_value",
       "principal_id": "user_01",
       "agent_id": "agent_01",
       "resource_id": "prod_01",
       "variant_id": "var_01",
       "amount_minor": 499900,
       "currency": "INR",
       "intent_purpose": "High-value workstation purchase"
     }'
   ```
   **Response**:
   ```json
   {
     "status": "PENDING_APPROVAL",
     "action_request_id": "act_...",
     "approval_id": "appr_...",
     "policy_evaluation": {
       "decision": "REQUIRES_APPROVAL",
       "reasons": ["EXCEEDS_SINGLE_TRANSACTION_LIMIT"]
     }
   }
   ```

2. **Approve & Execute via Control Plane (Admin Persona)**:
   A designated human approver can review the cryptographically bound 9-field context, approve (or grant), and execute the single-use approval token:
   ```powershell
   curl -X POST http://127.0.0.1:8000/api/v1/approvals/<APPROVAL_ID>/approve `
     -H "Authorization: Bearer test_bearer_admin_token" `
     -H "X-Tenant-ID: tenant_01" `
     -H "Content-Type: application/json" `
     -d '{
       "approver_id": "user_admin_01",
       "reason": "Approved high-priority hardware requisition"
     }'

   curl -X POST http://127.0.0.1:8000/api/v1/approvals/<APPROVAL_ID>/execute `
     -H "Authorization: Bearer test_bearer_agent_token" `
     -H "X-Tenant-ID: tenant_01" `
     -H "Idempotency-Key: idem_exec_01" `
     -H "Content-Type: application/json" `
     -d '{}'
   ```

---

## 7. Emergency Operations: The Kill Switch

AgentPay includes a shared DB-backed Emergency Kill Switch (`SqlAlchemyEmergencyPauseRepository`). When triggered, all mutating operations across the platform **immediately reject with HTTP 503 (`EMERGENCY_PAUSE_ACTIVE`)**, while read-only auditing and diagnostics remain accessible.

```powershell
# Activate Emergency Pause
curl -X POST http://127.0.0.1:8000/api/v1/emergency/pause `
  -H "Authorization: Bearer test_bearer_admin_token" `
  -H "Content-Type: application/json" `
  -d '{"operator_id": "admin_01", "reason": "Investigating upstream anomaly"}'

# Test a purchase during pause (fails immediately with 503)
# HTTP/1.1 503 Service Unavailable
# {"error": {"code": "EMERGENCY_PAUSE_ACTIVE", "message": "..."}}

# Resume Normal Operations
curl -X POST http://127.0.0.1:8000/api/v1/emergency/resume `
  -H "Authorization: Bearer test_bearer_admin_token" `
  -H "Content-Type: application/json" `
  -d '{"operator_id": "admin_01", "reason": "Investigation complete, all green"}'
```

---

## 8. Verifying Quality Gates & Test Suites

AgentPay maintains a zero-tolerance policy for test failures, lint errors, or type regressions. To run the full verification battery:

```powershell
uv run ruff format --check .       # Code style (393 files clean)
uv run ruff check .                # Lint rules (clean)
uv run ruff check --select S .     # Bandit security rules (clean)
uv run mypy                        # Strict static type checking (0 errors across 374 files)
uv run pytest                      # 1417 passed, 8 opt-in skips (live / PG / contract)
node --test tests/web.test.mjs     # 9 Control Center web tests (ARIA §121, CSP & live client)
```

### Auxiliary Verification Tools

```powershell
# Verify CycloneDX 1.7 Software Bill of Materials (59 components) & SLSA 1.2 build provenance
uv run python scripts/generate_sbom.py --verify

# Audit Ledger cryptographic SHA-256 chain verification tool
uv run python scripts/verify_audit_chain.py --help

# Live TCP socket E2E suite (27/27 passed) & Section 177 Adversarial stress harnesses (17/17)
uv run python scripts/test_api_live.py
uv run python tests/adversarial/stress_test_protocols.py
uv run python tests/adversarial/stress_test_webhooks.py
uv run python tests/adversarial/stress_test_concurrency.py
```

---

## 9. Next Steps

- Explore the architectural boundaries in [`docs/architecture/architecture.md`](../architecture/architecture.md).
- Review the security model and standards matrix in [`docs/security/standards-matrix.md`](../security/standards-matrix.md).
- Consult the operational runbooks in [`docs/runbooks/`](../runbooks/).
