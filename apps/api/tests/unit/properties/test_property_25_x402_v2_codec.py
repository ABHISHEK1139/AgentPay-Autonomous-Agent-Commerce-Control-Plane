"""Property 25: x402 v2 Header Codec Round-Trips (§18.6, Requirement 18.6).

Verifies:
1. Base64 JSON wire format encoding and decoding round-trips for PAYMENT-REQUIRED,
   PAYMENT-SIGNATURE, and PAYMENT-RESPONSE headers.
2. Headers decoding to more than 8192 bytes raise MalformedPayloadError.
3. Headers with scheme other than 'exact' raise UnsupportedPaymentSchemeError.
4. Unmapped on-chain assets raise UnsupportedPaymentAssetError.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import hypothesis.strategies as st
from hypothesis import given, settings

from agentpay.adapters.protocols.base import (
    MalformedPayloadError,
    UnsupportedPaymentAssetError,
    UnsupportedPaymentSchemeError,
)
from agentpay.adapters.protocols.x402_v2 import (
    FacilitatorClient,
    X402PaymentRequired,
    X402PaymentResponse,
    X402PaymentSignature,
    _base64url_encode,
    decode_payment_required,
    decode_payment_response,
    decode_payment_signature,
    encode_payment_required,
    encode_payment_response,
    encode_payment_signature,
)
from agentpay.security.ssrf import ValidatedTarget

# Strategies
_ascii_text = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-",
    min_size=1,
    max_size=32,
)
_currencies = st.sampled_from(["USD", "EUR", "INR", "GBP", "JPY"])
_positive_amounts = st.integers(min_value=1, max_value=10_000_000)


@given(
    asset=_currencies,
    amount=_positive_amounts,
    payee=_ascii_text,
    network=_ascii_text,
    facilitator_url=st.one_of(st.none(), st.just("https://facilitator.example.com")),
    expires_at=st.one_of(st.none(), st.integers(min_value=1_000_000_000, max_value=2_000_000_000)),
)
@settings(max_examples=50)
def test_payment_required_round_trip(
    asset: str,
    amount: int,
    payee: str,
    network: str,
    facilitator_url: str | None,
    expires_at: int | None,
) -> None:
    req = X402PaymentRequired(
        asset=asset,
        amount=amount,
        payee=payee,
        network=network,
        facilitator_url=facilitator_url,
        expires_at=expires_at,
    )
    encoded = encode_payment_required(req)
    decoded = decode_payment_required(encoded)

    assert decoded.scheme == "exact"
    assert decoded.asset == asset
    assert decoded.amount == amount
    assert decoded.payee == payee
    assert decoded.network == network
    assert decoded.facilitator_url == facilitator_url
    assert decoded.expires_at == expires_at


@given(
    asset=_currencies,
    amount=_positive_amounts,
    payee=_ascii_text,
    network=_ascii_text,
    signature=_ascii_text,
    payer=_ascii_text,
    nonce=_ascii_text,
)
@settings(max_examples=50)
def test_payment_signature_round_trip(
    asset: str,
    amount: int,
    payee: str,
    network: str,
    signature: str,
    payer: str,
    nonce: str,
) -> None:
    sig = X402PaymentSignature(
        asset=asset,
        amount=amount,
        payee=payee,
        network=network,
        signature=signature,
        payer=payer,
        nonce=nonce,
    )
    encoded = encode_payment_signature(sig)
    decoded = decode_payment_signature(encoded)

    assert decoded.scheme == "exact"
    assert decoded.asset == asset
    assert decoded.amount == amount
    assert decoded.payee == payee
    assert decoded.network == network
    assert decoded.signature == signature
    assert decoded.payer == payer
    assert decoded.nonce == nonce


@given(
    status=st.sampled_from(["SETTLED", "AUTHORIZED", "REJECTED"]),
    transaction_id=_ascii_text,
    settled_at=st.integers(min_value=1_000_000_000, max_value=2_000_000_000),
    amount=_positive_amounts,
    asset=_currencies,
)
@settings(max_examples=50)
def test_payment_response_round_trip(
    status: str,
    transaction_id: str,
    settled_at: int,
    amount: int,
    asset: str,
) -> None:
    resp = X402PaymentResponse(
        status=status,
        transaction_id=transaction_id,
        settled_at=settled_at,
        amount=amount,
        asset=asset,
    )
    encoded = encode_payment_response(resp)
    decoded = decode_payment_response(encoded)

    assert decoded.scheme == "exact"
    assert decoded.status == status
    assert decoded.transaction_id == transaction_id
    assert decoded.settled_at == settled_at
    assert decoded.amount == amount
    assert decoded.asset == asset


def test_payload_exceeding_8kib_raises_malformed_payload_error() -> None:
    huge_data = {
        "scheme": "exact",
        "asset": "USD",
        "amount": 100,
        "payee": "merchant",
        "network": "testnet",
        "padding": "x" * 9000,
    }
    raw = json.dumps(huge_data).encode("utf-8")
    encoded = _base64url_encode(raw)

    try:
        decode_payment_required(encoded)
        raise AssertionError("Expected MalformedPayloadError for >8 KiB payload")
    except MalformedPayloadError as err:
        assert "exceeds" in str(err)
        assert err.details.get("max_bytes") == 8192


def test_unsupported_scheme_raises_unsupported_payment_scheme_error() -> None:
    bad_scheme_data = {
        "scheme": "streaming",
        "asset": "USD",
        "amount": 100,
        "payee": "merchant",
        "network": "testnet",
    }
    raw = json.dumps(bad_scheme_data).encode("utf-8")
    encoded = _base64url_encode(raw)

    try:
        decode_payment_required(encoded)
        raise AssertionError("Expected UnsupportedPaymentSchemeError")
    except UnsupportedPaymentSchemeError as err:
        assert err.details.get("scheme") == "streaming"


def test_facilitator_client_asset_mapping_and_resilience() -> None:
    mock_validator = MagicMock()
    mock_validator.validate.return_value = ValidatedTarget(
        original_url="https://facilitator.example.com",
        scheme="https",
        host="facilitator.example.com",
        port=443,
        path="",
        query="",
        resolved_ips=("93.184.216.34",),
    )

    client = FacilitatorClient(
        validator=mock_validator,
        asset_map={"USDC:1": "USD"},
    )

    # Standard ISO currency resolves directly
    assert client.resolve_asset_to_iso4217("USD") == "USD"
    # Mapped on-chain asset resolves to configured fiat currency
    assert client.resolve_asset_to_iso4217("USDC:1") == "USD"

    # Unmapped cryptocurrency fails closed with UnsupportedPaymentAssetError (§1.2)
    try:
        client.resolve_asset_to_iso4217("ETH:1")
        raise AssertionError("Expected UnsupportedPaymentAssetError for unmapped asset")
    except UnsupportedPaymentAssetError as err:
        assert err.details.get("asset") == "ETH:1"

    # Settle call marks UNKNOWN and does not retry on failure (§43)
    mock_http = MagicMock()
    mock_http.post.side_effect = TimeoutError("Connection timed out to facilitator")

    resilient_client = FacilitatorClient(
        validator=mock_validator,
        asset_map={"USDC:1": "USD"},
        http_client=mock_http,
    )

    sig = X402PaymentSignature(
        asset="USD",
        amount=1500,
        payee="merchant_01",
        network="mainnet",
        signature="sig_123",
        payer="user_01",
        nonce="nonce_abc",
    )
    encoded_sig = encode_payment_signature(sig)

    settle_res = resilient_client.settle("https://facilitator.example.com", encoded_sig)
    assert settle_res["status"] == "UNKNOWN"
    assert "timed out" in settle_res["error"]
    # Verified non-retryable: exactly 1 post attempt made
    assert mock_http.post.call_count == 1
