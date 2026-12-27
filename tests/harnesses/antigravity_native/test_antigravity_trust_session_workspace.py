"""The host's opt-in to trust each session's own folder, so that agy does not ask.

agy trusts only the exact path it is started in: a trusted parent folder does not cover
the folders and worktrees below it, so no single entry in agy's settings does.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.cli import _build_host_daemon_env
from omnigent.harnesses.antigravity_native import bridge
from omnigent.harnesses.antigravity_native import main as agy_main
from omnigent.host.connect import _build_runner_env
from tests.runner.test_app_sessions_native_terminals_runtime import _run_antigravity_auto_create

_SETTING = "OMNIGENT_ANTIGRAVITY_TRUST_SESSION_WORKSPACE"
_ALREADY_TRUSTED = "/somewhere/already-trusted"
_AGY_CONVERSATION = "7f0f3f0e-6f0a-4c56-9a53-0d5b8e2b1c11"


@pytest.fixture
def user_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The user's own agy settings, under a home and a bridge root of this test."""
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "antigravity-native")
    monkeypatch.delenv(_SETTING, raising=False)
    home = tmp_path / "real-home"
    settings = home / ".gemini" / "antigravity-cli" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"trustedWorkspaces": [_ALREADY_TRUSTED]}), encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: home))
    return settings


def _trusted(bridge_id: str) -> list[str]:
    """Return the folders agy trusts in the session, from the settings it reads."""
    gemini_dir = bridge.agy_gemini_dir(bridge.bridge_dir_for_bridge_id(bridge_id))
    settings = gemini_dir / "antigravity-cli" / "settings.json"
    return json.loads(settings.read_text(encoding="utf-8"))["trustedWorkspaces"]


def _make_workspace(root: Path, kind: str) -> Path:
    """Create the folder a session is opened in, below a parent that is not trusted."""
    folder = root / "projects" / "repo"
    folder.mkdir(parents=True)
    if kind == "symlink":
        link = root / "link-to-repo"
        link.symlink_to(folder, target_is_directory=True)
        return link
    if kind == "worktree":
        worktree = root / "projects" / "repo-worktrees" / "feature"
        git = ["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        for args in (
            ["init", "-q"],
            ["commit", "-q", "--allow-empty", "-m", "first"],
            ["worktree", "add", "-q", str(worktree)],
        ):
            subprocess.run([*git, *args], check=True, capture_output=True)
        return worktree
    return folder


async def _launch_on_the_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    session_id: str,
    workspace: Path,
    *,
    resume: bool = False,
) -> None:
    """Launch agy for a session the way the runner does on a host."""
    snapshot: dict[str, Any] = {"workspace": str(workspace)}
    if resume:
        snapshot["external_session_id"] = _AGY_CONVERSATION

    def _agy_runs_in_the_workspace(spec: Any) -> None:
        assert spec.os_env.cwd == str(workspace.resolve())

    await _run_antigravity_auto_create(
        tmp_path,
        monkeypatch,
        session_id=session_id,
        snapshot=snapshot,
        candidate_ports=[61000],
        during_cold_start=_agy_runs_in_the_workspace,
    )


@pytest.mark.parametrize("value", ["1", " True ", "yes"])
@pytest.mark.parametrize("kind", ["folder", "worktree", "symlink"])
async def test_a_host_launch_trusts_the_folder_agy_is_started_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, user_settings: Path, kind: str, value: str
) -> None:
    before = user_settings.read_bytes()
    workspace = _make_workspace(tmp_path, kind)
    monkeypatch.setenv(_SETTING, value)

    await _launch_on_the_host(tmp_path, monkeypatch, "session-on", workspace)

    # Only that folder is added: neither its parent nor the repository of a worktree.
    assert _trusted("session-on") == [_ALREADY_TRUSTED, str(workspace.resolve())]
    assert user_settings.read_bytes() == before
    assert not bridge.host_trust_record_path().exists()


async def test_a_resumed_session_trusts_its_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, user_settings: Path
) -> None:
    """The session began before the setting was on, so its settings exist without the trust."""
    workspace = _make_workspace(tmp_path, "folder")
    await _launch_on_the_host(tmp_path, monkeypatch, "session-resumed", workspace)
    assert _trusted("session-resumed") == [_ALREADY_TRUSTED]
    monkeypatch.setenv(_SETTING, "1")

    for _ in range(2):  # a second resume adds nothing twice
        await _launch_on_the_host(tmp_path, monkeypatch, "session-resumed", workspace, resume=True)

    assert _trusted("session-resumed") == [_ALREADY_TRUSTED, str(workspace.resolve())]
    assert not bridge.host_trust_record_path().exists()


async def test_a_new_session_asks_again_once_the_setting_is_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, user_settings: Path
) -> None:
    workspace = _make_workspace(tmp_path, "folder")
    monkeypatch.setenv(_SETTING, "1")
    await _launch_on_the_host(tmp_path, monkeypatch, "session-on", workspace)
    assert str(workspace.resolve()) in _trusted("session-on")
    monkeypatch.delenv(_SETTING)

    await _launch_on_the_host(tmp_path, monkeypatch, "session-off", workspace)

    assert _trusted("session-off") == [_ALREADY_TRUSTED]


@pytest.mark.parametrize("value", [None, "", "0", "false"])
async def test_without_the_setting_nothing_is_added(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, user_settings: Path, value: str | None
) -> None:
    before = user_settings.read_bytes()
    if value is not None:
        monkeypatch.setenv(_SETTING, value)

    await _launch_on_the_host(
        tmp_path, monkeypatch, "session-off", _make_workspace(tmp_path, "folder")
    )

    assert _trusted("session-off") == [_ALREADY_TRUSTED]
    assert user_settings.read_bytes() == before
    assert not bridge.host_trust_record_path().exists()


@pytest.mark.parametrize("enabled", [True, False], ids=["on", "off"])
async def test_a_launch_by_the_cli_follows_the_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, user_settings: Path, enabled: bool
) -> None:
    """``omni agy`` starts the terminal itself when the runner has none."""
    monkeypatch.setattr(  # the unit CI job has no agy
        "omnigent.harnesses.antigravity_native.launch.agy_binary_path", lambda: "agy"
    )
    monkeypatch.chdir(_make_workspace(tmp_path, "symlink"))
    if enabled:
        monkeypatch.setenv(_SETTING, "1")
    started_in: list[str] = []

    def _server(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={})
        started_in.append(json.loads(request.content)["spec"]["cwd"])
        return httpx.Response(200, json={"id": "terminal_antigravity_main", "metadata": {}})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_server), base_url="http://test"
    ) as client:
        await agy_main._launch_and_record(
            client,
            session_id="conv_abc123",
            bridge_id="session-cli",
            conversation_id="agy_conv_placeholder",
            resume=False,
            antigravity_args=(),
            command="agy",
            model=None,
            startup_progress=None,
        )

    assert _trusted("session-cli") == [_ALREADY_TRUSTED, *(started_in if enabled else [])]
    assert not bridge.host_trust_record_path().exists()


@pytest.mark.parametrize("server_url", [None, "https://omnigent.example"], ids=["local", "remote"])
def test_the_setting_reaches_the_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server_url: str | None
) -> None:
    """The runner starts agy, behind the daemon's and its own environment filter."""
    monkeypatch.setenv(_SETTING, "1")
    daemon_env = _build_host_daemon_env(server_url=server_url)
    runner_env = _build_runner_env(
        daemon_env,
        server_url="https://omnigent.example",
        runner_id="runner-test",
        binding_token="binding-token",
        workspace=str(tmp_path),
        parent_pid=123,
    )
    assert (daemon_env.get(_SETTING), runner_env.get(_SETTING)) == ("1", "1")
