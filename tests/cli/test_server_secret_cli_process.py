"""The CLI keeps the credential-store key to itself, except where it starts a server.

Most ``omnigent`` commands start programs: agent CLIs, installers, git, tmux. A command
may also start the local server, which cannot work without the key. The tests therefore
run real children from inside a CLI command and read the environment they received.
"""

from __future__ import annotations

import contextlib
import logging
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import click
import pytest
from click.testing import CliRunner

from omnigent import cli as cli_module
from omnigent.runner.identity import SERVER_SECRET_ENV_VARS
from tests._helpers.credential_key import (
    ENC_KEY_ENV_VAR,
    KEY_BYTES,
    configure_credential_env,
    configure_github_app_env,
    encode_key,
)
from tests.repl.test_bang_command import _FakeFmt, _FakeHost

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the stub children are sh scripts")

KEY = encode_key(KEY_BYTES)
MARKER = "OMNIGENT_TEST_MARKER"
PROBE = "test-probe"


@pytest.fixture(autouse=True)
def _restore_logging_state() -> Iterator[None]:
    """Undo the logging setup of the real entry points, which later ``caplog`` tests would see.

    Like the fixture in ``test_cli.py``, and also for what ``omnigent server`` configures.
    """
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


@pytest.fixture(params=sorted(SERVER_SECRET_ENV_VARS))
def key_name(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """Export the key under one name, with a marker beside it."""
    for name in SERVER_SECRET_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(request.param, KEY)
    monkeypatch.setenv(MARKER, "present")
    return request.param


class Recorder:
    """A program that writes its environment to a file, under any name."""

    def __init__(self, root: Path) -> None:
        self.bin = root / "bin"
        self.bin.mkdir()
        self.dump = root / "child.env"
        self.path = self.install("recorder")

    def install(self, name: str) -> str:
        program = self.bin / name
        program.write_text(
            f'#!/bin/sh\nenv > "{self.dump}.tmp"\nmv "{self.dump}.tmp" "{self.dump}"\n'
        )
        program.chmod(0o755)
        return str(program)

    def run(self) -> None:
        subprocess.run([self.path], check=True)

    def names(self) -> set[str]:
        """Return which of the marker and the key's names the last child received.

        Only names: a failure must not print the developer's environment.
        """
        lines = [line.partition("=") for line in self.dump.read_text().splitlines()]
        self.dump.unlink()
        return {name for name, _, value in lines if name == MARKER or KEY in value}


@pytest.fixture
def recorder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Recorder:
    recorder = Recorder(tmp_path)
    monkeypatch.setenv("PATH", str(recorder.bin), prepend=os.pathsep)
    return recorder


@pytest.fixture
def in_cli() -> Iterator[Callable[[Callable[[], object]], None]]:
    """Run a function as the body of an ``omnigent`` command."""

    def run(body: Callable[[], object]) -> None:
        @click.command(PROBE)
        def probe() -> None:
            body()

        cli_module.cli.add_command(probe)
        result = CliRunner().invoke(cli_module.cli, [PROBE], catch_exceptions=False)
        assert result.exit_code == 0, result.output

    yield run
    cli_module.cli.commands.pop(PROBE, None)


# ── children that must not receive it, called directly ───────────────────


def _login_status(recorder: Recorder, _tmp_path: Path) -> None:
    from omnigent.onboarding.harness_install import harness_cli_logged_in

    recorder.install("claude")
    harness_cli_logged_in("anthropic")


def _upgrade_with(command: str) -> Callable[[Recorder, Path], None]:
    def upgrade(recorder: Recorder, _tmp_path: Path) -> None:
        from omnigent.update_check import _run_upgrade_command

        recorder.install(command.split()[0])
        assert _run_upgrade_command(command, Mock()) == 0

    return upgrade


def _git_clone(recorder: Recorder, tmp_path: Path) -> None:
    recorder.install("git")
    cli_module._clone_github_source("https://github.com/a/b.git", None, tmp_path / "clone")


def _databricks_login(recorder: Recorder, _tmp_path: Path) -> None:
    recorder.install("databricks")
    cli_module._run_databricks_browser_login("https://acme.example.com")


def _cli_version(recorder: Recorder, _tmp_path: Path) -> None:
    from omnigent.onboarding.harness_install import (
        _harness_cli_version_string,
        harness_install_spec,
    )

    spec = harness_install_spec("openai")
    assert spec is not None
    _harness_cli_version_string(spec, recorder.path)


def _installer(recorder: Recorder, _tmp_path: Path) -> None:
    from omnigent.onboarding.harness_install import _run_installer

    assert _run_installer([recorder.path], timeout=20)[0] == 0


def _logout(recorder: Recorder, _tmp_path: Path) -> None:
    from omnigent.onboarding import harness_install

    recorder.install("codex")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(harness_install, "harness_cli_logged_in", lambda _: False)
        assert harness_install.harness_logout("openai")


def _login(*, piped: bool) -> Callable[[Recorder, Path], None]:
    """A login with piped input opens the terminal itself, in a second code path."""

    def login(recorder: Recorder, _tmp_path: Path) -> None:
        from omnigent.onboarding import harness_install

        recorder.install("codex")
        real_open = os.open
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(harness_install, "harness_cli_logged_in", lambda _: False)
            patch.setattr(sys, "stdin", Mock(isatty=lambda: not piped))
            patch.setattr(
                os,
                "open",
                lambda path, *rest, **kw: real_open(
                    os.devnull if path == "/dev/tty" else path, *rest, **kw
                ),
            )
            harness_install.harness_login("openai")

    return login


@pytest.mark.parametrize(
    "child",
    [
        pytest.param(_cli_version, id="cli-version"),
        pytest.param(_installer, id="installer"),
        pytest.param(_login(piped=False), id="login"),
        pytest.param(_login(piped=True), id="login-piped"),
        pytest.param(_logout, id="logout"),
        pytest.param(_login_status, id="login-status"),
        pytest.param(_upgrade_with("uv tool upgrade omnigent"), id="upgrade-uv-tool"),
        pytest.param(_upgrade_with("pip install -U omnigent"), id="upgrade-pip"),
        pytest.param(_git_clone, id="git-clone"),
        pytest.param(_databricks_login, id="databricks-login"),
    ],
)
def test_child_does_not_receive_the_key(
    key_name: str, child: Callable[[Recorder, Path], None], recorder: Recorder, tmp_path: Path
) -> None:
    child(recorder, tmp_path)
    assert recorder.names() == {MARKER}


def test_uninstall_script(
    key_name: str, recorder: Recorder, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_module, "_uninstall_script_path", lambda: Path(recorder.path))
    monkeypatch.setattr(cli_module, "_write_uninstall_manifest", lambda _: tmp_path / "manifest")
    command = cli_module.cli.commands["uninstall"]
    # Without the group, so that this covers the command's own strip.
    CliRunner().invoke(command, ["--dry-run"])
    assert recorder.names() == {MARKER}


def test_crash_screen(key_name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """It runs after the CLI has unwound, when no command withholds the key any more."""
    import io
    import platform
    import threading

    from omnigent import crash_handler
    from tests.cli.test_crash_handler import FakeTTY

    def recorder(name: str, *programs: str) -> Recorder:
        (tmp_path / name).mkdir()
        recorder = Recorder(tmp_path / name)
        for program in programs:
            recorder.install(program)
        monkeypatch.setenv("PATH", str(recorder.bin), prepend=os.pathsep)
        return recorder

    children = {
        "platform": recorder("platform", "uname"),
        "clipboard": recorder("clipboard", "xclip", "pbcopy"),
        "browser": recorder("browser"),
    }
    # The report names the platform, which Python asks `uname` for, once per process.
    monkeypatch.setattr(platform, "_uname_cache", None)
    monkeypatch.setattr(platform, "_platform_cache", {})
    monkeypatch.setattr(
        crash_handler.webbrowser, "open", lambda *_, **__: children["browser"].run() or True
    )
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(crash_handler, "real_stderr", FakeTTY)
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))
    # Undo what installing the handler does to this process.
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)

    crash_handler.install_crash_handler("omnigent", "omnigent-ai/omnigent")
    crash_handler.handle_crash(RuntimeError("expected"), interactive=True, source="test")

    received = {name: child.names() for name, child in children.items()}
    assert received == {name: {MARKER} for name in children}
    assert os.environ.get(key_name) == KEY, "the caller's environment was not restored"


# ── any other child of a command ──────────────────────────────────────────


def test_no_child_of_a_command_receives_the_key(
    key_name: str, recorder: Recorder, in_cli: Callable[[Callable[[], object]], None]
) -> None:
    in_cli(recorder.run)
    assert recorder.names() == {MARKER}
    assert os.environ.get(key_name) == KEY, "the caller's environment was not restored"


def test_a_failing_command_restores_the_callers_environment(
    key_name: str, in_cli: Callable[[Callable[[], object]], None]
) -> None:
    def fail() -> None:
        raise RuntimeError("expected")

    with pytest.raises(RuntimeError, match="expected"):
        in_cli(fail)
    assert os.environ.get(key_name) == KEY


def test_work_before_the_command_does_not_pass_the_key_on(
    key_name: str, recorder: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``main`` checks for updates and the install ledger before it runs the command."""
    monkeypatch.setattr(sys, "argv", ["omnigent", "config", "list"])
    monkeypatch.setattr(
        cli_module, "_maybe_fast_backfill_install_ledger", lambda _: recorder.run()
    )
    monkeypatch.setattr("omnigent.crash_handler.install_crash_handler", lambda **_: None)
    monkeypatch.setattr("omnigent.cli_diagnostics.setup_cli_logging", lambda _: None)
    cli_module.main()
    assert recorder.names() == {MARKER}


def test_bang_command_note_inside_the_cli(
    key_name: str, in_cli: Callable[[Callable[[], object]], None]
) -> None:
    import asyncio

    from omnigent.repl import _repl

    host: Any = _FakeHost()
    fmt: Any = _FakeFmt()
    in_cli(lambda: asyncio.run(_repl._run_bang_command("true", host, fmt)))
    assert len([item for item in host.items if key_name in str(item)]) == 1


# ── what does need it ─────────────────────────────────────────────────────


@pytest.mark.parametrize("after_upgrade", [False, True])
def test_local_server_started_by_a_command_receives_the_key(
    key_name: str,
    after_upgrade: bool,
    recorder: Recorder,
    in_cli: Callable[[Callable[[], object]], None],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.host.local_server import _spawn_local_server
    from omnigent.update_check import _run_upgrade_command

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(sys, "executable", recorder.path)

    def body() -> None:
        if after_upgrade:
            assert _run_upgrade_command(f"{recorder.path} -U omnigent", Mock()) == 0
            assert recorder.names() == {MARKER}
        _spawn_local_server(1, "").proc.wait(timeout=20)

    in_cli(body)
    assert recorder.names() == {MARKER, key_name}


def test_server_of_a_direct_run_receives_the_key(
    key_name: str,
    recorder: Recorder,
    in_cli: Callable[[Callable[[], object]], None],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.chat import _start_local_server

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DATABRICKS_CONFIG_PROFILE", "unused")
    monkeypatch.setattr(sys, "executable", recorder.path)
    monkeypatch.setattr(
        cli_module, "_start_cli_runner_process", lambda **_: SimpleNamespace(proc=Mock())
    )
    in_cli(lambda: _start_local_server(tmp_path / "agent.yaml", 1, ephemeral=True).proc.wait(20))
    assert recorder.names() == {MARKER, key_name}


@pytest.mark.parametrize("server_url", [None, "https://example.com"])
def test_only_a_local_host_daemon_receives_the_key(
    server_url: str | None,
    in_cli: Callable[[Callable[[], object]], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``omnigent host enable`` saves this environment, and the daemon starts the server."""
    monkeypatch.setenv(ENC_KEY_ENV_VAR, KEY)
    built: list[dict[str, str]] = []
    in_cli(lambda: built.append(cli_module._build_host_daemon_env(server_url=server_url)))
    (env,) = built
    assert (env.get(ENC_KEY_ENV_VAR) == KEY) is (server_url is None)


def test_sibling_pane_starts_with_the_key(key_name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The new pane becomes a whole ``omnigent`` command, which may start the local server."""
    started: list[tuple[str | None, str | None]] = []
    monkeypatch.setattr(
        "omnigent.repl._tmux_pane.read_pane_option", lambda *_: '["omnigent", "run"]'
    )
    monkeypatch.setattr(
        os,
        "execvpe",
        lambda _file, _args, env: started.append((env.get(key_name), os.environ.get(key_name))),
    )
    # Guard: never replace the test process, whichever variant the code calls.
    monkeypatch.setattr(os, "execvp", lambda *_: pytest.fail("the key is in os.environ"))
    result = CliRunner().invoke(cli_module.cli, ["pane-picker", "--parent-pane", "%0"])
    assert result.exit_code == 0, result.output
    assert started == [(KEY, None)]


def test_foreground_server_reads_the_key_and_its_children_do_not_get_it(
    recorder: Recorder, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import uvicorn.server
    from fastapi.testclient import TestClient

    configure_github_app_env(monkeypatch)
    configure_credential_env(monkeypatch, **{ENC_KEY_ENV_VAR: KEY})
    monkeypatch.setenv(MARKER, "present")
    enabled: list[list[str]] = []

    def serve(server: Any, **_: object) -> None:
        recorder.run()
        info = TestClient(server.config.app).get("/v1/info").json()
        enabled.append(info["enabled_connections"])

    monkeypatch.setattr(uvicorn.server.Server, "run", serve)
    monkeypatch.setattr(
        cli_module, "_bind_server_listener", Mock(return_value=contextlib.nullcontext(Mock()))
    )
    (tmp_path / "server.yaml").write_text("{}\n")
    args = ["server", "--config", str(tmp_path / "server.yaml"), "--port", "44769", "--no-open"]
    args += ["--database-uri", f"sqlite:///{tmp_path / 'chat.db'}"]
    args += ["--artifact-location", str(tmp_path / "artifacts")]

    result = CliRunner().invoke(cli_module.cli, args)

    assert result.exit_code == 0, result.output
    assert enabled == [["github"]]
    assert recorder.names() == {MARKER}


def test_a_command_that_becomes_a_host_gives_the_key_up_for_good(
    key_name: str,
    recorder: Recorder,
    in_cli: Callable[[Callable[[], object]], None],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After ``drop_server_secrets`` not even a server start can bring it back."""
    from omnigent.host.local_server import _spawn_local_server
    from omnigent.runner.identity import drop_server_secrets

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(sys, "executable", recorder.path)

    def body() -> None:
        drop_server_secrets()
        _spawn_local_server(1, "").proc.wait(timeout=20)

    in_cli(body)
    assert recorder.names() == {MARKER}
