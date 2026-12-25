"""Programs the CLI starts for the user do not receive the credential-store key."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from omnigent.cli import cli
from omnigent.runner.identity import SERVER_SECRET_ENV_VARS
from tests._helpers.credential_key import ENC_KEY_ENV_VAR, KEY_BYTES, encode_key
from tests.repl.test_bang_command import _FakeFmt, _FakeHost

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the stub children are sh scripts")

KEY = encode_key(KEY_BYTES)
MARKER = "OMNIGENT_TEST_MARKER"


@pytest.fixture(params=sorted(SERVER_SECRET_ENV_VARS))
def key_name(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """Export the key under one name, with a marker beside it."""
    for name in SERVER_SECRET_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(request.param, KEY)
    monkeypatch.setenv(MARKER, "present")
    return request.param


@pytest.fixture
def recorder(tmp_path: Path) -> Path:
    """An executable that writes its environment to ``child.env`` beside it."""
    stub = tmp_path / "stub"
    stub.write_text(f'#!/bin/sh\nenv > "{tmp_path}/child.env"\n')
    stub.chmod(0o755)
    return stub


def _assert_without_key(output: str) -> None:
    # Compare names only: a failure must not print the developer's environment.
    lines = [line.partition("=") for line in output.splitlines()]
    seen = {name for name, _, value in lines if name == MARKER or KEY in value}
    assert seen == {MARKER}


def test_codex_model_catalog_probe(key_name: str, recorder: Path, tmp_path: Path) -> None:
    from omnigent.inner.codex_executor import _probe_codex_model_catalog

    _probe_codex_model_catalog(str(recorder), tmp_path, timeout=10)

    seen = (tmp_path / "child.env").read_text()
    _assert_without_key(seen)
    assert f"CODEX_HOME={tmp_path}" in seen.splitlines(), "the probe lost its CODEX_HOME"


async def test_bang_command_output_for_the_model(
    key_name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.repl import _repl

    monkeypatch.setattr(_repl, "_BANG_CONTEXT_MAX", 10**6)
    host: Any = _FakeHost()
    fmt: Any = _FakeFmt()
    _assert_without_key(await _repl._run_bang_command("env", host, fmt))


@pytest.mark.parametrize("mode", ["foreground", "background"])
def test_slack_bot(
    key_name: str, mode: str, recorder: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def start(argv: list[str], env: dict[str, str]) -> SimpleNamespace:
        subprocess.run(argv, env=env, check=True)
        return SimpleNamespace(pid=1, log_path=str(tmp_path / "slack.log"))

    daemon = SimpleNamespace(
        running_record=lambda: None, start=start, confirm_alive=lambda *_, **__: True
    )
    monkeypatch.setattr("omnigent.cli._slack_installed", lambda: True)
    monkeypatch.setattr("omnigent.cli._slack_daemon", lambda: daemon)
    monkeypatch.setattr("omnigent.cli._slack_argv", lambda: [str(recorder)])

    options = ["--background"] if mode == "background" else []
    result = CliRunner().invoke(cli, ["integration", "slack", *options])

    assert result.exit_code == 0, result.output
    _assert_without_key((tmp_path / "child.env").read_text())


@pytest.mark.parametrize("target", ["local", "local-without-key", "remote"])
def test_host_enable_warns_that_the_key_is_saved_in_the_service_file(
    target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.host import service

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "omnigent"))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(service.platform, "system", lambda: "Linux")
    monkeypatch.setattr(service, "_run_checked", lambda _args: None)
    monkeypatch.setattr("omnigent.cli._ensure_databricks_server_auth", lambda *_, **__: None)
    monkeypatch.setattr("omnigent.cli._find_daemon_record", lambda _target: None)
    if target == "local-without-key":
        monkeypatch.delenv(ENC_KEY_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(ENC_KEY_ENV_VAR, KEY)

    server = "https://example.com" if target == "remote" else ""
    result = CliRunner().invoke(cli, ["host", "enable", "--server", server, "--non-interactive"])

    assert result.exit_code == 0, result.output
    unit = tmp_path / "config" / "systemd" / "user" / service.SYSTEMD_UNIT
    saved = f'"{ENC_KEY_ENV_VAR}={KEY}"' in unit.read_text()
    assert saved is (target == "local"), "only the local server needs the key"
    assert os.stat(unit).st_mode & 0o777 == 0o600
    assert (ENC_KEY_ENV_VAR in result.output) is saved
    assert KEY not in result.output
    if saved:
        assert "plain text" in result.output
        assert service.SYSTEMD_UNIT in result.output
