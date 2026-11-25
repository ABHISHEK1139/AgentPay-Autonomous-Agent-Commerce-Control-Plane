"""Stripe webhook signature verifier and payload parser (ADR-0008, Req 3.6)."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
from collections.abc import Mapping
from datetime import UTC, datetime

from agentpay.application.ports.secret_port import RotatingSecret
from agentpay.application.ports.webhook_port import (
    VerifiedWebhook,
    WebhookRejected,
    WebhookVerifier,
)
from agentpay.domain.webhooks import ReplayIdentity


class StripeWebhookVerifier(WebhookVerifier):
    """Verifies Stripe webhooks over t.raw_body and enforces replay key from body id."""

    provider = "stripe"

    def __init__(self, secret: RotatingSecret | str) -> None:
        if isinstance(secret, str):
            self._secret = RotatingSecret.from_string(secret)
        else:
            self._secret = secret

    def verify(
        self,
        headers: Mapping[str, str],
        raw_body: bytes,
        now: datetime | None = None,
    ) -> VerifiedWebhook:
        h_lower = {k.lower(): v for k, v in headers.items()}
        signature_header = h_lower.get("stripe-signature")
        if not signature_header:
            raise WebhookRejected(
                401, "INVALID_WEBHOOK_SIGNATURE", "Missing Stripe-Signature header"
            )

        t_val: int | None = None
        v1_signatures: list[str] = []

        for item in signature_header.split(","):
            parts = item.strip().split("=", 1)
            if len(parts) == 2:
                scheme, val = parts[0].strip(), parts[1].strip()
                if scheme == "t":
                    with contextlib.suppress(ValueError):
                        t_val = int(val)
                elif scheme == "v1":
                    v1_signatures.append(val)

        if t_val is None or not v1_signatures:
            raise WebhookRejected(
                401, "INVALID_WEBHOOK_SIGNATURE", "Malformed Stripe-Signature header"
            )

        now_dt = now or datetime.now(UTC)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=UTC)

        timestamp_dt = datetime.fromtimestamp(t_val, tz=UTC)
        age_seconds = (now_dt - timestamp_dt).total_seconds()
        if age_seconds > 300 or age_seconds < -30:
            raise WebhookRejected(
                401,
                "EXPIRED_WEBHOOK_TIMESTAMP",
                f"Stripe webhook timestamp outside tolerance window: age={age_seconds:.1f}s",
            )

        signed_payload = f"{t_val}.".encode() + raw_body

        def _calc_sig(sec: str) -> str:
            return hmac.new(sec.encode(), signed_payload, hashlib.sha256).hexdigest()

        valid = any(
            self._secret.matches(
                sig,
                _calc_sig,
                now_dt,
            )
            for sig in v1_signatures
        )
        if not valid:
            raise WebhookRejected(
                401, "INVALID_WEBHOOK_SIGNATURE", "Invalid Stripe webhook signature"
            )

        try:
            parsed_body = json.loads(raw_body)
        except Exception as e:
            raise WebhookRejected(400, "INVALID_PAYLOAD", f"Malformed JSON: {e}") from e

        if not isinstance(parsed_body, dict):
            raise WebhookRejected(400, "INVALID_PAYLOAD", "Payload must be a JSON object")

        event_id = parsed_body.get("id")
        if not event_id or not isinstance(event_id, str):
            raise WebhookRejected(400, "INVALID_PAYLOAD", "Missing id in Stripe webhook payload")

        account_id = str(parsed_body.get("account") or "")
        replay_identity = ReplayIdentity(provider="stripe", account_id=account_id, key=event_id)

        delivery_id = h_lower.get("x-stripe-event-id") or h_lower.get("x-webhook-id")

        event_type = str(parsed_body.get("type") or "")
        canonical_event_type: str | None = None
        if event_type == "payment_intent.succeeded":
            canonical_event_type = "payment.captured"
        elif event_type == "payment_intent.payment_failed":
            canonical_event_type = "payment.failed"
        elif event_type == "charge.refunded":
            canonical_event_type = "payment.refunded"
        elif event_type == "charge.dispute.created":
            canonical_event_type = "payment.disputed"
        else:
            canonical_event_type = None

        data_wrap = parsed_body.get("data")
        data_object = data_wrap.get("object") if isinstance(data_wrap, dict) else {}
        if not isinstance(data_object, dict):
            data_object = {}

        if event_type == "charge.refunded" and data_object.get("amount_refunded") is not None:
            amount_val = data_object.get("amount_refunded")
        else:
            amount_val = data_object.get("amount")
        amount_minor = int(amount_val) if amount_val is not None else None

        currency_val = data_object.get("currency")
        currency = str(currency_val).upper() if currency_val else None

        pi_id = data_object.get("payment_intent")
        provider_payment_id: str | None = None
        if isinstance(pi_id, str) and pi_id.strip():
            provider_payment_id = pi_id.strip()
        elif data_object.get("id"):
            provider_payment_id = str(data_object.get("id"))

        metadata = data_object.get("metadata") or {}
        hints: list[str] = []
        if isinstance(metadata, dict) and metadata.get("tenant_id"):
            hints.append(str(metadata["tenant_id"]))
        if h_lower.get("x-tenant-id"):
            hints.append(str(h_lower["x-tenant-id"]))

        payload_hash = hashlib.sha256(raw_body).hexdigest()

        return VerifiedWebhook(
            provider="stripe",
            provider_account_id=account_id,
            replay_identity=replay_identity,
            raw_event_type=event_type,
            canonical_event_type=canonical_event_type,
            provider_payment_id=provider_payment_id,
            amount_minor=amount_minor,
            currency=currency,
            event_created_at=timestamp_dt,
            delivery_id=delivery_id,
            tenant_hints=tuple(hints),
            payload_hash=payload_hash,
            payload=parsed_body,
        )
