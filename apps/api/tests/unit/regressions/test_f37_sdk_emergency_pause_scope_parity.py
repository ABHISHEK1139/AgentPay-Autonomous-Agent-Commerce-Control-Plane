"""Regression test for Finding F-37.

Validates: Requirements 10.1, Area 15 (SDK client parity & emergency pause scope).
Issue: SDK EmergencyClient diverged from server API: hardcoded cluster-wide scope
breaking tenant admin pause and lacked scope in resume.
"""

from __future__ import annotations

from typing import Any

from agentpay_sdk.client import EmergencyClient as SdkEmergencyClient

from agentpay.client import EmergencyClient as InternalEmergencyClient


class DummyClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(("POST", path, payload))
        return {"status": "ok"}

    def _get(self, path: str) -> dict[str, Any]:
        self.calls.append(("GET", path, None))
        return {"status": "ok"}


def test_f37_sdk_emergency_pause_and_resume_scope_parity() -> None:
    """F-37: SDK EmergencyClient pause and resume must support optional scope matching internal client."""
    for client_cls in (InternalEmergencyClient, SdkEmergencyClient):
        dummy = DummyClient()
        ec = client_cls(dummy)  # type: ignore[arg-type]

        # 1. Pause without explicit scope: scope must be omitted from payload
        ec.pause(operator_id="op_01", reason="maintenance")
        method, path, payload = dummy.calls.pop()
        assert method == "POST"
        assert path == "/api/v1/emergency/pause"
        assert payload is not None
        assert payload["operator_id"] == "op_01"
        assert payload["reason"] == "maintenance"
        assert "scope" not in payload, f"Scope should be omitted when None in {client_cls.__name__}"

        # 2. Pause with explicit scope: scope must be present
        ec.pause(operator_id="op_01", reason="maintenance", scope="tenant:tenant_01")
        method, path, payload = dummy.calls.pop()
        assert payload is not None
        assert payload.get("scope") == "tenant:tenant_01"

        # 3. Resume without explicit scope: scope must be omitted from payload
        ec.resume(operator_id="op_01")
        method, path, payload = dummy.calls.pop()
        assert method == "POST"
        assert path == "/api/v1/emergency/resume"
        assert payload is not None
        assert payload["operator_id"] == "op_01"
        assert "scope" not in payload

        # 4. Resume with explicit scope: scope must be present
        ec.resume(operator_id="op_01", scope="tenant:tenant_01")
        method, path, payload = dummy.calls.pop()
        assert payload is not None
        assert payload.get("scope") == "tenant:tenant_01"
