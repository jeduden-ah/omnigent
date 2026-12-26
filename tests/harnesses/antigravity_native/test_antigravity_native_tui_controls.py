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
from typing import Any

import pytest

import omnigent.harnesses.antigravity_native.bridge as _mod
from omnigent.harnesses.antigravity_native.bridge import write_tmux_target

_IDLE_PANE = "> \n? for shortcuts"
_RUNNING_PANE = "● thinking…\n> \nesc to cancel"
_AUTO_IDLE_PANE = "> \n? for shortcuts                       auto · Gemini 4 Neon · high"
_PLAN_IDLE_PANE = "> \n? for shortcuts                       plan · Gemini 4 Neon · high"
# agy 1.5.25's tool-approval menu, captured verbatim (183x50 pane, Gemini API key,
# default mode), blank rows included: one sits between "4. No, cancel" and the
# footer. The ACTIVE footer row "esc to cancel ... · low" shows under the menu.
_CAPTURE_FILE = (
    Path(__file__).parents[2] / "fixtures" / "antigravity" / "approval_menu_1.5.25_183x50.txt"
)
_APPROVAL_PANE = _CAPTURE_FILE.read_text(encoding="utf-8")
_APPROVAL_FOOTER = "  ↑/↓ Navigate · tab Amend · ctrl+g edit/expand command"
_APPROVAL_STATUS = "esc to cancel" + " " * 150 + "Gemini 3.1 Pro · low"
_CAPTURED_ROWS = (
    "> 1. Yes, run command\n"
    "  2. Yes, and always allow in this conversation for commands that start with 'uname'\n"
    "  3. Yes, and always allow for commands that start with 'uname' (Persist to settings.json)\n"
    "  4. No, cancel\n"
)


def _approval_menu(
    rows: str = _CAPTURED_ROWS, *, width: int = 183, status: str | None = None
) -> str:
    """The verbatim capture with its rows, rule width or status row swapped out."""
    assert _CAPTURED_ROWS in _APPROVAL_PANE and _APPROVAL_STATUS in _APPROVAL_PANE, (
        "capture changed"
    )
    pane = _APPROVAL_PANE.replace(_CAPTURED_ROWS, rows).replace("─" * 183, "─" * width)
    if status is not None:
        pane = pane.replace(_APPROVAL_STATUS + "\n", status + "\n" if status else "")
    return pane


# The same menu in an 80-column pane: rows 2 and 3 wrap onto unnumbered lines.
_APPROVAL_PANE_80 = _approval_menu(
    "> 1. Yes, run command\n"
    "  2. Yes, and always allow in this conversation for commands that start with\n"
    "     'uname'\n"
    "  3. Yes, and always allow for commands that start with 'uname' (Persist to\n"
    "     settings.json)\n"
    "  4. No, cancel\n",
    width=80,
    status="esc to cancel" + " " * 47 + "Gemini 3.1 Pro · low",
)
# A 60-column pane: "(Persist to" lands on row 3's continuation line.
_APPROVAL_PANE_60 = _approval_menu(
    "> 1. Yes, run command\n"
    "  2. Yes, and always allow in this conversation for\n"
    "     commands that start with 'uname'\n"
    "  3. Yes, and always allow for commands that start with\n"
    "     'uname' (Persist to settings.json)\n"
    "  4. No, cancel\n",
    width=60,
    status="esc to cancel" + " " * 27 + "Gemini 3.1 Pro · low",
)
# A prompt with no persist pattern offers only the plain rows.
_APPROVAL_PANE_PLAIN = _approval_menu("> 1. Yes, run command\n  2. No, cancel\n")
# The menu footer's words far up in the transcript (the user pasted them, or an
# earlier menu scrolled away); the composer at the bottom is idle.
_TRANSCRIPT_MENTION_PANE = (
    "> what does '↑/↓ Navigate · enter Confirm' mean in agy?\n"
    + "".join(f"  answer line {i}\n" for i in range(12))
    + "> \n? for shortcuts"
)
# The footer's words quoted 1-3 rows above the composer, with nothing between.
_QUOTED_FOOTER_PANE = (
    "> why does agy show '↑/↓ Navigate · enter Confirm' sometimes?\n"
    "  ↑/↓ Navigate · enter Confirm is the footer of its selection menus.\n"
    "> \n? for shortcuts"
)
# The menu with its status row gone: no idle or active footer at all.
_MENU_ONLY_PANE = _approval_menu("> 1. Yes, run command\n  2. No, cancel\n", status="")
# A menu over a status row showing where the Shift+Tab cycle left agy.
_APPROVAL_OVER_ACCEPT_EDITS_PANE = _approval_menu(
    "> 1. Yes, run command\n  2. No, cancel\n",
    status="esc to cancel" + " " * 120 + "accept-edits · Gemini 3.1 Pro · low",
)
# The trust and onboarding menus' footer, inside a bordered box.
_BORDERED_MENU_PANE = (
    "Do you trust the contents of this project?\n"
    "│ > Yes, I trust this folder │\n"
    "│   No, exit                 │\n"
    "│ ↑/↓ Navigate · enter Confirm │\n"
    "Gemini 3.1 Pro · low"
)
# Transcript rows that merely START with Yes/No words, and a numbered "Yes" row in
# the transcript above a menu that has no plain Yes row.
_YES_NO_WORDS_PANE = "  Yesterday it worked.\n  Nothing changed since.\n> \n? for shortcuts"
_TRANSCRIPT_YES_ABOVE_MENU_PANE = (
    "  9. Yes, run command\n"
    "Run this command?\n"
    "> 1. No, cancel\n" + _APPROVAL_FOOTER + "\n" + _APPROVAL_STATUS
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
    switch_after_captures: int | None = None,
) -> list[list[str]]:
    """Answer tmux with a live session; record every call.

    The pane is *pane* until a call matching *switch_when* is made, then *then*:
    a menu that opens in the middle of a control's key sequence.
    """
    calls: list[list[str]] = []
    state: dict[str, Any] = {"pane": pane}

    def _run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        del kwargs
        calls.append(list(cmd))
        if "capture-pane" in cmd:
            captured = state["pane"]
            state["captures"] = state.get("captures", 0) + 1
            if then is not None and switch_after_captures == state["captures"]:
                state["pane"] = then
            return SimpleNamespace(returncode=0, stdout=captured, stderr="")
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
def test_slash_commands_type_and_submit_without_clearing_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None, call, typed: str
) -> None:
    """Into an empty box: the command typed literally, then Enter, and no clearing keys."""
    calls = _fake_tmux(monkeypatch, _IDLE_PANE)
    call(_bridge(tmp_path))
    assert _sent_keys(calls) == [typed, "Enter"]


def test_slash_command_settle_is_defined() -> None:
    """The settle the command waits between typing and Enter exists at import."""
    assert isinstance(getattr(_mod, "_TMUX_TYPE_SETTLE_S", None), float)


@pytest.mark.parametrize(
    "pane", [_TRANSCRIPT_MENTION_PANE, _QUOTED_FOOTER_PANE], ids=["far", "near"]
)
def test_menu_words_in_the_transcript_do_not_block_a_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None, pane: str
) -> None:
    """Only agy's menu footer ROW counts, never the words quoted in the transcript."""
    calls = _fake_tmux(monkeypatch, pane)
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


def test_controls_wait_out_a_running_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None
) -> None:
    """A turn that ends within the wait is not a refusal: the switch then runs."""
    calls = _fake_tmux(monkeypatch, _RUNNING_PANE, then=_IDLE_PANE, switch_after_captures=3)
    _mod.inject_model_command(_bridge(tmp_path), model="gemini-4-neon", timeout_s=0.5)
    assert _sent_keys(calls) == ["/model gemini-4-neon", "Enter"]


def test_slash_command_stops_before_enter_when_a_menu_opens_mid_sequence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None
) -> None:
    """A menu that opens after the text is typed must not get the Enter (Allow once)."""
    calls = _fake_tmux(
        monkeypatch, _IDLE_PANE, then=_APPROVAL_PANE, switch_when=lambda c: "-l" in c
    )
    with pytest.raises(RuntimeError, match="agy is waiting for a tool approval") as err:
        _mod.inject_model_command(_bridge(tmp_path), model="gemini-4-neon", timeout_s=0.2)
    assert "Enter" not in _sent_keys(calls)
    assert "typed text may have reached the menu" in str(err.value)


def test_permission_cycle_stops_when_a_menu_opens_mid_cycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None
) -> None:
    """A menu that opens after one BTab gets no further key."""
    calls = _fake_tmux(
        monkeypatch,
        _IDLE_PANE,
        then=_APPROVAL_OVER_ACCEPT_EDITS_PANE,
        switch_when=lambda c: c[-1] == "BTab",
    )
    with pytest.raises(
        _mod.AgyPermissionModeRefused, match="agy is waiting for a tool approval"
    ) as err:
        _mod.inject_permission_mode(_bridge(tmp_path), mode="plan", timeout_s=0.2)
    assert _sent_keys(calls) == ["BTab"]
    # The cycle stopped part-way: report where agy actually is, not the old label.
    assert err.value.settled_mode == "accept-edits"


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
    with pytest.raises(RuntimeError, match="agy is waiting for a tool approval") as err:
        _mod.inject_user_message_via_tui(_bridge(tmp_path), content="hello there", timeout_s=0.2)
    assert _pastes(calls) == []
    assert (
        "answer the pending approval (in Omnigent or the agy terminal), then send the "
        "message again; it was not delivered"
    ) in str(err.value)


def test_message_delivery_refuses_a_menu_without_waiting_out_the_prompt_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None
) -> None:
    """A menu drawn in place of the composer is refused at once, not after the wait."""
    import time

    calls = _fake_tmux(monkeypatch, _MENU_ONLY_PANE)
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="agy is waiting for a tool approval"):
        _mod.inject_user_message_via_tui(_bridge(tmp_path), content="hello there", timeout_s=3.0)
    assert time.monotonic() - started < 1.0
    assert _pastes(calls) == []


# --- answering approval cards still works (send_interaction_keys_via_tui) -----


def test_answering_an_approval_sends_keys_while_the_menu_is_on_screen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None
) -> None:
    """The verdict path is exempt from the menu refusals: it is how a menu is answered."""
    calls = _fake_tmux(monkeypatch, _APPROVAL_PANE)
    _mod.send_interaction_keys_via_tui(_bridge(tmp_path), "1", "Enter")
    assert [c[-2:] for c in calls if "send-keys" in c] == [["1", "Enter"]]


@pytest.mark.parametrize(
    "pane",
    [_APPROVAL_PANE, _APPROVAL_PANE_80, _APPROVAL_PANE_60],
    ids=["183-cols", "80-cols", "60-cols"],
)
@pytest.mark.parametrize(
    ("choice", "row"),
    [("approve", "1"), ("session", "2"), ("persist", "3"), ("reject", "4")],
)
def test_permission_verdicts_select_agys_menu_row_by_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None, pane: str, choice: str, row: str
) -> None:
    """agy 1.5.25's real menu, wrapped or not: the row is found by its label."""
    calls = _fake_tmux(monkeypatch, pane)
    _mod.send_interaction_keys_via_tui(_bridge(tmp_path), f"agy-permission:{choice}")
    assert [c[-2:] for c in calls if "send-keys" in c] == [[row, "Enter"]]


@pytest.mark.parametrize("choice", ["session", "persist"])
def test_a_missing_always_allow_row_is_refused_not_downgraded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None, choice: str
) -> None:
    """The user asked for a standing rule: never silently approve just once instead."""
    calls = _fake_tmux(monkeypatch, _APPROVAL_PANE_PLAIN)
    with pytest.raises(RuntimeError, match=f"no '{choice}' row"):
        _mod.send_interaction_keys_via_tui(_bridge(tmp_path), f"agy-permission:{choice}")
    assert [c for c in calls if "send-keys" in c] == []


def test_no_choice_is_pressed_without_a_menu(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None
) -> None:
    """Transcript rows starting with "Yesterday"/"Nothing" are not menu rows."""
    calls = _fake_tmux(monkeypatch, _YES_NO_WORDS_PANE)
    with pytest.raises(RuntimeError, match="no approval menu"):
        _mod.send_interaction_keys_via_tui(_bridge(tmp_path), "agy-permission:approve")
    _mod.send_interaction_keys_via_tui(_bridge(tmp_path), "agy-permission:reject")
    assert [c for c in calls if "send-keys" in c] == []


def test_rows_above_the_menu_prompt_are_not_menu_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None
) -> None:
    """The menu block ends at "Run this command?": a numbered transcript row is not it."""
    calls = _fake_tmux(monkeypatch, _TRANSCRIPT_YES_ABOVE_MENU_PANE)
    with pytest.raises(RuntimeError, match="no 'approve' row"):
        _mod.send_interaction_keys_via_tui(_bridge(tmp_path), "agy-permission:approve")
    assert [c for c in calls if "send-keys" in c] == []


@pytest.mark.parametrize(
    "pane",
    [_APPROVAL_PANE, _APPROVAL_PANE_80, _BORDERED_MENU_PANE],
    ids=["approval-183", "approval-80", "bordered-trust"],
)
def test_real_menu_footers_are_recognised_and_win_over_a_running_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None, pane: str
) -> None:
    """The approval footer has no "enter Confirm", and "esc to cancel" shows with it."""
    calls = _fake_tmux(monkeypatch, pane)
    with pytest.raises(RuntimeError, match="agy is waiting for a tool approval"):
        _mod.inject_model_command(_bridge(tmp_path), model="gemini-4-neon", timeout_s=5.0)
    assert _sent_keys(calls) == []
    # Refused at once, not after waiting out the "running" turn.
    assert sum("capture-pane" in c for c in calls) == 1


def test_an_unreadable_menu_rejects_with_escape_and_never_guesses_an_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None
) -> None:
    """No numbered rows: a reject cancels with Escape, an approval is refused."""
    calls = _fake_tmux(monkeypatch, "  something agy drew\n  ↑/↓ Navigate · enter Confirm")
    _mod.send_interaction_keys_via_tui(_bridge(tmp_path), "agy-permission:reject")
    assert [c[-1] for c in calls if "send-keys" in c] == ["Escape"]
    with pytest.raises(RuntimeError, match="approval menu"):
        _mod.send_interaction_keys_via_tui(_bridge(tmp_path), "agy-permission:approve")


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
    previous_launch_log: str | None = None,
) -> tuple[str | None, list[str]]:
    from omnigent.runner.native import orchestration

    log_dir = tmp_path / "bridge"
    log_dir.mkdir(exist_ok=True)
    log_file = log_dir / "agy-0123abcd.log"
    log_file.write_text(agy_log or "I1206 1 common.go:196] Launching CLI mode\n", encoding="utf-8")
    if previous_launch_log is not None:
        # An earlier launch's log, written AFTER this one: newest in the dir.
        older = log_dir / "agy-ffffeeee.log"
        older.write_text(previous_launch_log, encoding="utf-8")
        import os

        os.utime(older, (log_file.stat().st_mtime + 60,) * 2)
    _fake_tmux(monkeypatch, pane)
    server = _RecordingServer()
    effective = asyncio.run(
        orchestration._notice_if_agy_auto_mode_unavailable(
            session_id="sess-1",
            server_client=server,  # type: ignore[arg-type]
            terminal_launch_args=args,
            tmux_socket="/tmp/tmux.sock",
            tmux_target="main",
            log_file=log_file,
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


def test_an_earlier_launchs_refusal_is_not_this_launchs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _fast: None
) -> None:
    """Only the log file this launch passed to agy counts."""
    effective, notices = _check_auto(
        monkeypatch, tmp_path, pane=_IDLE_PANE, previous_launch_log=_AGY_LOG_AUTO_REFUSED
    )
    assert notices == []
    assert effective is None


def test_the_launch_log_file_is_read_from_the_agy_argv(tmp_path: Path) -> None:
    """The check reads exactly the ``--log-file`` the launch handed agy."""
    from omnigent.runner.native import orchestration

    path = tmp_path / "agy-0123abcd.log"
    argv = ["agy", "--csrf_token=x", f"--log-file={path}", "--mode", "auto"]
    assert orchestration._agy_launch_log_file(argv) == path
    assert orchestration._agy_launch_log_file(["agy", "--mode", "auto"]) is None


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


def test_auto_mode_never_escalates_to_skip_permissions(monkeypatch: pytest.MonkeyPatch) -> None:
    """Asking for auto launches ``--mode auto``, never the all-or-nothing bypass."""
    from omnigent.harnesses.antigravity_native import launch
    from omnigent.harnesses.antigravity_native.launch import build_agy_launch

    monkeypatch.setattr(launch, "agy_binary_path", lambda: "/opt/agy")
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


# --- third review round ------------------------------------------------------

_ACCEPT_EDITS_IDLE_PANE = "> \n? for shortcuts                accept-edits · Gemini 4 Neon · high"


def test_a_reject_dismissal_sends_nothing_without_a_menu(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None
) -> None:
    """With no menu on screen, Escape would cancel the running turn: send nothing."""
    calls = _fake_tmux(monkeypatch, _RUNNING_PANE)
    _mod.send_interaction_keys_via_tui(_bridge(tmp_path), "agy-permission:reject")
    assert [c for c in calls if "send-keys" in c] == []


def test_a_menu_hiding_the_footer_reports_the_mode_last_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None
) -> None:
    """The footer is gone under the menu: report the mode read before, not a guess."""
    _fake_tmux(
        monkeypatch,
        _ACCEPT_EDITS_IDLE_PANE,
        then=_MENU_ONLY_PANE,
        switch_when=lambda c: c[-1] == "BTab",
    )
    with pytest.raises(_mod.AgyPermissionModeRefused) as err:
        _mod.inject_permission_mode(_bridge(tmp_path), mode="plan", timeout_s=0.2)
    assert err.value.settled_mode == "accept-edits"


def test_an_unreached_mode_reports_only_a_positively_read_footer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None
) -> None:
    """No footer at the end of the cycle: never the 'default' fallback guess."""
    _fake_tmux(
        monkeypatch,
        _ACCEPT_EDITS_IDLE_PANE,
        then="agy redrew something unrecognisable",
        switch_when=lambda c: c[-1] == "BTab",
    )
    with pytest.raises(_mod.AgyPermissionModeRefused) as err:
        _mod.inject_permission_mode(_bridge(tmp_path), mode="plan", timeout_s=0.2)
    assert err.value.settled_mode == "accept-edits"


# --- final review: default mode renders nothing --------------------------------


def test_a_bare_status_row_keeps_the_last_positive_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None
) -> None:
    """agy shows no segment for default mode (see the capture's status row), so a
    bare row is no evidence of default: the mode last read positively stands."""
    _fake_tmux(
        monkeypatch,
        _ACCEPT_EDITS_IDLE_PANE,
        then=_APPROVAL_PANE,
        switch_when=lambda c: c[-1] == "BTab",
    )
    with pytest.raises(_mod.AgyPermissionModeRefused) as err:
        _mod.inject_permission_mode(_bridge(tmp_path), mode="plan", timeout_s=0.2)
    assert err.value.settled_mode == "accept-edits"


def test_a_cycle_that_never_read_a_mode_reports_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None
) -> None:
    """Only bare footers were seen: nothing positive to report, so nothing is pinned."""
    _fake_tmux(monkeypatch, _IDLE_PANE, then=_APPROVAL_PANE, switch_when=lambda c: c[-1] == "BTab")
    with pytest.raises(_mod.AgyPermissionModeRefused) as err:
        _mod.inject_permission_mode(_bridge(tmp_path), mode="plan", timeout_s=0.2)
    assert err.value.settled_mode is None


def test_switching_to_default_is_confirmed_by_a_bare_idle_footer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None
) -> None:
    """Reaching default is still recognised: no mode segment on the idle footer."""
    calls = _fake_tmux(monkeypatch, _IDLE_PANE)
    assert (
        _mod.inject_permission_mode(_bridge(tmp_path), mode="default", timeout_s=0.2) == "default"
    )
    assert _sent_keys(calls) == []


def test_a_running_turn_at_the_deadline_is_reported_as_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The deadline is read once per pass: a clock that crosses it between two
    reads must not turn a running turn into "not ready" (seen as a flaky test)."""
    _fake_tmux(monkeypatch, _RUNNING_PANE)
    monkeypatch.setattr(_mod.time, "sleep", lambda _s: None)
    ticks = iter([0.0, 0.1, 0.3])
    monkeypatch.setattr(_mod.time, "monotonic", lambda: next(ticks, 0.3))
    with pytest.raises(RuntimeError, match="agy is running a turn"):
        _mod._require_agy_prompt_for_keys("/tmp/tmux.sock", "main", timeout_s=0.2)


# --- the slash-command picker is not an approval -------------------------------

# agy 1.5.25's slash-command autocomplete, captured verbatim while
# "/model gemini-4-neon" sat typed in the composer (183x57 pane, blank rows
# included). Its footer also starts with "↑/↓ Navigate", but it asks for nothing:
# Enter submits the TYPED command (checked in tmux: with the highlight moved to
# Low, "/model gemini-4-neon" still set Medium), and clearing the draft closes it.
_PICKER_FILE = (
    Path(__file__).parents[2] / "fixtures" / "antigravity" / "model_picker_1.5.25_183x57.txt"
)
_PICKER_PANE = _PICKER_FILE.read_text(encoding="utf-8")
# An unknown "↑/↓ Navigate" footer over numbered Yes/No rows: still an approval.
_UNKNOWN_FOOTER_APPROVAL_PANE = (
    "Run this command?\n"
    "> 1. Yes, run command\n"
    "  2. No, cancel\n"
    "\n"
    "  ↑/↓ Navigate · space Toggle\n" + _APPROVAL_STATUS
)
# The picker's own footer over Yes/No rows: the rows win, it is an approval.
_PICKER_FOOTER_OVER_YES_NO_PANE = _UNKNOWN_FOOTER_APPROVAL_PANE.replace(
    "↑/↓ Navigate · space Toggle", "↑/↓ Navigate · enter Select · tab Complete"
)


def test_a_slash_command_is_submitted_while_its_picker_is_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None
) -> None:
    """Typing "/model …" opens agy's autocomplete: that is no approval, Enter goes out."""
    calls = _fake_tmux(monkeypatch, _IDLE_PANE, then=_PICKER_PANE, switch_when=lambda c: "-l" in c)
    _mod.inject_model_command(_bridge(tmp_path), model="gemini-4-neon", timeout_s=0.5)
    assert _sent_keys(calls) == ["/model gemini-4-neon", "Enter"]


@pytest.mark.parametrize("call", _CONTROLS)
@pytest.mark.parametrize(
    "pane",
    [_PICKER_PANE, "> half a thought\n? for shortcuts", "> first line\n  second\n? for shortcuts"],
    ids=["picker", "draft", "draft-of-two-lines"],
)
def test_controls_refuse_a_leftover_draft_or_picker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None, pane: str, call
) -> None:
    """The terminal user's draft is never cleared or typed into: agy binds Ctrl+K to
    approving a sub-agent's step. The refusal says where to clear it."""
    calls = _fake_tmux(monkeypatch, pane)
    with pytest.raises(RuntimeError, match="clear it in the Terminal") as err:
        call(_bridge(tmp_path), 0.05)
    assert str(err.value).startswith(_mod.AGY_CONTROL_REFUSALS)
    assert not str(err.value).startswith(_mod.AGY_APPROVAL_PENDING)
    assert _sent_keys(calls) == []


def test_a_box_agy_is_still_emptying_is_no_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None
) -> None:
    """A draft gone at the next read was only being redrawn: the switch runs."""
    calls = _fake_tmux(monkeypatch, _PICKER_PANE, then=_IDLE_PANE, switch_after_captures=1)
    _mod.inject_model_command(_bridge(tmp_path), model="gemini-4-neon-high", timeout_s=0.5)
    assert _sent_keys(calls) == ["/model gemini-4-neon-high", "Enter"]


def test_auto_mode_is_reapplied_over_a_draft(monkeypatch: pytest.MonkeyPatch, _fast: None) -> None:
    """The launch check only presses Shift+Tab, which leaves a draft as it is."""
    calls = _fake_tmux(
        monkeypatch,
        "> half a thought\n? for shortcuts",
        then="> half a thought\n? for shortcuts          auto · Gemini 4 Neon · high",
        switch_when=lambda c: c[-1] == "BTab",
    )
    assert _mod._reapply_agy_auto_locked("/tmp/tmux.sock", "main") == "auto"
    assert _sent_keys(calls) == ["BTab"]


def test_message_delivery_leaves_a_leftover_picker_to_the_terminal_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None
) -> None:
    """A draft with its picker open is not cleared: agy's Ctrl+K can approve a step.
    The message is refused, saying it was not typed, and is no approval refusal."""
    calls = _fake_tmux(monkeypatch, _PICKER_PANE)
    with pytest.raises(_mod.AgyMessageNotSentError) as err:
        _mod.inject_user_message_via_tui(_bridge(tmp_path), content="hello there", timeout_s=0.05)
    assert not str(err.value).startswith(_mod.AGY_APPROVAL_PENDING)
    assert _pastes(calls) == []


def test_the_picker_is_no_approval_menu_for_verdicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None
) -> None:
    """No approval row is pressed in the picker, and a reject sends nothing."""
    calls = _fake_tmux(monkeypatch, _PICKER_PANE)
    with pytest.raises(RuntimeError, match="no approval menu"):
        _mod.send_interaction_keys_via_tui(_bridge(tmp_path), "agy-permission:approve")
    _mod.send_interaction_keys_via_tui(_bridge(tmp_path), "agy-permission:reject")
    assert [c for c in calls if "send-keys" in c] == []


@pytest.mark.parametrize(
    "pane",
    [
        _UNKNOWN_FOOTER_APPROVAL_PANE,
        _PICKER_FOOTER_OVER_YES_NO_PANE,
        _APPROVAL_PANE,
        _BORDERED_MENU_PANE,
    ],
    ids=["unknown-footer-yes-no", "picker-footer-yes-no", "approval", "trust"],
)
def test_approval_detection_stays_strict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None, pane: str
) -> None:
    """Yes/No rows, "tab Amend" and "enter Confirm" are approvals whatever else shows."""
    calls = _fake_tmux(monkeypatch, pane)
    with pytest.raises(RuntimeError, match="agy is waiting for a tool approval"):
        _mod.inject_model_command(_bridge(tmp_path), model="gemini-4-neon", timeout_s=0.5)
    assert _sent_keys(calls) == []


def test_the_auto_mode_notice_shows_its_text_without_expanding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _fast: None
) -> None:
    """The web UI's notice pill shows ``title`` collapsed and hides ``message``
    behind an expand: the notice must carry a title."""
    from omnigent.runner.native import orchestration

    log_file = tmp_path / "agy-0123abcd.log"
    log_file.write_text(_AGY_LOG_AUTO_REFUSED, encoding="utf-8")
    _fake_tmux(monkeypatch, _IDLE_PANE)
    server = _RecordingServer()
    asyncio.run(
        orchestration._notice_if_agy_auto_mode_unavailable(
            session_id="sess-1",
            server_client=server,  # type: ignore[arg-type]
            terminal_launch_args=("--mode", "auto"),
            tmux_socket="/tmp/tmux.sock",
            tmux_target="main",
            log_file=log_file,
            timeout_s=0.2,
        )
    )
    (item,) = [b["data"]["item_data"] for _, b in server.posts]  # type: ignore[index]
    assert item["level"] == "info"
    assert item["title"] == "agy auto mode is unavailable for this account"
    assert "running in default mode, so tools ask for approval" in item["message"]


# --- picker review: bounded wait, never during a turn, narrow footers --------

_PICKER_STATUS_ROW = [row for row in _PICKER_PANE.splitlines() if row.strip()][-1]
# The picker over a RUNNING turn: the status row shows "esc to cancel".
_PICKER_RUNNING_PANE = _PICKER_PANE.replace(
    _PICKER_STATUS_ROW, "esc to cancel" + _PICKER_STATUS_ROW[len("esc to cancel") :]
)
# The picker in a pane about 40 columns wide: its footer is cut off.
_PICKER_NARROW_PANE = _PICKER_PANE.replace(
    "  ↑/↓ Navigate · enter Select · tab Complete", "  ↑/↓ Navigate · enter Select · tab Com"
)


def test_a_picker_that_never_closes_is_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None
) -> None:
    """A picker that stays open is refused within the budget, with no key sent."""
    import time

    calls = _fake_tmux(monkeypatch, _PICKER_PANE)
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="earlier draft"):
        _mod.inject_model_command(_bridge(tmp_path), model="gemini-4-neon", timeout_s=0.2)
    assert time.monotonic() - started < 1.0
    assert _sent_keys(calls) == []


def test_a_picker_over_a_running_turn_gets_no_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None
) -> None:
    """A draft typed during a turn is the terminal user's: no clear, the turn is waited out."""
    calls = _fake_tmux(monkeypatch, _PICKER_RUNNING_PANE)
    with pytest.raises(RuntimeError, match="agy is running a turn"):
        _mod.inject_model_command(_bridge(tmp_path), model="gemini-4-neon", timeout_s=0.2)
    assert _sent_keys(calls) == []


def test_delivery_does_not_clear_a_picker_over_a_running_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None
) -> None:
    """The delivery wait sees the running turn and sends no clear of its own."""
    calls = _fake_tmux(monkeypatch, _PICKER_RUNNING_PANE)
    _mod._wait_for_agy_prompt_ready(_bridge(tmp_path), "/tmp/tmux.sock", "main", timeout_s=0.2)
    assert _sent_keys(calls) == []


def test_a_narrow_picker_footer_is_still_the_picker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast: None
) -> None:
    """A footer cut at ~40 columns ("… enter Select · tab Com") is the picker, not an approval."""
    assert _mod._agy_menu_kind(_PICKER_NARROW_PANE) == "picker"
    calls = _fake_tmux(
        monkeypatch, _IDLE_PANE, then=_PICKER_NARROW_PANE, switch_when=lambda c: "-l" in c
    )
    _mod.inject_model_command(_bridge(tmp_path), model="gemini-4-neon", timeout_s=0.5)
    assert _sent_keys(calls)[-1] == "Enter"
