"""Async HTTP client for Forgejo's OAuth2 token endpoint and user API.

It never builds credentials itself: :mod:`omnigent.server.forgejo_app` owns the client
secret and the form fields that carry it. Redirects are not followed, so neither the
secret nor a token can reach another host.
"""

from __future__ import annotations

import asyncio
from weakref import WeakValueDictionary

import httpx

from omnigent.server.forgejo_app import (
    ForgejoAppError,
    ForgejoConfig,
    ForgejoTokenSet,
    token_set_from_payload,
)

_HTTP_TIMEOUT_S = 15.0


class ForgejoAppClient:
    """Async HTTP client for one Forgejo. Build it once and share it.

    A refresh token works once, and a new sign-in ends the earlier ones, so whoever
    reads and replaces a user's stored tokens holds :meth:`user_lock` meanwhile.
    """

    def __init__(self, config: ForgejoConfig) -> None:
        self._config = config
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    @property
    def host(self) -> str:
        """The Forgejo this client talks to, e.g. ``"git.example.com"``."""
        return self._config.host

    def user_lock(self, user_id: str) -> asyncio.Lock:
        """The lock that guards *user_id*'s stored tokens in this server process."""
        return self._locks.setdefault(user_id, asyncio.Lock())

    async def exchange_code(self, code: str, *, code_verifier: str) -> ForgejoTokenSet:
        """Exchange an authorization code for tokens.

        :raises ForgejoAppError: When Forgejo rejects the exchange.
        """
        fields = self._config.code_exchange_fields(code, code_verifier=code_verifier)
        return await self._token_request(fields)

    async def refresh_token(self, refresh_token: str) -> ForgejoTokenSet:
        """Exchange a refresh token, which this uses up, for new tokens.

        :raises ForgejoAppError: When Forgejo rejects the refresh.
        """
        return await self._token_request(self._config.token_refresh_fields(refresh_token))

    async def fetch_user(self, access_token: str) -> tuple[str, int]:
        """Fetch the authenticated user's ``(login, numeric id)``.

        :raises ForgejoAppError: When the API call fails.
        """
        async with self._http_client() as client:
            resp = await client.get(
                f"{self._config.url}/api/v1/user",
                headers={"Authorization": f"Bearer {access_token}"},
            )
        if resp.status_code != 200:
            raise ForgejoAppError(f"Forgejo user API returned {resp.status_code}")
        data = resp.json()
        login, user_id = (data.get("login"), data.get("id")) if isinstance(data, dict) else ("", 0)
        if not login or not isinstance(user_id, int):
            raise ForgejoAppError("Forgejo user API response has no login or id")
        return str(login), user_id

    def _http_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S, follow_redirects=False)

    async def _token_request(self, fields: dict[str, str]) -> ForgejoTokenSet:
        async with self._http_client() as client:
            resp = await client.post(
                f"{self._config.url}/login/oauth/access_token",
                data=fields,
                headers={"Accept": "application/json"},
            )
        if resp.status_code != 200:
            raise ForgejoAppError(f"Forgejo token endpoint returned {resp.status_code}")
        return token_set_from_payload(resp.json())
