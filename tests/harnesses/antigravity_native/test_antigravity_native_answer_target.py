"""An answer from the web reaches the request it was given for, or the chat says it did not.

agy 1.6.1 and 1.6.5 take a menu's digit without an Enter and may open the next menu at once.
The tests run the reader's own wiring, with agy's screen, its RPC steps and the server faked.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.harnesses.antigravity_native import bridge, interactions, reader
from omnigent.harnesses.antigravity_native.steps import pending_interaction
from omnigent.server.schemas import ElicitationResult
from tests.harnesses.antigravity_native import test_antigravity_native_keys as keys
from tests.harnesses.antigravity_native import test_antigravity_native_resize_gap as resize

_FIXTURES = Path(__file__).parents[2] / "fixtures" / "antigravity"
_ACCEPT = {"action": "accept"}
_ANSWERS: dict[str, dict[str, Any]] = {
    "approve": _ACCEPT,
    "reject": {"action": "decline"},
    "session": {**_ACCEPT, "_meta": {"persist": "session"}},
    "always": {**_ACCEPT, "_meta": {"persist": "always"}},
}


class _Request:
    """One thing agy waits for: its step in the trajectory and its menu on the screen."""

    def __init__(self, index: int, spec: dict[str, Any], pane: str) -> None:
        self.index = index
        self.spec = spec
        self.pane = pane

    def step(self) -> dict[str, Any]:
        info = {"trajectoryId": "traj-1", "stepIndex": self.index, "cascadeId": "cascade-1"}
        return {
            "type": "CORTEX_STEP_TYPE_RUN_COMMAND",
            "status": "CORTEX_STEP_STATUS_WAITING",
            "requestedInteraction": self.spec,
            "metadata": {"sourceTrajectoryStepInfo": info},
        }


def _command(index: int, command: str, pane: str | None = None) -> _Request:
    spec = {
        "resource": {"action": "command", "target": command},
        "persistSuggestionType": "PERSIST_SUGGESTION_TYPE_SUGGESTED",
        "suggestedPersistPattern": command.split()[0],
    }
    drawn = (
        f"{keys._RULE}\nRequesting permission for:\n   {command}\n\nRun this command?\n"
        "> 1. Yes, run command\n"
        "  2. Yes, and always allow in this conversation for commands that start with 'x'\n"
        "  3. Yes, and always allow for commands that start with 'x' (Persist to settings.json)\n"
        "  4. No, cancel\n\n  ↑/↓ Navigate · tab Amend\nesc to cancel      Gemini 3.1 Pro · low"
    )
    return _Request(index, {"permission": spec}, pane or drawn)


def _question(index: int, text: str) -> _Request:
    options = [{"id": "1", "text": "Red"}, {"id": "2", "text": "Green"}]
    pane = resize._QUESTION.replace("Which colour do you like?", text)
    return _Request(
        index, {"askQuestion": {"questions": [{"question": text, "options": options}]}}, pane
    )


class _Agy(resize._ResizedAgy):
    """agy with requests that wait one after the other."""

    def __init__(self) -> None:
        super().__init__()
        self.waiting: list[_Request] = []
        self.on_screen: list[_Request] | None = None  # when it is not the waiting ones
        self.digit_answers = True  # agy 1.6; an older one also needs Enter
        self.rpc_answers = False  # agy 1.6 closes the menu; an older one leaves it open
        self.step_reads_left = 1000
        self.after_step_read: tuple[int, Callable[[], object]] | None = None
        self.step_reads = 0
        self.pressed: list[tuple[int, str]] = []

    def shown(self) -> list[_Request]:
        return self.waiting if self.on_screen is None else self.on_screen

    def screen(self) -> str:
        return self.shown()[0].pane if self.shown() else super().screen()

    def press(self, key: str) -> None:
        if not self.shown():
            super().press(key)
            return
        self.pressed.append((self.shown()[0].index, key))
        if key == "Enter" or (key.isdigit() and self.digit_answers):
            self.shown().pop(0)

    def steps(self, _port: int, _cascade_id: str) -> list[dict[str, Any]]:
        self.step_reads_left -= 1
        if self.step_reads_left < 0:
            raise httpx.ConnectError("agy does not answer")
        steps = [request.step() for request in self.waiting]
        self.step_reads += 1
        if self.after_step_read is not None and self.step_reads == self.after_step_read[0]:
            self.after_step_read[1]()
        return steps


class _Web:
    """The person's answer, and what the chat then shows."""

    def __init__(self, agy: _Agy, bridge_dir: Path) -> None:
        self.agy = agy
        self.bridge_dir = bridge_dir
        self.errors: list[dict[str, Any]] = []
        self.delivered: list[int] = []

    async def answer(self, result: dict[str, Any]) -> None:
        """Answer the first waiting request the way the web does."""
        pending = pending_interaction(self.agy.waiting[0].step())
        assert pending is not None

        def _server(request: httpx.Request) -> httpx.Response:
            event = json.loads(request.content)
            assert event["data"]["item_type"] == "error"
            self.errors.append(event["data"]["item_data"])
            return httpx.Response(200, json={})

        async def _supervise(*_args: object, **kwargs: Any) -> None:
            await kwargs["on_pending_interaction"]("cascade-1", 1234, pending)

        async def _verdict(*_args: object, **_kwargs: object) -> ElicitationResult:
            return ElicitationResult.model_validate(result)

        def _rpc(*_args: object, step_index: int, **_kwargs: object) -> None:
            self.delivered.append(step_index)
            if self.agy.rpc_answers:
                self.agy.waiting.pop(0)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(reader, "supervise_reader", _supervise)
            patch.setattr(reader, "_request_agy_elicitation", _verdict)
            patch.setattr(reader, "get_trajectory_steps", self.agy.steps)
            patch.setattr(interactions, "handle_user_interaction", _rpc)
            patch.setattr(
                "omnigent.cli_auth.open_server_client",
                lambda url, **_kwargs: httpx.AsyncClient(
                    base_url=url, transport=httpx.MockTransport(_server)
                ),
            )
            await reader.run_reader_with_bridge(
                base_url="http://test",
                headers={},
                auth=None,
                session_id="conv_1",
                bridge_dir=self.bridge_dir,
            )


@pytest.fixture
def agy(monkeypatch: pytest.MonkeyPatch) -> _Agy:
    fake = _Agy()
    fake.clock = resize._Clock()
    monkeypatch.setattr("subprocess.run", fake.run)
    monkeypatch.setattr(bridge, "time", fake.clock)
    monkeypatch.setattr(bridge, "_REDRAWN_AFTER", {})
    return fake


@pytest.fixture
def web(agy: _Agy, tmp_path: Path) -> _Web:
    bridge.write_tmux_target(tmp_path, socket_path=Path("/tmp/tmux.sock"), tmux_target="main")
    return _Web(agy, tmp_path)


_CASES = [
    pytest.param(_command(3, "make test"), _command(4, "rm -rf build"), _ANSWERS[name], id=name)
    for name in _ANSWERS
] + [
    pytest.param(
        _question(3, "Which colour?"),
        _question(4, "Which wall?"),
        {**_ACCEPT, "content": {"0": "Green"}},
        id="question",
    )
]
# Only their steps tell these two apart.
_TWINS = [
    pytest.param(_command(3, "make test"), _command(4, "make test"), _ANSWERS[name], id=name)
    for name in _ANSWERS
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("first", "second", "result"), _CASES + _TWINS)
async def test_no_key_reaches_a_request_that_opens_during_the_wait(
    agy: _Agy, web: _Web, first: _Request, second: _Request, result: dict[str, Any]
) -> None:
    """The answered request ends behind a resize gap, and another one takes its place."""
    agy.waiting = [first, second]
    agy.gap_from_read = 1
    agy.after_gap = lambda: agy.waiting.pop(0) and None

    await web.answer(result)

    assert agy.pressed == []
    assert agy.waiting == [second]
    # What RPC delivered has arrived, though its menu was gone before it could be closed.
    assert len(web.errors) == (0 if web.delivered else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("read", range(1, 6))
@pytest.mark.parametrize(("first", "second", "result"), _CASES)
async def test_no_key_reaches_a_request_that_opens_while_agys_steps_are_read(
    agy: _Agy,
    web: _Web,
    first: _Request,
    second: _Request,
    result: dict[str, Any],
    read: int,
) -> None:
    """The steps still name the answered request, but it ended before they arrived."""
    agy.waiting = [first, second]
    agy.digit_answers = False
    agy.after_step_read = (read, lambda: agy.waiting.remove(first) if first in agy.waiting else 0)

    await web.answer(result)

    assert [index for index, _key in agy.pressed if index != 3] == []
    assert agy.waiting == [second]


@pytest.mark.asyncio
@pytest.mark.parametrize(("first", "second", "result"), _CASES)
async def test_an_enter_does_not_reach_the_next_menu_while_the_steps_lag(
    agy: _Agy, web: _Web, first: _Request, second: _Request, result: dict[str, Any]
) -> None:
    """The digit closed the menu and another opened, but the old step still waits."""
    agy.waiting = [first]
    agy.on_screen = [first, second]

    await web.answer(result)

    assert [index for index, _key in agy.pressed] == [3]


@pytest.mark.asyncio
async def test_a_reject_without_a_menu_is_reported_while_the_request_waits(
    agy: _Agy, web: _Web
) -> None:
    """The input box alone does not show that nothing is left to reject."""
    agy.waiting = [_command(3, "make test")]
    agy.on_screen = []

    await web.answer(_ANSWERS["reject"])

    assert len(web.errors) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("first", "second", "result"), _CASES)
async def test_no_key_reaches_a_menu_of_another_request_that_covers_the_answered_one(
    agy: _Agy, web: _Web, first: _Request, second: _Request, result: dict[str, Any]
) -> None:
    """The step still waits, but the screen asks for something else, e.g. for a sub-agent."""
    agy.waiting = [first]
    agy.on_screen = [second]

    await web.answer(result)

    assert agy.pressed == []
    assert len(web.errors) == 1, "the request stays open, so the person must hear of it"


@pytest.mark.asyncio
@pytest.mark.parametrize(("first", "second", "result"), _CASES + _TWINS)
async def test_an_enter_after_the_digit_does_not_reach_the_next_request(
    agy: _Agy, web: _Web, first: _Request, second: _Request, result: dict[str, Any]
) -> None:
    """The digit alone answered; Enter would take the next menu's highlighted Yes."""
    agy.waiting = [first, second]

    await web.answer(result)

    assert [index for index, _key in agy.pressed] == [3]
    assert agy.waiting == [second]
    assert web.errors == []


@pytest.mark.asyncio
@pytest.mark.parametrize("gap", [False, True], ids=["steady", "resized"])
@pytest.mark.parametrize("digit_answers", [True, False], ids=["agy-1.6", "digit-needs-enter"])
@pytest.mark.parametrize(("first", "second", "result"), _CASES)
async def test_an_answer_to_the_waiting_request_arrives_once(
    agy: _Agy,
    web: _Web,
    first: _Request,
    second: _Request,
    result: dict[str, Any],
    digit_answers: bool,
    gap: bool,
) -> None:
    del second
    agy.waiting = [first]
    agy.digit_answers = digit_answers
    agy.gap_from_read = int(gap)

    await web.answer(result)

    assert agy.waiting == []
    assert len(agy.pressed) == (1 if digit_answers else 2)
    assert web.errors == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("first", "second", "result"), _CASES)
async def test_a_menu_that_shows_late_still_gets_its_answer(
    agy: _Agy,
    web: _Web,
    monkeypatch: pytest.MonkeyPatch,
    first: _Request,
    second: _Request,
    result: dict[str, Any],
) -> None:
    """The step waits, and for a second only the input box is on screen."""
    del second
    agy.waiting = [first]
    shows_at = agy.clock.now + 1.0
    shown = agy.shown
    monkeypatch.setattr(agy, "shown", lambda: shown() if agy.clock.now >= shows_at else [])

    await web.answer(result)

    assert agy.waiting == []
    assert len(agy.pressed) == 1
    assert web.errors == []


_LONG = "make test ARGS='--only the-slow-ones --twice --verbose'"


@pytest.mark.asyncio
@pytest.mark.parametrize("gaps", [1, 8], ids=["resized", "dragged"])
@pytest.mark.parametrize("read", range(1, 9))
@pytest.mark.parametrize("digit_answers", [True, False], ids=["agy-1.6", "digit-needs-enter"])
@pytest.mark.parametrize(
    ("request_", "result"),
    [pytest.param(_command(3, _LONG), _ANSWERS[name], id=name) for name in _ANSWERS]
    + [
        pytest.param(
            _question(3, f"May I run {_LONG}?"),
            {**_ACCEPT, "content": {"0": "Red"}},
            id="question",
        )
    ],
)
async def test_a_menu_cut_by_a_narrower_pane_is_read_again(
    agy: _Agy,
    web: _Web,
    request_: _Request,
    result: dict[str, Any],
    digit_answers: bool,
    read: int,
    gaps: int,
) -> None:
    """Its text and its rows end at the new edge for a moment, then agy redraws them."""
    agy.waiting = [request_]
    agy.digit_answers = digit_answers
    agy.gap_from_read = read
    agy.gaps = gaps
    agy.frame = resize._cut_then_footer_only

    await web.answer(result)

    assert agy.waiting == []
    assert len(agy.pressed) == (1 if digit_answers else 2)
    assert web.errors == []


@pytest.mark.asyncio
@pytest.mark.parametrize("reads", [0, 1, 2, 3])
@pytest.mark.parametrize(("first", "second", "result"), _CASES)
async def test_no_key_is_sent_while_agys_steps_cannot_be_read(
    agy: _Agy,
    web: _Web,
    first: _Request,
    second: _Request,
    result: dict[str, Any],
    reads: int,
) -> None:
    """agy stops answering after *reads* reads of its steps, at the latest after the digit."""
    del second
    agy.waiting = [first]
    agy.digit_answers = False
    agy.step_reads_left = reads

    await web.answer(result)

    before_the_first_key = 2 if web.delivered or reads == 0 else 1
    if reads <= before_the_first_key:
        assert agy.pressed == []
    assert (3, "Enter") not in agy.pressed or reads > before_the_first_key
    assert len(web.errors) == (1 if agy.waiting else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fixture", "command"),
    [
        ("approval_wrapped_1.6.5_62x50", "echo " + " ".join(f"word{i}" for i in range(40))),
        (
            "approval_hidden_lines_1.6.5_62x50",
            "cat <<'EOF' > f\nline one\n  line two\n\nline four\nEOF",
        ),
        (
            "approval_long_script_1.6.5_120x50",
            "\n".join(f"echo row {i} of a script" for i in range(80)),
        ),
        ("approval_short_scrolled_1.6.5_90x10", "touch x"),
        (
            "approval_wrap_scrolled_1.6.5_90x10",
            "echo " + " ".join(f"word{i}" for i in range(40)),
        ),
        (
            "approval_huge_scrolled_1.6.5_90x10",
            "\n".join(f"echo row {i} of a script" for i in range(80)),
        ),
    ],
    ids=["wrapped", "hidden-lines", "long-script", "top-off", "wrapped-top-off", "long-top-off"],
)
@pytest.mark.parametrize("changed", [False, True], ids=["same", "other-command"])
async def test_the_command_is_recognised_as_agy_draws_it(
    agy: _Agy, web: _Web, fixture: str, command: str, changed: bool
) -> None:
    """agy wraps a long command, or shows its first rows and how many it hides."""
    pane = (_FIXTURES / f"{fixture}.txt").read_text(encoding="utf-8")
    # A pane whose top scrolled off cannot show a different start, but a different end.
    asked = f"sudo {command[:-1]}z" if changed else command
    if changed and "huge_scrolled" in fixture:
        asked = "rm -rf build"
    agy.waiting = [_command(3, asked, pane)]

    await web.answer(_ANSWERS["always"])

    assert agy.pressed == ([] if changed else [(3, "3")])
    assert len(web.errors) == (1 if changed else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("result", "stays_open"), [(_ANSWERS["always"], False), (_ANSWERS["approve"], True)]
)
async def test_the_chat_says_when_an_answer_did_not_reach_agy(
    agy: _Agy, web: _Web, result: dict[str, Any], stays_open: bool
) -> None:
    """The error names the command and what the person can do now."""
    agy.waiting = [_command(3, "make test")]
    agy.gap_from_read = 1
    agy.gap_s = 1e9 if stays_open else resize._GAP_S
    agy.after_gap = lambda: agy.waiting.clear()

    await web.answer(result)

    assert agy.pressed == []
    assert len(web.errors) == 1
    error = web.errors[0]
    assert error["code"] == "antigravity_native_answer_not_delivered"
    assert "make test" in error["message"]
    assert ("answer it in the Terminal" in error["message"]) is stays_open


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [_ANSWERS["approve"], _ANSWERS["reject"]])
async def test_an_answer_agy_took_over_rpc_is_no_error(
    agy: _Agy, web: _Web, result: dict[str, Any]
) -> None:
    """agy 1.6 ends the step and closes its menu itself; nothing is left to dismiss."""
    agy.waiting = [_command(3, "make test")]
    agy.rpc_answers = True

    await web.answer(result)

    assert web.delivered == [3]
    assert agy.pressed == []
    assert web.errors == []


@pytest.mark.asyncio
async def test_an_answer_that_comes_after_its_request_ended_is_reported(
    agy: _Agy, web: _Web, monkeypatch: pytest.MonkeyPatch
) -> None:
    agy.waiting = [_command(3, "make test")]
    answered: Callable[..., Any] = agy.steps
    monkeypatch.setattr(agy, "steps", lambda *args: answered(*args) and [])

    await web.answer(_ANSWERS["approve"])

    assert web.delivered == []
    assert len(web.errors) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("shown", ["https://example.com/a", "https://example.com/other"])
async def test_a_menu_with_another_question_must_name_what_was_asked(
    agy: _Agy, web: _Web, shown: str
) -> None:
    """agy may word a request that is no command differently (assumed; none was captured)."""
    drawn = _command(3, "x").pane.replace("Run this command?", f"Allow reading {shown}?")
    request = _command(3, "https://example.com/a", drawn.replace("   x\n", ""))
    agy.waiting = [request]

    await web.answer(_ANSWERS["always"])

    same = shown.endswith("/a")
    assert agy.pressed == ([(3, "3")] if same else [])
    assert len(web.errors) == (0 if same else 1)
