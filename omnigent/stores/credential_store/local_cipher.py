"""Local-key :class:`SecretCipher`, for deployments without AWS KMS or Vault.

The operator supplies one 256-bit key in ``OMNIGENT_CREDENTIAL_ENC_KEY`` and the
server encrypts with AES-256-GCM. The row identity is the associated data, so a
ciphertext decrypts only for the row it was written for, the same binding KMS gets
from its encryption context.

Unlike with KMS or Vault, the key is in the server's environment (and is kept out of
runners and agents, see ``SERVER_SECRET_ENV_VARS``): whoever controls the server can
read it and decrypt every stored secret. What stays protected is a
stolen database or backup, as long as the key is not stored with it.

An unreadable ciphertext (wrong key or context, corrupt, foreign) decrypts to
``None``, which means "reconnect". There is one key and no rotation: a changed key
makes every stored secret unreadable, and reconnecting overwrites the ciphertext the
old key could still read. See ``designs/CREDENTIAL_STORE.md``.
"""

from __future__ import annotations

import base64
import json
import logging
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from omnigent.runner.identity import server_environment
from omnigent.stores.credential_store.secret_cipher import SecretContext

_logger = logging.getLogger(__name__)

#: Holds the encryption key: 32 random bytes in standard base64, as printed by
#: ``openssl rand -base64 32``. Unset or blank ⇒ this backend is not configured.
CREDENTIAL_ENC_KEY_ENV_VAR = "OMNIGENT_CREDENTIAL_ENC_KEY"

_KEY_BYTES = 32
_NONCE_BYTES = 12  # the size GCM is specified for; random per encryption

#: Marks our format, ``oslocal:v1:<base64(nonce + ciphertext + tag)>``, so a later
#: format can be told apart from this one.
_PREFIX = "oslocal:v1:"


def build_local_secret_cipher() -> LocalSecretCipher | None:
    """Build the cipher from ``OMNIGENT_CREDENTIAL_ENC_KEY``, or ``None`` when unset.

    :raises ValueError: When the key is not 32 bytes in standard base64. The message
        never includes any part of the value, because startup errors are logged.
    """
    encoded = server_environment().get(CREDENTIAL_ENC_KEY_ENV_VAR, "").strip()
    if not encoded:
        return None
    try:
        # Strict: the lenient decoder skips characters it does not know, such as the
        # URL-safe "-" and "_", and would return a different key.
        key = base64.b64decode(encoded, validate=True)
    except ValueError:
        key = b""
    if len(key) != _KEY_BYTES:
        raise ValueError(
            f"{CREDENTIAL_ENC_KEY_ENV_VAR} must be {_KEY_BYTES} random bytes in standard "
            "base64; generate one with `openssl rand -base64 32`."
        )
    return LocalSecretCipher(key)


def _associated_data(context: SecretContext) -> bytes:
    """Serialize the row identity as sorted-key JSON, which is unambiguous.

    Empty values are dropped on both encrypt and decrypt, as the KMS and Vault
    ciphers do, so ``account_id=""`` and an absent account are the same identity.
    """
    items = {name: value for name, value in context.items() if value != ""}
    return json.dumps(items, sort_keys=True, separators=(",", ":")).encode("utf-8")


class LocalSecretCipher:
    """:class:`SecretCipher` backed by AES-256-GCM under one operator-supplied key.

    :param key: The 32 raw key bytes.
    """

    def __init__(self, key: bytes) -> None:
        self._aead = AESGCM(key)

    def encrypt(self, plaintext: str, *, context: SecretContext) -> str:
        nonce = os.urandom(_NONCE_BYTES)
        sealed = self._aead.encrypt(nonce, plaintext.encode("utf-8"), _associated_data(context))
        return _PREFIX + base64.b64encode(nonce + sealed).decode("ascii")

    def decrypt(self, ciphertext: str, *, context: SecretContext) -> str | None:
        """Return the plaintext, or ``None`` when the ciphertext/context is unusable."""
        if not ciphertext.startswith(_PREFIX):
            _logger.warning(
                "local cipher: a stored value is not in this backend's format. It was "
                "written by another backend (KMS or Vault), or it is corrupt. The "
                "affected integration will read as disconnected until reconnected."
            )
            return None
        associated_data = _associated_data(context)
        try:
            blob = base64.b64decode(ciphertext.removeprefix(_PREFIX), validate=True)
            # A blob too short to hold a nonce is a ValueError, too short for a tag
            # an InvalidTag.
            plaintext = self._aead.decrypt(
                blob[:_NONCE_BYTES], blob[_NONCE_BYTES:], associated_data
            )
        except (ValueError, InvalidTag):
            _logger.warning(
                "local cipher: could not decrypt (wrong key/context or corrupt) — the "
                "affected integration will read as disconnected until reconnected. If "
                "this affects every user, check that %s is the key the secrets were "
                "written with before anyone reconnects.",
                CREDENTIAL_ENC_KEY_ENV_VAR,
            )
            return None
        return plaintext.decode("utf-8")
