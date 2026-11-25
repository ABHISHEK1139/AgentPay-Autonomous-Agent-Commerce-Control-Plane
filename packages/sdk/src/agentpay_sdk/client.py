"""Thin Developer SDK for AgentPay Control Plane (§109).

Exposes typed interfaces for ActionRequest submission, approval status polling,
product catalog discovery, and emergency kill switch controls. Supports both
in-process application dispatch (for fast, hermetic execution) and remote HTTP endpoints.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from agentpay.api.app import AgentPayApiApp


class AgentPayClientError(Exception):
    """Raised when the AgentPay API returns a non-2xx error envelope."""

    def __init__(
        self,
        code: str,
        message: str,
        status_code: int = 400,
        request_id: str | None = None,
        trace_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(f"[{code}] {message} (HTTP {status_code})")
        self.code = code
        self.message = message
        self.status_code = status_code
        self.request_id = request_id
        self.trace_id = trace_id
        self.details = details or {}


class ActionsClient:
    """Client for submitting and querying ActionRequests (§6, §38)."""

    def __init__(self, client: AgentPay) -> None:
        self._client = client

    def request_purchase(
        self,
        product_id: str,
        variant_id: str,
        amount_minor: int,
        currency: str = "INR",
        action_id: str | None = None,
        principal_id: str = "user_01",
        agent_id: str = "agent_01",
        intent_purpose: str = "Purchase requested via AgentPay SDK",
        quantity: int = 1,
        idempotency_key: str | None = None,
        authorization_mode: str = "AUTONOMOUS",
    ) -> dict[str, Any]:
        """Submit an autonomous purchase ActionRequest (§6, §109)."""
        act_id = action_id or f"act_{uuid.uuid4().hex[:12]}"
        idem_key = idempotency_key or f"idem_{uuid.uuid4().hex[:12]}"
        payload = {
            "action_id": act_id,
            "principal_id": principal_id,
            "agent_id": agent_id,
            "domain": "commerce",
            "action": "purchase",
            "resource_type": "product_variant",
            "resource_id": product_id,
            "variant_id": variant_id,
            "quantity": quantity,
            "amount_minor": amount_minor,
            "currency": currency,
            "intent_purpose": intent_purpose,
            "idempotency_key": idem_key,
            "authorization_mode": authorization_mode,
        }
        return self._client._post("/api/v1/actions", payload)


class CatalogClient:
    """Client for product discovery and inventory inspection (§30, §38)."""

    def __init__(self, client: AgentPay) -> None:
        self._client = client

    def list_products(self, query: str | None = None) -> dict[str, Any]:
        """List products available in the tenant catalog, optionally filtered by query."""
        if query is not None and query.strip():
            qs = urllib.parse.urlencode({"q": query.strip()})
            return self._client._get(f"/agent/catalog?{qs}")
        return self._client._get("/agent/catalog")

    def search_products(self, query: str) -> dict[str, Any]:
        """Search products in the tenant catalog using a query string."""
        return self.list_products(query=query)

    def get_product(self, product_id: str) -> dict[str, Any]:
        """Get full details and specifications for a product."""
        encoded = urllib.parse.quote(product_id, safe="")
        return self._client._get(f"/agent/products/{encoded}")

    def get_inventory(self, variant_id: str) -> dict[str, Any]:
        """Get live inventory stock for a product variant."""
        encoded = urllib.parse.quote(variant_id, safe="")
        return self._client._get(f"/agent/products/{encoded}/inventory")


class ApprovalsClient:
    """Client for human approval workflow inspection and decisions (§20, §66)."""

    def __init__(self, client: AgentPay) -> None:
        self._client = client

    def list_pending(self) -> list[dict[str, Any]]:
        """List pending approvals awaiting human decision."""
        res = self._client._get("/api/v1/approvals")
        approvals = res.get("approvals", [])
        if isinstance(approvals, list):
            return approvals
        return []

    def grant(self, approval_id: str, approver_id: str) -> dict[str, Any]:
        """Grant approval for a pending action."""
        encoded = urllib.parse.quote(approval_id, safe="")
        payload = {"approver_id": approver_id}
        return self._client._post(f"/api/v1/approvals/{encoded}/grant", payload)

    def reject(self, approval_id: str, approver_id: str, reason: str = "") -> dict[str, Any]:
        """Reject a pending approval."""
        encoded = urllib.parse.quote(approval_id, safe="")
        payload = {"approver_id": approver_id, "reason": reason}
        return self._client._post(f"/api/v1/approvals/{encoded}/reject", payload)

    def execute(self, approval_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """Execute an approved action bound to approval_id (§20, §66)."""
        encoded = urllib.parse.quote(approval_id, safe="")
        return self._client._post(f"/api/v1/approvals/{encoded}/execute", payload or {})


class EmergencyClient:
    """Client for emergency kill switch controls (§21, §67)."""

    def __init__(self, client: AgentPay) -> None:
        self._client = client

    def get_status(self) -> dict[str, Any]:
        """Query current emergency pause status."""
        return self._client._get("/api/v1/emergency/status")

    def pause(
        self,
        operator_id: str,
        reason: str,
        scope: str | None = None,
    ) -> dict[str, Any]:
        """Trigger cluster-wide emergency pause on autonomous payments."""
        payload: dict[str, Any] = {"operator_id": operator_id, "reason": reason}
        if scope is not None:
            payload["scope"] = scope
        return self._client._post("/api/v1/emergency/pause", payload)

    def resume(self, operator_id: str, scope: str | None = None) -> dict[str, Any]:
        """Resume normal autonomous operations."""
        payload: dict[str, Any] = {"operator_id": operator_id}
        if scope is not None:
            payload["scope"] = scope
        return self._client._post("/api/v1/emergency/resume", payload)


class AgentPay:
    """Thin developer SDK client for the AgentPay platform (§109).

    Can be instantiated with an in-process AgentPayApiApp for fast, hermetic local
    testing, or with base_url and credentials for remote network execution.
    """

    def __init__(
        self,
        api_key: str | None = None,
        bearer_token: str | None = None,
        tenant_id: str = "tenant_01",
        base_url: str = "http://localhost:8000",
        app: AgentPayApiApp | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.api_key = api_key
        self.bearer_token = bearer_token
        self.tenant_id = tenant_id
        self.base_url = base_url.rstrip("/")
        self._app = app
        self.timeout = max(0.1, float(timeout))

        self.actions = ActionsClient(self)
        self.catalog = CatalogClient(self)
        self.approvals = ApprovalsClient(self)
        self.emergency = EmergencyClient(self)

    def _build_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Tenant-ID": self.tenant_id,
        }
        if self.bearer_token:
            headers["Authorization"] = f"Bearer {self.bearer_token}"
        elif self.api_key:
            headers["X-API-Key"] = self.api_key
        return headers

    def _handle_response(self, status_code: int, body: dict[str, Any]) -> dict[str, Any]:
        if 200 <= status_code < 300:
            return body

        error_data = body.get("error", {})
        code = error_data.get("code", "UNKNOWN_ERROR")
        message = error_data.get("message", "API request failed")
        req_id = error_data.get("request_id")
        trace_id = error_data.get("trace_id")
        details = error_data.get("details", {})
        raise AgentPayClientError(
            code=code,
            message=message,
            status_code=status_code,
            request_id=req_id,
            trace_id=trace_id,
            details=details,
        )

    def _parse_http_error(self, err: urllib.error.HTTPError) -> dict[str, Any]:
        raw_err = err.read() if getattr(err, "fp", None) is not None else b""
        try:
            parsed = json.loads(raw_err.decode("utf-8")) if raw_err else {}
            if isinstance(parsed, dict) and "error" in parsed:
                return parsed
            if isinstance(parsed, dict) and parsed:
                return {
                    "error": {
                        "code": str(parsed.get("code", "HTTP_ERROR")),
                        "message": str(parsed.get("message", str(parsed))),
                    }
                }
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
            pass
        text = raw_err.decode("utf-8", errors="replace").strip() if raw_err else ""
        return {
            "error": {
                "code": "HTTP_ERROR",
                "message": text or str(err.reason or f"HTTP {err.code}"),
            }
        }

    def _get(self, path: str) -> dict[str, Any]:
        headers = self._build_headers()
        if self._app is not None:
            status, body = self._app.handle_request("GET", path, headers)
            return self._handle_response(status, body)

        url = f"{self.base_url}{path}"
        req = urllib.request.Request(url, headers=headers, method="GET")  # noqa: S310
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310
                status_code = resp.status
                body = json.loads(resp.read().decode("utf-8"))
                return self._handle_response(status_code, body)
        except urllib.error.HTTPError as err:
            err_body = self._parse_http_error(err)
            return self._handle_response(err.code, err_body)

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        headers = self._build_headers()
        if self._app is not None:
            status, body = self._app.handle_request("POST", path, headers, payload)
            return self._handle_response(status, body)

        url = f"{self.base_url}{path}"
        data_bytes = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data_bytes, headers=headers, method="POST")  # noqa: S310
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310
                status_code = resp.status
                body = json.loads(resp.read().decode("utf-8"))
                return self._handle_response(status_code, body)
        except urllib.error.HTTPError as err:
            err_body = self._parse_http_error(err)
            return self._handle_response(err.code, err_body)
