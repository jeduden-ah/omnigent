"""Resolve a user's Forgejo access token for the credential broker."""

from __future__ import annotations

import asyncio
import logging

import httpx

from omnigent.connections.forgejo import ForgejoConnectionStore
from omnigent.db.utils import now_epoch
from omnigent.entities import ForgejoConnection
from omnigent.server.forgejo_app import ForgejoAppError
from omnigent.server.forgejo_app_client import ForgejoAppClient

_logger = logging.getLogger(__name__)

# Refresh a token this close to its expiry, so that it outlasts the git operation.
_REFRESH_MARGIN_S = 300


async def resolve_forgejo_credential(
    user_id: str, *, store: ForgejoConnectionStore, client: ForgejoAppClient
) -> dict[str, object] | None:
    """Resolve the Forgejo broker payload for *user_id*, or ``None``.

    Refreshes a token that is about to expire and stores the new ones. A failed refresh
    is logged, and a token that is still valid is used until it expires. The payload
    names the ``host`` the token is for, and callers must not send it anywhere else.
    """
    async with client.user_lock(user_id):
        connection = await asyncio.to_thread(store.get, user_id, with_tokens=True)
        # A connection made before the server moved to another Forgejo is no use there.
        if connection is None or connection.forgejo_host != client.host:
            return None
        token = await _usable_token(connection, store=store, client=client)
    if token is None:
        return None
    return {
        "username": connection.forgejo_login,
        "token": token,
        "login": connection.forgejo_login,
        "host": client.host,
    }


async def _usable_token(
    connection: ForgejoConnection, *, store: ForgejoConnectionStore, client: ForgejoAppClient
) -> str | None:
    """The connection's access token, refreshed if need be. Call with the user's lock held."""
    expires_at = connection.token_expires_at
    if expires_at is None or expires_at > now_epoch() + _REFRESH_MARGIN_S:
        return connection.access_token
    still_valid = connection.access_token if expires_at > now_epoch() else None
    if not connection.access_token or not connection.refresh_token:
        return still_valid
    user_id = connection.user_id
    try:
        renewed = await client.refresh_token(connection.refresh_token)
    except (ForgejoAppError, httpx.HTTPError, ValueError) as exc:
        _logger.warning("Forgejo token refresh failed for %s: %s", user_id, exc)
        return still_valid
    try:
        await asyncio.to_thread(store.update_tokens, user_id, renewed)
    except Exception:  # the new token still works for its lifetime
        _logger.exception(
            "Forgejo tokens of %s could not be stored; they must connect again once "
            "the current one expires",
            user_id,
        )
    return renewed.access_token
