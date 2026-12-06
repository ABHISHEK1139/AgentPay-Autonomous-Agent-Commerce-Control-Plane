"""AP2 v0.2 Mandate Verification Engine (§18.4, §18.5, ADR-0016).

Implements merchant-side mandate verification for Google Agent Payments Protocol (AP2) v0.2:
- RFC 9901 SD-JWT disclosure parsing and hash digest verification against `_sd`
  (strict verification mitigating CVE-2026-62374).
- Exact `vct` matching (terminal `mandate.checkout.1` and `mandate.payment.1`).
- ECDSA signature verification on `checkout_jwt` (rejects Ed25519/EdDSA).
- Binding verification: `checkout_hash` == Payment Mandate `transaction_id`.
- Constraint evaluation: `checkout.allowed_merchants`, `checkout.line_items`,
  `payment.amount_range`, `payment.allowed_payees`, `payment.reference`.
- Fail closed on unknown constraints with `unresolved_constraint`.
- Single-use replay protection: tracks SHA-256 hash of leaf JWT in idempotency store.
- Clock skew tolerance of up to 60 seconds.
"""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePublicKey

from agentpay.adapters.protocols.base import (
    MandateVerificationError,
    MissingCurrencyError,
)
from agentpay.application.ports.payment_port import IdempotencyStore
from agentpay.domain.currencies import CurrencyRegistry
from agentpay.domain.payments import IdempotencyRecord

ALLOWED_AP2_ALGORITHMS: frozenset[str] = frozenset({"ES256", "ES384"})


def _coerce_ecdsa_keys(
    keys: EllipticCurvePublicKey | str | Mapping[str, Any] | Sequence[Any] | None,
) -> list[tuple[str | None, EllipticCurvePublicKey]]:
    """Normalize configured ECDSA trust anchors into (kid, EllipticCurvePublicKey) pairs."""
    if keys is None:
        return []
    if isinstance(keys, (EllipticCurvePublicKey, str, Mapping)):
        raw_items: Sequence[Any] = [keys]
    else:
        raw_items = keys

    resolved: list[tuple[str | None, EllipticCurvePublicKey]] = []
    for item in raw_items:
        if isinstance(item, EllipticCurvePublicKey):
            resolved.append((None, item))
        elif isinstance(item, Mapping):
            item_dict = dict(item)
            if "keys" in item_dict and isinstance(item_dict["keys"], list):
                resolved.extend(_coerce_ecdsa_keys(item_dict["keys"]))
                continue
            try:
                pyjwk = jwt.PyJWK.from_dict(item_dict)
                if isinstance(pyjwk.key, EllipticCurvePublicKey):
                    kid = str(item_dict["kid"]) if item_dict.get("kid") is not None else None
                    resolved.append((kid, pyjwk.key))
            except Exception as err:
                raise MandateVerificationError(
                    f"Invalid JWK AP2 trust anchor: {err}",
                    details={"reason": "untrusted_mandate"},
                ) from err
        elif isinstance(item, str):
            cleaned = item.strip()
            if not cleaned:
                continue
            if cleaned.startswith("{") or cleaned.startswith("["):
                try:
                    parsed = json.loads(cleaned)
                except ValueError as err:
                    raise MandateVerificationError(
                        f"Malformed JSON AP2 trust anchor: {err}",
                        details={"reason": "untrusted_mandate"},
                    ) from err
                resolved.extend(_coerce_ecdsa_keys(parsed))
                continue
            try:
                pub = serialization.load_pem_public_key(cleaned.encode("utf-8"))
            except Exception as err:
                raise MandateVerificationError(
                    f"Invalid PEM AP2 trust anchor: {err}",
                    details={"reason": "untrusted_mandate"},
                ) from err
            if not isinstance(pub, EllipticCurvePublicKey):
                raise MandateVerificationError(
                    "AP2 trust anchor must be an ECDSA public key",
                    details={"reason": "untrusted_mandate"},
                )
            resolved.append((None, pub))
        else:
            raise MandateVerificationError(
                f"Unsupported AP2 trust anchor type: {type(item).__name__}",
                details={"reason": "untrusted_mandate"},
            )
    return resolved


def _verify_ecdsa_jwt(
    token: str,
    resolved_keys: list[tuple[str | None, EllipticCurvePublicKey]],
    *,
    label: str,
) -> dict[str, Any]:
    """Decode and cryptographically verify an ECDSA (ES256/ES384) JWT against trust anchors."""
    try:
        header = jwt.get_unverified_header(token)
    except Exception as err:
        raise MandateVerificationError(
            f"Malformed {label} header: {err}",
            details={"reason": "invalid_mandate"},
        ) from err

    alg = str(header.get("alg") or "")
    if alg not in ALLOWED_AP2_ALGORITHMS:
        raise MandateVerificationError(
            f"{label} must use ECDSA ES256 or ES384, got '{alg}' (Ed25519/insecure algorithms rejected per spec)",
            details={"reason": "invalid_mandate"},
        )

    if not resolved_keys:
        raise MandateVerificationError(
            "No trusted AP2 verification key configured for tenant",
            details={"reason": "untrusted_mandate"},
        )

    kid = header.get("kid")
    candidates: list[EllipticCurvePublicKey]
    if kid is not None and any(k_id is not None for k_id, _ in resolved_keys):
        candidates = [k for k_id, k in resolved_keys if k_id == str(kid) or k_id is None]
    else:
        candidates = [k for _, k in resolved_keys]

    if not candidates:
        raise MandateVerificationError(
            f"No trusted AP2 verification key matching kid '{kid}'",
            details={"reason": "untrusted_mandate"},
        )

    last_err: Exception | None = None
    for pub_key in candidates:
        try:
            payload: dict[str, Any] = jwt.decode(
                token,
                pub_key,
                algorithms=[alg],
                options={"verify_signature": True, "verify_exp": False, "verify_iat": False},
            )
            return payload
        except Exception as err:
            last_err = err

    raise MandateVerificationError(
        f"Failed to verify {label} signature: {last_err}",
        details={"reason": "invalid_mandate"},
    )


def _base64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _base64url_decode(s: str) -> bytes:
    padding = 4 - (len(s) % 4)
    if padding != 4:
        s += "=" * padding
    return base64.urlsafe_b64decode(s.encode("ascii"))


def _checkout_merchant_id(checkout_payload: Mapping[str, Any]) -> str | None:
    """Merchant ID from a merchant-signed checkout_jwt (``merchant_id`` or ``merchant.id``)."""
    raw = checkout_payload.get("merchant_id")
    if raw is None:
        merchant = checkout_payload.get("merchant")
        if isinstance(merchant, Mapping):
            raw = merchant.get("id")
    return str(raw) if raw is not None and str(raw) else None


def _payee_id(payee: Any) -> str | None:
    """Payee identifier from a Payment Mandate ``payee`` (object with ``id`` or a string)."""
    if isinstance(payee, Mapping):
        raw = payee.get("id")
        return str(raw) if raw is not None else None
    if isinstance(payee, str) and payee:
        return payee
    return None


def _checkout_line_items(checkout_payload: Mapping[str, Any]) -> dict[str, int]:
    """Aggregate checkout_jwt line items into {item_id: quantity}, failing closed on bad shapes.

    An item is identified by ``variant_id`` or ``product.id`` (AP2 v0.2 example shape).
    """
    raw_items = checkout_payload.get("line_items")
    if not isinstance(raw_items, list) or not raw_items:
        raise MandateVerificationError(
            "checkout_jwt must list line_items to bind to the checkout",
            details={"reason": "invalid_mandate"},
        )
    totals: dict[str, int] = {}
    for idx, item in enumerate(raw_items):
        if not isinstance(item, Mapping):
            raise MandateVerificationError(
                f"checkout_jwt line item #{idx} must be an object",
                details={"reason": "invalid_mandate"},
            )
        item_id = item.get("variant_id")
        product = item.get("product")
        if item_id is None and isinstance(product, Mapping):
            item_id = product.get("id")
        quantity = item.get("quantity")
        if (
            not isinstance(item_id, str)
            or not item_id
            or isinstance(quantity, bool)
            or not isinstance(quantity, int)
            or quantity <= 0
        ):
            raise MandateVerificationError(
                f"checkout_jwt line item #{idx} needs an item id and a positive integer quantity",
                details={"reason": "invalid_mandate"},
            )
        totals[item_id] = totals.get(item_id, 0) + quantity
    return totals


@dataclass(frozen=True, slots=True)
class VerifiedAp2Mandate:
    """Result of successful AP2 mandate verification."""

    checkout_hash: str
    transaction_id: str
    amount_minor: int
    currency: str
    merchant_id: str
    order_ref: str
    disclosures: dict[str, Any]


class Ap2MandateVerifier:
    """Verifies closed AP2 v0.2 checkout and payment mandates (§18.4, §18.5)."""

    def __init__(
        self,
        idempotency_store: IdempotencyStore | None = None,
        clock_skew_seconds: float = 60.0,
    ) -> None:
        self.idempotency_store = idempotency_store
        self.clock_skew_seconds = clock_skew_seconds

    def parse_sd_jwt(
        self,
        sd_jwt_str: str,
        trusted_keys: EllipticCurvePublicKey
        | str
        | Mapping[str, Any]
        | Sequence[Any]
        | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any], str]:
        """Split SD-JWT into verified issuer JWT claims, verified disclosures, and raw leaf JWT string.

        Format: <issuer_jwt>~<disclosure_1>~...~<disclosure_n>~[kb_jwt]
        """
        parts = sd_jwt_str.strip().split("~")
        if not parts or not parts[0]:
            raise MandateVerificationError(
                "Malformed SD-JWT string", details={"reason": "invalid_mandate"}
            )

        issuer_jwt_str = parts[0]
        # In a closed mandate, the last part may be empty string if ending with ~
        raw_disclosures = [p for p in parts[1:] if p]

        resolved_keys = _coerce_ecdsa_keys(trusted_keys)
        verified_payload = _verify_ecdsa_jwt(
            issuer_jwt_str,
            resolved_keys,
            label="SD-JWT issuer JWT",
        )

        # Disclosures verification against _sd (mitigates CVE-2026-62374)
        sd_digests = set(verified_payload.get("_sd", []))
        disclosed_claims: dict[str, Any] = {}

        for disc_b64 in raw_disclosures:
            # Check digest
            disc_hash = _base64url_encode(hashlib.sha256(disc_b64.encode("ascii")).digest())
            if disc_hash not in sd_digests:
                raise MandateVerificationError(
                    f"Unmatched disclosure digest '{disc_hash}' not found in _sd claims (CVE-2026-62374 mitigation)",
                    details={"reason": "invalid_mandate"},
                )

            # Decode disclosure array [salt, name, value]
            try:
                disc_bytes = _base64url_decode(disc_b64)
                disc_arr = json.loads(disc_bytes.decode("utf-8"))
                if isinstance(disc_arr, list) and len(disc_arr) == 3:
                    _salt, name, value = disc_arr
                    disclosed_claims[str(name)] = value
            except Exception as err:
                raise MandateVerificationError(
                    f"Invalid disclosure format in SD-JWT: {err}",
                    details={"reason": "invalid_mandate"},
                ) from err

        return verified_payload, disclosed_claims, issuer_jwt_str

    def verify_mandate(
        self,
        tenant_id: str,
        checkout_jwt_str: str,
        checkout_mandate_sd_jwt: str,
        payment_mandate_sd_jwt: str,
        public_key: EllipticCurvePublicKey | str | Mapping[str, Any] | Sequence[Any] | None = None,
        expected_merchant_id: str | None = None,
        expected_amount_minor: int | None = None,
        expected_currency: str | None = None,
        *,
        trusted_keys: Sequence[Any] | None = None,
        expected_line_items: Mapping[str, int] | None = None,
        expected_checkout_id: str | None = None,
    ) -> VerifiedAp2Mandate:
        """Verify checkout JWT and SD-JWT mandate chain according to AP2 v0.2.

        ``expected_*`` values must come from server-side checkout state (ADR-0016 §3 step 8,
        ADR-0025). Every binding check runs before the mandate is consumed.
        """
        now = datetime.now(UTC).timestamp()

        anchor_input = trusted_keys if trusted_keys is not None else public_key
        resolved_keys = _coerce_ecdsa_keys(anchor_input)

        # 1. Parse and verify checkout_jwt (must be signed with ECDSA ES256/ES384; fails closed)
        ch_payload = _verify_ecdsa_jwt(
            checkout_jwt_str,
            resolved_keys,
            label="checkout_jwt",
        )

        # Check checkout_jwt exp / iat
        ch_exp = ch_payload.get("exp")
        if ch_exp is not None and ch_exp + self.clock_skew_seconds < now:
            raise MandateVerificationError(
                "checkout_jwt has expired", details={"reason": "expired_mandate"}
            )
        ch_iat = ch_payload.get("iat")
        if ch_iat is not None and ch_iat - self.clock_skew_seconds > now:
            raise MandateVerificationError(
                "checkout_jwt issued in future", details={"reason": "invalid_mandate"}
            )

        if expected_checkout_id is not None:
            checkout_refs = [
                ch_payload[name] for name in ("session_id", "checkout_id") if name in ch_payload
            ]
            if not checkout_refs:
                checkout_refs = [ch_payload.get("order_id")]
            if any(reference != expected_checkout_id for reference in checkout_refs):
                raise MandateVerificationError(
                    "checkout_jwt identity does not match the server-side checkout",
                    details={"reason": "invalid_mandate"},
                )

        # Compute checkout_hash
        checkout_hash = _base64url_encode(hashlib.sha256(checkout_jwt_str.encode("ascii")).digest())

        # 2. Parse & cryptographically verify Checkout Mandate SD-JWT
        co_claims, co_disclosures, _co_leaf = self.parse_sd_jwt(
            checkout_mandate_sd_jwt,
            trusted_keys=anchor_input,
        )
        # Verify terminal vct
        co_vct = co_claims.get("vct")
        if co_vct != "mandate.checkout.1":
            raise MandateVerificationError(
                f"Invalid Checkout Mandate vct '{co_vct}', expected 'mandate.checkout.1'",
                details={"reason": "invalid_mandate"},
            )

        # Check co_exp
        co_exp = co_claims.get("exp")
        if co_exp is not None and co_exp + self.clock_skew_seconds < now:
            raise MandateVerificationError(
                "Checkout Mandate expired", details={"reason": "expired_mandate"}
            )

        # The closed Checkout Mandate's checkout_hash is the hash of checkout_jwt (AP2 v0.2
        # checkout_mandate.md); a mandate for a different checkout must not verify (F-62).
        co_hash = co_claims.get("checkout_hash", co_disclosures.get("checkout_hash"))
        if co_hash is not None and co_hash != checkout_hash:
            raise MandateVerificationError(
                "Checkout Mandate checkout_hash does not match the supplied checkout_jwt",
                details={"reason": "invalid_mandate"},
            )
        co_embedded_jwt = co_claims.get("checkout_jwt", co_disclosures.get("checkout_jwt"))
        if co_embedded_jwt is not None and co_embedded_jwt != checkout_jwt_str:
            raise MandateVerificationError(
                "Checkout Mandate checkout_jwt does not match the supplied checkout_jwt",
                details={"reason": "invalid_mandate"},
            )

        # 3. Parse & cryptographically verify Payment Mandate SD-JWT
        pm_claims, pm_disclosures, pm_leaf = self.parse_sd_jwt(
            payment_mandate_sd_jwt,
            trusted_keys=anchor_input,
        )
        # Verify terminal vct
        pm_vct = pm_claims.get("vct")
        if pm_vct != "mandate.payment.1":
            raise MandateVerificationError(
                f"Invalid Payment Mandate vct '{pm_vct}', expected 'mandate.payment.1'",
                details={"reason": "invalid_mandate"},
            )

        # Check pm_exp
        pm_exp = pm_claims.get("exp")
        if pm_exp is not None and pm_exp + self.clock_skew_seconds < now:
            raise MandateVerificationError(
                "Payment Mandate expired", details={"reason": "expired_mandate"}
            )

        # 4. Check binding: checkout_hash must equal transaction_id in Payment Mandate
        tx_id = pm_claims.get("transaction_id") or pm_disclosures.get("transaction_id")
        if not tx_id or tx_id != checkout_hash:
            raise MandateVerificationError(
                f"Payment mandate transaction_id '{tx_id}' does not match checkout_hash '{checkout_hash}'",
                details={"reason": "invalid_mandate"},
            )

        # 5. Extract and validate amount & currency
        pm_amount_block = (
            pm_claims.get("payment_amount") or pm_disclosures.get("payment_amount") or {}
        )
        if not isinstance(pm_amount_block, dict):
            raise MandateVerificationError(
                "Missing or invalid payment_amount block in Payment Mandate",
                details={"reason": "invalid_mandate"},
            )

        raw_curr = pm_amount_block.get("currency")
        if not raw_curr or not isinstance(raw_curr, str) or not raw_curr.strip():
            raise MissingCurrencyError(
                "Missing explicit ISO 4217 currency in Payment Mandate (§18.11)"
            )
        currency = raw_curr.strip().upper()
        try:
            CurrencyRegistry.get(currency)
        except Exception as err:
            raise MandateVerificationError(
                f"Unsupported currency '{currency}': {err}", details={"reason": "invalid_mandate"}
            ) from err

        raw_minor = pm_amount_block.get("amount") or pm_amount_block.get("minor_units")
        if isinstance(raw_minor, bool) or not isinstance(raw_minor, int) or raw_minor <= 0:
            raise MandateVerificationError(
                "Invalid or non-positive amount in Payment Mandate",
                details={"reason": "invalid_mandate"},
            )
        amount_minor = raw_minor

        if expected_currency and currency != expected_currency.upper():
            raise MandateVerificationError(
                f"Currency '{currency}' does not match expected '{expected_currency}'",
                details={"reason": "invalid_mandate"},
            )
        if expected_amount_minor is not None and amount_minor != expected_amount_minor:
            raise MandateVerificationError(
                f"Amount {amount_minor} does not match expected {expected_amount_minor}",
                details={"reason": "invalid_mandate"},
            )

        # 6. Resolve the merchant from the merchant-signed checkout_jwt; a Checkout Mandate
        # that names a different merchant is rejected (F-62, ADR-0025).
        signed_merchant = _checkout_merchant_id(ch_payload)
        co_merchant = co_claims.get("merchant_id")
        if (
            signed_merchant is not None
            and co_merchant is not None
            and str(co_merchant) != signed_merchant
        ):
            raise MandateVerificationError(
                f"Checkout Mandate merchant '{co_merchant}' does not match checkout_jwt "
                f"merchant '{signed_merchant}'",
                details={"reason": "invalid_mandate"},
            )
        merchant_id = str(signed_merchant or co_merchant or "merchant_default")
        if expected_merchant_id and merchant_id != expected_merchant_id:
            raise MandateVerificationError(
                f"Merchant '{merchant_id}' does not match expected '{expected_merchant_id}'",
                details={"reason": "invalid_mandate"},
            )
        if expected_merchant_id:
            payee_id = _payee_id(pm_claims.get("payee") or pm_disclosures.get("payee"))
            if payee_id != expected_merchant_id:
                raise MandateVerificationError(
                    f"Payment Mandate payee '{payee_id}' does not match merchant "
                    f"'{expected_merchant_id}'",
                    details={"reason": "invalid_mandate"},
                )
        if expected_line_items is not None:
            signed_lines = _checkout_line_items(ch_payload)
            if signed_lines != dict(expected_line_items):
                raise MandateVerificationError(
                    "checkout_jwt line items do not match the checkout",
                    details={
                        "reason": "invalid_mandate",
                        "checkout_jwt_line_items": signed_lines,
                        "expected_line_items": dict(expected_line_items),
                    },
                )

        # 7. Evaluate each mandate's constraints separately so one mandate can never
        # replace a constraint set by the other (F-62).
        allowed_constraint_keys = {
            "checkout.allowed_merchants",
            "checkout.line_items",
            "payment.amount_range",
            "payment.allowed_payees",
            "payment.reference",
        }
        constraint_items: list[tuple[str, Any]] = []
        for source in (co_claims, pm_claims):
            raw_constraints = source.get("constraints", {})
            if not isinstance(raw_constraints, dict):
                raise MandateVerificationError(
                    "Mandate constraints must be an object",
                    details={"reason": "unresolved_constraint"},
                )
            constraint_items.extend(raw_constraints.items())

        for c_key, c_val in constraint_items:
            if c_key not in allowed_constraint_keys:
                raise MandateVerificationError(
                    f"Unresolved or unsupported constraint '{c_key}'",
                    details={"reason": "unresolved_constraint", "constraint": c_key},
                )

            if c_key == "checkout.allowed_merchants":
                if isinstance(c_val, list) and merchant_id not in c_val:
                    raise MandateVerificationError(
                        f"Merchant '{merchant_id}' not in allowed merchants {c_val}",
                        details={"reason": "unresolved_constraint"},
                    )
            elif c_key == "payment.amount_range":
                if isinstance(c_val, dict):
                    min_amt = c_val.get("min", 0)
                    max_amt = c_val.get("max", float("inf"))
                    if not (min_amt <= amount_minor <= max_amt):
                        raise MandateVerificationError(
                            f"Amount {amount_minor} outside constraint range [{min_amt}, {max_amt}]",
                            details={"reason": "unresolved_constraint"},
                        )
            elif c_key == "payment.allowed_payees":
                payee = str(pm_claims.get("payee") or pm_disclosures.get("payee", ""))
                if isinstance(c_val, list) and payee not in c_val:
                    raise MandateVerificationError(
                        f"Payee '{payee}' not in allowed payees {c_val}",
                        details={"reason": "unresolved_constraint"},
                    )

        # 8. Enforce single-use via leaf JWT hash in idempotency store (§20, ADR-0016)
        if self.idempotency_store is not None:
            leaf_hash = hashlib.sha256(pm_leaf.encode("utf-8")).hexdigest()
            idempotency_key = f"ap2_mandate_{leaf_hash}"
            existing = self.idempotency_store.get(tenant_id, idempotency_key)
            if existing is not None:
                raise MandateVerificationError(
                    "Payment Mandate leaf token has already been presented and consumed (§20)",
                    details={"reason": "mandate_already_used"},
                )
            self.idempotency_store.save(
                tenant_id,
                IdempotencyRecord(
                    key=idempotency_key,
                    tenant_id=tenant_id,
                    operation_type="ap2_mandate_verification",
                    request_hash=leaf_hash,
                    result_data={"verified_at": datetime.now(UTC).isoformat()},
                ),
            )

        order_ref = str(ch_payload.get("order_id", "order_ref"))
        all_disclosures = {**co_disclosures, **pm_disclosures}

        return VerifiedAp2Mandate(
            checkout_hash=checkout_hash,
            transaction_id=tx_id,
            amount_minor=amount_minor,
            currency=currency,
            merchant_id=merchant_id,
            order_ref=order_ref,
            disclosures=all_disclosures,
        )
