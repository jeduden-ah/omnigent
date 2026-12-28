"""Fixed test keys and environment for the credential store's env-supplied key."""

from __future__ import annotations

import base64
import logging
from collections.abc import Iterator

import pytest

ENC_KEY_ENV_VAR = "OMNIGENT_CREDENTIAL_ENC_KEY"

# Fixed byte patterns, never real keys. KEY_BYTES encodes to text that holds both
# "+" and "/", so a decoder for the URL-safe alphabet cannot read it by accident.
KEY_BYTES = bytes((3 * index + 251) % 256 for index in range(32))
OTHER_KEY_BYTES = bytes((91 * index + 17) % 256 for index in range(32))


def encode_key(raw: bytes) -> str:
    """Encode *raw* as ``openssl rand -base64`` prints it."""
    return base64.b64encode(raw).decode("ascii")


def configure_credential_env(monkeypatch: pytest.MonkeyPatch, **settings: str) -> None:
    """Leave *settings* as the only credential-store settings in the environment."""
    for name in (
        ENC_KEY_ENV_VAR,
        "OMNIGENT_CREDENTIAL_CIPHER",
        "OMNIGENT_CREDENTIAL_KMS_KEY_ID",
        "OMNIGENT_CREDENTIAL_VAULT_KEY",
        "OMNIGENT_CREDENTIAL_VAULT_MOUNT",
    ):
        monkeypatch.delenv(name, raising=False)
    for name, value in settings.items():
        monkeypatch.setenv(name, value)


def configure_github_app_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Configure a fake GitHub App and no other user of the credential store."""
    for name in (
        "OMNIGENT_GITHUB_APP_ID",
        "OMNIGENT_GITHUB_APP_PRIVATE_KEY",
        "OMNIGENT_GITHUB_APP_PRIVATE_KEY_PATH",
        "OMNIGENT_DATABRICKS_CLIENT_ID",
        "OMNIGENT_DATABRICKS_CLIENT_SECRET",
        "OMNIGENT_MCP_REGISTRY",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OMNIGENT_GITHUB_APP_CLIENT_ID", "Iv1abc")
    monkeypatch.setenv("OMNIGENT_GITHUB_APP_CLIENT_SECRET", "shh")
    monkeypatch.setenv("OMNIGENT_GITHUB_APP_REDIRECT_URI", "https://omnigent.example.com/cb")


def configure_databricks_connect_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Configure a fake Databricks Connect client, the other user of the credential store."""
    monkeypatch.setenv("OMNIGENT_DATABRICKS_CLIENT_ID", "client")
    monkeypatch.setenv("OMNIGENT_DATABRICKS_CLIENT_SECRET", "shh")
    monkeypatch.setenv("OMNIGENT_DATABRICKS_REDIRECT_URI", "https://omnigent.example.com/dbx")


def configure_oidc_env(monkeypatch: pytest.MonkeyPatch, cookie_key: bytes) -> None:
    """Configure sign-in through an identity provider that is never contacted."""
    idp = "https://idp.example.com"
    for name, value in {
        "OMNIGENT_AUTH_PROVIDER": "oidc",
        "OMNIGENT_OIDC_ISSUER": idp,
        "OMNIGENT_OIDC_CLIENT_ID": "cid",
        "OMNIGENT_OIDC_TOKEN_ENDPOINT_AUTH_METHOD": "none",
        "OMNIGENT_OIDC_REDIRECT_URI": "https://omnigent.example.com/auth/callback",
        "OMNIGENT_OIDC_COOKIE_SECRET": cookie_key.hex(),
        "OMNIGENT_OIDC_AUTHORIZATION_ENDPOINT": f"{idp}/authorize",
        "OMNIGENT_OIDC_TOKEN_ENDPOINT": f"{idp}/token",
        "OMNIGENT_OIDC_JWKS_URI": f"{idp}/jwks",
    }.items():
        monkeypatch.setenv(name, value)


def key_fragments_in(text: str, key: str, *, size: int = 5) -> list[str]:
    """Return every *size*-character run of *key* that *text* contains."""
    runs = (key[start : start + size] for start in range(max(1, len(key) - size + 1)))
    return [run for run in runs if run in text]


@pytest.fixture
def restore_process_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Undo what the real entry points do to logging and ``os.environ``.

    Later tests in the same process would otherwise lose ``caplog`` records or read
    a deleted server config.
    """
    for name in (
        "OMNIGENT_ACCOUNTS_AUTO_OPEN",
        "OMNIGENT_CLIENT_COMPONENT",
        "OMNIGENT_CONFIG",
    ):
        # Setting it first makes monkeypatch restore a name that was not set.
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    names = ("", "omnigent", "omnigent_ui_sdk", "httpx", "httpcore", "asyncio", "urllib3")
    names += ("alembic", "sqlalchemy.engine", "uvicorn", "uvicorn.access", "uvicorn.error")
    loggers = [logging.getLogger(name) for name in names]
    before = [(logger.level, logger.propagate, list(logger.handlers)) for logger in loggers]

    yield

    for logger, (level, propagate, handlers) in zip(loggers, before, strict=True):
        for handler in logger.handlers:
            if handler not in handlers:
                handler.close()
        logger.handlers = handlers
        logger.setLevel(level)
        logger.propagate = propagate
