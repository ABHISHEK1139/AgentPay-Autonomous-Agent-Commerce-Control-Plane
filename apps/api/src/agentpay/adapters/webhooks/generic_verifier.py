"""Generic webhook signature verifier and payload parser (ADR-0008, Req 3.4, 3.5, 3.8)."""

from __future__ import annotations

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


class GenericWebhookVerifier(WebhookVerifier):
    """Verifies generic webhooks strictly over timestamp.raw_body and rejects raw-only signatures."""

    provider = "generic"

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
        signature = h_lower.get("x-webhook-signature") or h_lower.get("x-signature")
        if not signature:
            raise WebhookRejected(
                401, "INVALID_WEBHOOK_SIGNATURE", "Missing generic webhook signature header"
            )

        timestamp_header = h_lower.get("x-webhook-timestamp") or h_lower.get(
            "x-signature-timestamp"
        )
        if not timestamp_header:
            raise WebhookRejected(
                401, "INVALID_WEBHOOK_SIGNATURE", "Missing x-webhook-timestamp header"
            )

        now_dt = now or datetime.now(UTC)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=UTC)

        try:
            try:
                ts_num = float(timestamp_header)
                timestamp_dt = datetime.fromtimestamp(ts_num, tz=UTC)
            except ValueError:
                timestamp_dt = datetime.fromisoformat(
                    timestamp_header.replace("Z", "+00:00")
                ).astimezone(UTC)
        except Exception as e:
            raise WebhookRejected(
                400, "INVALID_WEBHOOK_TIMESTAMP", f"Invalid timestamp header format: {e}"
            ) from e

        age_seconds = (now_dt - timestamp_dt).total_seconds()
        if age_seconds > 300 or age_seconds < -30:
            raise WebhookRejected(
                401,
                "EXPIRED_WEBHOOK_TIMESTAMP",
                f"Generic webhook timestamp outside tolerance window: age={age_seconds:.1f}s",
            )

        signed_payload = f"{timestamp_header}.".encode() + raw_body
        valid = self._secret.matches(
            signature,
            lambda sec: hmac.new(sec.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest(),
            now_dt,
        )
        if not valid:
            raise WebhookRejected(
                401, "INVALID_WEBHOOK_SIGNATURE", "Invalid generic webhook signature"
            )

        try:
            parsed_body = json.loads(raw_body)
        except Exception as e:
            raise WebhookRejected(400, "INVALID_PAYLOAD", f"Malformed JSON: {e}") from e

        if not isinstance(parsed_body, dict):
            raise WebhookRejected(400, "INVALID_PAYLOAD", "Payload must be a JSON object")

        event_id = parsed_body.get("event_id")
        if not event_id or not isinstance(event_id, str):
            raise WebhookRejected(
                400, "INVALID_PAYLOAD", "Missing event_id in generic webhook payload"
            )

        account_id = str(parsed_body.get("account_id") or "")
        payload_provider = str(parsed_body.get("provider") or "").strip().lower()
        effective_provider = payload_provider if payload_provider else "generic"
        replay_identity = ReplayIdentity(
            provider=effective_provider, account_id=account_id, key=event_id
        )

        delivery_id = h_lower.get("x-webhook-id")

        raw_event_type = str(parsed_body.get("event_type") or parsed_body.get("event") or "")
        canonical_event_type: str | None = None
        if raw_event_type in {
            "payment.authorized",
            "payment.captured",
            "payment.failed",
            "payment.refunded",
            "payment.disputed",
        }:
            canonical_event_type = raw_event_type

        provider_payment_id = (
            parsed_body.get("provider_payment_id")
            or parsed_body.get("payment_id")
            or parsed_body.get("payment_intent_id")
            or parsed_body.get("attempt_id")
        )
        if provider_payment_id is not None:
            provider_payment_id = str(provider_payment_id)

        amount_val = (
            parsed_body.get("amount_minor")
            if parsed_body.get("amount_minor") is not None
            else parsed_body.get("amount")
        )
        currency_val = parsed_body.get("currency")
        amount_minor: int | None = None
        if isinstance(amount_val, dict):
            if "minor_units" in amount_val and isinstance(amount_val["minor_units"], (int, float)):
                amount_minor = int(amount_val["minor_units"])
            if not currency_val and "currency" in amount_val:
                currency_val = amount_val["currency"]
        elif amount_val is not None:
            try:
                amount_minor = int(amount_val)
            except (ValueError, TypeError):
                amount_minor = None

        currency = str(currency_val).upper() if currency_val else None

        hints: list[str] = []
        if parsed_body.get("tenant_id"):
            hints.append(str(parsed_body["tenant_id"]))
        if h_lower.get("x-tenant-id"):
            hints.append(str(h_lower["x-tenant-id"]))

        payload_hash = hashlib.sha256(raw_body).hexdigest()

        return VerifiedWebhook(
            provider=effective_provider,
            provider_account_id=account_id,
            replay_identity=replay_identity,
            raw_event_type=raw_event_type,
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
