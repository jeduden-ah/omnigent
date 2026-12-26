"""Every process that serves Omnigent can use the credential-store key and passes it to nobody.

``omnigent server`` is covered by ``tests/cli/test_server_secret_cli_process.py``. These
are the ways to start a server that do not go through the CLI.
"""

from __future__ import annotations

import importlib
import os
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from omnigent.runner.identity import drop_server_secrets
from tests._helpers.credential_key import (  # noqa: F401 — registers the fixture
    ENC_KEY_ENV_VAR,
    KEY_BYTES,
    configure_credential_env,
    configure_databricks_connect_env,
    configure_github_app_env,
    encode_key,
    restore_process_state,
)
from tests._helpers.providers import isolate_provider_resolution
from tests.cli.test_server_secret_cli_process import MARKER, Recorder
from tests.deploy.test_databricks_app_lakebase_cold_start import (  # noqa: F401 — registers the fixture
    _APP_MODULE,
    _patch_migrations,
    _stub_downstream_boot,
    boot_exit_codes,
)

pytestmark = [
    pytest.mark.skipif(sys.platform == "win32", reason="the stub children are sh scripts"),
    pytest.mark.usefixtures("restore_process_state"),
]

KEY = encode_key(KEY_BYTES)


@pytest.fixture
def recorder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Recorder]:
    """A recording child, with the key and a marker in the environment."""
    configure_credential_env(monkeypatch, **{ENC_KEY_ENV_VAR: KEY})
    monkeypatch.setenv(MARKER, "present")
    yield Recorder(tmp_path)
    # Some entry points withhold the key for the life of the process.
    drop_server_secrets()


def _assert_cipher_works() -> None:
    """Build a cipher now, as code that first needs one while serving would."""
    from omnigent.stores.credential_store import build_secret_cipher

    cipher = build_secret_cipher()
    assert cipher is not None, "the server cannot build its cipher"
    context = {"provider": "github", "user_id": "alice"}
    assert cipher.decrypt(cipher.encrypt("token", context=context), context=context) == "token"


def test_docker_entrypoint(
    recorder: Recorder, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from deploy.docker import entrypoint

    isolate_provider_resolution(monkeypatch, tmp_path / "providers")
    config_file = tmp_path / "config.yaml"
    config_file.write_text("{}\n")
    monkeypatch.setenv("OMNIGENT_CONFIG", str(config_file))
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'entrypoint.db'}")
    monkeypatch.setenv("ARTIFACT_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("OMNIGENT_AUTH_ENABLED", "0")
    monkeypatch.delenv("OMNIGENT_ARTIFACT_URI", raising=False)
    # uvicorn reads this one; it must not turn the server into several processes.
    monkeypatch.setenv("WEB_CONCURRENCY", "2")
    configure_github_app_env(monkeypatch)
    received: list[set[str]] = []
    enabled: list[list[str]] = []
    server_pids: list[int] = []

    real_migrations = entrypoint.run_migrations

    def migrate(database_url: str) -> None:
        recorder.run()
        received.append(recorder.names())
        real_migrations(database_url)

    def serve(server: Any, **_: object) -> None:
        server.started = True
        server_pids.append(os.getpid())
        recorder.run()
        received.append(recorder.names())
        _assert_cipher_works()
        info = TestClient(server.config.app).get("/v1/info").json()
        enabled.append(info["enabled_connections"])

    import uvicorn.server

    monkeypatch.setattr(entrypoint, "run_migrations", migrate)
    monkeypatch.setattr(uvicorn.server.Server, "run", serve)
    monkeypatch.setattr("time.sleep", lambda _seconds: None)

    entrypoint.main()

    assert received == [{MARKER}, {MARKER}], "a child before or while serving got the key"
    assert enabled == [["github"]]
    assert server_pids == [os.getpid()], "the server runs in the process that holds the key"
    assert os.environ.get(ENC_KEY_ENV_VAR) == KEY, "the caller's environment was not restored"


def test_databricks_entrypoint(
    request: pytest.FixtureRequest, recorder: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    exit_codes = request.getfixturevalue("boot_exit_codes")
    configure_databricks_connect_env(monkeypatch)
    import omnigent.connections.databricks as connections
    import omnigent.server.app as server_app

    received: list[set[str]] = []

    def migrate(_attempt: int) -> None:
        recorder.run()
        received.append(recorder.names())

    def create_app(**_: object) -> MagicMock:
        recorder.run()
        received.append(recorder.names())
        _assert_cipher_works()
        return MagicMock()

    _patch_migrations(monkeypatch, migrate)
    _stub_downstream_boot(monkeypatch)
    store = MagicMock()
    monkeypatch.setattr(connections, "DatabricksConnectionStore", store)
    monkeypatch.setattr(server_app, "create_app", create_app)

    importlib.import_module(_APP_MODULE)

    assert exit_codes == []
    assert received == [{MARKER}, {MARKER}]
    store.assert_called_once()
    # Serving starts after the module body, so the key must stay withheld and usable.
    recorder.run()
    assert recorder.names() == {MARKER}
    _assert_cipher_works()


def test_local_host_daemon(
    recorder: Recorder, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The daemon's helpers do not get the key, and the server it starts does."""
    from omnigent.host import _daemon_entry, local_server
    from omnigent.host import identity as identity_module
    from omnigent.host.identity import HostIdentity

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(sys, "argv", ["omnigent.host._daemon_entry", "--local"])
    monkeypatch.setattr(sys, "executable", recorder.path)
    monkeypatch.setattr(
        "omnigent.process_logging.configure_process_logging",
        lambda *_a, **_kw: tmp_path / "host.log",
    )
    monkeypatch.setattr("omnigent.host.connect.run_host_process", lambda **_: None)
    received: list[set[str]] = []

    def identity() -> HostIdentity:
        recorder.run()
        received.append(recorder.names())
        return HostIdentity(host_id="host_local", name="local")

    def start_server() -> local_server.LocalServerStartup:
        local_server._spawn_local_server(1, "").proc.wait(timeout=20)
        received.append(recorder.names())
        return local_server.LocalServerStartup(url="http://127.0.0.1:1", spawned=True)

    monkeypatch.setattr(identity_module, "load_or_create_host_identity", identity)
    monkeypatch.setattr(local_server, "ensure_local_omnigent_server", start_server)

    _daemon_entry.main()

    assert received == [{MARKER}, {MARKER, ENC_KEY_ENV_VAR}]
