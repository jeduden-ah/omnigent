"""Forgejo OAuth2 configuration and credential handling.

Lets a user connect their account on one self-hosted Forgejo, so that ``git`` on their
own hosts signs in there as them. See ``docs/FORGEJO_SETUP.md``.

This module owns everything that touches the client secret and makes no network calls.
The HTTP client lives in :mod:`omnigent.server.forgejo_app_client`.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from urllib.parse import urlencode, urlsplit

from omnigent.forgejo_host import is_forgejo_host
from omnigent.runner.identity import server_environment

_logger = logging.getLogger(__name__)

# Repositories and pull requests, and nothing else of the account. Without a scope it
# knows, Forgejo issues a token that can do everything the user can.
SCOPES = "read:user write:repository write:issue"


class ForgejoAppError(Exception):
    """Raised when a Forgejo OAuth2 or API interaction fails."""


class ForgejoSignInEndedError(ForgejoAppError):
    """Forgejo refused a refresh token for good: it was used, has expired or was revoked."""


@dataclass(frozen=True)
class ForgejoTokenSet:
    """Result of a code exchange or refresh.

    :param access_token: The access token, one hour by default.
    :param refresh_token: The refresh token. It works once.
    :param expires_at: Unix epoch seconds the access token expires at, or ``None``.
    """

    access_token: str = field(repr=False)
    refresh_token: str | None = field(repr=False)
    expires_at: int | None


@dataclass(frozen=True)
class ForgejoConfig:
    """Validated Forgejo OAuth2 client configuration.

    :param host: The Forgejo's ``host`` or ``host:port``. Always reached over HTTPS.
    :param client_id: The OAuth2 application's client id.
    :param client_secret: The OAuth2 application's client secret.
    :param redirect_uri: The callback URL registered on the application.
    """

    host: str
    client_id: str
    client_secret: str = field(repr=False)
    redirect_uri: str

    @property
    def url(self) -> str:
        """The Forgejo's origin."""
        return f"https://{self.host}"

    def code_exchange_fields(self, code: str, *, code_verifier: str) -> dict[str, str]:
        """Form fields for exchanging an authorization code for tokens (PKCE)."""
        return {
            "grant_type": "authorization_code",
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "code": code,
            "redirect_uri": self.redirect_uri,
            "code_verifier": code_verifier,
        }

    def token_refresh_fields(self, refresh_token: str) -> dict[str, str]:
        """Form fields for refreshing an access token."""
        return {
            "grant_type": "refresh_token",
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "refresh_token": refresh_token,
        }

    @staticmethod
    def from_env() -> ForgejoConfig | None:
        """Build the config from ``OMNIGENT_FORGEJO_*``, or ``None``.

        Needs a URL, a client id, a client secret and a redirect URI, which defaults to
        the callback on ``OMNIGENT_DOMAIN``. Anything missing or invalid is logged and
        leaves the connection off.
        """
        names = ("URL", "CLIENT_ID", "CLIENT_SECRET")
        environment = server_environment()  # the client secret is withheld from os.environ
        values = {
            f"OMNIGENT_FORGEJO_{name}": environment.get(f"OMNIGENT_FORGEJO_{name}", "").strip()
            for name in names
        }
        if not any(values.values()):
            return None
        if missing := [name for name, value in values.items() if not value]:
            _logger.error("Forgejo stays disabled: %s not set", ", ".join(missing))
            return None
        url, client_id, client_secret = values.values()
        host = _https_host(url)
        if host is None:
            # Not the value: it can hold a password.
            _logger.error(
                "Forgejo stays disabled: OMNIGENT_FORGEJO_URL must be https:// and a host, "
                "without a user, path or query"
            )
            return None
        redirect_uri = os.environ.get("OMNIGENT_FORGEJO_REDIRECT_URI", "").strip()
        if not redirect_uri:
            domain = os.environ.get("OMNIGENT_DOMAIN", "").strip()
            if not domain:
                _logger.error(
                    "Forgejo stays disabled: set OMNIGENT_FORGEJO_REDIRECT_URI or OMNIGENT_DOMAIN"
                )
                return None
            redirect_uri = f"https://{domain}/v1/connections/forgejo/callback"
        return ForgejoConfig(host, client_id, client_secret, redirect_uri)


def _https_host(url: str) -> str | None:
    """The host of an ``https://host[:port]`` origin as git names it, else ``None``."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    host = parsed.netloc.lower().removesuffix(":443")
    is_origin = parsed.scheme == "https" and url.lower().rstrip("/") in (
        f"https://{host}",
        f"https://{host}:443",
    )
    return host if is_origin and is_forgejo_host(host) else None


def authorize_url(config: ForgejoConfig, *, state: str, code_challenge: str) -> str:
    """Build the Forgejo authorization URL to redirect the user to."""
    params = {
        "response_type": "code",
        "client_id": config.client_id,
        "redirect_uri": config.redirect_uri,
        "scope": SCOPES,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    return f"{config.url}/login/oauth/authorize?{urlencode(params)}"


def token_set_from_payload(payload: object) -> ForgejoTokenSet:
    """Parse the token endpoint's JSON answer.

    :raises ForgejoAppError: When it carries no access token.
    """
    access = payload.get("access_token") if isinstance(payload, dict) else None
    if not isinstance(payload, dict) or not access:
        raise ForgejoAppError("Forgejo token response has no access_token")
    expires_in = payload.get("expires_in")
    return ForgejoTokenSet(
        access_token=str(access),
        refresh_token=payload.get("refresh_token") or None,
        expires_at=int(time.time()) + int(expires_in) if expires_in is not None else None,
    )
