"""Stripe Test Mode Payment Provider Adapter (§39, §41, §42, §61, Req 24).

Real Stripe test-mode provider implementing the PaymentProvider port:
- Communicates with Stripe API v1 endpoints over stdlib HTTPS.
- Enforces fail-fast credential validation (must start with sk_test_).
- Outbound SSRF protection via agentpay.security.ssrf.
- Idempotency-Key derived as 'agentpay-' + sha256(tenant_id + ':' + idempotency_key).
- Financial mutations marked non-retryable in RetryPolicy (is_idempotent=False).
- Currency exponent checking against CurrencyRegistry.
- Form-urlencoded serialization for Stripe REST API.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from agentpay.application.ports.payment_port import PaymentProvider
from agentpay.config.config import PLACEHOLDER_SUBSTRINGS, LivePaymentDisabledError
from agentpay.domain.currencies import CurrencyRegistry
from agentpay.domain.errors import InvalidPaymentError
from agentpay.domain.money import Money
from agentpay.domain.payments import PaymentAttempt, PaymentStatus, Refund
from agentpay.infrastructure.resilience.retry import RetryPolicy
from agentpay.security.ssrf import SSRFConfig, inject_traceparent_header, validate_outbound_url


class StripeTestModeCredentialError(InvalidPaymentError):
    """Raised when Stripe test-mode credentials fail validation (Req 24.1)."""

    code = "STRIPE_TEST_MODE_CREDENTIAL_INVALID"


class StripeWebhookSignatureError(InvalidPaymentError):
    """Raised when inbound Stripe webhook signature verification fails (§61)."""

    code = "STRIPE_WEBHOOK_SIGNATURE_INVALID"


def derive_stripe_idempotency_key(tenant_id: str, idempotency_key: str) -> str:
    """Derive bounded, anonymous Stripe Idempotency-Key header (Req 24.2, Property 34).

    Format: 'agentpay-' + hex SHA-256(tenant_id + ':' + idempotency_key).
    Length is exactly 73 characters, well under Stripe's 255 character ceiling.
    """
    raw = f"{tenant_id}:{idempotency_key}".encode()
    return f"agentpay-{hashlib.sha256(raw).hexdigest()}"


def _flatten_for_stripe_form(data: dict[str, Any], prefix: str = "") -> dict[str, str]:
    """Flatten nested dicts into Stripe form keys, e.g. metadata[tenant_id]."""
    items: dict[str, str] = {}
    for k, v in data.items():
        key = f"{prefix}[{k}]" if prefix else str(k)
        if isinstance(v, dict):
            items.update(_flatten_for_stripe_form(v, prefix=key))
        elif isinstance(v, bool):
            items[key] = "true" if v else "false"
        elif v is not None:
            items[key] = str(v)
    return items


@dataclass(frozen=True, slots=True)
class StripeTestModeConfig:
    """Configuration for Stripe test-mode client."""

    api_key: str
    webhook_secret: str = ""
    base_url: str = "https://api.stripe.com/v1"
    connect_timeout_seconds: float = 5.0
    read_timeout_seconds: float = 10.0
    auto_capture: bool = True
    confirm_on_create: bool = True
    default_payment_method: str = "pm_card_visa"


class StripeTestModeProvider(PaymentProvider):
    """Real Stripe test-mode adapter implementing PaymentProvider port (Req 24)."""

    def __init__(
        self,
        api_key: str = "",
        webhook_secret: str = "",
        base_url: str = "https://api.stripe.com/v1",
        connect_timeout_seconds: float = 5.0,
        read_timeout_seconds: float = 10.0,
        auto_capture: bool = True,
        confirm_on_create: bool = True,
        default_payment_method: str = "pm_card_visa",
        config: StripeTestModeConfig | None = None,
        transport: (
            Callable[[urllib.request.Request], tuple[int, bytes, dict[str, str]]] | None
        ) = None,
        resolve_dns: bool = True,
        retry_policy: RetryPolicy | None = None,
    ) -> None:
        if config is not None:
            self.api_key = config.api_key
            self.webhook_secret = config.webhook_secret
            self.base_url = config.base_url
            self.connect_timeout_seconds = config.connect_timeout_seconds
            self.read_timeout_seconds = config.read_timeout_seconds
            self.auto_capture = config.auto_capture
            self.confirm_on_create = config.confirm_on_create
            self.default_payment_method = config.default_payment_method
        else:
            self.api_key = api_key
            self.webhook_secret = webhook_secret
            self.base_url = base_url
            self.connect_timeout_seconds = connect_timeout_seconds
            self.read_timeout_seconds = read_timeout_seconds
            self.auto_capture = auto_capture
            self.confirm_on_create = confirm_on_create
            self.default_payment_method = default_payment_method

        self._transport = transport
        self.resolve_dns = resolve_dns
        self._retry_policy = retry_policy or RetryPolicy(max_retries=3)
        self._attempt_to_pi_map: dict[str, str] = {}
        self._lock = threading.Lock()
        self._validate_credentials()

    def _validate_credentials(self) -> None:
        """Fail fast if test-mode credentials are missing, malformed, or live keys."""
        if not self.api_key or not self.api_key.strip():
            raise StripeTestModeCredentialError("STRIPE_API_KEY is missing or empty in test mode")

        key = self.api_key.strip()

        # CV-4 & Req 24.5: Prohibit live keys
        if key.startswith("sk_live_") or key.startswith("rk_live_"):
            raise LivePaymentDisabledError(
                "STRIPE_API_KEY with live key prefix is prohibited (§151)"
            )

        if not key.startswith("sk_test_"):
            raise StripeTestModeCredentialError(
                f"Stripe test mode API key must begin with 'sk_test_', got '{key[:10]}...'"
            )

        if len(key) < 16:
            raise StripeTestModeCredentialError("STRIPE_API_KEY length must be at least 16 chars")

        key_lower = key.lower()
        for placeholder in PLACEHOLDER_SUBSTRINGS:
            if placeholder in key_lower:
                raise StripeTestModeCredentialError(
                    f"STRIPE_API_KEY contains disallowed placeholder string: '{placeholder}'"
                )

    def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        is_idempotent: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        """Execute validated HTTP request through SSRF filter and RetryPolicy."""
        url = f"{self.base_url.rstrip('/')}/{path.lstrip('/')}"

        # Pre-flight SSRF validation
        if self._transport is None:
            validate_outbound_url(url, config=SSRFConfig(resolve_dns=self.resolve_dns))

        body_bytes: bytes | None = None
        if payload is not None:
            flattened = _flatten_for_stripe_form(payload)
            body_bytes = urllib.parse.urlencode(flattened).encode("utf-8")

        req_headers: dict[str, str] = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "User-Agent": "AgentPay-Stripe-TestMode-Client/1.0",
        }
        if idempotency_key is not None:
            req_headers["Idempotency-Key"] = idempotency_key

        req_headers = inject_traceparent_header(req_headers)

        req = urllib.request.Request(  # noqa: S310
            url,
            data=body_bytes,
            headers=req_headers,
            method=method,
        )

        def _do_call() -> tuple[int, dict[str, Any]]:
            try:
                if self._transport is not None:
                    status_code, resp_bytes, _ = self._transport(req)
                else:
                    with urllib.request.urlopen(req, timeout=self.read_timeout_seconds) as resp:  # noqa: S310
                        status_code = getattr(resp, "status", 200)
                        resp_bytes = resp.read()

                parsed = json.loads(resp_bytes.decode("utf-8")) if resp_bytes else {}
                if not isinstance(parsed, dict):
                    parsed = {"data": parsed}
                if status_code >= 400:
                    err_desc = parsed.get("error", {}).get("message") or str(parsed)
                    safe_msg = str(err_desc).replace(self.api_key, "[REDACTED]")
                    raise InvalidPaymentError(f"Stripe API error HTTP {status_code}: {safe_msg}")
                return status_code, parsed

            except urllib.error.HTTPError as http_err:
                status_code = http_err.code
                try:
                    err_body = http_err.read().decode("utf-8")
                    err_data = json.loads(err_body)
                    err_desc = err_data.get("error", {}).get("message") or str(err_data)
                except Exception:
                    err_desc = http_err.reason
                safe_msg = str(err_desc).replace(self.api_key, "[REDACTED]")
                raise InvalidPaymentError(
                    f"Stripe API error HTTP {status_code}: {safe_msg}"
                ) from http_err

            except TimeoutError as timeout_err:
                raise InvalidPaymentError(
                    "Gateway timeout connecting to Stripe test mode"
                ) from timeout_err

            except urllib.error.URLError as url_err:
                reason = getattr(url_err, "reason", None)
                if isinstance(reason, TimeoutError) or "timed out" in str(url_err).lower():
                    raise InvalidPaymentError(
                        "Gateway timeout connecting to Stripe test mode"
                    ) from url_err
                raise InvalidPaymentError(
                    f"Stripe network communication error: {url_err}"
                ) from url_err

        # Financial operations are marked non-retryable in RetryPolicy (is_idempotent=False)
        return self._retry_policy.call(_do_call, is_idempotent=is_idempotent)

    def create_payment(
        self,
        tenant_id: str,
        intent_id: str,
        amount: Money,
        idempotency_key: str,
    ) -> PaymentAttempt:
        """Create a Stripe PaymentIntent in test mode (Req 24.1, 24.2)."""
        if amount.minor_units <= 0:
            raise InvalidPaymentError("Payment amount must be positive minor units")

        # Exponent checking against CurrencyRegistry
        CurrencyRegistry.get(amount.currency)

        derived_idem = derive_stripe_idempotency_key(tenant_id, idempotency_key)
        attempt_id = f"pay_{uuid.uuid4().hex[:16]}"

        payload: dict[str, Any] = {
            "amount": amount.minor_units,
            "currency": amount.currency.lower(),
            "capture_method": "automatic" if self.auto_capture else "manual",
            "metadata": {
                "tenant_id": tenant_id,
                "intent_id": intent_id,
                "attempt_id": attempt_id,
                "idempotency_key": idempotency_key,
            },
            "description": "AgentPay purchase transaction",
        }

        if self.confirm_on_create:
            payload["payment_method"] = self.default_payment_method
            payload["confirm"] = "true"

        try:
            _, data = self._request(
                "POST",
                "/payment_intents",
                payload,
                idempotency_key=derived_idem,
                is_idempotent=False,
            )
        except InvalidPaymentError as exc:
            if "timeout" in str(exc).lower():
                return PaymentAttempt(
                    attempt_id=attempt_id,
                    intent_id=intent_id,
                    tenant_id=tenant_id,
                    amount=amount,
                    status=PaymentStatus.UNKNOWN,
                    idempotency_key=idempotency_key,
                    provider="stripe",
                    provider_payment_id=None,
                    failure_reason="Gateway timeout; reconciliation required",
                )
            raise

        provider_pi_id = data.get("id")
        if not provider_pi_id or not isinstance(provider_pi_id, str):
            raise InvalidPaymentError("Stripe API response missing payment_intent id")

        resp_meta = data.get("metadata", {})
        if isinstance(resp_meta, dict):
            actual_attempt_id = str(resp_meta.get("attempt_id") or attempt_id)
        else:
            actual_attempt_id = attempt_id

        with self._lock:
            self._attempt_to_pi_map[actual_attempt_id] = provider_pi_id

        raw_status = data.get("status", "")
        if raw_status == "succeeded":
            status = PaymentStatus.CAPTURED
        elif raw_status == "requires_capture":
            status = PaymentStatus.AUTHORIZED
        elif raw_status == "canceled":
            status = PaymentStatus.FAILED
        elif raw_status in (
            "requires_payment_method",
            "requires_confirmation",
            "requires_action",
            "processing",
        ):
            status = (
                PaymentStatus.AUTHORIZED
                if (self.auto_capture and not self.confirm_on_create)
                else PaymentStatus.PENDING
            )
        else:
            status = PaymentStatus.PENDING

        return PaymentAttempt(
            attempt_id=actual_attempt_id,
            intent_id=intent_id,
            tenant_id=tenant_id,
            amount=amount,
            status=status,
            idempotency_key=idempotency_key,
            provider="stripe",
            provider_payment_id=provider_pi_id,
            failure_reason=None,
        )

    def get_payment(self, tenant_id: str, attempt_id: str) -> PaymentAttempt:
        """Fetch PaymentIntent status from Stripe for reconciliation (§43)."""
        with self._lock:
            pi_id = self._attempt_to_pi_map.get(attempt_id, attempt_id)
        target_path = f"/payment_intents/{pi_id}"

        try:
            _, data = self._request("GET", target_path, is_idempotent=True)
        except InvalidPaymentError as exc:
            if "timeout" in str(exc).lower():
                return PaymentAttempt(
                    attempt_id=attempt_id,
                    intent_id=f"intent_{attempt_id}",
                    tenant_id=tenant_id,
                    amount=Money(0, "USD"),
                    status=PaymentStatus.UNKNOWN,
                    idempotency_key=f"idem_{attempt_id}",
                    provider="stripe",
                    provider_payment_id=pi_id,
                    failure_reason="Gateway timeout; reconciliation required",
                )
            raise

        metadata = data.get("metadata", {})
        if not isinstance(metadata, dict):
            metadata = {}
        intent_id = str(metadata.get("intent_id") or f"intent_{attempt_id}")
        idem_key = str(metadata.get("idempotency_key") or f"idem_{attempt_id}")
        currency = str(data.get("currency") or "usd").upper()
        amount_minor = int(data.get("amount") or 0)
        noted_tenant = str(metadata.get("tenant_id") or "").strip()
        record_tenant = noted_tenant if noted_tenant else tenant_id

        if record_tenant != tenant_id:
            raise InvalidPaymentError(
                f"Payment attempt '{attempt_id}' belongs to tenant '{record_tenant}', not '{tenant_id}'"
            )

        raw_status = data.get("status", "")
        if raw_status == "succeeded":
            status = PaymentStatus.CAPTURED
        elif raw_status == "requires_capture":
            status = PaymentStatus.AUTHORIZED
        elif raw_status == "canceled":
            status = PaymentStatus.FAILED
        else:
            status = PaymentStatus.PENDING

        failure_msg = None
        last_err = data.get("last_payment_error")
        if isinstance(last_err, dict):
            failure_msg = last_err.get("message")

        return PaymentAttempt(
            attempt_id=attempt_id,
            intent_id=intent_id,
            tenant_id=record_tenant,
            amount=Money(amount_minor, currency),
            status=status,
            idempotency_key=idem_key,
            provider="stripe",
            provider_payment_id=data.get("id"),
            failure_reason=failure_msg,
        )

    def capture_payment(self, tenant_id: str, attempt_id: str) -> PaymentAttempt:
        """Capture an authorized Stripe PaymentIntent (§41)."""
        attempt = self.get_payment(tenant_id, attempt_id)
        if attempt.tenant_id != tenant_id:
            raise InvalidPaymentError(
                f"Payment attempt '{attempt_id}' belongs to tenant '{attempt.tenant_id}', not '{tenant_id}'"
            )
        if attempt.status == PaymentStatus.CAPTURED:
            return attempt
        if attempt.status != PaymentStatus.AUTHORIZED:
            raise InvalidPaymentError(
                f"Cannot capture payment '{attempt_id}' in non-authorizable status '{attempt.status.value}'"
            )

        with self._lock:
            pi_id = self._attempt_to_pi_map.get(attempt_id, attempt_id)
        target_path = f"/payment_intents/{pi_id}/capture"
        payload = {"amount_to_capture": attempt.amount.minor_units}
        derived_idem = derive_stripe_idempotency_key(tenant_id, f"capture_{attempt_id}")

        _, _ = self._request(
            "POST",
            target_path,
            payload,
            idempotency_key=derived_idem,
            is_idempotent=False,
        )
        return attempt.transition_to(PaymentStatus.CAPTURED)

    def refund(
        self,
        tenant_id: str,
        attempt_id: str,
        amount: Money,
        reason: str,
    ) -> Refund:
        """Issue a refund against a captured Stripe payment (§44)."""
        if amount.minor_units <= 0:
            raise InvalidPaymentError("Refund amount must be strictly positive")

        attempt = self.get_payment(tenant_id, attempt_id)
        if attempt.tenant_id != tenant_id:
            raise InvalidPaymentError(
                f"Payment attempt '{attempt_id}' belongs to tenant '{attempt.tenant_id}', not '{tenant_id}'"
            )
        if amount.currency != attempt.amount.currency:
            raise InvalidPaymentError(
                f"Refund currency '{amount.currency}' does not match payment currency '{attempt.amount.currency}'"
            )
        if amount.minor_units > attempt.amount.minor_units:
            raise InvalidPaymentError("Refund amount exceeds payment amount")

        with self._lock:
            pi_id = self._attempt_to_pi_map.get(attempt_id, attempt_id)
        target_path = "/refunds"
        derived_idem = derive_stripe_idempotency_key(
            tenant_id, f"refund_{attempt_id}_{amount.minor_units}"
        )

        stripe_reason = (
            reason
            if reason in ("duplicate", "fraudulent", "requested_by_customer")
            else "requested_by_customer"
        )

        payload = {
            "payment_intent": pi_id,
            "amount": amount.minor_units,
            "reason": stripe_reason,
            "metadata": {
                "tenant_id": tenant_id,
                "attempt_id": attempt_id,
                "reason": reason,
            },
        }

        _, data = self._request(
            "POST",
            target_path,
            payload,
            idempotency_key=derived_idem,
            is_idempotent=False,
        )
        refund_id = str(data.get("id") or f"re_{uuid.uuid4().hex[:16]}")

        return Refund(
            refund_id=refund_id,
            tenant_id=tenant_id,
            payment_attempt_id=attempt_id,
            amount=amount,
            reason=reason,
        )

    def generate_webhook_signature(
        self,
        payload: bytes,
        timestamp: int | None = None,
        secret: str | None = None,
    ) -> str:
        """Generate a Stripe-compatible signature header `t={timestamp},v1={hmac}` (§61)."""
        ts = timestamp if timestamp is not None else int(time.time())
        sec = secret or self.webhook_secret
        signed_payload = f"{ts}.".encode() + payload
        mac = hmac.new(sec.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
        return f"t={ts},v1={mac}"

    def verify_webhook_signature(
        self,
        payload: bytes,
        signature_header: str,
        tolerance_seconds: int = 300,
        current_time: int | None = None,
    ) -> bool:
        """Cryptographically verify Stripe signature with timestamp tolerance checking (§61)."""
        if not signature_header or not payload:
            return False

        parts = signature_header.split(",")
        timestamp: int | None = None
        signatures: list[str] = []

        for part in parts:
            item = part.strip()
            if item.startswith("t="):
                try:
                    timestamp = int(item[2:])
                except ValueError:
                    return False
            elif item.startswith("v1="):
                signatures.append(item[3:])

        if timestamp is None or not signatures:
            return False

        now = current_time if current_time is not None else int(time.time())
        if abs(now - timestamp) > tolerance_seconds:
            return False

        signed_payload = f"{timestamp}.".encode() + payload
        expected_mac = hmac.new(
            self.webhook_secret.encode("utf-8"), signed_payload, hashlib.sha256
        ).hexdigest()

        return any(hmac.compare_digest(expected_mac, sig) for sig in signatures)

    def parse_webhook_event(
        self,
        payload: bytes,
        signature_header: str,
        tolerance_seconds: int = 300,
        current_time: int | None = None,
    ) -> dict[str, Any]:
        """Verify signature and parse Stripe webhook payload into canonical format (§61)."""
        if not self.verify_webhook_signature(
            payload,
            signature_header,
            tolerance_seconds=tolerance_seconds,
            current_time=current_time,
        ):
            raise StripeWebhookSignatureError("Invalid or expired Stripe webhook signature")

        try:
            data = json.loads(payload.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as err:
            raise InvalidPaymentError(f"Malformed Stripe webhook JSON: {err}") from err

        if not isinstance(data, dict):
            raise InvalidPaymentError("Malformed Stripe webhook JSON payload")

        stripe_type = data.get("type", "")
        obj = data.get("data", {}).get("object", {})
        if not isinstance(obj, dict):
            obj = {}

        metadata = obj.get("metadata", {})
        if not isinstance(metadata, dict):
            metadata = {}
        attempt_id = str(metadata.get("attempt_id") or obj.get("metadata_attempt_id") or "").strip()
        tenant_id = str(metadata.get("tenant_id") or "").strip()

        type_mapping = {
            "payment_intent.succeeded": "payment.captured",
            "payment_intent.payment_failed": "payment.failed",
            "charge.refunded": "payment.refunded",
        }
        canonical_type = type_mapping.get(stripe_type, stripe_type)

        failure_msg = None
        last_err = obj.get("last_payment_error")
        if isinstance(last_err, dict):
            failure_msg = last_err.get("message")

        return {
            "event_type": canonical_type,
            "provider": "stripe",
            "tenant_id": tenant_id,
            "attempt_id": attempt_id,
            "data": {
                "provider_payment_id": obj.get("id"),
                "amount": obj.get("amount"),
                "currency": (obj.get("currency") or "usd").upper(),
                "status": obj.get("status"),
                "failure_reason": failure_msg,
                "received_at": datetime.now(UTC).isoformat(),
            },
        }
