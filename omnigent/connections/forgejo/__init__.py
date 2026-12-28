"""Per-user Forgejo connection store.

A Forgejo-typed :class:`~omnigent.connections.ConnectionStore` façade
(``provider="forgejo"``) over the generic credential store, whose cipher encrypts the
tokens at rest. See ``designs/CREDENTIAL_STORE.md``.
"""

from __future__ import annotations

import logging
from typing import Any, ClassVar

from omnigent.connections import ConnectionStore
from omnigent.entities import ForgejoConnection, ProviderConnection
from omnigent.server.forgejo_app import ForgejoConfig, ForgejoTokenSet
from omnigent.stores.credential_store.secret_cipher import SecretCipher

_logger = logging.getLogger(__name__)


class ForgejoConnectionStore(ConnectionStore[ForgejoConnection]):
    """Forgejo-typed façade over the shared credential store.

    Reads leave out a row that is of no use: one for another Forgejo than *host*, and
    one whose sign-in has ended. Every caller then agrees that the user must connect.

    :param host: The configured Forgejo, e.g. ``"git.example.com"``.
    """

    _PROVIDER: ClassVar[str] = "forgejo"

    def __init__(self, storage_location: str, secret_cipher: SecretCipher, host: str) -> None:
        super().__init__(storage_location, secret_cipher)
        self._host = host

    @staticmethod
    def _to_entity(conn: ProviderConnection) -> ForgejoConnection:
        """Rebuild a :class:`ForgejoConnection` from a generic connection."""
        secret = conn.secret or {}
        meta = conn.metadata
        return ForgejoConnection(
            user_id=conn.user_id,
            forgejo_host=str(meta.get("forgejo_host") or ""),
            forgejo_login=str(meta.get("forgejo_login") or ""),
            forgejo_user_id=int(meta.get("forgejo_user_id") or 0),
            access_token=secret.get("access_token"),
            refresh_token=secret.get("refresh_token"),
            token_expires_at=meta.get("token_expires_at"),
            created_at=conn.created_at,
            updated_at=conn.updated_at,
            needs_sign_in=meta.get("needs_sign_in") is True,
        )

    def _is_usable(self, connection: ForgejoConnection) -> bool:
        return connection.forgejo_host == self._host and not connection.needs_sign_in

    def get(self, user_id: str, *, with_tokens: bool = False) -> ForgejoConnection | None:
        """Return the user's usable connection to the configured Forgejo, or ``None``."""
        connection = super().get(user_id, with_tokens=with_tokens)
        return connection if connection is not None and self._is_usable(connection) else None

    def list_all(self) -> list[ForgejoConnection]:
        """All usable connections to the configured Forgejo (metadata only)."""
        return [connection for connection in super().list_all() if self._is_usable(connection)]

    def needs_sign_in(self, user_id: str) -> bool:
        """Whether the user was connected to the configured Forgejo and the sign-in ended."""
        connection = super().get(user_id)
        return (
            connection is not None
            and connection.forgejo_host == self._host
            and connection.needs_sign_in
        )

    @staticmethod
    def _secret(tokens: ForgejoTokenSet | ForgejoConnection) -> dict[str, Any]:
        return {"access_token": tokens.access_token, "refresh_token": tokens.refresh_token}

    @staticmethod
    def _metadata(connection: ForgejoConnection, expires_at: int | None) -> dict[str, Any]:
        return {
            "forgejo_host": connection.forgejo_host,
            "forgejo_login": connection.forgejo_login,
            "forgejo_user_id": connection.forgejo_user_id,
            "token_expires_at": expires_at,
        }

    def upsert(
        self,
        user_id: str,
        *,
        forgejo_host: str,
        forgejo_login: str,
        forgejo_user_id: int,
        tokens: ForgejoTokenSet,
    ) -> ForgejoConnection:
        """Create or replace a user's Forgejo connection (idempotent on ``user_id``)."""
        conn = self._store.upsert(
            user_id,
            self._PROVIDER,
            secret=self._secret(tokens),
            metadata={
                "forgejo_host": forgejo_host,
                "forgejo_login": forgejo_login,
                "forgejo_user_id": forgejo_user_id,
                "token_expires_at": tokens.expires_at,
            },
        )
        return self._to_entity(conn)

    def replace_tokens(self, connection: ForgejoConnection, tokens: ForgejoTokenSet) -> bool:
        """Store *tokens* if *connection*, read with its tokens, is still what is stored.

        :returns: ``False`` when it was replaced or removed meanwhile; nothing changed.
        """
        return self._store.replace_secret(
            connection.user_id,
            self._PROVIDER,
            expected=self._secret(connection),
            secret=self._secret(tokens),
            metadata=self._metadata(connection, tokens.expires_at),
        )

    def end_sign_in(self, connection: ForgejoConnection) -> bool:
        """Mark *connection* as needing a new sign-in, if it is still what is stored.

        The tokens stay, so a server that did renew them can still store the new ones,
        which removes the mark.
        """
        return self._store.replace_secret(
            connection.user_id,
            self._PROVIDER,
            expected=self._secret(connection),
            metadata={
                **self._metadata(connection, connection.token_expires_at),
                "needs_sign_in": True,
            },
        )


def forgejo_connection_from_env(
    database_uri: str,
) -> tuple[ForgejoConfig | None, ForgejoConnectionStore | None]:
    """The Forgejo client and connection store the environment configures.

    :returns: The two arguments for ``create_app``. The connection stays off unless
        both are present.
    """
    config = ForgejoConfig.from_env()
    if config is None:
        return None, None
    from omnigent.stores.credential_store import build_secret_cipher

    cipher = build_secret_cipher()
    if cipher is None:
        _logger.error(
            "Forgejo is configured but disabled: set OMNIGENT_CREDENTIAL_ENC_KEY, "
            "the credential store's encryption key, to the output of "
            "`openssl rand -base64 32` to enable it."
        )
        return config, None
    return config, ForgejoConnectionStore(database_uri, cipher, config.host)
