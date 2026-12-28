"""Host-facing endpoint that vends a session's per-user credential.

Generic over the connection providers. A managed sandbox authenticates back to
the server with its launch token (:data:`~omnigent.host.identity.MANAGED_HOST_TOKEN_HEADER`)
— the same channel the host tunnel uses. This route resolves that token to the
session **owner** and returns the owner's credential for the requested provider,
so the sandbox obtains it *over the existing authenticated channel* instead of
having each executor inject it into the environment.

A self-hosted host has no launch token. It sends its owner's ``omnigent login``
as a bearer instead, which is accepted only for a host that owner registered with
the git credential opt-in, for a provider that supports it, and on a server that
issues those logins itself. A browser session cookie never counts here, and
neither does a runner's token or one whose authority was restricted at mint.

One route serves every provider that registers a ``credential_resolver`` on
:mod:`omnigent.server.connections_registry`; the resolver owns the
provider-specific secret lookup + attribution metadata. Consumers (all on
the host/runner, never the agent's own process) pass ``provider`` in the
path — e.g. the git credential helper and the GitHub MCP proxy pass ``github``.

The credential is fetched on demand and never persisted in the sandbox: the
server re-resolves it on each request and stops vending the moment the launch
token expires or the host row is deleted (session teardown). For a self-hosted
host it stops when the login expires or is revoked, or the host is removed. Responses are
``Cache-Control: no-store`` so no intermediary retains it.

Threat model (unchanged from the original GitHub-only broker): what this vends
is the owner's provider credential — for GitHub, their **full-scope user
token**. Teardown stops *future* vends, but a token already handed out stays
valid at the provider for its own lifetime; this endpoint cannot revoke it. Any
in-sandbox process that can reach this endpoint (it authenticates with the
launch token baked into the sandbox) can obtain that credential for its TTL. So
the trust boundary is the sandbox itself, not this endpoint. On a self-hosted
host the same holds for any process that can read the owner's login. See
``designs/CREDENTIAL_STORE.md``.
"""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Header, HTTPException, Request, Response
from starlette.requests import HTTPConnection

from omnigent.connections import ConnectionStore
from omnigent.server.auth import AuthProvider, verifies_bearer_logins
from omnigent.server.connections_registry import connection_providers
from omnigent.server.oidc import RUNNER_TOKEN_CLAIM
from omnigent.stores.host_store import Host, HostStore

_logger = logging.getLogger(__name__)


def _bearer_login(request: Request, auth_provider: AuthProvider | None) -> tuple[str, bool] | None:
    """The user a verified bearer names, and whether it is that user's own login.

    :returns: ``None`` without such a bearer. Other sign-in modes take the identity
        from elsewhere, so they never verify the bearer and are refused.
    """
    import jwt

    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if auth_provider is None or not verifies_bearer_logins(auth_provider):
        return None
    if scheme != "Bearer" or not token:
        return None
    # A fresh scope drops the session cookie, which would win over the bearer, and
    # any identity already resolved from that cookie.
    bearer_only = HTTPConnection(
        {
            "type": "http",
            "method": request.method,
            "path": request.url.path,
            "query_string": b"",
            "headers": [(b"authorization", f"Bearer {token}".encode("latin-1"))],
        }
    )
    user_id = auth_provider.get_user_id(bearer_only)
    if user_id is None:
        return None
    claims = jwt.decode(token, options={"verify_signature": False})  # verified just above
    return user_id, not ({"scope", RUNNER_TOKEN_CLAIM} & claims.keys())


async def _may_be_linked(store: ConnectionStore, user_id: str) -> bool:
    """Whether *user_id* linked this provider; ``True`` too when that is unknown."""
    try:
        return await asyncio.to_thread(store.get, user_id) is not None
    except Exception:  # any store fault leaves the answer open
        _logger.warning("connection lookup failed", exc_info=True)
        return True


def create_host_credentials_router(
    host_store: HostStore, auth_provider: AuthProvider | None = None
) -> APIRouter:
    """Build the host-facing, provider-generic credential router.

    :param host_store: Resolves a launch token + host id to the session owner.
    :param auth_provider: Verifies a self-hosted owner's bearer login. ``None``
        accepts launch tokens only.
    :returns: A router exposing ``GET /hosts/{host_id}/credentials/{provider}``.
    """
    resolvers = {
        provider.name: provider.credential_resolver
        for provider in connection_providers()
        if provider.credential_resolver is not None
    }

    self_hosted_providers = {
        provider.name for provider in connection_providers() if provider.self_hosted
    }
    managed_providers = {provider.name for provider in connection_providers() if provider.managed}

    router = APIRouter()

    @router.get("/hosts/{host_id}/credentials/{provider}")
    async def host_credential(
        host_id: str,
        provider: str,
        request: Request,
        response: Response,
        x_omnigent_host_token: str | None = Header(default=None),
    ) -> dict[str, object]:
        """Return the session owner's *provider* credential for *host_id*.

        A managed host authenticates with its launch token (constant-time,
        expiry-aware, and bound to *host_id*), exactly like the host tunnel. A
        self-hosted host sends its owner's bearer login; session cookies are
        ignored. ``401`` when neither resolves; ``404`` for a host the login
        may not use, and for a provider with no broker resolver or
        not configured on this server; ``{"connected": false}`` when the owner
        hasn't linked it, so a caller can fall back cleanly. A self-hosted host
        gets ``503`` when the owner linked it but no token is usable right now.
        """
        # Never let a proxy/browser cache a vended credential.
        response.headers["Cache-Control"] = "no-store"
        host: Host | None
        if x_omnigent_host_token:
            host = await asyncio.to_thread(
                host_store.resolve_launch_token, host_id, x_omnigent_host_token
            )
            if host is None:
                raise HTTPException(status_code=401, detail="unauthenticated")
        else:
            login = await asyncio.to_thread(_bearer_login, request, auth_provider)
            if login is None:
                raise HTTPException(status_code=401, detail="missing host token")
            user_id, is_own_login = login
            host = await asyncio.to_thread(host_store.get_host, host_id)
            if (
                host is None
                or host.user_id != user_id
                or host.sandbox_provider is not None
                or not host.git_credentials_opt_in
                or not is_own_login
            ):
                # Not "unknown credential provider": that answer clears the helper.
                raise HTTPException(status_code=404, detail="host not found")
        # Resolve provider only after auth so the endpoint reveals nothing to an
        # unauthenticated caller. A resolver with no configured store on this
        # server (or an unknown provider) is a 404 — nothing to vend.
        resolver = resolvers.get(provider)
        store = getattr(request.app.state, f"{provider}_store", None)
        client = getattr(request.app.state, f"{provider}_client", None)
        # Only a managed host has a launch token.
        self_hosted = not x_omnigent_host_token
        if (
            resolver is None
            or store is None
            or provider not in (self_hosted_providers if self_hosted else managed_providers)
        ):
            raise HTTPException(status_code=404, detail="unknown credential provider")
        try:
            payload = await resolver(host.user_id, store=store, client=client)
        except Exception:  # a provider resolver fault must degrade, not 500
            _logger.warning("credential resolve failed for provider %r", provider, exc_info=True)
            payload = None
        if payload is None:
            # A self-hosted host removes its git helper when the owner is not
            # connected, so say so only when that is certain.
            if self_hosted and await _may_be_linked(store, host.user_id):
                raise HTTPException(status_code=503, detail="credential temporarily unavailable")
            return {"connected": False}
        return {"connected": True, "owner": host.user_id, **payload}

    return router
