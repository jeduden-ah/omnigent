"""The credential-store key stays with the server and out of every child it does not need.

Each test puts the key in the environment of the process that starts a child, starts a
real child, and reads the environment that child received. ``MARKER`` travels along, so
a child that received nothing at all cannot pass for one that was kept clean.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from omnigent.inner.agent_env import clean_agent_env
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.os_env import create_os_environment
from omnigent.inner.terminal import terminal_pane_environment
from tests._helpers.credential_key import ENC_KEY_ENV_VAR, KEY_BYTES, encode_key

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the stub child is a sh script")

KEY = encode_key(KEY_BYTES)
MARKER = "OMNIGENT_TEST_MARKER"

# ``omnigent/__init__`` copies the older prefixes onto OMNIGENT_ in every process, so a
# child that receives one of these names ends up with the key under its current name.
KEY_NAMES = [
    f"{prefix}{secret}"
    for prefix in ("OMNIGENT_", "OMNIGENTS_", "OMNIAGENTS_")
    for secret in ("CREDENTIAL_ENC_KEY", "FORGEJO_CLIENT_SECRET", "GITHUB_APP_CLIENT_SECRET")
]


@pytest.fixture(params=KEY_NAMES)
def key_name(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """Export the key under one name, with a marker beside it."""
    for name in KEY_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(request.param, KEY)
    monkeypatch.setenv(MARKER, "present")
    return request.param


@pytest.fixture
def children(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Children:
    """Replace the Python interpreter that spawn code starts with a recording stub."""
    recorder = Children(tmp_path)
    monkeypatch.setattr(sys, "executable", str(recorder.stub))
    return recorder


class Children:
    """A stand-in interpreter that writes down its arguments and environment."""

    def __init__(self, root: Path) -> None:
        self.root = root / "children"
        self.root.mkdir()
        self.stub = root / "python-stub"
        self.stub.write_text(
            "#!/bin/sh\n"
            f'printf "%s\\n" "$*" > "{self.root}/$$.args"\n'
            f'env -0 > "{self.root}/$$.tmp"\n'
            f'mv "{self.root}/$$.tmp" "{self.root}/$$.env"\n'
            "exec sleep 2\n"
        )
        self.stub.chmod(0o755)

    def env_of(self, module: str) -> dict[str, str]:
        """Return the environment of the child whose arguments name *module*."""
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            for dump in self.root.glob("*.env"):
                if module in dump.with_suffix(".args").read_text():
                    return _parse_env(dump.read_text())
            time.sleep(0.02)
        raise AssertionError(f"no child was started for {module}")


def _parse_env(dump: str) -> dict[str, str]:
    """Parse ``env -0`` output."""
    return dict(entry.split("=", 1) for entry in dump.split("\0") if "=" in entry)


def _parse_lines(output: str) -> dict[str, str]:
    """Parse plain ``env`` output, for tools that only return text."""
    return dict(line.split("=", 1) for line in output.splitlines() if "=" in line)


def _received(env: dict[str, str]) -> dict[str, str]:
    """Run a real child with *env* and return what it saw."""
    return _parse_env(subprocess.check_output(["/usr/bin/env", "-0"], env=env, text=True))


def _assert_without_key(env: dict[str, str]) -> None:
    assert env.get(MARKER) == "present", "the child did not inherit the environment under test"
    assert [name for name, value in env.items() if name in KEY_NAMES or KEY in value] == []


# ── processes that start a runner ─────────────────────────────────────────


def test_omnigent_run_gives_the_key_to_the_server_and_not_to_the_runner(
    key_name: str, children: Children, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.chat import _start_local_server, _stop_server
    from omnigent.cli import _stop_cli_runner_process

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DATABRICKS_CONFIG_PROFILE", "unused")

    local = _start_local_server(tmp_path / "agent.yaml", 1, ephemeral=True)
    assert local.runner_proc is not None
    try:
        server_env = children.env_of("omnigent.cli server")
        runner_env = children.env_of("omnigent.runner._entry")
    finally:
        _stop_cli_runner_process(local.runner_proc)
        _stop_server(local.proc)

    assert server_env[key_name] == KEY
    _assert_without_key(runner_env)


def test_extra_env_cannot_give_the_runner_the_key(key_name: str, children: Children) -> None:
    from omnigent.cli import _start_cli_runner_process, _stop_cli_runner_process

    runner = _start_cli_runner_process(
        server_url="http://127.0.0.1:1", extra_env={key_name: KEY, "EXTRA": "kept"}
    )
    try:
        env = children.env_of("omnigent.runner._entry")
    finally:
        _stop_cli_runner_process(runner.proc)

    _assert_without_key(env)
    assert env["EXTRA"] == "kept"


@pytest.mark.parametrize("extra_env", [{}, {"EXTRA": "kept"}], ids=["inherit", "extra"])
@pytest.mark.parametrize("transport", ["tcp", "uds"])
def test_transport_runner_does_not_receive_the_key(
    key_name: str, children: Children, transport: str, extra_env: dict[str, str]
) -> None:
    from omnigent.runner.transports.tcp import RunnerTCPSubprocess
    from omnigent.runner.transports.uds import RunnerSubprocess

    kind = {"tcp": RunnerTCPSubprocess, "uds": RunnerSubprocess}[transport]
    runner = kind(app_factory_path="unused:app", startup_timeout_s=0.5, extra_env=extra_env)

    # The stub never listens, so start-up gives up once the child has been recorded.
    with contextlib.suppress(RuntimeError, TimeoutError), runner:
        pass

    env = children.env_of("uvicorn")
    _assert_without_key(env)
    assert extra_env.items() <= env.items()


_HOST_SCRIPT = """
import json, os, sys
from pathlib import Path
from omnigent.host import connect
from omnigent.host.git_worktree import _exec_git
from omnigent.host.runner_zygote import ZygoteManager, ZygoteUnavailable

out, stub = Path(sys.argv[1]), sys.argv[2]

def serve(*_args, **_kwargs):
    # git runs the hooks of the repository an agent works in.
    git = _exec_git(["-c", "alias.dump=!env -0", "dump"], cwd=str(out.parent), timeout=20)
    out.write_text(git.stdout)
    try:
        ZygoteManager(python_executable=stub).start()
    except ZygoteUnavailable:
        pass
    return False

connect._serve_host_until_exit = serve
connect.run_host_process(server_url="http://127.0.0.1:1")
"""


def test_host_process_drops_the_key_before_it_starts_helpers(
    key_name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers what the host starts with its own environment: git, zygote, probes, logins."""
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    recorder = Children(tmp_path)
    # The host waits for the zygote's answer; end at once instead of sleeping.
    recorder.stub.write_text(recorder.stub.read_text().replace("exec sleep 2\n", "exit 0\n"))
    dump = tmp_path / "git.env"

    done = subprocess.run(
        [sys.executable, "-c", _HOST_SCRIPT, str(dump), str(recorder.stub)],
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )

    assert dump.exists(), done.stderr
    _assert_without_key(_parse_env(dump.read_text()))
    _assert_without_key(recorder.env_of("omnigent.runner._zygote"))


def test_passthrough_cannot_carry_the_key_to_a_remote_host_or_its_runner(
    key_name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.cli import _build_host_daemon_env
    from omnigent.host.connect import RUNNER_ENV_PASSTHROUGH_ENV_VAR, _build_runner_env

    monkeypatch.setattr("omnigent.onboarding.provider_config.load_config", dict)
    monkeypatch.setenv(RUNNER_ENV_PASSTHROUGH_ENV_VAR, f"{key_name},{MARKER}")

    def runner_env(base: dict[str, str]) -> dict[str, str]:
        return _build_runner_env(
            base,
            server_url="https://example.com",
            runner_id="runner_x",
            binding_token="synthetic-binding-token",
            workspace="/tmp/workspace",
            parent_pid=1,
        )

    _assert_without_key(_received(_build_host_daemon_env(server_url="https://example.com")))
    _assert_without_key(_received(runner_env(dict(os.environ))))


def test_warm_pod_activation_does_not_pass_the_key_on(
    key_name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its environment starts the pod's prepare command and then the host."""
    from omnigent.host import warm_bootstrap

    monkeypatch.setattr(warm_bootstrap, "_pod_uid", lambda: "pod")
    activation = warm_bootstrap.Activation(
        version=1,
        pod_uid="pod",
        host_id="host",
        host_name="name",
        token="synthetic-host-token",
        server_url="https://example.com",
        prepare_command=("true",),
        generation="1",
    )

    _assert_without_key(_received(activation.environment()))


def test_local_host_daemon_and_its_server_keep_the_key(
    children: Children, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard: the local daemon starts the server, and the server cannot work without it."""
    from omnigent.cli import _build_host_daemon_env
    from omnigent.host.local_server import _spawn_local_server

    monkeypatch.setenv(ENC_KEY_ENV_VAR, KEY)
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    assert _received(_build_host_daemon_env(server_url=None))[ENC_KEY_ENV_VAR] == KEY

    spawned = _spawn_local_server(1, "")
    try:
        assert children.env_of("omnigent.cli server")[ENC_KEY_ENV_VAR] == KEY
    finally:
        spawned.proc.kill()
        spawned.proc.wait()


def test_runner_started_by_hand_drops_the_key(key_name: str) -> None:
    """``python -m omnigent.runner._entry`` from a shell that exports the key."""
    script = (
        "import asyncio, subprocess\n"
        "from omnigent.runner import _entry\n"
        "def run(coro):\n"
        "    coro.close()\n"
        "    subprocess.run(['/usr/bin/env', '-0'])\n"
        "asyncio.run = run\n"
        "_entry.main()\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=90, check=True
    )
    _assert_without_key(_parse_env(done.stdout))


# ── processes that start agents and helpers ───────────────────────────────


def _unsandboxed_shell(tmp_path: Path) -> dict[str, str]:
    os_env = create_os_environment(
        OSEnvSpec(type="caller_process", cwd=str(tmp_path), sandbox=OSEnvSandboxSpec(type="none"))
    )
    assert os_env is not None
    try:
        result = asyncio.run(os_env.shell("env"))
    finally:
        os_env.close()
    return _parse_lines(result["stdout"])


def _agent_with_the_key_passed_through(_tmp_path: Path) -> dict[str, str]:
    names = (*KEY_NAMES, MARKER)
    source = {**os.environ, "OMNIGENT_RUNNER_ENV_PASSTHROUGH": ",".join(names)}
    return _received(clean_agent_env(extra_allowed=names, source=source))


def _harness(_tmp_path: Path) -> dict[str, str]:
    from omnigent.runtime.harnesses.process_manager import _build_harness_spawn_env

    return _received(_build_harness_spawn_env({"HARNESS_X": "1"}))


def _terminal(_tmp_path: Path) -> dict[str, str]:
    return _received(terminal_pane_environment(inherit_env=True, env={}, env_unset=()))


def _client_side_bash(_tmp_path: Path) -> dict[str, str]:
    """The ``coding`` tool set runs the agent's commands inside the CLI process."""
    from omnigent.client_tools.coding import execute_tool

    return _parse_lines(execute_tool("Bash", {"command": "env"}))


def _client_side_grep(tmp_path: Path) -> dict[str, str]:
    from omnigent.client_tools.coding import execute_tool

    stub = tmp_path / "bin" / "rg"
    stub.parent.mkdir()
    stub.write_text("#!/bin/sh\nexec env\n")
    stub.chmod(0o755)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("PATH", f"{stub.parent}:{os.environ['PATH']}")
        return _parse_lines(execute_tool("Grep", {"pattern": "x", "path": str(tmp_path)}))


def _claude_model_probe(_tmp_path: Path) -> dict[str, str]:
    from omnigent.harnesses.claude_native.main import _claude_model_probe_invocation

    return _received(_claude_model_probe_invocation(None)[2])


@pytest.mark.parametrize(
    "child",
    [
        _unsandboxed_shell,
        _agent_with_the_key_passed_through,
        _harness,
        _terminal,
        _client_side_bash,
        _client_side_grep,
        _claude_model_probe,
    ],
)
def test_agent_side_child_does_not_receive_the_key(
    key_name: str, child: Callable[[Path], dict[str, str]], tmp_path: Path
) -> None:
    _assert_without_key(child(tmp_path))
