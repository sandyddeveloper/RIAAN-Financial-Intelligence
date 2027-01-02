"""Offline unit tests for Phase B1 AI settings and keyring validation."""

from __future__ import annotations

import pytest
from app.accounting.services.market_data_providers.credentials import KeyringSecretCipher
from app.accounting.services.market_data_providers.errors import ProviderCredentialDecryptionError
from cryptography.fernet import Fernet
from pydantic import ValidationError
from tests.conftest import make_test_settings

pytestmark = [pytest.mark.unit]


def test_b1_settings_ai_defaults_and_ollama_loopback_guard() -> None:
    s = make_test_settings()
    assert s.cloud_llm_egress_enabled is False
    assert s.ollama_allow_non_loopback is False
    assert s.ollama_max_concurrency == 1
    assert s.ollama_base_url == "http://127.0.0.1:11434"

    # Non-loopback Ollama URL rejected by default
    with pytest.raises(ValidationError, match="loopback"):
        make_test_settings(ollama_base_url="http://192.168.1.50:11434")

    # Invalid scheme rejected
    with pytest.raises(ValidationError, match="http://"):
        make_test_settings(ollama_base_url="ftp://127.0.0.1:11434")

    # Explicit opt-in allows non-loopback
    s_remote = make_test_settings(
        ollama_base_url="https://ollama.internal.lan:11434",
        ollama_allow_non_loopback=True,
    )
    assert s_remote.ollama_allow_non_loopback is True


def test_b1_keyring_missing_version_fails_closed() -> None:
    k1 = Fernet.generate_key().decode("utf-8")
    k2 = Fernet.generate_key().decode("utf-8")
    ring_v1 = KeyringSecretCipher({1: k1}, primary_version=1)
    ct, ver = ring_v1.encrypt("sk-test-secret-123456")
    assert ver == 1

    # Keyring with only v2 cannot decrypt v1 ciphertext
    ring_v2_only = KeyringSecretCipher({2: k2}, primary_version=2)
    with pytest.raises(ProviderCredentialDecryptionError):
        ring_v2_only.decrypt(ct, key_version=1)
