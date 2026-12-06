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
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

import omnigent.harnesses.antigravity_native.bridge as _mod
from omnigent.harnesses.antigravity_native.bridge import write_tmux_target

_IDLE_PANE = "> \n? for shortcuts"
_RUNNING_PANE = "● thinking…\n> \nesc to cancel"
_AUTO_IDLE_PANE = "> \n? for shortcuts                       auto · Gemini 4 Neon · high"
_PLAN_IDLE_PANE = "> \n? for shortcuts                       plan · Gemini 4 Neon · high"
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
# The menu footer's words far up in the transcript (the user pasted them, or an
# earlier menu scrolled away); the composer at the bottom is idle.
_TRANSCRIPT_MENTION_PANE = (
    "> what does '↑/↓ Navigate · enter Confirm' mean in agy?\n"
    + "".join(f"  answer line {i}\n" for i in range(12))
    + "> \n? for shortcuts"
)
_BOOTING_PANE = "loading..."
_AUTO_UNAVAILABLE_PANE = (
    "warning: --mode auto is not available for this account; continuing in the default mode.\n"
    + _IDLE_PANE
)
# Generic wording that names no ``--mode auto``, above a footer that shows auto.
_GENERIC_UNAVAILABLE_PANE = (
    "> is gpt-9 in my plan?\n  That model is not available for this account.\n" + _AUTO_IDLE_PANE
)
_AGY_LOG_AUTO_REFUSED = (
    "I1206 18:35:33.686501 1 manager.go:1848] SetCycleMode called: auto\n"
    "I1206 18:35:33.686555 1 manager.go:1854] auto mode is unavailable, falling back to default\n"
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


def _fake_tmux(
    monkeypatch: pytest.MonkeyPatch,
    pane: str,
    *,
    then: str | None = None,
    switch_when: Callable[[list[str]], bool] | None = None,
) -> list[list[str]]:
    """Answer tmux with a live session; record every call.

    The pane is *pane* until a call matching *switch_when* is made, then *then*:
    a menu that opens in the middle of a control's key sequence.
    """
    calls: list[list[str]] = []
    state = {"pane": pane}

    def _run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        del kwargs
        calls.append(list(cmd))
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=state["pane"], stderr="")
        if then is not None and switch_when is not None and switch_when(cmd):
            state["pane"] = then
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _run)
    return calls


def _sent_keys(calls: list[list[str]]) -> list[str]:
    return [call[-1] for call in calls if "send-keys" in call]


def _pastes(calls: list[list[str]]) -> list[list[str]]:
    return [c for c in calls if "load-buffer" in c or "paste-buffer" in c or "send-keys" in c]


def _bridge(tmp_path: Path) -> Path:
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/tmux.sock"), tmux_target="main")
    return bridge_dir


_CONTROLS = [
    pytest.param(
        lambda b, t: _mod.inject_model_command(b, model="gemini-4-neon", timeout_s=t), id="model"
    ),
    pytest.param(
        lambda b, t: _mod.inject_effort_command(b, effort="high", timeout_s=t), id="effort"
    ),
    pytest.param(
        lambda b, t: _mod.inject_permission_mode(b, mode="plan", timeout_s=t), id="permission-mode"
    ),
]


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


def test_menu_words_in_the_transcript_do_not_block_a_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None
) -> None:
    """Only the bottom rows (composer and menu) count, not text further up."""
    calls = _fake_tmux(monkeypatch, _TRANSCRIPT_MENTION_PANE)
    _mod.inject_model_command(_bridge(tmp_path), model="gemini-4-neon", timeout_s=0.2)
    assert _sent_keys(calls)[-1] == "Enter"


# --- 2. Never type into agy's approval menu ----------------------------------


@pytest.mark.parametrize("call", _CONTROLS)
def test_controls_refuse_an_open_approval_menu(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None, call
) -> None:
    """With agy's tool-approval menu up, no key is sent: any key would answer it."""
    calls = _fake_tmux(monkeypatch, _APPROVAL_PANE)
    with pytest.raises(RuntimeError, match="agy is waiting for a tool approval"):
        call(_bridge(tmp_path), 0.2)
    assert _sent_keys(calls) == []


@pytest.mark.parametrize("call", _CONTROLS)
def test_controls_refuse_while_a_turn_is_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None, call
) -> None:
    """A running turn is when approval menus open: no control types into it."""
    calls = _fake_tmux(monkeypatch, _RUNNING_PANE)
    with pytest.raises(RuntimeError, match="agy is running a turn"):
        call(_bridge(tmp_path), 0.2)
    assert _sent_keys(calls) == []


def test_slash_command_stops_before_enter_when_a_menu_opens_mid_sequence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None
) -> None:
    """A menu that opens after the text is typed must not get the Enter (Allow once)."""
    calls = _fake_tmux(
        monkeypatch, _IDLE_PANE, then=_APPROVAL_PANE, switch_when=lambda c: "-l" in c
    )
    with pytest.raises(RuntimeError, match="agy is waiting for a tool approval"):
        _mod.inject_model_command(_bridge(tmp_path), model="gemini-4-neon", timeout_s=0.2)
    assert "Enter" not in _sent_keys(calls)


def test_permission_cycle_stops_when_a_menu_opens_mid_cycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None
) -> None:
    """A menu that opens after one BTab gets no further key."""
    calls = _fake_tmux(
        monkeypatch, _IDLE_PANE, then=_APPROVAL_PANE, switch_when=lambda c: c[-1] == "BTab"
    )
    with pytest.raises(RuntimeError, match="agy is waiting for a tool approval"):
        _mod.inject_permission_mode(_bridge(tmp_path), mode="plan", timeout_s=0.2)
    assert _sent_keys(calls) == ["BTab"]


@pytest.mark.parametrize("call", _CONTROLS)
def test_controls_refuse_with_their_own_message_when_not_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None, call
) -> None:
    """No footer within the wait: refuse, saying so, not blaming an approval."""
    calls = _fake_tmux(monkeypatch, _BOOTING_PANE)
    with pytest.raises(RuntimeError, match="not ready") as err:
        call(_bridge(tmp_path), 0.05)
    assert not str(err.value).startswith(_mod.AGY_APPROVAL_PENDING)
    assert _sent_keys(calls) == []


def test_message_delivery_refuses_an_open_approval_menu(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None
) -> None:
    """A web message is not pasted into the approval menu (it would answer it)."""
    calls = _fake_tmux(monkeypatch, _APPROVAL_PANE)
    with pytest.raises(RuntimeError, match="agy is waiting for a tool approval"):
        _mod.inject_user_message_via_tui(_bridge(tmp_path), content="hello there", timeout_s=0.2)
    assert _pastes(calls) == []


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


def _check_auto(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    pane: str,
    args: tuple[str, ...] = ("--mode", "auto"),
    agy_log: str | None = None,
) -> tuple[str | None, list[str]]:
    from omnigent.runner.native import orchestration

    log_dir = tmp_path / "bridge"
    log_dir.mkdir(exist_ok=True)
    if agy_log is not None:
        (log_dir / "agy-0123abcd.log").write_text(agy_log, encoding="utf-8")
    _fake_tmux(monkeypatch, pane)
    server = _RecordingServer()
    effective = asyncio.run(
        orchestration._notice_if_agy_auto_mode_unavailable(
            session_id="sess-1",
            server_client=server,  # type: ignore[arg-type]
            terminal_launch_args=args,
            tmux_socket="/tmp/tmux.sock",
            tmux_target="main",
            log_dir=log_dir,
            timeout_s=0.2,
        )
    )
    return effective, _notice_messages(server)


_NOTICE = (
    "agy auto mode is unavailable for this account; running in default mode, "
    "so tools ask for approval"
)


@pytest.mark.parametrize(
    ("pane", "agy_log"),
    [(_IDLE_PANE, _AGY_LOG_AUTO_REFUSED), (_AUTO_UNAVAILABLE_PANE, None)],
    ids=["agy-log", "pane-warning"],
)
def test_auto_mode_refusal_is_noticed_and_reported_as_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _fast: None, pane: str, agy_log: str | None
) -> None:
    """agy's own ``--mode auto`` refusal yields the notice and the default mode."""
    effective, notices = _check_auto(monkeypatch, tmp_path, pane=pane, agy_log=agy_log)
    assert effective == "default"
    assert notices == [_NOTICE]


@pytest.mark.parametrize(
    ("args", "pane"),
    [
        (("--mode", "auto"), _AUTO_IDLE_PANE),
        (("--mode", "auto"), _GENERIC_UNAVAILABLE_PANE),
        (("--mode", "auto"), _PLAN_IDLE_PANE),
        (("--mode", "auto"), _IDLE_PANE),
        (("--mode", "plan"), _IDLE_PANE),
        ((), _IDLE_PANE),
    ],
    ids=[
        "auto-honoured",
        "generic-wording-is-not-the-auto-warning",
        "user-moved-to-plan",
        "footer-without-marker-is-no-evidence",
        "not-auto",
        "no-mode",
    ],
)
def test_no_auto_notice_without_agys_explicit_refusal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _fast: None, args: tuple[str, ...], pane: str
) -> None:
    """Only agy's explicit ``--mode auto`` refusal is noticed."""
    effective, notices = _check_auto(monkeypatch, tmp_path, pane=pane, args=args)
    assert notices == []
    assert effective != "default"


def test_a_relaunch_cancels_the_previous_auto_mode_check() -> None:
    """The check lives with the terminal: a recreate or forwarder cancel stops it."""
    from omnigent.runner.native import orchestration

    async def _scenario() -> tuple[bool, bool]:
        first = asyncio.create_task(asyncio.sleep(60))
        orchestration._track_agy_auto_mode_task("sess-1", first)
        second = asyncio.create_task(asyncio.sleep(60))
        orchestration._track_agy_auto_mode_task("sess-1", second)
        await asyncio.sleep(0)
        await orchestration._cancel_auto_forwarder_task("sess-1")
        await asyncio.sleep(0)
        return first.cancelled(), second.cancelled()

    assert asyncio.run(_scenario()) == (True, True)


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
