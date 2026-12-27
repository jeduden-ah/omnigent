"""The host's opt-in to trust a session's folder: setting -> daemon -> runner -> real agy.

Needs agy and tmux, but no credentials and no model: no prompt is sent::

    OMNIGENT_E2E_ANTIGRAVITY=mock uv run --no-sync pytest --ui-skip-build -v \
        tests/e2e_ui/shells/test_antigravity_trust_session_workspace.py
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import httpx
import psutil
import pytest

from omnigent.harnesses.antigravity_native.bridge import (
    _AGY_IDLE_MARKER,
    _AGY_TRUST_PROMPT_MARKER,
    bridge_dir_for_bridge_id,
    read_tmux_info,
)
from tests._helpers.native_session import create_native_session
from tests.e2e_ui.shells.test_antigravity_gateway_setup import _wait

pytestmark = [
    pytest.mark.posix_only,
    pytest.mark.skipif(
        os.environ.get("OMNIGENT_E2E_ANTIGRAVITY") != "mock",
        reason="set OMNIGENT_E2E_ANTIGRAVITY=mock; requires agy and tmux",
    ),
    pytest.mark.timeout(240),
]
_ROOT = Path(__file__).resolve().parents[3]
_SETTING = "OMNIGENT_ANTIGRAVITY_TRUST_SESSION_WORKSPACE"


@contextlib.contextmanager
def _host(directory: Path, settings: dict[str, str]) -> Iterator[httpx.Client]:
    """Run a background host with its own home, server and data, and yield its client."""
    home = directory / "home"
    home.mkdir()
    kept = {"PATH", "USER", "SHELL", "TMPDIR", "LANG"}
    env = {key: value for key, value in os.environ.items() if key in kept} | {
        "HOME": str(home),
        "PYTHONPATH": str(_ROOT),
        "OMNIGENT_CONFIG_HOME": str(directory / "config"),
        "OMNIGENT_DATA_DIR": str(directory / "data"),
        "OMNIGENT_DISABLE_KEYRING": "1",
        "OMNIGENT_AUTH_PROVIDER": "header",
        "OMNIGENT_LOCAL_SINGLE_USER": "1",
        "OMNIGENT_DISABLE_CATALOG_LOOKUP": "1",
        "OMNIGENT_RUNNER_ENV_PASSTHROUGH": "AGY_CLI_DISABLE_AUTO_UPDATE",
        "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
        # agy must not find the developer's own login in the desktop keyring.
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent",
        "GEMINI_API_KEY": "mock-gemini-key",
        "GOOGLE_GEMINI_BASE_URL": "http://127.0.0.1:9/",
        "NO_PROXY": "127.0.0.1,localhost",
        **settings,
    }

    def omni(*args: str) -> subprocess.CompletedProcess[str]:
        command = [sys.executable, "-m", "omnigent", *args]
        return subprocess.run(
            command, env=env, cwd=directory, capture_output=True, text=True, timeout=90
        )

    processes: list[psutil.Process] = []
    try:
        started = omni("host", "--background", "--non-interactive")
        assert started.returncode == 0, started.stdout + started.stderr
        pidfile = directory / "data" / "local_server.pid"
        _wait(pidfile.exists, "the daemon did not start its server")
        pid, port = pidfile.read_text().splitlines()[:2]
        processes.append(psutil.Process(int(pid)))
        for record in (directory / "data" / "daemons").glob("*.json"):
            processes.append(psutil.Process(json.loads(record.read_text())["pid"]))
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=15) as client:
            yield client
    finally:
        with contextlib.suppress(subprocess.TimeoutExpired):
            omni("host", "stop", "--all", "--force")
        for process in processes:
            with contextlib.suppress(psutil.NoSuchProcess):
                family = [*process.children(recursive=True), process]
                for member in family:
                    with contextlib.suppress(psutil.NoSuchProcess):
                        member.terminate()
                for member in psutil.wait_procs(family, timeout=5)[1]:
                    with contextlib.suppress(psutil.NoSuchProcess):
                        member.kill()


def _workspaces(directory: Path) -> dict[str, Path]:
    """Return a plain folder, a git worktree and a symlink, below one parent."""
    projects = directory / "projects"
    folder, worktree = projects / "repo", projects / "repo-worktrees" / "feature"
    folder.mkdir(parents=True)
    git = ["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    for args in (
        ["init", "-q"],
        ["commit", "-q", "--allow-empty", "-m", "first"],
        ["worktree", "add", "-q", str(worktree)],
    ):
        subprocess.run([*git, *args], check=True, capture_output=True)
    target = projects / "target"
    target.mkdir()
    link = projects / "link"
    link.symlink_to(target, target_is_directory=True)
    return {"folder": folder, "worktree": worktree, "symlink": link}


@pytest.mark.parametrize("enabled", [True, False], ids=["on", "off"])
def test_agy_asks_for_folder_trust_only_without_the_setting(tmp_path: Path, enabled: bool) -> None:
    """With it, agy shows its input box at once, in a worktree and behind a symlink too."""
    assert shutil.which("agy") and shutil.which("tmux"), "install agy and tmux"
    workspaces = _workspaces(tmp_path)
    sessions: dict[str, str] = {}

    def screen(session_id: str) -> str:
        # The bridge of a session of this host, whose data directory is not this process's.
        name = bridge_dir_for_bridge_id(session_id).name
        info = read_tmux_info(tmp_path / "data" / "antigravity-native" / name)
        if info is None:
            return ""
        return subprocess.run(
            ["tmux", "-S", info["socket_path"], "capture-pane", "-p", "-t", info["tmux_target"]],
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout

    def first_screens() -> dict[str, str] | None:
        """Return what each agy shows first, once every one shows a question or its input box."""
        shown = {}
        for kind, session_id in sessions.items():
            text = screen(session_id)
            if _AGY_TRUST_PROMPT_MARKER in text:
                shown[kind] = "asks for trust"
            elif _AGY_IDLE_MARKER in text:
                shown[kind] = "input box"
        return shown if len(shown) == len(sessions) else None

    with _host(tmp_path, {_SETTING: "1"} if enabled else {}) as client:

        def online_host() -> str | None:
            with contextlib.suppress(httpx.HTTPError):
                response = client.get("/v1/hosts")
                if response.status_code == 200:
                    for host in response.json()["hosts"]:
                        if host["status"] == "online":
                            return host["host_id"]
            return None

        host_id = _wait(online_host, "the host did not connect")
        try:
            for kind, workspace in workspaces.items():
                created = create_native_session(
                    client,
                    str(client.base_url).rstrip("/"),
                    harness="antigravity",
                    metadata={"host_id": host_id, "workspace": str(workspace)},
                )
                sessions[kind] = created["session_id"]
            shown = _wait(first_screens, "agy showed neither its input box nor a question", 120)
        finally:
            for session_id in sessions.values():
                with contextlib.suppress(httpx.HTTPError):
                    client.delete(f"/v1/sessions/{session_id}")

    assert shown == dict.fromkeys(workspaces, "input box" if enabled else "asks for trust")
    assert not (tmp_path / "home" / ".gemini" / "antigravity-cli" / "settings.json").exists()
    assert not list((tmp_path / "data").rglob("trusted_workspaces.json"))
