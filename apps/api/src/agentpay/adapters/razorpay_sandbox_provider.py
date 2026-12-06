"""Razorpay Sandbox Payment Provider Adapter (§39, §41, §42, §61, AP-004).

Real Razorpay sandbox provider implementing the PaymentProvider port:
- Communicates with Razorpay API endpoints (default: https://api.razorpay.com/v1).
- Enforces fail-fast credential validation against missing, malformed, or placeholder keys.
- Pre-flight outbound SSRF validation via agentpay.security.ssrf (§60).
- Maps network timeouts to PaymentStatus.UNKNOWN (§43).
- Strict non-fabrication of provider identifiers: preserves real order and payment IDs.
- Provides cryptographic HMAC-SHA256 webhook signature verification (§61).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from agentpay.application.ports.payment_port import PaymentProvider
from agentpay.domain.errors import InvalidPaymentError
from agentpay.domain.money import Money
from agentpay.domain.payments import (
    PaymentAttempt,
    PaymentStatus,
    Refund,
)
from agentpay.security.ssrf import (
    SSRFConfig,
    inject_traceparent_header,
    open_pinned_connection,
    validate_outbound_url,
)

PLACEHOLDER_SUBSTRINGS: Final[tuple[str, ...]] = (
    "placeholder",
    "your_key",
    "your_secret",
    "dummy",
    "changeme",
    "change_me",
    "test_secret",
    "sample",
    "replace_me",
    "xxx",
    "0000",
)


class RazorpaySandboxCredentialError(InvalidPaymentError):
    """Raised when Razorpay sandbox credentials fail validation (§39, AP-004)."""

    code = "RAZORPAY_SANDBOX_CREDENTIAL_INVALID"


class RazorpayWebhookSignatureError(InvalidPaymentError):
    """Raised when inbound Razorpay webhook signature verification fails (§61)."""

    code = "RAZORPAY_WEBHOOK_SIGNATURE_INVALID"


@dataclass(frozen=True, slots=True)
class RazorpaySandboxConfig:
    """Configuration for Razorpay sandbox client."""

    key_id: str
    key_secret: str
    webhook_secret: str = ""
    base_url: str = "https://api.razorpay.com/v1"
    connect_timeout_seconds: float = 5.0
    read_timeout_seconds: float = 10.0
    auto_capture: bool = True
    provider_account_id: str = ""


class RazorpaySandboxProvider(PaymentProvider):
    """Real Razorpay sandbox adapter implementing the PaymentProvider port (§39, AP-004)."""

    def __init__(
        self,
        key_id: str = "",
        key_secret: str = "",
        webhook_secret: str = "",
        base_url: str = "https://api.razorpay.com/v1",
        connect_timeout_seconds: float = 5.0,
        read_timeout_seconds: float = 10.0,
        auto_capture: bool = True,
        provider_account_id: str = "",
        config: RazorpaySandboxConfig | None = None,
        transport: (
            Callable[[urllib.request.Request], tuple[int, bytes, dict[str, str]]] | None
        ) = None,
        resolve_dns: bool = True,
    ) -> None:
        if config is not None:
            self.key_id = config.key_id
            self.key_secret = config.key_secret
            self.webhook_secret = config.webhook_secret
            self.base_url = config.base_url
            self.connect_timeout_seconds = config.connect_timeout_seconds
            self.read_timeout_seconds = config.read_timeout_seconds
            self.auto_capture = config.auto_capture
            self.provider_account_id = config.provider_account_id
        else:
            self.key_id = key_id
            self.key_secret = key_secret
            self.webhook_secret = webhook_secret
            self.base_url = base_url
            self.connect_timeout_seconds = connect_timeout_seconds
            self.read_timeout_seconds = read_timeout_seconds
            self.auto_capture = auto_capture
            self.provider_account_id = provider_account_id

        self._transport = transport
        self.resolve_dns = resolve_dns
        self._lock = threading.Lock()
        self._attempt_to_provider_id: dict[str, str] = {}
        self._attempt_context: dict[str, tuple[str, Money, str, str]] = {}
        self._validate_credentials()

    def _validate_credentials(self) -> None:
        """Fail fast if sandbox credentials are missing, malformed, or placeholders."""
        if not self.key_id or not self.key_id.strip():
            raise RazorpaySandboxCredentialError(
                "RAZORPAY_KEY_ID is missing or empty in sandbox mode"
            )
        if not self.key_secret or not self.key_secret.strip():
            raise RazorpaySandboxCredentialError(
                "RAZORPAY_KEY_SECRET is missing or empty in sandbox mode"
            )

        k_id = self.key_id.strip()
        k_sec = self.key_secret.strip()

        if not k_id.startswith("rzp_test_"):
            raise RazorpaySandboxCredentialError(
                f"RAZORPAY_KEY_ID must begin with 'rzp_test_', got '{k_id[:10]}...'"
            )
        if len(k_id) < 14:
            raise RazorpaySandboxCredentialError("RAZORPAY_KEY_ID length must be at least 14 chars")
        if len(k_sec) < 16:
            raise RazorpaySandboxCredentialError(
                "RAZORPAY_KEY_SECRET length must be at least 16 chars"
            )

        k_id_lower = k_id.lower()
        k_sec_lower = k_sec.lower()
        for placeholder in PLACEHOLDER_SUBSTRINGS:
            if placeholder in k_id_lower:
                raise RazorpaySandboxCredentialError(
                    f"RAZORPAY_KEY_ID contains disallowed placeholder string: '{placeholder}'"
                )
            if placeholder in k_sec_lower:
                raise RazorpaySandboxCredentialError(
                    f"RAZORPAY_KEY_SECRET contains disallowed placeholder string: '{placeholder}'"
                )

    def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Execute validated HTTP request to Razorpay sandbox endpoint (§39, §60)."""
        url = f"{self.base_url.rstrip('/')}/{path.lstrip('/')}"

        target = None
        if self._transport is None:
            target = validate_outbound_url(url, config=SSRFConfig(resolve_dns=self.resolve_dns))

        auth_str = f"{self.key_id}:{self.key_secret}"
        auth_b64 = base64.b64encode(auth_str.encode("utf-8")).decode("ascii")

        body_bytes: bytes | None = None
        if payload is not None:
            body_bytes = json.dumps(payload).encode("utf-8")

        req_headers = {
            "Authorization": f"Basic {auth_b64}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "AgentPay-Sandbox-Client/1.0",
        }
        req_headers = inject_traceparent_header(req_headers)

        req = urllib.request.Request(  # noqa: S310
            url,
            data=body_bytes,
            headers=req_headers,
            method=method,
        )

        try:
            if self._transport is not None:
                status_code, resp_bytes, _ = self._transport(req)
                if status_code >= 400:
                    try:
                        err_data = json.loads(resp_bytes.decode("utf-8")) if resp_bytes else {}
                        err_desc = err_data.get("error", {}).get("description") or str(err_data)
                    except Exception:
                        err_desc = f"HTTP {status_code}"
                    safe_msg = (
                        str(err_desc)
                        .replace(self.key_secret, "[REDACTED]")
                        .replace(self.key_id, "[REDACTED]")
                    )
                    raise InvalidPaymentError(f"Razorpay API error HTTP {status_code}: {safe_msg}")
            else:
                if target is None or target.pinned_ip is None:
                    raise InvalidPaymentError("Razorpay target has no validated pinned address")
                connection = open_pinned_connection(target, timeout=self.connect_timeout_seconds)
                try:
                    connection.connect()
                    if connection.sock is None:
                        raise InvalidPaymentError("Razorpay connection was not established")
                    connection.sock.settimeout(self.read_timeout_seconds)
                    # HTTP authority remains the validated host, not the pinned TCP address.
                    host = f"[{target.host}]" if ":" in target.host else target.host
                    if (target.scheme, target.port) not in (("http", 80), ("https", 443)):
                        host = f"{host}:{target.port}"
                    connection.request(
                        method,
                        target.path_with_query,
                        body=body_bytes,
                        headers={**req_headers, "Host": host},
                    )
                    response = connection.getresponse()
                    status_code = response.status
                    if 300 <= status_code < 400:
                        raise InvalidPaymentError(
                            f"Razorpay API redirect is not permitted (HTTP {status_code})"
                        )
                    if not 200 <= status_code < 300:
                        raise InvalidPaymentError(f"Razorpay API error HTTP {status_code}")
                    resp_bytes = response.read()
                finally:
                    connection.close()

            parsed = json.loads(resp_bytes.decode("utf-8")) if resp_bytes else {}
            if not isinstance(parsed, dict):
                parsed = {"data": parsed}
            return status_code, parsed

        except urllib.error.HTTPError as http_err:
            status_code = http_err.code
            try:
                err_body = http_err.read().decode("utf-8")
                err_data = json.loads(err_body)
                err_desc = err_data.get("error", {}).get("description") or str(err_data)
            except Exception:
                err_desc = http_err.reason
            # Redact secrets from error message
            safe_msg = (
                str(err_desc)
                .replace(self.key_secret, "[REDACTED]")
                .replace(self.key_id, "[REDACTED]")
            )
            raise InvalidPaymentError(
                f"Razorpay API error HTTP {status_code}: {safe_msg}"
            ) from http_err

        except TimeoutError as timeout_err:
            raise InvalidPaymentError(
                "Gateway timeout connecting to Razorpay sandbox"
            ) from timeout_err

        except http.client.HTTPException as http_err:
            raise InvalidPaymentError("Razorpay returned an invalid HTTP response") from http_err

        except urllib.error.URLError as url_err:
            reason = getattr(url_err, "reason", None)
            if isinstance(reason, TimeoutError) or "timed out" in str(url_err).lower():
                raise InvalidPaymentError(
                    "Gateway timeout connecting to Razorpay sandbox"
                ) from url_err
            raise InvalidPaymentError(
                f"Razorpay network communication error: {url_err}"
            ) from url_err

    def create_payment(
        self,
        tenant_id: str,
        intent_id: str,
        amount: Money,
        idempotency_key: str,
    ) -> PaymentAttempt:
        """Create a Razorpay order in sandbox for the specified minor units (§39, §42)."""
        if amount.minor_units <= 0:
            raise InvalidPaymentError("Payment amount must be positive minor units")

        safe_receipt = (
            idempotency_key
            if len(idempotency_key) <= 40
            else f"rcpt_{hashlib.sha256(idempotency_key.encode('utf-8')).hexdigest()[:32]}"
        )

        payload = {
            "amount": amount.minor_units,
            "currency": amount.currency,
            "receipt": safe_receipt,
            "notes": {
                "tenant_id": tenant_id,
                "intent_id": intent_id,
                "idempotency_key": idempotency_key,
            },
        }

        try:
            _, data = self._request("POST", "/orders", payload)
        except InvalidPaymentError as exc:
            if "timeout" in str(exc).lower():
                return PaymentAttempt(
                    attempt_id=f"pay_unknown_{uuid.uuid4().hex[:12]}",
                    intent_id=intent_id,
                    tenant_id=tenant_id,
                    amount=amount,
                    status=PaymentStatus.UNKNOWN,
                    idempotency_key=idempotency_key,
                    provider="razorpay",
                    provider_payment_id=None,
                    failure_reason="Gateway timeout; reconciliation required",
                )
            raise

        provider_order_id = data.get("id")
        if not provider_order_id or not isinstance(provider_order_id, str):
            raise InvalidPaymentError("Razorpay API response missing order id")

        returned_amount = data.get("amount")
        if (
            isinstance(returned_amount, bool)
            or not isinstance(returned_amount, int)
            or returned_amount != amount.minor_units
        ):
            raise InvalidPaymentError("Razorpay order response amount does not match request")
        returned_currency = data.get("currency")
        if (
            not isinstance(returned_currency, str)
            or returned_currency.strip().upper() != amount.currency
        ):
            raise InvalidPaymentError("Razorpay order response currency does not match request")

        notes = data.get("notes")
        if not isinstance(notes, dict):
            raise InvalidPaymentError("Razorpay order response is missing request metadata")
        for field, expected in (
            ("tenant_id", tenant_id),
            ("intent_id", intent_id),
            ("idempotency_key", idempotency_key),
        ):
            value = notes.get(field)
            if not isinstance(value, str) or value != expected:
                raise InvalidPaymentError(f"Razorpay order response {field} does not match request")

        resp_status = data.get("status", "")
        if resp_status == "created":
            status = PaymentStatus.CREATED
        elif resp_status == "attempted":
            status = PaymentStatus.PENDING
        elif resp_status == "paid":
            amount_paid = data.get("amount_paid")
            amount_due = data.get("amount_due")
            if (
                isinstance(amount_paid, bool)
                or not isinstance(amount_paid, int)
                or amount_paid != amount.minor_units
                or isinstance(amount_due, bool)
                or not isinstance(amount_due, int)
                or amount_due != 0
            ):
                raise InvalidPaymentError(
                    "Razorpay paid order response does not prove the full amount was paid"
                )
            status = PaymentStatus.CAPTURED
        elif resp_status == "failed":
            status = PaymentStatus.FAILED
        else:
            status = PaymentStatus.UNKNOWN

        attempt_id = f"pay_{uuid.uuid4().hex[:16]}"
        with self._lock:
            self._attempt_to_provider_id[attempt_id] = provider_order_id
            self._attempt_context[attempt_id] = (intent_id, amount, idempotency_key, tenant_id)
        return PaymentAttempt(
            attempt_id=attempt_id,
            intent_id=intent_id,
            tenant_id=tenant_id,
            amount=amount,
            status=status,
            idempotency_key=idempotency_key,
            provider="razorpay",
            provider_payment_id=provider_order_id,
            failure_reason=None,
        )

    def register_provider_payment_id(self, attempt_id: str, provider_payment_id: str) -> None:
        """Associate an internal attempt_id with a Razorpay order/payment ID (BUG-09)."""
        if attempt_id and provider_payment_id:
            with self._lock:
                self._attempt_to_provider_id[attempt_id] = provider_payment_id

    def _resolve_provider_payment_id(self, attempt_id: str) -> str:
        """Resolve an internal attempt_id to a real Razorpay payment ID (`pay_...`) for capture/refund."""
        with self._lock:
            mapped_id = self._attempt_to_provider_id.get(attempt_id, attempt_id)
        if not mapped_id.startswith("order_"):
            return mapped_id

        _, payments_data = self._request("GET", f"/orders/{mapped_id}/payments")
        items = payments_data.get("items")
        with self._lock:
            context = self._attempt_context.get(attempt_id)
        if context is None:
            raise InvalidPaymentError(
                "Razorpay attempt context is unavailable for payment resolution"
            )
        _intent_id, expected_amount, _idem_key, expected_tenant = context
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                payment_id = item.get("id")
                if not isinstance(payment_id, str) or not payment_id.strip():
                    continue
                if item.get("order_id") != mapped_id:
                    continue
                item_status = item.get("status")
                if item_status not in ("authorized", "captured"):
                    continue
                item_amount = item.get("amount")
                item_currency = item.get("currency")
                if (
                    isinstance(item_amount, bool)
                    or not isinstance(item_amount, int)
                    or item_amount != expected_amount.minor_units
                    or not isinstance(item_currency, str)
                    or item_currency.strip().upper() != expected_amount.currency
                ):
                    continue
                notes = item.get("notes")
                if isinstance(notes, dict):
                    item_tenant = notes.get("tenant_id")
                    if item_tenant is not None and item_tenant != expected_tenant:
                        continue
                with self._lock:
                    self._attempt_to_provider_id[attempt_id] = payment_id
                return payment_id
        raise InvalidPaymentError(
            f"No matching authorized or captured Razorpay payment found for order '{mapped_id}'"
        )

    def get_payment(self, tenant_id: str, attempt_id: str) -> PaymentAttempt:
        """Fetch payment status from Razorpay for reconciliation (§43, BUG-09)."""
        with self._lock:
            provider_id = self._attempt_to_provider_id.get(attempt_id, attempt_id)
            known_context = self._attempt_context.get(attempt_id)
        if known_context is not None and known_context[3] != tenant_id:
            raise InvalidPaymentError(
                f"Payment attempt '{attempt_id}' belongs to tenant '{known_context[3]}', "
                f"not '{tenant_id}'"
            )
        target_path = (
            f"/orders/{provider_id}"
            if provider_id.startswith("order_")
            else f"/payments/{provider_id}"
        )
        try:
            _, data = self._request("GET", target_path)
        except InvalidPaymentError as exc:
            if "timeout" in str(exc).lower():
                with self._lock:
                    context = self._attempt_context.get(attempt_id)
                if context is None:
                    raise InvalidPaymentError(
                        "Razorpay payment context is unavailable after timeout; reconciliation required"
                    ) from exc
                intent_id, amount, idem_key, context_tenant = context
                if context_tenant != tenant_id:
                    raise InvalidPaymentError(
                        f"Payment attempt '{attempt_id}' belongs to tenant '{context_tenant}', not '{tenant_id}'"
                    ) from exc
                return PaymentAttempt(
                    attempt_id=attempt_id,
                    intent_id=intent_id,
                    tenant_id=context_tenant,
                    amount=amount,
                    status=PaymentStatus.UNKNOWN,
                    idempotency_key=idem_key,
                    provider="razorpay",
                    provider_payment_id=provider_id,
                    failure_reason="Gateway timeout; reconciliation required",
                )
            raise

        returned_provider_id = data.get("id")
        if not isinstance(returned_provider_id, str) or returned_provider_id != provider_id:
            raise InvalidPaymentError("Razorpay returned a mismatched provider transaction ID")
        resolved_provider_id = returned_provider_id
        notes = data.get("notes", {})
        if not isinstance(notes, dict):
            notes = {}
        known_intent = known_context[0] if known_context is not None else ""
        known_idem = known_context[2] if known_context is not None else ""
        raw_tenant = notes.get("tenant_id")
        known_tenant = known_context[3] if known_context is not None else None
        if isinstance(raw_tenant, str) and raw_tenant.strip():
            record_tenant = raw_tenant.strip()
            if known_tenant is not None and record_tenant != known_tenant:
                raise InvalidPaymentError("Razorpay payment tenant does not match stored attempt")
        elif known_tenant is not None:
            record_tenant = known_tenant
        else:
            raise InvalidPaymentError("Razorpay payment response is missing tenant identity")
        if record_tenant != tenant_id:
            raise InvalidPaymentError(
                f"Payment attempt '{attempt_id}' belongs to tenant '{record_tenant}', not '{tenant_id}'"
            )

        raw_intent = notes.get("intent_id")
        raw_idem = notes.get("idempotency_key")
        if isinstance(raw_intent, str) and raw_intent.strip():
            intent_id = raw_intent.strip()
        elif known_context is not None:
            intent_id = known_intent
        else:
            raise InvalidPaymentError("Razorpay payment response is missing intent identity")
        if isinstance(raw_idem, str) and raw_idem.strip():
            idem_key = raw_idem.strip()
        elif known_context is not None:
            idem_key = known_idem
        else:
            raise InvalidPaymentError("Razorpay payment response is missing idempotency identity")
        currency_raw = data.get("currency")
        if not isinstance(currency_raw, str) or not currency_raw.strip():
            raise InvalidPaymentError("Razorpay payment response is missing a valid currency")
        currency = currency_raw.strip().upper()
        amount_raw = data.get("amount")
        if isinstance(amount_raw, bool) or not isinstance(amount_raw, int) or amount_raw <= 0:
            raise InvalidPaymentError("Razorpay payment response is missing a valid amount")
        amount_minor = amount_raw
        if known_context is not None:
            known_intent, known_amount, known_idem, _known_tenant = known_context
            if (
                intent_id != known_intent
                or Money(amount_minor, currency) != known_amount
                or idem_key != known_idem
            ):
                raise InvalidPaymentError(
                    "Razorpay payment response does not match stored attempt identity or amount"
                )

        # Only provider evidence may advance payment state (F-39, ADR-0023): a Razorpay
        # order in ``created`` is not an authorisation, and unrecognised statuses must be
        # reconciled rather than treated as in-flight success.
        raw_status = data.get("status", "")
        if raw_status == "created":
            status = PaymentStatus.CREATED
        elif raw_status == "attempted":
            status = PaymentStatus.PENDING
        elif raw_status == "authorized":
            status = PaymentStatus.AUTHORIZED
        elif raw_status == "captured":
            status = PaymentStatus.CAPTURED
        elif raw_status == "paid":
            amount_paid = data.get("amount_paid")
            amount_due = data.get("amount_due")
            if (
                isinstance(amount_paid, bool)
                or not isinstance(amount_paid, int)
                or amount_paid != amount_minor
                or isinstance(amount_due, bool)
                or not isinstance(amount_due, int)
                or amount_due != 0
            ):
                raise InvalidPaymentError(
                    "Razorpay paid order response does not prove the full amount was paid"
                )
            status = PaymentStatus.CAPTURED
        elif raw_status == "failed":
            status = PaymentStatus.FAILED
        elif raw_status == "refunded":
            status = PaymentStatus.REFUNDED
        else:
            status = PaymentStatus.UNKNOWN

        with self._lock:
            self._attempt_context[attempt_id] = (
                intent_id,
                Money(amount_minor, currency),
                idem_key,
                record_tenant,
            )
        return PaymentAttempt(
            attempt_id=attempt_id,
            intent_id=intent_id,
            tenant_id=record_tenant,
            amount=Money(amount_minor, currency),
            status=status,
            idempotency_key=idem_key,
            provider="razorpay",
            provider_payment_id=resolved_provider_id,
            failure_reason=data.get("error_description"),
        )

    def capture_payment(self, tenant_id: str, attempt_id: str) -> PaymentAttempt:
        """Capture an authorized Razorpay payment in sandbox (§41, BUG-09)."""
        attempt = self.get_payment(tenant_id, attempt_id)
        if attempt.status == PaymentStatus.CREATED and (
            attempt.provider_payment_id or ""
        ).startswith("order_"):
            # The order resource itself may remain `created` after a payment was
            # authorized. Resolve the concrete payment and require its own status.
            self._resolve_provider_payment_id(attempt_id)
            attempt = self.get_payment(tenant_id, attempt_id)
        if attempt.tenant_id != tenant_id:
            raise InvalidPaymentError(
                f"Payment attempt '{attempt_id}' belongs to tenant '{attempt.tenant_id}', not '{tenant_id}'"
            )
        if attempt.status == PaymentStatus.CAPTURED:
            return attempt
        if attempt.status != PaymentStatus.AUTHORIZED:
            raise InvalidPaymentError(
                f"Cannot capture payment '{attempt_id}' in non-authorizable status "
                f"'{attempt.status.value}'"
            )

        payment_id = self._resolve_provider_payment_id(attempt_id)
        target_path = f"/payments/{payment_id}/capture"
        payload = {"amount": attempt.amount.minor_units, "currency": attempt.amount.currency}
        _, data = self._request("POST", target_path, payload)
        returned_id = data.get("id")
        if not isinstance(returned_id, str) or returned_id != payment_id:
            raise InvalidPaymentError("Razorpay capture response payment ID does not match request")
        if data.get("status") != "captured":
            raise InvalidPaymentError("Razorpay capture response status is not captured")
        returned_amount = data.get("amount")
        if (
            isinstance(returned_amount, bool)
            or not isinstance(returned_amount, int)
            or returned_amount != attempt.amount.minor_units
        ):
            raise InvalidPaymentError("Razorpay capture response amount does not match payment")
        returned_currency = data.get("currency")
        if (
            not isinstance(returned_currency, str)
            or returned_currency.strip().upper() != attempt.amount.currency
        ):
            raise InvalidPaymentError("Razorpay capture response currency does not match payment")
        return attempt.transition_to(PaymentStatus.CAPTURED, provider_payment_id=returned_id)

    def refund(
        self,
        tenant_id: str,
        attempt_id: str,
        amount: Money,
        reason: str,
    ) -> Refund:
        """Issue a refund against a payment in sandbox (§44, BUG-09)."""
        if amount.minor_units <= 0:
            raise InvalidPaymentError("Refund amount must be strictly positive")

        attempt = self.get_payment(tenant_id, attempt_id)
        if attempt.tenant_id != tenant_id:
            raise InvalidPaymentError(
                f"Payment attempt '{attempt_id}' belongs to tenant '{attempt.tenant_id}', not '{tenant_id}'"
            )
        if attempt.status not in (PaymentStatus.CAPTURED, PaymentStatus.PARTIALLY_REFUNDED):
            raise InvalidPaymentError(
                f"Cannot refund payment '{attempt_id}' in non-refundable status "
                f"'{attempt.status.value}'"
            )
        if amount.currency != attempt.amount.currency:
            raise InvalidPaymentError(
                f"Refund currency '{amount.currency}' does not match payment currency '{attempt.amount.currency}'"
            )
        if amount.minor_units > attempt.amount.minor_units:
            raise InvalidPaymentError("Refund amount exceeds payment amount")

        payment_id = self._resolve_provider_payment_id(attempt_id)
        target_path = f"/payments/{payment_id}/refund"
        payload = {
            "amount": amount.minor_units,
            "notes": {
                "tenant_id": tenant_id,
                "attempt_id": attempt_id,
                "intent_id": attempt.intent_id,
                "idempotency_key": attempt.idempotency_key,
                "reason": reason,
            },
        }

        _, data = self._request("POST", target_path, payload)
        refund_id = data.get("id")
        if not isinstance(refund_id, str) or not refund_id.strip():
            raise InvalidPaymentError("Razorpay refund response is missing a valid refund id")
        returned_amount = data.get("amount")
        if (
            isinstance(returned_amount, bool)
            or not isinstance(returned_amount, int)
            or returned_amount != amount.minor_units
        ):
            raise InvalidPaymentError("Razorpay refund response amount does not match request")
        returned_currency = data.get("currency")
        if (
            not isinstance(returned_currency, str)
            or returned_currency.strip().upper() != amount.currency
        ):
            raise InvalidPaymentError("Razorpay refund response currency does not match request")
        if data.get("payment_id") != payment_id:
            raise InvalidPaymentError("Razorpay refund response payment ID does not match request")
        if data.get("status") != "processed":
            raise InvalidPaymentError("Razorpay refund response status is not processed")

        refund_notes = data.get("notes")
        if not isinstance(refund_notes, dict):
            raise InvalidPaymentError("Razorpay refund response is missing request metadata")
        for field, expected in (
            ("tenant_id", tenant_id),
            ("attempt_id", attempt_id),
            ("intent_id", attempt.intent_id),
            ("idempotency_key", attempt.idempotency_key),
        ):
            if refund_notes.get(field) != expected:
                raise InvalidPaymentError(
                    f"Razorpay refund response {field} does not match request"
                )

        return Refund(
            refund_id=refund_id.strip(),
            tenant_id=tenant_id,
            payment_attempt_id=attempt_id,
            amount=amount,
            reason=reason,
        )

    def generate_webhook_signature(
        self,
        payload: bytes,
        secret: str | None = None,
    ) -> str:
        """Generate HMAC-SHA256 signature for Razorpay webhook testing (§61)."""
        key = (secret or self.webhook_secret).encode("utf-8")
        return hmac.new(key, payload, hashlib.sha256).hexdigest()

    def verify_webhook_signature(
        self,
        payload: bytes,
        signature: str,
        secret: str | None = None,
        timestamp: int | None = None,
        tolerance_seconds: int = 300,
        current_time: int | None = None,
    ) -> bool:
        """Verify Razorpay webhook signature with timing-safe comparison (§61)."""
        if not signature:
            return False

        if timestamp is not None:
            now = current_time if current_time is not None else int(datetime.now(UTC).timestamp())
            if abs(now - timestamp) > tolerance_seconds:
                return False

        expected_sig = self.generate_webhook_signature(payload, secret=secret)
        return hmac.compare_digest(expected_sig, signature)

    def parse_webhook_event(
        self,
        payload: bytes,
        signature: str,
        timestamp: int | None = None,
        tolerance_seconds: int = 300,
        current_time: int | None = None,
    ) -> dict[str, Any]:
        """Verify signature and parse Razorpay webhook payload into canonical format (§61)."""
        if not self.verify_webhook_signature(
            payload,
            signature,
            timestamp=timestamp,
            tolerance_seconds=tolerance_seconds,
            current_time=current_time,
        ):
            raise RazorpayWebhookSignatureError("Invalid Razorpay webhook signature")

        try:
            data = json.loads(payload.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as err:
            raise InvalidPaymentError(f"Malformed Razorpay webhook JSON: {err}") from err

        event_name = data.get("event", "")
        payload_entity = data.get("payload", {})
        payment_entity = payload_entity.get("payment", {}).get("entity", {})

        notes = payment_entity.get("notes", {})
        if not isinstance(notes, dict):
            notes = {}
        attempt_id = str(notes.get("attempt_id") or notes.get("payment_attempt_id") or "").strip()
        tenant_id = str(notes.get("tenant_id") or "").strip()

        type_mapping = {
            "payment.captured": "payment.captured",
            "payment.failed": "payment.failed",
            "refund.processed": "payment.refunded",
        }
        canonical_type = type_mapping.get(event_name, event_name)

        return {
            "event_type": canonical_type,
            "provider": "razorpay",
            "tenant_id": tenant_id,
            "attempt_id": attempt_id,
            "data": {
                "provider_payment_id": payment_entity.get("id"),
                "amount": payment_entity.get("amount"),
                "currency": (
                    payment_entity.get("currency").upper()
                    if isinstance(payment_entity.get("currency"), str)
                    and payment_entity.get("currency").strip()
                    else None
                ),
                "status": payment_entity.get("status"),
                "error_description": payment_entity.get("error_description"),
                "received_at": datetime.now(UTC).isoformat(),
            },
        }


__all__ = [
    "RazorpaySandboxConfig",
    "RazorpaySandboxCredentialError",
    "RazorpaySandboxProvider",
    "RazorpayWebhookSignatureError",
]
