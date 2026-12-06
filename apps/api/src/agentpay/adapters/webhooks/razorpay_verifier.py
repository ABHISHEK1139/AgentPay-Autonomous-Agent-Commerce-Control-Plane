"""Razorpay webhook signature verifier and payload parser (ADR-0008, Req 3.1-3.3)."""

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


class RazorpayWebhookVerifier(WebhookVerifier):
    """Verifies Razorpay webhooks over signed raw body and enforces freshness."""

    provider = "razorpay"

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
        signature = h_lower.get("x-razorpay-signature") or h_lower.get("x-webhook-signature")
        if not signature:
            raise WebhookRejected(
                401, "INVALID_WEBHOOK_SIGNATURE", "Missing Razorpay signature header"
            )

        now_dt = now or datetime.now(UTC)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=UTC)

        valid = self._secret.matches(
            signature,
            lambda sec: hmac.new(sec.encode("utf-8"), raw_body, hashlib.sha256).hexdigest(),
            now_dt,
        )
        if not valid:
            raise WebhookRejected(
                401, "INVALID_WEBHOOK_SIGNATURE", "Invalid Razorpay webhook signature"
            )

        try:
            parsed_body = json.loads(raw_body)
        except Exception as e:
            raise WebhookRejected(400, "INVALID_PAYLOAD", f"Malformed JSON: {e}") from e

        if not isinstance(parsed_body, dict):
            raise WebhookRejected(400, "INVALID_PAYLOAD", "Payload must be a JSON object")

        created_at_raw = parsed_body.get("created_at")
        if created_at_raw is None:
            raise WebhookRejected(
                400, "INVALID_PAYLOAD", "Missing created_at in Razorpay webhook payload"
            )

        try:
            created_at_sec = int(created_at_raw)
        except (ValueError, TypeError) as e:
            raise WebhookRejected(
                400, "INVALID_PAYLOAD", "created_at must be an integer epoch timestamp"
            ) from e

        event_created_at = datetime.fromtimestamp(created_at_sec, tz=UTC)
        age_seconds = (now_dt - event_created_at).total_seconds()
        if age_seconds > 86400 or age_seconds < -300:
            raise WebhookRejected(
                401,
                "EXPIRED_WEBHOOK_TIMESTAMP",
                f"Webhook timestamp outside tolerance window: age={age_seconds:.1f}s",
            )

        event = parsed_body.get("event")
        if not event or not isinstance(event, str):
            raise WebhookRejected(400, "INVALID_PAYLOAD", "Missing or invalid event in payload")

        payload_dict = parsed_body.get("payload")
        if not isinstance(payload_dict, dict):
            payload_dict = {}

        payment_wrap = payload_dict.get("payment")
        payment_entity = payment_wrap.get("entity") if isinstance(payment_wrap, dict) else {}
        if not isinstance(payment_entity, dict):
            payment_entity = {}

        refund_wrap = payload_dict.get("refund")
        refund_entity = refund_wrap.get("entity") if isinstance(refund_wrap, dict) else {}
        if not isinstance(refund_entity, dict):
            refund_entity = {}

        order_wrap = payload_dict.get("order")
        order_entity = order_wrap.get("entity") if isinstance(order_wrap, dict) else {}
        if not isinstance(order_entity, dict):
            order_entity = {}

        entity_id: str | None = None
        if event.startswith("refund."):
            entity_id = refund_entity.get("id")
        elif event.startswith("payment."):
            entity_id = payment_entity.get("id")
        elif event.startswith("order."):
            entity_id = payment_entity.get("id") or order_entity.get("id")
        else:
            entity_id = (
                payment_entity.get("id") or refund_entity.get("id") or order_entity.get("id")
            )
            if not entity_id or not isinstance(entity_id, str):
                for val in payload_dict.values():
                    if isinstance(val, dict):
                        inner_ent = val.get("entity")
                        if isinstance(inner_ent, dict) and inner_ent.get("id"):
                            entity_id = str(inner_ent.get("id"))
                            break

        if not entity_id or not isinstance(entity_id, str):
            raise WebhookRejected(400, "INVALID_PAYLOAD", f"Missing entity ID for event '{event}'")

        account_id = str(parsed_body.get("account_id") or "")
        replay_key = f"{event}:{entity_id}:{created_at_sec}"
        replay_identity = ReplayIdentity(provider="razorpay", account_id=account_id, key=replay_key)

        delivery_id = h_lower.get("x-razorpay-event-id") or h_lower.get("x-webhook-id")

        canonical_event_type: str | None = None
        if event == "payment.authorized":
            canonical_event_type = "payment.authorized"
        elif event == "payment.captured":
            canonical_event_type = "payment.captured"
        elif event == "payment.failed":
            canonical_event_type = "payment.failed"
        elif event == "order.paid":
            canonical_event_type = "payment.captured" if payment_entity.get("id") else None
        elif event == "refund.processed":
            canonical_event_type = "payment.refunded"
        else:
            canonical_event_type = None

        if event == "refund.processed":
            currency_val = refund_entity.get("currency") or payment_entity.get("currency")
            amount_val = refund_entity.get("amount")
            if isinstance(amount_val, bool) or not isinstance(amount_val, int) or amount_val <= 0:
                raise WebhookRejected(
                    400,
                    "INVALID_PAYLOAD",
                    "refund.processed event is missing a positive integer refund amount",
                )
        else:
            currency_val = payment_entity.get("currency") or (
                refund_entity.get("currency") if refund_entity else None
            )
            amount_val = payment_entity.get("amount") or (
                refund_entity.get("amount") if refund_entity else None
            )
        currency = str(currency_val).upper() if currency_val else None
        amount_minor = int(amount_val) if amount_val is not None else None

        provider_payment_id = (
            payment_entity.get("id")
            or (refund_entity.get("payment_id") if refund_entity else None)
            or (order_entity.get("id") if order_entity else None)
        )

        notes = (
            payment_entity.get("notes")
            or order_entity.get("notes")
            or parsed_body.get("notes")
            or {}
        )
        hints: list[str] = []
        if isinstance(notes, dict) and notes.get("tenant_id"):
            hints.append(str(notes["tenant_id"]))
        if h_lower.get("x-tenant-id"):
            hints.append(str(h_lower["x-tenant-id"]))

        payload_hash = hashlib.sha256(raw_body).hexdigest()

        return VerifiedWebhook(
            provider="razorpay",
            provider_account_id=account_id,
            replay_identity=replay_identity,
            raw_event_type=event,
            canonical_event_type=canonical_event_type,
            provider_payment_id=provider_payment_id,
            amount_minor=amount_minor,
            currency=currency,
            event_created_at=event_created_at,
            delivery_id=delivery_id,
            tenant_hints=tuple(hints),
            payload_hash=payload_hash,
            payload=parsed_body,
        )
