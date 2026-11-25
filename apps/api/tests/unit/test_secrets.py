"""Unit tests for SecretProviders and FileMountSecretProvider (§58, Req 20.3)."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from agentpay.config.config import AppConfig, ConfigValidationError, Environment
from agentpay.config.secrets import EnvSecretProvider, FileMountSecretProvider


def test_file_mount_secret_provider_basic(tmp_path: Path) -> None:
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()

    sec_file = secrets_dir / "STRIPE_WEBHOOK_SECRET"
    sec_file.write_text("whsec_test_stripe_secret_12345\n", encoding="utf-8")

    provider = FileMountSecretProvider(
        secrets_dir=secrets_dir, ttl_seconds=10.0, enforce_permissions=False
    )

    val = provider.get("STRIPE_WEBHOOK_SECRET")
    assert val == "whsec_test_stripe_secret_12345"

    # Non-existent secret
    assert provider.get("NON_EXISTENT") is None

    # Path traversal attempts rejected
    assert provider.get("../secret") is None
    assert provider.get("sub/secret") is None
    assert provider.get("sub\\secret") is None


def test_file_mount_secret_provider_caching(tmp_path: Path) -> None:
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()

    sec_file = secrets_dir / "APP_KEY"
    sec_file.write_text("val_one\n", encoding="utf-8")

    provider = FileMountSecretProvider(
        secrets_dir=secrets_dir, ttl_seconds=60.0, enforce_permissions=False
    )
    assert provider.get("APP_KEY") == "val_one"

    # Overwrite file directly on disk without updating mtime past TTL
    sec_file.write_text("val_two\n", encoding="utf-8")

    # Should still return cached value if within TTL and cache valid
    provider._cache["APP_KEY"] = (
        "val_one",
        time.monotonic(),
        sec_file.stat().st_mtime,
        sec_file.stat().st_size,
    )
    assert provider.get("APP_KEY") == "val_one"

    # Expire TTL
    provider._cache["APP_KEY"] = (
        "val_one",
        time.monotonic() - 100.0,
        sec_file.stat().st_mtime,
        sec_file.stat().st_size,
    )
    assert provider.get("APP_KEY") == "val_two"


def test_file_mount_secret_provider_rotating(tmp_path: Path) -> None:
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()

    (secrets_dir / "API_KEY").write_text("current_key_abc\n", encoding="utf-8")
    (secrets_dir / "API_KEY_PREVIOUS").write_text("previous_key_xyz\n", encoding="utf-8")
    future_time = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
    (secrets_dir / "API_KEY_PREVIOUS_VALID_UNTIL").write_text(f"{future_time}\n", encoding="utf-8")

    provider = FileMountSecretProvider(
        secrets_dir=secrets_dir, ttl_seconds=10.0, enforce_permissions=False
    )
    rot = provider.get_rotating("API_KEY")

    assert rot is not None
    assert rot.current == "current_key_abc"
    assert rot.previous == "previous_key_xyz"
    assert rot.previous_valid_until is not None
    assert rot.previous_valid_until.tzinfo is not None


def test_file_mount_secret_provider_permissions_posix(tmp_path: Path) -> None:
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()

    sec_file = secrets_dir / "TOKEN"
    sec_file.write_text("secret_val", encoding="utf-8")

    provider = FileMountSecretProvider(secrets_dir=secrets_dir, enforce_permissions=True)

    # Simulate POSIX environment with insecure 0644 mode
    with patch("os.name", "posix"):

        class MockStat:
            st_mode = 0o100644
            st_mtime = 1000.0
            st_size = 10

        with (
            patch.object(Path, "stat", return_value=MockStat()),
            pytest.raises(PermissionError, match="Insecure permissions"),
        ):
            provider.get("TOKEN")

        # Now simulate secure 0600 mode
        MockStat.st_mode = 0o100600
        with patch.object(Path, "stat", return_value=MockStat()):
            val = provider.get("TOKEN")
            assert val == "secret_val"


def test_env_secret_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_SEC", "live_secret")
    monkeypatch.setenv("TEST_SEC_PREVIOUS", "old_secret")
    expiry = (datetime.now(UTC) + timedelta(minutes=30)).isoformat()
    monkeypatch.setenv("TEST_SEC_PREVIOUS_VALID_UNTIL", expiry)

    provider = EnvSecretProvider()
    assert provider.get("TEST_SEC") == "live_secret"

    rot = provider.get_rotating("TEST_SEC")
    assert rot is not None
    assert rot.current == "live_secret"
    assert rot.previous == "old_secret"
    assert rot.previous_valid_until is not None


def test_factory_production_requires_secret_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agentpay.api.factory import create_app
    from agentpay.config.config import PaymentProviderType

    # Ensure no secrets dir exists
    empty_dir = tmp_path / "no_secrets"
    monkeypatch.setenv("AGENTPAY_SECRETS_DIR", str(empty_dir))

    prod_config = AppConfig(
        environment=Environment.PRODUCTION,
        payment_provider=PaymentProviderType.RAZORPAY_SANDBOX,
        database_url="sqlite:///:memory:",
        razorpay_key_id="rzp_test_real12345",
        razorpay_key_secret="sec_real_secret_32bytes_value",
        razorpay_webhook_secret="whsec_sandbox_rzp_secret_32bytes",
        stripe_webhook_secret="whsec_sandbox_stripe_secret_32bytes",
        x402_signing_secret="x402_prod_signing_secret_32_bytes_val!",
        seed_demo_data=False,
        allow_unsafe_demo_seed=False,
        require_observability_auth=False,
    )

    with patch("agentpay.api.factory._verify_database_schema_ready"):
        with pytest.raises(ConfigValidationError, match="A configured SecretProvider adapter"):
            create_app(prod_config)

        # Supplying explicit provider satisfies the requirement
        dummy_provider = EnvSecretProvider()
        app = create_app(prod_config, secret_provider=dummy_provider)
        assert app.secret_provider is dummy_provider
