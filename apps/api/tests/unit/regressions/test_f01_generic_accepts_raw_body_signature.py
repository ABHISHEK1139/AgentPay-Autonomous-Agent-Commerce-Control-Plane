"""Regression reproduction for Finding F-01 (Task 4.1).

Validates: Requirements 2.2, 2.3, 3.4, 3.5, 3.8, ADR-0008.
Issue: Generic webhook endpoint /api/v1/webhooks/payments accepts an HMAC over the
raw body alone without timestamp binding, enabling replay and cross-endpoint spoofing.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any

from agentpay.api.app import ApiTestClient
from agentpay.api.factory import create_app


def test_f01_generic_webhook_rejects_raw_body_signature_without_timestamp() -> None:
    """F-01: Raw-body signature without timestamp binding must return 401 INVALID_WEBHOOK_SIGNATURE."""
    app = create_app()
    client = ApiTestClient(app)
    secret = getattr(app, "generic_webhook_secret", None) or getattr(app, "webhook_secret", None)
    assert secret is not None

    payload: dict[str, Any] = {
        "event_id": "evt_f01_raw_sig_01",
        "event_type": "payment.captured",
        "attempt_id": "att_f01_01",
        "provider": "payment",
    }
    raw_body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")

    # Generate signature over raw_body alone (no timestamp prefix)
    raw_only_sig = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()

    ts = int(time.time())
    response = client.request(
        "POST",
        "/api/v1/webhooks/payments",
        headers={
            "X-Webhook-Signature": raw_only_sig,
            "X-Webhook-Timestamp": str(ts),
            "X-Tenant-ID": "tenant_01",
            "Content-Type": "application/json",
        },
        json_body=payload,
        raw_body=raw_body,
        auth=False,
    )

    # UNMODIFIED: Returns 200 or 400/409 (passes signature check because raw_body is accepted)
    # FIXED: Must reject with 401 INVALID_WEBHOOK_SIGNATURE
    assert response.status_code == 401, (
        f"Expected 401 for raw-only signature, got {response.status_code}: {response.body}"
    )
    assert response.body["error"]["code"] == "INVALID_WEBHOOK_SIGNATURE"
