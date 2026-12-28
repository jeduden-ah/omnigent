"""Resolve a user's Forgejo access token for the credential broker."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace

import httpx

from omnigent.connections.forgejo import ForgejoConnectionStore
from omnigent.db.utils import now_epoch
from omnigent.entities import ForgejoConnection
from omnigent.server.forgejo_app import ForgejoAppError, ForgejoSignInEndedError
from omnigent.server.forgejo_app_client import ForgejoAppClient

_logger = logging.getLogger(__name__)

# Refresh a token this close to its expiry, so that it outlasts the git operation.
_REFRESH_MARGIN_S = 300

# When a refresh token was used already, how long to wait for whoever used it.
_REREAD_DELAYS_S = (0.0, 0.2, 0.5, 1.0)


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
        if connection is not None and _expires_within(connection, _REFRESH_MARGIN_S):
            connection = await _renewed(connection, store=store, client=client)
    if connection is None or not connection.access_token or _expires_within(connection, 0):
        return None
    return {
        "username": connection.forgejo_login,
        "token": connection.access_token,
        "login": connection.forgejo_login,
        "host": client.host,
    }


def _expires_within(connection: ForgejoConnection, seconds: int) -> bool:
    expires_at = connection.token_expires_at
    return expires_at is not None and expires_at <= now_epoch() + seconds


async def _renewed(
    connection: ForgejoConnection,
    *,
    store: ForgejoConnectionStore,
    client: ForgejoAppClient,
    confirming: bool = False,
) -> ForgejoConnection | None:
    """The connection with new tokens, or as good as it gets. Call with the user's lock held.

    :param confirming: Whether Forgejo refused this token before, so that a refusal counts.
    """
    if not connection.access_token or not connection.refresh_token:
        return connection
    user_id = connection.user_id
    try:
        tokens = await client.refresh_token(connection.refresh_token)
    except ForgejoSignInEndedError as exc:
        if not confirming:
            return await _after_refusal(connection, store=store, client=client)
        _logger.warning("Forgejo sign-in of %s ended, they must connect again: %s", user_id, exc)
        if await asyncio.to_thread(store.end_sign_in, connection):
            return connection  # its access token may still work, this once
        return await asyncio.to_thread(store.get, user_id, with_tokens=True)
    except (ForgejoAppError, httpx.HTTPError, ValueError) as exc:
        _logger.warning("Forgejo token refresh failed for %s: %s", user_id, exc)
        return connection
    try:
        stored = await asyncio.to_thread(store.replace_tokens, connection, tokens)
    except Exception:  # the new token still works for its lifetime
        _logger.exception(
            "Forgejo tokens of %s could not be stored; they must connect again once "
            "the current one expires",
            user_id,
        )
        stored = True
    if not stored:  # disconnected, or connected again on another server
        return await asyncio.to_thread(store.get, user_id, with_tokens=True)
    return replace(
        connection,
        access_token=tokens.access_token,
        refresh_token=tokens.refresh_token,
        token_expires_at=tokens.expires_at,
    )


async def _after_refusal(
    connection: ForgejoConnection, *, store: ForgejoConnectionStore, client: ForgejoAppClient
) -> ForgejoConnection | None:
    """The tokens that another server got instead, or else those of a second attempt.

    Forgejo changes nothing when it refuses a used token, so asking again is harmless.
    """
    for delay in _REREAD_DELAYS_S:
        await asyncio.sleep(delay)
        current = await asyncio.to_thread(store.get, connection.user_id, with_tokens=True)
        if current is None or current.refresh_token != connection.refresh_token:
            return current
    return await _renewed(connection, store=store, client=client, confirming=True)
