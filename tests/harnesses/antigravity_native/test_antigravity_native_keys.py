"""No key that Omnigent sends to agy may answer for the person.

agy's chat view binds Ctrl+K to approving the step a sub-agent waits for. The request
is drawn above the normal input box, so it does not look like an open menu.
"""

from __future__ import annotations

import ast
import contextlib
import inspect
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnigent.harnesses.antigravity_native import bridge

_RULE = "─" * 60
_WAITING = "┃ self: Test Helper needs approval for Bash\n┃ ctrl+k approve · alt+j manage\n"
_MENU = (
    "Run this command?\n> 1. Yes, run command\n  2. No, cancel\n\n"
    "  ↑/↓ Navigate · tab Amend\nesc to cancel      Gemini 3.1 Pro · low"
)
# What Alt+J opens in the terminal: Enter answers this menu.
_SUB_AGENT_VIEW = (
    f"main › self: Test Helper\n{_RULE}\n⚠ Approval Required\n  > Bash\n    touch x\n"
    f"    > 1. Yes, approve\n      2. No, deny\n{_RULE}\n"
    "↑/↓ navigate · / select · enter confirm · esc cancel\nGemini 3.1 Pro · low"
)
# What Down and Enter open: its details, with no input box and no menu.
_SUB_AGENT_DETAILS = (
    f"{_RULE}\n⚠ Approval Required\n  Bash\n    touch x\n{_RULE}\n● Bash(touch x)\n"
    "↑/↓ scroll · pgup/pgdown page\nctrl+o expand · a respond · shift+k kill · esc back\n"
    "Gemini 3.1 Pro · low"
)
# Both a switch's and a message's refusal send the person to the Terminal.
_CLEAR_IT = "clear it in the Terminal|open the Terminal and clear it"
_TMUX_WRAPPERS = {"_run_tmux", "_type_into_agy", "_fenced_type_into_agy"}
_MODES = ["", "accept-edits · ", "plan · ", "auto · "]


class _Clock:
    """Time that passes only while the bridge sleeps."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.on_sleep: Callable[[], None] = lambda: None

    def monotonic(self) -> float:
        return self.now

    time = monotonic

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        self.on_sleep()


class _FakeAgy:
    """agy's pane as captured from 1.5.25 and 1.6.1, and what its keys do."""

    clock: _Clock

    def __init__(self) -> None:
        self.draft = ""
        self.running = False
        self.menu = False
        self.asks_at_once = False  # the turn's first command needs an approval
        self.menu_answered = False
        self.view = ""  # a sub-agent's own screen
        self.sub_agent_waits = False
        self.approved = False
        self.mode = 0
        self.ignored_enters = 0
        self.rejected_turns = 0  # "verifying your account eligibility"
        self.notice = ""
        self.submitted: list[str] = []
        self.keys: list[str] = []
        self.senders: set[str] = set()
        self._buffer = ""

    def screen(self) -> str:
        if self.menu:
            sent = f"{_RULE}\n> {self.submitted[-1]}\n{_RULE}\n" if self.submitted else ""
            return sent + _MENU
        if self.view:
            return self.view
        footer = "esc to cancel" if self.running else "" if self.draft else "? for shortcuts"
        footer += f"        {_MODES[self.mode]}Gemini 3.1 Pro · low"
        if self.draft.startswith("/"):
            footer = "> low\n  high\n\n  ↑/↓ Navigate · enter Select · tab Complete"
        rows = self.draft if self.draft.startswith("↑") else f"> {self.draft}"
        waiting = _WAITING if self.sub_agent_waits else ""
        return f"{self.notice}\n{waiting}{_RULE}\n{rows}\n{_RULE}\n{footer}"

    def press(self, key: str) -> None:
        self.keys.append(key)
        if key == "C-k" and self.sub_agent_waits:
            self.approved, self.sub_agent_waits = True, False
        elif key == "C-k":
            self.draft = ""
        elif key == bridge._AGY_STEER_KEY and self.running and not self.menu and self.draft:
            self.submitted.append(self.draft)
            self.draft = ""
        elif key == "BTab":
            self.mode = (self.mode + 1) % len(_MODES)
        elif key == "Enter" and self.menu:
            self.menu, self.menu_answered = False, True
        elif key == "Enter" and self.view:
            self.approved = True
        elif key == "Enter" and self.ignored_enters:
            self.ignored_enters -= 1
        elif key == "Enter" and self.draft:
            text, self.draft, self.notice = self.draft, "", ""
            if self.rejected_turns:
                self.rejected_turns -= 1
                self.notice = "We are verifying your account eligibility, try again shortly"
                return
            self.submitted.append(text)
            self.running = not text.startswith("/")
            self.menu = self.asks_at_once

    def run(self, argv: list[str], **_kwargs: object) -> SimpleNamespace:
        command, *args = argv[3:]
        if command == "send-keys":
            frame = sys._getframe(1)
            while frame.f_code.co_name in _TMUX_WRAPPERS:
                assert frame.f_back is not None
                frame = frame.f_back
            self.senders.add(frame.f_code.co_name)
            typed = args[args.index("-t") + 2 :]
            if "-l" in args:
                self.draft += typed[0]
            else:
                for key in typed:
                    self.press(key)
        elif command == "load-buffer":
            self._buffer = Path(args[-1]).read_text().replace("\r", "\n").strip()
        elif command == "paste-buffer":
            self.draft += self._buffer
        stdout = self.screen() if command == "capture-pane" else ""
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")


@pytest.fixture
def agy(monkeypatch: pytest.MonkeyPatch) -> _FakeAgy:
    fake = _FakeAgy()
    fake.clock = _Clock()
    monkeypatch.setattr("subprocess.run", fake.run)
    monkeypatch.setattr(bridge, "time", fake.clock)
    monkeypatch.setattr(bridge, "_VERIFY_RETRY_INTERVAL_S", 0.0)
    return fake


@pytest.fixture
def bridge_dir(tmp_path: Path) -> Path:
    bridge.write_tmux_target(tmp_path, socket_path=Path("/tmp/tmux.sock"), tmux_target="main")
    return tmp_path


def _message(bridge_dir: Path) -> None:
    bridge.inject_user_message_via_tui(bridge_dir, content="fix the tests", timeout_s=5.0)


def _model(bridge_dir: Path) -> None:
    bridge.inject_model_command(bridge_dir, model="gemini-4-neon-low", timeout_s=5.0)


def _effort(bridge_dir: Path) -> None:
    bridge.inject_effort_command(bridge_dir, effort="high", timeout_s=5.0)


def _mode(bridge_dir: Path) -> None:
    bridge.inject_permission_mode(bridge_dir, mode="plan", timeout_s=5.0)


def _launch_check(_bridge_dir: Path) -> None:
    keys = bridge._agy_pane_keys("/tmp/tmux.sock", "main")
    bridge._reapply_agy_auto("/tmp/tmux.sock", "main", keys, started=0.0, timeout_s=5.0)


def _approve(bridge_dir: Path) -> None:
    bridge.send_interaction_keys_via_tui(bridge_dir, "agy-permission:approve")


_COLOUR = "agy-question:Which colour do you like?"


def _answer(bridge_dir: Path) -> None:
    bridge.send_interaction_keys_via_tui(bridge_dir, _COLOUR, "1", "Enter")


def _skip(bridge_dir: Path) -> None:
    bridge.send_interaction_keys_via_tui(bridge_dir, _COLOUR, "Escape")


_ALL = [_message, _model, _effort, _mode, _launch_check, _approve, _answer, _skip]
_TYPING = [_message, _model, _effort]
_STATES: dict[str, dict[str, object]] = {
    "idle": {},
    "turn-running": {"running": True},
    "enter-ignored": {"ignored_enters": 2},
    "account-verifying": {"rejected_turns": 2},
    "draft": {"draft": "half a thought"},
    "picker": {"draft": "/model gem"},
    "menu": {"menu": True},
    "asks-at-once": {"asks_at_once": True},
    "sub-agent-view": {"view": _SUB_AGENT_VIEW},
}


def _set(agy: _FakeAgy, **state: object) -> None:
    for name, value in state.items():
        setattr(agy, name, value)


def _name(value: object) -> str | None:
    return value.__name__.strip("_") if callable(value) else None


def test_no_path_sends_a_key_that_answers_for_the_person(agy: _FakeAgy, bridge_dir: Path) -> None:
    """Every path in every state, and every function that sends keys is among them."""
    for state in _STATES.values():
        for call in _ALL:
            for waits in (False, True):
                senders = agy.senders
                agy.__init__()  # type: ignore[misc]
                agy.senders = senders
                _set(agy, sub_agent_waits=waits, **state)
                with contextlib.suppress(RuntimeError):
                    call(bridge_dir)
                where = f"{call.__name__} with {state or 'an idle agy'}"
                assert "C-k" not in agy.keys, where
                answers = {"1", "Enter"} if call is _approve and state.get("menu") else set()
                assert set(agy.keys) <= {"Enter", "BTab", bridge._AGY_STEER_KEY} | answers, where
                assert not agy.approved, where
                assert call is _approve or not agy.menu_answered, where
    in_source = {
        function.name
        for function in ast.walk(ast.parse(inspect.getsource(bridge)))
        if isinstance(function, ast.FunctionDef)
        and any(isinstance(n, ast.Constant) and n.value == "send-keys" for n in ast.walk(function))
    }
    assert in_source == agy.senders, "a function that sends keys is not covered here"


@pytest.mark.parametrize("call", _TYPING, ids=_name)
def test_an_empty_box_takes_the_text_while_a_sub_agent_waits(
    agy: _FakeAgy, bridge_dir: Path, call: Callable[[Path], None]
) -> None:
    agy.sub_agent_waits = True
    call(bridge_dir)
    assert agy.submitted in (["fix the tests"], ["/model gemini-4-neon-low"], ["/effort high"])
    assert agy.keys == ["Enter"]
    assert agy.sub_agent_waits, "the sub-agent's request was answered"


@pytest.mark.parametrize("state", ["turn-running", "enter-ignored", "account-verifying"])
def test_a_message_still_arrives_while_a_sub_agent_waits(
    agy: _FakeAgy, bridge_dir: Path, state: str
) -> None:
    _set(agy, sub_agent_waits=True, **_STATES[state])
    _message(bridge_dir)
    assert agy.submitted == ["fix the tests"]
    assert agy.sub_agent_waits, "the sub-agent's request was answered"


@pytest.mark.parametrize("call", _TYPING, ids=_name)
@pytest.mark.parametrize(
    "draft",
    [
        "half a thought",
        "first line\n  second line",
        "\n  only the second line",
        "[Pasted text #1 +17 lines]",
        "↑ 3 more lines\n  the end of a tall draft",
        "/model gem",
    ],
    ids=["text", "lines", "empty-first-line", "folded", "scrolled", "picker"],
)
def test_a_draft_is_left_alone_and_the_person_is_told(
    agy: _FakeAgy, bridge_dir: Path, draft: str, call: Callable[[Path], None]
) -> None:
    agy.draft = draft
    # Delivery takes an open picker for a menu, so it names the hidden box instead.
    picker_message = call is _message and draft.startswith("/")
    reason = "the message was not typed" if picker_message else _CLEAR_IT
    with pytest.raises(RuntimeError, match=reason) as refused:
        call(bridge_dir)
    assert (agy.keys, agy.draft, agy.submitted) == ([], draft, [])
    if call is not _message:  # what makes the server restore the stored model or effort
        assert str(refused.value).startswith(bridge.AGY_CONTROL_REFUSALS)


def test_a_draft_typed_during_a_turn_is_not_sent_with_the_message(
    agy: _FakeAgy, bridge_dir: Path
) -> None:
    _set(agy, running=True, draft="half a thought")
    with pytest.raises(RuntimeError, match=_CLEAR_IT):
        _message(bridge_dir)
    assert (agy.keys, agy.draft, agy.submitted) == ([], "half a thought", [])


def test_a_draft_that_agy_is_still_redrawing_does_not_block(
    agy: _FakeAgy, bridge_dir: Path
) -> None:
    """agy may show the last message for a moment after it took it."""
    agy.draft = "the last message"

    def redraw() -> None:
        if agy.clock.now > 1000.3 and agy.draft == "the last message":
            agy.draft = ""

    agy.clock.on_sleep = redraw
    _message(bridge_dir)
    assert agy.submitted == ["fix the tests"]


def test_a_repeated_enter_does_not_answer_the_menu_the_message_led_to(
    agy: _FakeAgy, bridge_dir: Path
) -> None:
    """The menu may open before Omnigent sees that agy took the message."""
    agy.asks_at_once = True
    # The sent message is drawn above the menu, so delivery cannot tell that it left.
    with pytest.raises(RuntimeError, match="after sending; check the Terminal"):
        _message(bridge_dir)
    assert agy.keys == ["Enter"]
    assert agy.submitted == ["fix the tests"]
    assert not agy.menu_answered, "Omnigent approved the command"


@pytest.mark.parametrize("running", [False, True], ids=["agy-idle", "turn-running"])
def test_a_menu_that_opens_after_the_paste_gets_no_enter(
    agy: _FakeAgy, bridge_dir: Path, running: bool
) -> None:
    agy.running = running

    def open_menu() -> None:
        agy.menu = agy.menu or bool(agy.draft)

    agy.clock.on_sleep = open_menu
    with pytest.raises(RuntimeError, match=r"not sent|not delivered"):
        _message(bridge_dir)
    assert agy.keys == []
    assert not agy.menu_answered, "Omnigent approved the command"


@pytest.mark.parametrize("view", [_SUB_AGENT_VIEW, _SUB_AGENT_DETAILS], ids=["menu", "details"])
@pytest.mark.parametrize("call", _TYPING, ids=_name)
def test_an_open_sub_agent_view_gets_no_text(
    agy: _FakeAgy, bridge_dir: Path, call: Callable[[Path], None], view: str
) -> None:
    agy.view = view
    with pytest.raises(RuntimeError, match="input box is not"):
        call(bridge_dir)
    assert (agy.keys, agy.draft) == ([], "")


_TRUST_MENU = (
    "Do you trust the contents of this project?\n> Yes, I trust this folder\n  No, exit\n"
)


@pytest.mark.parametrize(
    "view",
    [_SUB_AGENT_VIEW, _SUB_AGENT_DETAILS, _TRUST_MENU, "a screen of a later agy"],
    ids=["sub-agent-menu", "sub-agent-details", "trust-menu", "unknown"],
)
@pytest.mark.parametrize("call", [_model, _effort], ids=_name)
def test_a_screen_opened_while_a_command_is_typed_gets_no_enter(
    agy: _FakeAgy, bridge_dir: Path, call: Callable[[Path], None], view: str
) -> None:
    """The person may press Alt+J between the typed command and its Enter."""

    def open_view() -> None:
        if agy.draft:
            agy.view = view

    agy.clock.on_sleep = open_view
    with pytest.raises(RuntimeError, match="Enter was not sent") as refused:
        call(bridge_dir)
    assert agy.keys == []
    assert not agy.approved, "Omnigent answered for the person"
    assert str(refused.value).startswith(bridge.AGY_CONTROL_REFUSALS)


@pytest.mark.parametrize("call", [_model, _effort], ids=_name)
def test_text_the_person_adds_to_a_typed_command_is_not_sent(
    agy: _FakeAgy, bridge_dir: Path, call: Callable[[Path], None]
) -> None:
    def type_more() -> None:
        if agy.draft and not agy.draft.endswith("mine"):
            agy.draft += " and mine"

    agy.clock.on_sleep = type_more
    with pytest.raises(RuntimeError, match="Enter was not sent"):
        call(bridge_dir)
    assert (agy.keys, agy.submitted) == ([], [])


def test_a_command_that_a_narrow_terminal_wraps_is_sent(agy: _FakeAgy, bridge_dir: Path) -> None:
    show = agy.screen
    agy.screen = lambda: show().replace("gemini-4-neon-low", "gemini-4-n\n  eon-low")  # type: ignore[method-assign]
    _model(bridge_dir)
    assert agy.submitted == ["/model gemini-4-neon-low"]


@pytest.mark.parametrize("call", [_model, _effort], ids=_name)
@pytest.mark.parametrize("seen", [None, ""], ids=["unreadable", "blank-frame"])
def test_a_typed_command_is_sent_after_one_bad_look_at_the_screen(
    agy: _FakeAgy,
    bridge_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    call: Callable[[Path], None],
    seen: str | None,
) -> None:
    """Giving up would leave the command in the box, which blocks every later message."""
    capture = bridge._capture_pane
    bad = [seen]
    monkeypatch.setattr(
        bridge,
        "_capture_pane",
        lambda *a, **k: bad.pop() if agy.draft and bad else capture(*a, **k),
    )
    call(bridge_dir)
    assert agy.keys == ["Enter"]
    assert agy.draft == ""


def test_a_command_is_not_sent_when_the_screen_stays_unreadable(
    agy: _FakeAgy, bridge_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    capture = bridge._capture_pane
    monkeypatch.setattr(
        bridge, "_capture_pane", lambda *a, **k: None if agy.draft else capture(*a, **k)
    )
    with pytest.raises(RuntimeError, match="could not be read"):
        _model(bridge_dir)
    assert agy.keys == []
    assert agy.clock.now < 1003, "the switch kept its caller waiting"


def _question_pane(name: str) -> str:
    """A question agy 1.6.1 asked in an 80x24 terminal; 1.5.25 draws the same."""
    directory = Path(__file__).parents[2] / "fixtures" / "antigravity"
    return (directory / f"question_{name}_1.6.1_80x24.txt").read_text()


_LONG_QUESTION = (
    "Please think about this one carefully before you answer: "
    + "which of the following colours would you like to see " * 5
    + "?"
)


@pytest.mark.parametrize("keys", [["1", "Enter"], ["Escape"]], ids=["answer", "skip"])
@pytest.mark.parametrize(
    ("pane", "question"),
    [
        ("one", "Which colour do you like?"),
        ("multi", "Which colours do you like?"),
        ("long", _LONG_QUESTION),
    ],
    ids=["one", "multi-select", "wrapped"],
)
def test_a_question_on_screen_gets_its_answer(
    agy: _FakeAgy, bridge_dir: Path, pane: str, question: str, keys: list[str]
) -> None:
    agy.view = _question_pane(pane)
    bridge.send_interaction_keys_via_tui(bridge_dir, f"agy-question:{question}", *keys)
    assert agy.keys == keys


@pytest.mark.parametrize("keys", [["1", "Enter"], ["Escape"]], ids=["answer", "skip"])
@pytest.mark.parametrize(
    "screen",
    [
        _MENU,
        _SUB_AGENT_VIEW,
        _SUB_AGENT_DETAILS,
        _question_pane("multi"),
        _question_pane("two"),
        f"{_question_pane('one')}\n{_MENU}",
        f"{_question_pane('one')}\n{_RULE}\n>\n{_RULE}\n? for shortcuts",
    ],
    ids=[
        "approval",
        "sub-agent-menu",
        "sub-agent-details",
        "another-question",
        "first-of-two-questions",
        "approval-below-an-old-question",
        "answered",
    ],
)
def test_another_screen_does_not_get_a_questions_answer(
    agy: _FakeAgy, bridge_dir: Path, screen: str, keys: list[str]
) -> None:
    """Enter approves a command, and in a list of questions it also answers the next one."""
    agy.view = screen
    with pytest.raises(RuntimeError, match="no keys were sent"):
        bridge.send_interaction_keys_via_tui(bridge_dir, _COLOUR, *keys)
    assert agy.keys == []


def test_keys_that_name_no_prompt_are_never_sent(agy: _FakeAgy, bridge_dir: Path) -> None:
    agy.menu = True
    with pytest.raises(RuntimeError, match="no keys were sent"):
        bridge.send_interaction_keys_via_tui(bridge_dir, "1", "Enter")
    assert agy.keys == []
    assert not agy.menu_answered, "Omnigent approved the command"
