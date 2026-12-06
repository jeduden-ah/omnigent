"""agy TUI controls: slash commands, permission-mode cycling and the auto-mode fallback.

Three production faults on a host-spawned agy 1.5.25 session:

* ``/model`` and ``/effort`` raised ``NameError`` (``_TMUX_TYPE_SETTLE_S`` was never
  defined) after typing the command but before Enter, so every switch failed.
* A switch typed into agy's open tool-approval menu: the keys answered the menu
  ``approved=false`` and cancelled the user's turn.
* ``--mode auto`` is unavailable on some agy accounts (Gemini API key); agy falls
  back to its default mode without telling the user, so every tool asks.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

import omnigent.harnesses.antigravity_native.bridge as _mod
from omnigent.harnesses.antigravity_native.bridge import write_tmux_target

_IDLE_PANE = "> \n? for shortcuts"
_AUTO_IDLE_PANE = "> \n? for shortcuts                       auto · Gemini 4 Neon · high"
# agy's tool-approval menu: a numbered selection with the menu footer. The idle
# footer is left in on purpose: the menu check must win even if it is visible.
_APPROVAL_PANE = (
    "● Bash(uname -a; free -h; nvidia-smi)\n"
    "> 1. Allow once\n"
    "  2. Always allow\n"
    "  3. Deny\n"
    "  ↑/↓ Navigate · enter Confirm\n"
    "? for shortcuts"
)
_BOOTING_PANE = "loading..."
_AUTO_UNAVAILABLE_PANE = (
    "warning: --mode auto is not available for this account; continuing in the default mode.\n"
    + _IDLE_PANE
)


@pytest.fixture
def _fast(monkeypatch: pytest.MonkeyPatch) -> None:
    """No real sleeping.

    ``time.sleep`` is stubbed rather than the settle constant patched: setting a
    missing ``_TMUX_TYPE_SETTLE_S`` here would define it and hide the very
    ``NameError`` production hit.
    """
    monkeypatch.setattr(_mod, "_TMUX_POLL_INTERVAL_S", 0.001)
    monkeypatch.setattr(_mod.time, "sleep", lambda _s: None)


def _fake_tmux(monkeypatch: pytest.MonkeyPatch, pane: str) -> list[list[str]]:
    """Answer tmux with a live session and a fixed pane; record every call."""
    calls: list[list[str]] = []

    def _run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        del kwargs
        calls.append(list(cmd))
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=pane, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _run)
    return calls


def _sent_keys(calls: list[list[str]]) -> list[str]:
    return [call[-1] for call in calls if "send-keys" in call]


def _bridge(tmp_path: Path) -> Path:
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/tmux.sock"), tmux_target="main")
    return bridge_dir


# --- 1. /model and /effort reach Enter --------------------------------------


@pytest.mark.parametrize(
    ("call", "typed"),
    [
        (
            lambda b: _mod.inject_model_command(b, model="gemini-4-neon", timeout_s=0.2),
            "/model gemini-4-neon",
        ),
        (lambda b: _mod.inject_effort_command(b, effort="high", timeout_s=0.2), "/effort high"),
    ],
    ids=["model", "effort"],
)
def test_slash_commands_clear_type_and_submit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None, call, typed: str
) -> None:
    """The draft is cleared, the command typed literally, then Enter submits it."""
    calls = _fake_tmux(monkeypatch, _IDLE_PANE)
    call(_bridge(tmp_path))
    assert _sent_keys(calls) == ["C-a", "C-k", typed, "Enter"]


def test_slash_command_settle_is_defined() -> None:
    """The settle the command waits between typing and Enter exists at import."""
    assert isinstance(getattr(_mod, "_TMUX_TYPE_SETTLE_S", None), float)


# --- 2. Never type into agy's approval menu ----------------------------------


@pytest.mark.parametrize(
    "call",
    [
        lambda b: _mod.inject_model_command(b, model="gemini-4-neon", timeout_s=0.2),
        lambda b: _mod.inject_effort_command(b, effort="high", timeout_s=0.2),
        lambda b: _mod.inject_permission_mode(b, mode="plan", timeout_s=0.2),
    ],
    ids=["model", "effort", "permission-mode"],
)
def test_controls_refuse_an_open_approval_menu(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None, call
) -> None:
    """With agy's tool-approval menu up, no key is sent: any key would answer it."""
    calls = _fake_tmux(monkeypatch, _APPROVAL_PANE)
    with pytest.raises(RuntimeError, match="agy is waiting for a tool approval"):
        call(_bridge(tmp_path))
    assert _sent_keys(calls) == []


@pytest.mark.parametrize(
    "call",
    [
        lambda b: _mod.inject_model_command(b, model="gemini-4-neon", timeout_s=0.05),
        lambda b: _mod.inject_effort_command(b, effort="high", timeout_s=0.05),
        lambda b: _mod.inject_permission_mode(b, mode="plan", timeout_s=0.05),
    ],
    ids=["model", "effort", "permission-mode"],
)
def test_controls_refuse_when_the_prompt_never_becomes_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None, call
) -> None:
    """No footer within the wait: refuse rather than type into an unknown screen."""
    calls = _fake_tmux(monkeypatch, _BOOTING_PANE)
    with pytest.raises(RuntimeError, match="agy is waiting for a tool approval"):
        call(_bridge(tmp_path))
    assert _sent_keys(calls) == []


# --- 3. agy's auto mode falling back is surfaced, never escalated ------------


class _RecordingServer:
    """The runner's server client: records the session events it is sent."""

    def __init__(self) -> None:
        self.posts: list[tuple[str, dict[str, object]]] = []

    async def post(self, url: str, *, json: dict[str, object], timeout: float) -> SimpleNamespace:
        del timeout
        self.posts.append((url, json))
        return SimpleNamespace(raise_for_status=lambda: None)


def _notice_messages(server: _RecordingServer) -> list[str]:
    return [
        str(body["data"]["item_data"]["message"])  # type: ignore[index]
        for _, body in server.posts
        if body.get("type") == "external_conversation_item"
    ]


@pytest.mark.parametrize("pane", [_IDLE_PANE, _AUTO_UNAVAILABLE_PANE], ids=["footer", "warning"])
def test_auto_mode_fallback_is_noticed_and_reported_as_default(
    monkeypatch: pytest.MonkeyPatch, _fast: None, pane: str
) -> None:
    """``--mode auto`` that agy refuses yields the notice and the default mode."""
    from omnigent.runner.native import orchestration

    _fake_tmux(monkeypatch, pane)
    server = _RecordingServer()
    effective = asyncio.run(
        orchestration._notice_if_agy_auto_mode_unavailable(
            session_id="sess-1",
            server_client=server,  # type: ignore[arg-type]
            terminal_launch_args=("--mode", "auto"),
            tmux_socket="/tmp/tmux.sock",
            tmux_target="main",
            timeout_s=0.2,
        )
    )
    assert effective == "default"
    assert _notice_messages(server) == [
        "agy auto mode is unavailable for this account; running in default mode, "
        "so tools ask for approval"
    ]


@pytest.mark.parametrize(
    ("args", "pane"),
    [
        (("--mode", "auto"), _AUTO_IDLE_PANE),
        (("--mode", "plan"), _IDLE_PANE),
        ((), _IDLE_PANE),
    ],
    ids=["auto-honoured", "not-auto", "no-mode"],
)
def test_no_auto_notice_when_agy_runs_what_was_asked(
    monkeypatch: pytest.MonkeyPatch, _fast: None, args: tuple[str, ...], pane: str
) -> None:
    """Only a refused auto mode is noticed."""
    from omnigent.runner.native import orchestration

    _fake_tmux(monkeypatch, pane)
    server = _RecordingServer()
    asyncio.run(
        orchestration._notice_if_agy_auto_mode_unavailable(
            session_id="sess-1",
            server_client=server,  # type: ignore[arg-type]
            terminal_launch_args=args,
            tmux_socket="/tmp/tmux.sock",
            tmux_target="main",
            timeout_s=0.2,
        )
    )
    assert _notice_messages(server) == []


def test_auto_mode_never_escalates_to_skip_permissions() -> None:
    """Asking for auto launches ``--mode auto``, never the all-or-nothing bypass."""
    from omnigent.harnesses.antigravity_native.launch import build_agy_launch

    argv, _ = build_agy_launch(
        conversation_id=None,
        model=None,
        effort=None,
        resume=False,
        permission_mode=None,
        headless=False,
        extra_args=("--mode", "auto"),
        log_dir=None,
    )
    assert "--dangerously-skip-permissions" not in argv
    assert argv[argv.index("--mode") + 1] == "auto"
