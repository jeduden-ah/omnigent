"""The server as its Docker image starts it, configured only through the environment."""

from __future__ import annotations

import contextlib
import importlib.util
import logging
import sys
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
import uvicorn

from omnigent.server.oidc import mint_session_cookie
from omnigent.stores.host_store import HostStore
from tests._helpers.credential_key import (
    ENC_KEY_ENV_VAR,
    KEY_BYTES,
    configure_credential_env,
    configure_oidc_env,
    encode_key,
)
from tests._helpers.polling import poll_until
from tests._helpers.providers import isolate_provider_resolution

SELF_HOSTED_ID = "11111111111111111111111111111111"
OWNER = "alice@example.com"
OTHER_USER = "bob@example.com"
_COOKIE_KEY = b"s" * 32
_ENTRYPOINT = Path(__file__).parents[2] / "deploy" / "docker" / "entrypoint.py"


@dataclass
class DeployedServer:
    """A listening server with one opted-in self-hosted host of :data:`OWNER`."""

    app: Any
    url: str

    def login(self, user_id: str = OWNER) -> str:
        """The login ``omnigent login`` would store for *user_id*."""
        return mint_session_cookie(user_id, _COOKIE_KEY, 8, "oidc")

    def request(self, method: str, path: str, user_id: str = OWNER) -> httpx.Response:
        # The second header counts only on a server that trusts a sign-in proxy.
        headers = {
            "Authorization": f"Bearer {self.login(user_id)}",
            "X-Forwarded-Email": user_id,
        }
        return httpx.request(method, f"{self.url}{path}", headers=headers, timeout=30)

    def get(self, path: str, user_id: str = OWNER) -> httpx.Response:
        return self.request("GET", path, user_id)

    def enabled_connections(self) -> list[str]:
        return self.get("/v1/info").json()["enabled_connections"]

    def credential(self, provider: str, user_id: str = OWNER) -> httpx.Response:
        return self.get(f"/v1/hosts/{SELF_HOSTED_ID}/credentials/{provider}", user_id)


def _load_entrypoint() -> ModuleType:
    """Load the entrypoint by path: ``tests/deploy`` can shadow the ``deploy`` package."""
    spec = importlib.util.spec_from_file_location("_deployed_server_entrypoint", _ENTRYPOINT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(sys.modules, spec.name, module)  # Its dataclasses look themselves up.
        # Its forced logging setup would remove pytest's log capture.
        patch.setattr(logging, "basicConfig", lambda **_: None)
        spec.loader.exec_module(module)
    return module


@contextlib.contextmanager
def deployed_server(
    monkeypatch: pytest.MonkeyPatch, directory: Path, db_uri: str, *, sign_in: str = "oidc"
) -> Iterator[DeployedServer]:
    """Build the server from the environment, with *sign_in* as sign-in mode, and serve it."""
    entrypoint = _load_entrypoint()
    directory.mkdir()
    isolate_provider_resolution(monkeypatch, directory / "providers")
    configure_credential_env(monkeypatch, **{ENC_KEY_ENV_VAR: encode_key(KEY_BYTES)})
    (directory / "server.yaml").write_text("{}\n")
    monkeypatch.delenv("OMNIGENT_LOCAL_SINGLE_USER", raising=False)
    configure_oidc_env(monkeypatch, _COOKIE_KEY)
    monkeypatch.setenv("OMNIGENT_AUTH_PROVIDER", sign_in)
    for name, value in {
        "OMNIGENT_CONFIG": str(directory / "server.yaml"),
        "DATABASE_URL": db_uri,
        "ARTIFACT_DIR": str(directory / "artifacts"),
    }.items():
        monkeypatch.setenv(name, value)
    app = entrypoint.build_app(entrypoint._resolve_config()).app
    HostStore(db_uri).upsert_on_connect(
        SELF_HOSTED_ID, "workstation", OWNER, git_credentials_opt_in=True
    )
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, lifespan="off", log_config=None)
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        poll_until(lambda: server.started, timeout_s=15, interval_s=0.02)
        port = server.servers[0].sockets[0].getsockname()[1]
        yield DeployedServer(app, f"http://127.0.0.1:{port}")
    finally:
        server.should_exit = True
        thread.join(timeout=10)
