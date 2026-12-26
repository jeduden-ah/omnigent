"""Programs the CLI starts for the user do not receive the credential-store key."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from contextlib import nullcontext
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


async def test_bang_command_tells_the_user_that_the_key_was_withheld(
    key_name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.repl import _repl

    fmt: Any = _FakeFmt()

    async def shown_and_sent() -> tuple[list[str], str]:
        host: Any = _FakeHost()
        sent = await _repl._run_bang_command("true", host, fmt)
        return [str(item) for item in host.items], sent

    shown, sent = await shown_and_sent()
    notes = [line for line in shown if key_name in line]
    assert len(notes) == 1
    assert "normal shell" in notes[0]
    assert "\n" not in notes[0]
    assert KEY not in "".join(shown)
    assert key_name not in sent, "the note is for the user, not for the conversation"

    monkeypatch.delenv(key_name)
    shown, _ = await shown_and_sent()
    assert not [line for line in shown if "normal shell" in line]


@pytest.fixture
def agent_cli(recorder: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    """Start an agent CLI the way ``omnigent setup`` does, with the recorder as its binary."""
    from omnigent.cli_config import _run_opencode_auth_list

    monkeypatch.setattr(
        "omnigent.onboarding.harness_install.harness_install_spec",
        lambda _key: SimpleNamespace(binary=str(recorder)),
    )
    return _run_opencode_auth_list


def test_setup_command(
    key_name: str, agent_cli: Callable[[], None], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "omnigent"))
    monkeypatch.setattr("omnigent.cli._run_configure_harnesses_interactive", agent_cli)

    result = CliRunner().invoke(cli, ["setup"])

    assert result.exit_code == 0, result.output
    _assert_without_key((tmp_path / "child.env").read_text())


@pytest.mark.parametrize(
    "step", ["_adopt_ambient_credentials", "_run_configure_harnesses_interactive"]
)
@pytest.mark.parametrize("fails", [False, True])
def test_first_run_setup_withholds_the_key_and_gives_it_back(
    key_name: str,
    step: str,
    fails: bool,
    agent_cli: Callable[[], None],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bare ``omnigent run`` goes on to start the local server, which needs the key."""
    from omnigent import cli as cli_module

    def run_step() -> None:
        agent_cli()
        if fails:
            raise KeyboardInterrupt

    monkeypatch.setattr(cli_module, "_adopt_ambient_credentials", lambda: None)
    monkeypatch.setattr(cli_module, "_run_configure_harnesses_interactive", lambda: None)
    monkeypatch.setattr(cli_module, "_pick_first_run_harness", lambda: None)
    monkeypatch.setattr(cli_module, step, run_step)

    with pytest.raises(KeyboardInterrupt) if fails else nullcontext():
        cli_module._resolve_first_run_plan()

    _assert_without_key((tmp_path / "child.env").read_text())
    assert os.environ.get(key_name) == KEY, "the local server would start without its key"


def test_sandbox_wheel_build(
    key_name: str, recorder: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.onboarding.sandboxes import bootstrap

    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "uv").symlink_to(recorder)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"), prepend=os.pathsep)
    monkeypatch.delenv("UV_INDEX_URL", raising=False)
    monkeypatch.setattr(bootstrap, "WHEEL_PACKAGE_PATHS", (".",))

    bootstrap.build_wheels(
        tmp_path,
        tgz_path=tmp_path / "wheels.tgz",
        build_log=tmp_path / "build.log",
        pypi_proxy="https://pypi.example.com",
    )

    seen = (tmp_path / "child.env").read_text()
    _assert_without_key(seen)
    assert "UV_INDEX_URL=https://pypi.example.com" in seen.splitlines()


@pytest.mark.posix_only
def test_two_process_server_children_receive_the_key(
    key_name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both planes are the server, so the supervisor hands them the key it withholds."""
    from omnigent.planes import supervisor
    from omnigent.runner.identity import server_secrets_withheld

    started: list[dict[str, str]] = []

    class _Child:
        returncode = 0

        def __init__(self, _args: list[str], *, env: dict[str, str], **_kwargs: object) -> None:
            self.pid = os.getpid()
            started.append(env)

        def poll(self) -> int:
            return 0

        def wait(self, timeout: float) -> int:
            return 0

    monkeypatch.setattr(supervisor, "subprocess", SimpleNamespace(Popen=_Child))
    monkeypatch.setattr(supervisor, "_wait_ready", lambda *_args: None)
    with server_secrets_withheld():
        assert key_name not in os.environ
        with supervisor.PairLease(tmp_path, "signature") as lease:
            # The stand-in children have already exited, which ends the pair.
            with pytest.raises(SystemExit):
                supervisor.run_pair(
                    lease,
                    arguments=[],
                    host="127.0.0.1",
                    port=1,
                    listener=None,
                    canonical=False,
                )

    assert [env.get(key_name) == KEY for env in started] == [True, True]
