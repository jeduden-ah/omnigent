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
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from fastapi import APIRouter, Request
from httpx import HTTPError

from omnigent.connections.forgejo import ForgejoConnectionStore
from omnigent.server.auth import AuthProvider
from omnigent.server.databricks_app import derive_pkce
from omnigent.server.forgejo_app import (
    ForgejoAppError,
    ForgejoConfig,
    ForgejoTokenSet,
    authorize_url,
)
from omnigent.server.forgejo_app_client import ForgejoAppClient
from omnigent.server.routes.connections_base import (
    ConnectionError,
    ConnectStart,
    create_connection_router,
)

_logger = logging.getLogger(__name__)

# Keeps the state key apart from every other use of the client secret.
_STATE_KEY_INFO = b"omnigent.connections.forgejo.oauth-state.v1"

_ATTEMPTS = 3
_RETRY_DELAY_S = 0.3

_T = TypeVar("_T")


async def _persistently(step: str, attempt: Callable[[], Awaitable[_T]]) -> _T:
    """Run *attempt* until it succeeds, a few times at most.

    :raises ConnectionError: When the last attempt fails too. The error names its type
        only, because a database error quotes the values it was given.
    """
    for remaining in reversed(range(_ATTEMPTS)):
        try:
            return await attempt()
        except Exception as exc:  # whatever the store or the network raises
            if not remaining:
                raise ConnectionError(f"{step} failed: {type(exc).__name__}") from exc
        await asyncio.sleep(_RETRY_DELAY_S)
    raise AssertionError("unreachable")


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
            except (ForgejoAppError, HTTPError, ValueError) as exc:
                raise ConnectionError(str(exc)) from exc
            # The exchange ended the account's earlier refresh token, so a short fault
            # from here on must not cost the user a connection that worked.
            login, forgejo_user_id = await _persistently(
                "account lookup", lambda: self.api.fetch_user(tokens.access_token)
            )
            if await _persistently(
                "account check",
                lambda: asyncio.to_thread(self._give_to_holder, user_id, forgejo_user_id, tokens),
            ):
                raise ConnectionError(
                    "another user has this Forgejo account", status="account-in-use"
                )
            await _persistently(
                "store",
                lambda: asyncio.to_thread(
                    self.store.upsert,
                    user_id,
                    forgejo_host=self.config.host,
                    forgejo_login=login,
                    forgejo_user_id=forgejo_user_id,
                    tokens=tokens,
                ),
            )
        _logger.info("Forgejo account %s connected for %s", login, user_id)

    def _give_to_holder(self, user_id: str, forgejo_user_id: int, tokens: ForgejoTokenSet) -> bool:
        """Whether another user holds this account; if so, hand them the new tokens.

        Forgejo names the account only after the exchange, which has ended the holder's
        refresh token by then. The new tokens are for the same account and application.
        """
        holder = next(
            (
                each.user_id
                for each in self.store.list_all()
                if each.forgejo_user_id == forgejo_user_id and each.user_id != user_id
            ),
            None,
        )
        if holder is None:
            return False
        for _ in range(_ATTEMPTS):  # a refresh of theirs may be storing older tokens
            connection = self.store.get(holder, with_tokens=True)
            if connection is None or self.store.replace_tokens(connection, tokens):
                break
        return True


def create_connections_forgejo_router(
    config: ForgejoConfig,
    store: ForgejoConnectionStore,
    *,
    auth_provider: AuthProvider | None = None,
    client: ForgejoAppClient | None = None,
) -> APIRouter:
    """Build the Forgejo adapter over the shared ``/connections/{provider}/*`` flow."""
    return create_connection_router(
        ForgejoConnectionHooks(config, store, client),
        auth_provider=auth_provider,
        extra_status=lambda user_id: {"needs_sign_in": store.needs_sign_in(user_id)},
    )
