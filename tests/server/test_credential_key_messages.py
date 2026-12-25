"""What an operator is told about credential-store keys, in logs and errors."""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

import pytest

from omnigent.stores.credential_store.secret_cipher import (
    KmsSecretCipher,
    SecretTooLargeError,
    build_secret_cipher,
)
from tests._helpers.credential_key import (
    ENC_KEY_ENV_VAR,
    KEY_BYTES,
    OTHER_KEY_BYTES,
    configure_credential_env,
    encode_key,
)

CONTEXT = {"provider": "github", "user_id": "alice"}


def _decrypt_log(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    ciphertext: str,
    key: bytes = KEY_BYTES,
) -> str:
    """Return what the local cipher logs when it cannot read *ciphertext*."""
    configure_credential_env(monkeypatch, **{ENC_KEY_ENV_VAR: encode_key(key)})
    cipher = build_secret_cipher()
    assert cipher is not None
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert cipher.decrypt(ciphertext, context=CONTEXT) is None
    (record,) = caplog.records
    return record.getMessage()


@pytest.mark.parametrize("ciphertext", ["vault:v1:c2VjcmV0", "AQICAHhB", "", "oslocal:v2:AAAA"])
def test_value_from_another_backend_is_not_blamed_on_the_key(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, ciphertext: str
) -> None:
    message = _decrypt_log(monkeypatch, caplog, ciphertext)

    assert ENC_KEY_ENV_VAR not in message
    assert "another backend" in message
    assert "reconnect" in message
    assert ciphertext == "" or ciphertext not in message


def test_value_from_another_key_names_the_key(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Guard: a value in our own format still points at the key."""
    configure_credential_env(monkeypatch, **{ENC_KEY_ENV_VAR: encode_key(OTHER_KEY_BYTES)})
    cipher = build_secret_cipher()
    assert cipher is not None

    message = _decrypt_log(monkeypatch, caplog, cipher.encrypt("s", context=CONTEXT))

    assert ENC_KEY_ENV_VAR in message
    assert "another backend" not in message


def test_kms_size_error_says_a_switch_disconnects_everyone() -> None:
    with pytest.raises(SecretTooLargeError, match=r"every user .*reconnect"):
        KmsSecretCipher("key", client=MagicMock()).encrypt("x" * 4097, context=CONTEXT)
