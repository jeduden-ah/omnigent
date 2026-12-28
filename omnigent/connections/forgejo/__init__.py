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

_logger = logging.getLogger(__name__)


class ForgejoConnectionStore(ConnectionStore[ForgejoConnection]):
    """Forgejo-typed façade over the shared credential store."""

    _PROVIDER: ClassVar[str] = "forgejo"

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
        )

    @staticmethod
    def _secret(tokens: ForgejoTokenSet) -> dict[str, Any]:
        return {"access_token": tokens.access_token, "refresh_token": tokens.refresh_token}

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

    def update_tokens(self, user_id: str, tokens: ForgejoTokenSet) -> None:
        """Persist a refreshed token set. No-op if the connection was removed meanwhile."""
        existing = self._store.get(user_id, self._PROVIDER)
        if existing is None:
            return
        self._store.update_secret(
            user_id,
            self._PROVIDER,
            secret=self._secret(tokens),
            metadata={**existing.metadata, "token_expires_at": tokens.expires_at},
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
    return config, ForgejoConnectionStore(database_uri, cipher)
