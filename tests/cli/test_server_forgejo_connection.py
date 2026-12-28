"""``omnigent server`` reads the Forgejo client that the Docker image also reads."""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
import uvicorn.server
from click.testing import CliRunner
from fastapi.testclient import TestClient

from omnigent import cli as cli_module
from tests._helpers.credential_key import (
    ENC_KEY_ENV_VAR,
    KEY_BYTES,
    configure_credential_env,
    encode_key,
    restore_process_state,  # noqa: F401 — registers the fixture
)
from tests._helpers.forgejo import configure_forgejo_env


@pytest.mark.usefixtures("restore_process_state")
def test_server_command_offers_a_configured_forgejo(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    configure_credential_env(monkeypatch, **{ENC_KEY_ENV_VAR: encode_key(KEY_BYTES)})
    configure_forgejo_env(monkeypatch, "https://git.example.com")
    offered: list[list[str]] = []

    def serve(server: Any, **_: object) -> None:
        info = TestClient(server.config.app).get("/v1/info").json()
        offered.append(info["enabled_connections"])

    monkeypatch.setattr(uvicorn.server.Server, "run", serve)
    listener = Mock(return_value=contextlib.nullcontext(Mock()))
    monkeypatch.setattr(cli_module, "_bind_server_listener", listener)
    (tmp_path / "server.yaml").write_text("{}\n")
    args = ["server", "--config", str(tmp_path / "server.yaml"), "--port", "44769", "--no-open"]
    args += ["--database-uri", f"sqlite:///{tmp_path / 'chat.db'}"]
    args += ["--artifact-location", str(tmp_path / "artifacts")]
    result = CliRunner().invoke(cli_module.cli, args)
    assert result.exit_code == 0, result.output
    assert offered == [["forgejo"]]
