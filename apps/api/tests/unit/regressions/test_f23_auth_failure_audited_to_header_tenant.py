"""Regression reproduction for Finding F-23 (Task 8.1).

Validates: Requirements 2.2, 2.3, 6.5, 9.1, F-23, ADR-0009.
Issue: record_auth_failure writes SECURITY_ALERT audit event to the tenant asserted
in unsigned X-Tenant-ID header, and abuse detector dictionaries grow unboundedly.
"""

from __future__ import annotations

from agentpay.api.app import ApiTestClient
from agentpay.api.factory import create_app
from agentpay.domain.audit import AuditEventType


def test_f23_auth_failure_does_not_audit_to_header_tenant() -> None:
    """F-23: Auth failure SECURITY_ALERT must not be attributed to tenant asserted in X-Tenant-ID."""
    app = create_app()
    client = ApiTestClient(app)
    victim_tenant = "victim_tenant_f23"

    assert app.abuse_detector is not None

    # Send 5 failed auth requests with X-Tenant-ID: victim_tenant_f23
    for _ in range(5):
        client.request(
            "POST",
            "/api/v1/actions",
            headers={
                "X-Tenant-ID": victim_tenant,
                "Authorization": "Bearer bad_token_123",
            },
            json_body={"action": "test"},
            auth=False,
        )

    # UNMODIFIED: Event was appended to victim_tenant's audit chain
    # FIXED: Security alerts from unauthenticated callers must be attributed to SYSTEM, not victim_tenant
    assert app.abuse_detector.audit_ledger is not None
    victim_events = app.abuse_detector.audit_ledger.get_events(tenant_id=victim_tenant)
    security_alerts = [e for e in victim_events if e.event_type == AuditEventType.SECURITY_ALERT]
    assert len(security_alerts) == 0, (
        f"Auth failure SECURITY_ALERT was recorded in victim tenant audit ledger: {security_alerts}"
    )
