"""Forgejo connection routes: connect / callback / status / disconnect.

Mounted under ``/v1`` as ``/v1/connections/forgejo/...``, only when a
:class:`~omnigent.server.forgejo_app.ForgejoConfig` is configured. The shared OAuth flow
lives in :mod:`omnigent.server.routes.connections_base`; this module is the Forgejo
adapter. See ``docs/FORGEJO_SETUP.md``.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import secrets
from typing import Any

from fastapi import APIRouter, Request
from httpx import HTTPError

from omnigent.connections.forgejo import ForgejoConnectionStore
from omnigent.server.auth import AuthProvider
from omnigent.server.databricks_app import derive_pkce
from omnigent.server.forgejo_app import ForgejoAppError, ForgejoConfig, authorize_url
from omnigent.server.forgejo_app_client import ForgejoAppClient
from omnigent.server.routes.connections_base import (
    ConnectionError,
    ConnectStart,
    create_connection_router,
)

_logger = logging.getLogger(__name__)

# Keeps the state key apart from every other use of the client secret.
_STATE_KEY_INFO = b"omnigent.connections.forgejo.oauth-state.v1"


class ForgejoConnectionHooks:
    """Forgejo half of the shared connection flow: OAuth2 with PKCE against one host.

    Only a nonce travels in the signed state. The callback derives the PKCE verifier
    from it, so the browser never sees the verifier.
    """

    provider = "forgejo"

    def __init__(
        self,
        config: ForgejoConfig,
        store: ForgejoConnectionStore,
        client: ForgejoAppClient | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.api = client if client is not None else ForgejoAppClient(config)

    def signing_key(self) -> bytes:
        secret = self.config.client_secret.encode()
        return hmac.new(secret, _STATE_KEY_INFO, hashlib.sha256).digest()

    def status_fields(self, connection: Any | None) -> dict[str, Any]:
        return {
            "host": self.config.host,
            "login": connection.forgejo_login if connection is not None else None,
        }

    def begin(self, request: Request, build_state: Any) -> ConnectStart:
        del request
        nonce = secrets.token_urlsafe(32)
        _verifier, challenge = derive_pkce(self.config.client_secret, nonce)
        state = build_state({"nonce": nonce})
        return ConnectStart(authorize_url(self.config, state=state, code_challenge=challenge))

    async def complete(self, user_id: str, code: str, claims: dict[str, Any]) -> None:
        nonce = claims.get("nonce")
        if not nonce:
            raise ConnectionError("missing PKCE nonce in state")
        verifier, _challenge = derive_pkce(self.config.client_secret, str(nonce))
        # A refresh under way would otherwise store its tokens over the new ones.
        async with self.api.user_lock(user_id):
            try:
                tokens = await self.api.exchange_code(code, code_verifier=verifier)
                login, forgejo_user_id = await self.api.fetch_user(tokens.access_token)
            except (ForgejoAppError, HTTPError, ValueError) as exc:
                raise ConnectionError(str(exc)) from exc
            await asyncio.to_thread(
                self.store.upsert,
                user_id,
                forgejo_host=self.config.host,
                forgejo_login=login,
                forgejo_user_id=forgejo_user_id,
                tokens=tokens,
            )
        _logger.info("Forgejo account %s connected for %s", login, user_id)


def create_connections_forgejo_router(
    config: ForgejoConfig,
    store: ForgejoConnectionStore,
    *,
    auth_provider: AuthProvider | None = None,
    client: ForgejoAppClient | None = None,
) -> APIRouter:
    """Build the Forgejo adapter over the shared ``/connections/{provider}/*`` flow."""
    return create_connection_router(
        ForgejoConnectionHooks(config, store, client), auth_provider=auth_provider
    )
