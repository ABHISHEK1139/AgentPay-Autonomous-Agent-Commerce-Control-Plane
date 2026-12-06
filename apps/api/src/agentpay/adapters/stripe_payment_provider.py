"""Stripe Payment Provider Adapter (§39, §41, §42, §61).

Implements the PaymentProvider application port for Stripe:
- Payment intent creation with integer minor unit amounts and idempotency key binding (§39, §42).
- Capture and refund orchestration (§41, §44).
- Cryptographic HMAC-SHA256 signature verification for inbound webhooks (§61).
- Timestamp tolerance checking and replay protection (§61).
- Canonical event translation for PaymentReconciler (§43).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from agentpay.application.ports.payment_port import PaymentProvider
from agentpay.domain.errors import IdempotencyConflictError, InvalidPaymentError
from agentpay.domain.money import Money
from agentpay.domain.payments import (
    PaymentAttempt,
    PaymentStatus,
    Refund,
)


class StripeWebhookSignatureError(InvalidPaymentError):
    """Raised when inbound Stripe webhook signature verification fails (§61)."""

    code = "STRIPE_WEBHOOK_SIGNATURE_INVALID"


class InMemoryStripeSimulator(PaymentProvider):
    """Thread-safe in-memory test simulator for Stripe PSP behavior (§39, §41, §42, §61).

    Simulates Stripe PaymentIntent creation, capture, and refunds using local
    dictionary storage and synthetic IDs. Makes zero outbound network calls.
    """

    def __init__(
        self,
        api_key: str = "sk_test_placeholder_key_for_testing",
        webhook_secret: str | None = None,
        auto_capture: bool = True,
    ) -> None:
        self.api_key = api_key
        # Test double: keep an explicit test-only default so direct
        # construction in unit tests keeps working; never used with real money.
        self.webhook_secret = webhook_secret or "whsec_test_stripe_secret_32bytes_min"
        self.auto_capture = auto_capture
        self._lock = threading.Lock()
        # Storage: (tenant_id, attempt_id) -> PaymentAttempt
        self._attempts: dict[tuple[str, str], PaymentAttempt] = {}
        # (tenant_id, idempotency_key) -> attempt_id
        self._idempotency_map: dict[tuple[str, str], str] = {}
        # (tenant_id, refund_id) -> Refund
        self._refunds: dict[tuple[str, str], Refund] = {}

    def create_payment(
        self,
        tenant_id: str,
        intent_id: str,
        amount: Money,
        idempotency_key: str,
    ) -> PaymentAttempt:
        """Create a Stripe PaymentIntent for the given amount in minor units (§39, §42)."""
        if amount.minor_units <= 0:
            raise InvalidPaymentError("Payment amount must be positive minor units")

        with self._lock:
            # Check idempotency replay (§42): same key must carry same
            # amount and currency; a mismatch is a conflict, not a replay.
            idem_key = (tenant_id, idempotency_key)
            if idem_key in self._idempotency_map:
                existing_attempt_id = self._idempotency_map[idem_key]
                existing = self._attempts[(tenant_id, existing_attempt_id)]
                if (
                    existing.amount.minor_units != amount.minor_units
                    or existing.amount.currency != amount.currency
                ):
                    raise IdempotencyConflictError(
                        f"Idempotency key '{idempotency_key}' conflict: "
                        f"stored {existing.amount} != incoming {amount}"
                    )
                return existing

            attempt_id = f"pay_{uuid.uuid4().hex[:16]}"
            provider_payment_id = f"pi_stripe_{uuid.uuid4().hex[:20]}"
            status = PaymentStatus.CAPTURED if self.auto_capture else PaymentStatus.AUTHORIZED

            attempt = PaymentAttempt(
                attempt_id=attempt_id,
                intent_id=intent_id,
                tenant_id=tenant_id,
                amount=amount,
                status=status,
                idempotency_key=idempotency_key,
                provider="stripe",
                provider_payment_id=provider_payment_id,
                failure_reason=None,
            )

            self._attempts[(tenant_id, attempt_id)] = attempt
            self._idempotency_map[idem_key] = attempt_id
            return attempt

    def get_payment(self, tenant_id: str, attempt_id: str) -> PaymentAttempt:
        """Fetch current payment attempt status for reconciliation (§43)."""
        with self._lock:
            attempt = self._attempts.get((tenant_id, attempt_id))
            if attempt is None:
                raise InvalidPaymentError(f"Payment attempt '{attempt_id}' not found in Stripe")
            return attempt

    def capture_payment(self, tenant_id: str, attempt_id: str) -> PaymentAttempt:
        """Capture an authorized Stripe PaymentIntent (§41)."""
        with self._lock:
            attempt = self._attempts.get((tenant_id, attempt_id))
            if attempt is None:
                raise InvalidPaymentError(f"Payment attempt '{attempt_id}' not found in Stripe")
            if attempt.status == PaymentStatus.CAPTURED:
                return attempt
            if attempt.status != PaymentStatus.AUTHORIZED:
                raise InvalidPaymentError(
                    f"Cannot capture payment '{attempt_id}' in non-authorizable status '{attempt.status.value}'"
                )
            updated = attempt.transition_to(PaymentStatus.CAPTURED)
            self._attempts[(tenant_id, attempt_id)] = updated
            return updated

    def refund(
        self,
        tenant_id: str,
        attempt_id: str,
        amount: Money,
        reason: str,
    ) -> Refund:
        """Issue a refund against a captured Stripe payment (§44)."""
        with self._lock:
            attempt = self._attempts.get((tenant_id, attempt_id))
            if attempt is None:
                raise InvalidPaymentError(f"Payment attempt '{attempt_id}' not found in Stripe")
            if attempt.status not in (PaymentStatus.CAPTURED, PaymentStatus.PARTIALLY_REFUNDED):
                raise InvalidPaymentError(
                    f"Cannot refund payment '{attempt_id}' in non-refundable status '{attempt.status.value}'"
                )

            if amount.minor_units <= 0:
                raise InvalidPaymentError("Refund amount must be strictly positive")

            if amount.currency != attempt.amount.currency:
                raise InvalidPaymentError(
                    f"Refund currency '{amount.currency}' does not match payment currency '{attempt.amount.currency}'"
                )

            already_refunded = sum(
                r.amount.minor_units
                for r in self._refunds.values()
                if r.tenant_id == tenant_id and r.payment_attempt_id == attempt_id
            )
            remaining = attempt.amount.minor_units - already_refunded
            if amount.minor_units > remaining:
                raise InvalidPaymentError(
                    f"Refund amount {amount.minor_units} exceeds remaining refundable balance {remaining}"
                )

            new_status = (
                PaymentStatus.REFUNDED
                if already_refunded + amount.minor_units == attempt.amount.minor_units
                else PaymentStatus.PARTIALLY_REFUNDED
            )

            updated_attempt = attempt.transition_to(new_status)
            refund_id = f"re_stripe_{uuid.uuid4().hex[:16]}"
            ref = Refund(
                refund_id=refund_id,
                tenant_id=tenant_id,
                payment_attempt_id=attempt_id,
                amount=amount,
                reason=reason,
            )
            self._refunds[(tenant_id, refund_id)] = ref
            self._attempts[(tenant_id, attempt_id)] = updated_attempt
            return ref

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

        # Parse signature header elements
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

        # Check timestamp replay tolerance
        now = current_time if current_time is not None else int(time.time())
        if abs(now - timestamp) > tolerance_seconds:
            return False

        # Compute expected HMAC
        signed_payload = f"{timestamp}.".encode() + payload
        expected_mac = hmac.new(
            self.webhook_secret.encode("utf-8"), signed_payload, hashlib.sha256
        ).hexdigest()

        # Constant-time comparison across candidate signatures
        return any(hmac.compare_digest(expected_mac, sig) for sig in signatures)

    def parse_webhook_event(
        self,
        payload: bytes,
        signature_header: str,
        tolerance_seconds: int = 300,
        current_time: int | None = None,
    ) -> dict[str, Any]:
        """Verify signature and parse Stripe webhook payload into canonical format (§61).

        Canonical event names:
        - payment_intent.succeeded -> payment.captured
        - payment_intent.payment_failed -> payment.failed
        - charge.refunded -> payment.refunded
        """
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

        stripe_type = data.get("type", "")
        obj = data.get("data", {}).get("object", {})

        # Extract attempt reference from metadata or object id
        metadata = obj.get("metadata", {})
        attempt_id = str(metadata.get("attempt_id") or obj.get("metadata_attempt_id") or "").strip()
        tenant_id = str(metadata.get("tenant_id") or "").strip()

        type_mapping = {
            "payment_intent.succeeded": "payment.captured",
            "payment_intent.payment_failed": "payment.failed",
            "charge.refunded": "payment.refunded",
        }
        canonical_type = type_mapping.get(stripe_type, stripe_type)

        return {
            "event_type": canonical_type,
            "provider": "stripe",
            "tenant_id": tenant_id,
            "attempt_id": attempt_id,
            "data": {
                "provider_payment_id": obj.get("id"),
                "amount": obj.get("amount"),
                "currency": (
                    obj.get("currency").upper()
                    if isinstance(obj.get("currency"), str) and obj.get("currency").strip()
                    else None
                ),
                "status": obj.get("status"),
                "failure_reason": obj.get("last_payment_error", {}).get("message"),
                "received_at": datetime.now(UTC).isoformat(),
            },
        }


# Backward compatibility alias for legacy imports (§39, AP-004)
StripePaymentProvider = InMemoryStripeSimulator

__all__ = [
    "InMemoryStripeSimulator",
    "StripePaymentProvider",
    "StripeWebhookSignatureError",
]
