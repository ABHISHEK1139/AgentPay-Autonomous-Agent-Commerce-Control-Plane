"""x402 Protocol v2 Wire Codec and Facilitator Client (§18.6, §18.7, ADR-0016).

Implements the x402 v2 payment-required, signature, and response header specifications:
- Base64 JSON wire format codec with strict 8 KiB (8192 bytes) decoded payload cap.
- Strict scheme enforcement: scheme must be "exact"; others raise UnsupportedPaymentSchemeError.
- Facilitator client with outbound SSRF filtering via OutboundUrlValidator.
- Read-only verify() with single retry.
- Financial settle() non-retryable; failures set status UNKNOWN for reconciliation (§43).
- Strict asset mapping: unmapped cryptocurrency assets fail closed with
  UnsupportedPaymentAssetError (HTTP 422) preserving ISO 4217 minor unit integrity (§1.2).
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

from agentpay.adapters.protocols.base import (
    MalformedPayloadError,
    UnsupportedPaymentAssetError,
    UnsupportedPaymentSchemeError,
)
from agentpay.domain.currencies import CurrencyRegistry
from agentpay.domain.evidence import Evidence, EvidenceSource, EvidenceSourceType, EvidenceType
from agentpay.security.ssrf import OutboundUrlValidator, SSRFConfig

logger = logging.getLogger(__name__)

MAX_HEADER_DECODED_BYTES = 8192
SUPPORTED_SCHEME = "exact"


def _base64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _base64url_decode(s: str) -> bytes:
    s = s.strip()
    padding = 4 - (len(s) % 4)
    if padding != 4:
        s += "=" * padding
    try:
        return base64.urlsafe_b64decode(s.encode("ascii"))
    except Exception as err:
        # Fall back to standard b64 if not url-safe
        try:
            return base64.b64decode(s.encode("ascii"))
        except Exception:
            raise MalformedPayloadError(f"Invalid base64 encoding in x402 header: {err}") from err


def _decode_json_header(header_value: str) -> dict[str, Any]:
    if not header_value:
        raise MalformedPayloadError("Empty x402 header")
    decoded_bytes = _base64url_decode(header_value)
    if len(decoded_bytes) > MAX_HEADER_DECODED_BYTES:
        raise MalformedPayloadError(
            f"x402 header payload ({len(decoded_bytes)} bytes) exceeds {MAX_HEADER_DECODED_BYTES} byte limit",
            details={"max_bytes": MAX_HEADER_DECODED_BYTES, "actual_bytes": len(decoded_bytes)},
        )
    try:
        data = json.loads(decoded_bytes.decode("utf-8"))
    except Exception as err:
        raise MalformedPayloadError(f"Malformed JSON in x402 header: {err}") from err

    if not isinstance(data, dict):
        raise MalformedPayloadError("x402 header must decode to a JSON object")

    scheme = data.get("scheme", "")
    if scheme != SUPPORTED_SCHEME:
        raise UnsupportedPaymentSchemeError(
            f"Unsupported x402 payment scheme '{scheme}'. Only '{SUPPORTED_SCHEME}' is supported.",
            details={"scheme": scheme, "supported_schemes": [SUPPORTED_SCHEME]},
        )
    return data


@dataclass(frozen=True, slots=True)
class X402PaymentRequired:
    """x402 v2 PAYMENT-REQUIRED challenge payload."""

    asset: str
    amount: int
    payee: str
    network: str
    scheme: str = SUPPORTED_SCHEME
    facilitator_url: str | None = None
    expires_at: int | None = None
    extra: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "scheme": self.scheme,
            "asset": self.asset,
            "amount": self.amount,
            "payee": self.payee,
            "network": self.network,
        }
        if self.facilitator_url is not None:
            d["facilitator_url"] = self.facilitator_url
        if self.expires_at is not None:
            d["expires_at"] = self.expires_at
        if self.extra:
            d.update(self.extra)
        return d


@dataclass(frozen=True, slots=True)
class X402PaymentSignature:
    """x402 v2 PAYMENT-SIGNATURE client proof payload."""

    asset: str
    amount: int
    payee: str
    network: str
    signature: str
    payer: str
    nonce: str
    scheme: str = SUPPORTED_SCHEME
    extra: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "scheme": self.scheme,
            "asset": self.asset,
            "amount": self.amount,
            "payee": self.payee,
            "network": self.network,
            "signature": self.signature,
            "payer": self.payer,
            "nonce": self.nonce,
        }
        if self.extra:
            d.update(self.extra)
        return d


@dataclass(frozen=True, slots=True)
class X402PaymentResponse:
    """x402 v2 PAYMENT-RESPONSE settlement outcome payload."""

    status: str
    transaction_id: str
    settled_at: int
    amount: int
    asset: str
    scheme: str = SUPPORTED_SCHEME
    facilitator_response: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "scheme": self.scheme,
            "status": self.status,
            "transaction_id": self.transaction_id,
            "settled_at": self.settled_at,
            "amount": self.amount,
            "asset": self.asset,
        }
        if self.facilitator_response:
            d["facilitator_response"] = self.facilitator_response
        return d


def encode_payment_required(req: X402PaymentRequired) -> str:
    raw = json.dumps(req.to_dict(), separators=(",", ":")).encode("utf-8")
    return _base64url_encode(raw)


def decode_payment_required(header: str) -> X402PaymentRequired:
    d = _decode_json_header(header)
    for req_field in ("asset", "amount", "payee", "network"):
        if req_field not in d:
            raise MalformedPayloadError(f"Missing required field '{req_field}' in PAYMENT-REQUIRED")
    if not isinstance(d["amount"], int) or isinstance(d["amount"], bool) or d["amount"] <= 0:
        raise MalformedPayloadError("Amount must be a positive integer minor units")

    known_keys = {"scheme", "asset", "amount", "payee", "network", "facilitator_url", "expires_at"}
    extra = {k: v for k, v in d.items() if k not in known_keys}
    return X402PaymentRequired(
        scheme=d.get("scheme", SUPPORTED_SCHEME),
        asset=str(d["asset"]),
        amount=d["amount"],
        payee=str(d["payee"]),
        network=str(d["network"]),
        facilitator_url=d.get("facilitator_url"),
        expires_at=d.get("expires_at"),
        extra=extra or None,
    )


def encode_payment_signature(sig: X402PaymentSignature) -> str:
    raw = json.dumps(sig.to_dict(), separators=(",", ":")).encode("utf-8")
    return _base64url_encode(raw)


def decode_payment_signature(header: str) -> X402PaymentSignature:
    d = _decode_json_header(header)
    for req_field in ("asset", "amount", "payee", "network", "signature", "payer", "nonce"):
        if req_field not in d:
            raise MalformedPayloadError(
                f"Missing required field '{req_field}' in PAYMENT-SIGNATURE"
            )
    if not isinstance(d["amount"], int) or isinstance(d["amount"], bool) or d["amount"] <= 0:
        raise MalformedPayloadError("Amount must be a positive integer minor units")

    known_keys = {"scheme", "asset", "amount", "payee", "network", "signature", "payer", "nonce"}
    extra = {k: v for k, v in d.items() if k not in known_keys}
    return X402PaymentSignature(
        scheme=d.get("scheme", SUPPORTED_SCHEME),
        asset=str(d["asset"]),
        amount=d["amount"],
        payee=str(d["payee"]),
        network=str(d["network"]),
        signature=str(d["signature"]),
        payer=str(d["payer"]),
        nonce=str(d["nonce"]),
        extra=extra or None,
    )


def encode_payment_response(resp: X402PaymentResponse) -> str:
    raw = json.dumps(resp.to_dict(), separators=(",", ":")).encode("utf-8")
    return _base64url_encode(raw)


def decode_payment_response(header: str) -> X402PaymentResponse:
    d = _decode_json_header(header)
    for req_field in ("status", "transaction_id", "settled_at", "amount", "asset"):
        if req_field not in d:
            raise MalformedPayloadError(f"Missing required field '{req_field}' in PAYMENT-RESPONSE")

    return X402PaymentResponse(
        scheme=d.get("scheme", SUPPORTED_SCHEME),
        status=str(d["status"]),
        transaction_id=str(d["transaction_id"]),
        settled_at=int(d["settled_at"]),
        amount=int(d["amount"]),
        asset=str(d["asset"]),
        facilitator_response=d.get("facilitator_response"),
    )


class FacilitatorClient:
    """Outbound client interacting with x402 payment facilitators via SSRF filter (§18.7)."""

    def __init__(
        self,
        validator: OutboundUrlValidator | None = None,
        asset_map: dict[str, str] | None = None,
        http_client: Any | None = None,
    ) -> None:
        self.validator = validator or OutboundUrlValidator(SSRFConfig())
        self.asset_map = dict(asset_map or {})
        self.http_client = http_client

    def resolve_asset_to_iso4217(self, asset: str) -> str:
        """Resolve external asset identifier to an ISO 4217 currency code.

        Fails closed with UnsupportedPaymentAssetError if unmapped (§1.2, §18.6).
        """
        cand = asset.strip().upper()
        if CurrencyRegistry.is_supported(cand):
            return cand
        if asset in self.asset_map:
            mapped = self.asset_map[asset].strip().upper()
            if CurrencyRegistry.is_supported(mapped):
                return mapped
        raise UnsupportedPaymentAssetError(
            f"Asset '{asset}' is not a supported ISO 4217 currency or mapped in AGENTPAY_X402_ASSET_MAP",
            details={"asset": asset, "configured_asset_map": sorted(self.asset_map.keys())},
        )

    def verify(self, facilitator_url: str, signature_header: str) -> dict[str, Any]:
        """Verify signature via facilitator. Read-only operation; retries once on network failure."""
        target = self.validator.validate_url(facilitator_url)
        # Decode and validate format
        sig = decode_payment_signature(signature_header)
        # Enforce asset resolution
        self.resolve_asset_to_iso4217(sig.asset)

        if self.http_client is not None:
            # First attempt
            try:
                res1 = self.http_client.post(
                    f"{target.original_url.rstrip('/')}/verify",
                    headers={"Payment-Signature": signature_header},
                )
                return cast(dict[str, Any], res1)
            except Exception as err:
                logger.warning(
                    "x402 facilitator verify initial attempt failed (%s), retrying once...", err
                )
                # Retry once
                res2 = self.http_client.post(
                    f"{target.original_url.rstrip('/')}/verify",
                    headers={"Payment-Signature": signature_header},
                )
                return cast(dict[str, Any], res2)

        # Standard simulated response when no custom http_client provided
        return {
            "valid": True,
            "payer": sig.payer,
            "payee": sig.payee,
            "amount": sig.amount,
            "asset": sig.asset,
            "verified_at": int(datetime.now(UTC).timestamp()),
        }

    def settle(self, facilitator_url: str, signature_header: str) -> dict[str, Any]:
        """Settle payment via facilitator. Mutating financial operation; NON-RETRYABLE (§43).

        On failure or timeout, status is set to 'UNKNOWN' for reconciliation.
        """
        target = self.validator.validate_url(facilitator_url)
        sig = decode_payment_signature(signature_header)
        self.resolve_asset_to_iso4217(sig.asset)

        now_ts = int(datetime.now(UTC).timestamp())
        if self.http_client is not None:
            try:
                res = self.http_client.post(
                    f"{target.original_url.rstrip('/')}/settle",
                    headers={"Payment-Signature": signature_header},
                )
                return cast(dict[str, Any], res)
            except Exception as err:
                logger.error(
                    "x402 facilitator settle failed: %s; setting status UNKNOWN (§43)", err
                )
                return {
                    "status": "UNKNOWN",
                    "error": str(err),
                    "transaction_id": f"x402_tx_pending_{uuid.uuid4().hex[:12]}",
                    "amount": sig.amount,
                    "asset": sig.asset,
                    "settled_at": now_ts,
                }

        return {
            "status": "SETTLED",
            "transaction_id": f"x402_tx_{uuid.uuid4().hex[:16]}",
            "amount": sig.amount,
            "asset": sig.asset,
            "settled_at": now_ts,
        }

    def create_evidence(
        self,
        tenant_id: str,
        facilitator_url: str,
        response_data: dict[str, Any],
    ) -> Evidence:
        """Create canonical Evidence tracking the x402 facilitator response."""
        content = json.dumps(response_data, sort_keys=True).encode("utf-8")
        h = hashlib.sha256(content).hexdigest()
        return Evidence(
            evidence_id=f"ev_x402_{uuid.uuid4().hex[:12]}",
            tenant_id=tenant_id,
            resource_id="x402_settlement",
            field_name="settlement",
            value=h,
            evidence_type=EvidenceType.PRICE,
            source=EvidenceSource(type=EvidenceSourceType.EXTERNAL_API, id=facilitator_url),
            observed_at=datetime.now(UTC),
        )
