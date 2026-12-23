"""Read synthetic persisted secrets produced by the pre-upgrade library."""

import json
from pathlib import Path

import pytest

from app.config import settings
from app.services.credential_crypto import decrypt_credential
from app.services.mfa_crypto import decrypt_mfa_secret

FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "credential_crypto_v50.json").read_text()
)


@pytest.mark.parametrize("name", ["email", "password", "api_key", "oauth_tokens", "unicode"])
def test_reads_credentials_encrypted_before_library_upgrade(monkeypatch, name: str) -> None:
    assert FIXTURE["generated_with"] == "cryptography==50.0.2"
    monkeypatch.setattr(settings, "credential_encryption_key", FIXTURE["public_test_key"])
    stored = FIXTURE["values"][name]

    assert decrypt_credential(stored["ciphertext"].encode()) == stored["plaintext"]


def test_reads_totp_secret_encrypted_before_library_upgrade(monkeypatch) -> None:
    monkeypatch.setattr(settings, "mfa_encryption_key", FIXTURE["public_test_key"])
    stored = FIXTURE["values"]["mfa"]

    assert decrypt_mfa_secret(stored["ciphertext"].encode()) == stored["plaintext"]


def test_reads_legacy_base64_whitespace_after_library_upgrade(monkeypatch) -> None:
    # 51.0.1 restores Fernet's acceptance of ASCII whitespace from before 51.0.0.
    monkeypatch.setattr(
        settings, "credential_encryption_key", "\n" + FIXTURE["public_test_key"] + "\n"
    )
    stored = FIXTURE["values"]["oauth_tokens"]

    assert decrypt_credential((stored["ciphertext"] + "\n").encode()) == stored["plaintext"]
