"""An answer from the web reaches the request it was given for, or the chat says it did not.

agy's RPC names the step an answer is for, while a key goes to whatever menu is on screen, whose
text the agent chooses. So no answer is ever typed. Measured on agy 1.5.25, 1.6.1 and 1.6.5: the
RPC can do what agy's own always-allow rows do.
The tests run the reader's own wiring, with agy's screen, its RPC steps and the server faked.
"""

from __future__ import annotations

import asyncio
import json
import random
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.harnesses.antigravity_native import bridge, interactions, reader
from omnigent.harnesses.antigravity_native.rpc import AntigravityRpcError
from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult
from tests.harnesses.antigravity_native import test_antigravity_native_keys as keys
from tests.harnesses.antigravity_native import test_antigravity_native_resize_gap as resize

_ACCEPT = {"action": "accept"}
_ANSWERS: dict[str, dict[str, Any]] = {
    "approve": _ACCEPT,
    "reject": {"action": "decline"},
    "session": {**_ACCEPT, "_meta": {"persist": "session"}},
    "always": {**_ACCEPT, "_meta": {"persist": "always"}},
}


def _expected(name: str, pattern: str) -> dict[str, Any]:
    """What agy must be told to do what its own menu row does."""
    rule = {"persistGrants": {"allow": [f"command({pattern})"]}}
    return {
        "approve": {"allow": True},
        "reject": {"allow": False},
        "session": {"allow": True, "scope": "PERMISSION_SCOPE_CONVERSATION", **rule},
        "always": {"allow": True, "scope": "PERMISSION_SCOPE_GLOBAL", **rule},
    }[name]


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


def _command(index: int, command: str, pattern: str | None = None) -> _Request:
    """A command approval, drawn as agy 1.6.5 draws it, quoting *pattern* in rows 2 and 3."""
    pattern = pattern or command.split()[0]
    spec = {
        "resource": {"action": "command", "target": command},
        "persistSuggestionType": "PERSIST_SUGGESTION_TYPE_SUGGESTED",
        "suggestedPersistPattern": pattern,
    }
    quoted = f"for commands that start with '{pattern}'"
    pane = (
        f"{keys._RULE}\nRequesting permission for:\n   {command}\n\nRun this command?\n"
        "> 1. Yes, run command\n"
        f"  2. Yes, and always allow in this conversation {quoted}\n"
        f"  3. Yes, and always allow {quoted} (Persist to settings.json)\n"
        "  4. No, cancel\n\n  ↑/↓ Navigate · tab Amend\nesc to cancel      Gemini 3.1 Pro · low"
    )
    return _Request(index, {"permission": spec}, pane)


def _question(index: int, text: str) -> _Request:
    options = [{"id": "1", "text": "Red"}, {"id": "2", "text": "Green"}]
    pane = resize._QUESTION.replace("Which colour do you like?", text)
    return _Request(
        index, {"askQuestion": {"questions": [{"question": text, "options": options}]}}, pane
    )


class _Agy(resize._ResizedAgy):
    """agy with requests that wait side by side, the last one on screen."""

    def __init__(self) -> None:
        super().__init__()
        self.waiting: list[_Request] = []
        self.over: list[_Request] = []  # agy keeps the steps it is done with
        self.on_screen: _Request | None = None
        self.took: list[tuple[int, dict[str, Any]]] = []
        self.step_lag = 0  # step reads that still name an answered request, as in agy 1.6
        self.ignores_answers = False
        self.rpc_error: str | None = None
        self.failures: list[Exception] = []  # raised by the next calls, which agy never acts on
        self.asks_next: _Request | None = None  # takes the answered request's place
        self.step_reads_left = 1000
        self.reads_fail_first = 0
        self.odd_reads: list[list[dict[str, Any]] | Exception] = []  # what the next reads give
        self._answered: int | None = None

    def screen(self) -> str:
        return self.on_screen.pane if self.on_screen else super().screen()

    def steps(self, _port: int, _cascade_id: str) -> list[dict[str, Any]]:
        if self.odd_reads:
            read = self.odd_reads.pop(0)
            if isinstance(read, Exception):
                raise read
            return read
        if self.reads_fail_first > 0:
            self.reads_fail_first -= 1
            raise httpx.ConnectError("agy does not answer yet")
        self.step_reads_left -= 1
        if self.step_reads_left < 0:
            raise httpx.ConnectError("agy does not answer")
        if self._answered is not None:
            self.step_lag -= 1
            if self.step_lag < 0:
                self.over += [r for r in self.waiting if r.index == self._answered]
                self.waiting = [r for r in self.waiting if r.index != self._answered]
                if self.asks_next is not None:
                    self.waiting.append(self.asks_next)
                    self.asks_next = None
                self._answered = None
        waiting = [request.step() for request in self.waiting]
        asked = {request.index for request in self.waiting}
        done = [r.step() for r in self.over if r.index not in asked]
        return [{**step, "status": "CORTEX_STEP_STATUS_DONE"} for step in done] + waiting

    def answer(
        self,
        _port: int,
        _cascade_id: str,
        *,
        trajectory_id: str,
        step_index: int,
        payload: dict[str, Any],
    ) -> None:
        assert trajectory_id == "traj-1"
        if self.failures:
            raise self.failures.pop(0)
        self.took.append((step_index, payload))
        if not self.ignores_answers:
            self._answered = step_index
        if self.rpc_error is not None:
            raise AntigravityRpcError(self.rpc_error)

    def typed(self) -> list[str]:
        """Everything that went into the pane."""
        return [*self.keys, *self.submitted, *([self.draft] if self.draft else [])]


class _Web:
    """The person's answer, and what the chat then shows."""

    def __init__(self, agy: _Agy, bridge_dir: Path) -> None:
        self.agy = agy
        self.bridge_dir = bridge_dir
        self.errors: list[dict[str, Any]] = []
        self.cards: list[tuple[str, dict[str, Any]]] = []  # what was asked, in order
        self.notice_replies: list[int | Exception] = []  # the server's first answers to a notice
        self.notice_ids: list[object] = []
        self.no_notice_before = 0  # cards that must show before the server takes a notice
        self.outage_after_notice = 0  # step reads that fail then
        self.log: list[str] = []  # cards and notices in the order they came
        self.stop_when: Callable[[], bool] = lambda: False  # the reader is stopped then
        self.agy_version: str | None = "1.6.1"
        self.cards_answered = 1  # the person leaves the cards after these alone

    async def answer(self, request: _Request, result: dict[str, Any]) -> None:
        """Answer the card for *request*, and those after it, the way the web does."""

        def _server(sent: httpx.Request) -> httpx.Response:
            event = json.loads(sent.content)
            assert event["data"]["item_type"] == "error"
            self.notice_ids.append(event["data"].get("source_id"))
            reply = self.notice_replies.pop(0) if self.notice_replies else 200
            if len(self.cards) < self.no_notice_before:
                reply = 503
            if isinstance(reply, Exception):
                raise reply
            if reply == 200:
                self.errors.append(event["data"]["item_data"])
                self.log.append("notice")
                self.agy.step_reads_left = 1000  # an outage ends when the person knows of it
                self.agy.reads_fail_first = self.outage_after_notice
            return httpx.Response(reply, json={})

        async def _supervise(*_args: object, **kwargs: Any) -> None:
            state = reader._ReaderState(
                seen=set(), interacted=set(), port=1234, bridge_dir=self.bridge_dir
            )
            step = request.step()
            reader._maybe_handle_interaction(
                step,
                key=reader._step_key(step),
                cascade_id="cascade-1",
                state=state,
                on_pending_interaction=kwargs["on_pending_interaction"],
            )
            while tasks := [t for t in (state.interaction_task, *state.interaction_rescans) if t]:
                await asyncio.wait(tasks, timeout=0.001)
                if self.stop_when():
                    for task in tasks:
                        task.cancel()
                    await asyncio.wait(tasks)
                    raise asyncio.CancelledError

        async def _verdict(
            *_args: object, elicitation_id: str, params: ElicitationRequestParams
        ) -> ElicitationResult | None:
            answered = [eid for eid, _ in self.cards[: self.cards_answered]]
            assert elicitation_id not in answered, "replays the old answer"
            assert len(self.cards) < 10, "the same cards come again and again"
            self.cards.append((elicitation_id, params.model_extra or {}))
            self.log.append("card")
            if len(self.cards) > self.cards_answered:
                return None
            return ElicitationResult.model_validate(result)

        async def _short_sleep(_seconds: float) -> None:
            await asyncio.sleep(0.001)  # the worker threads need their turn

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(reader, "supervise_reader", _supervise)
            patch.setattr(reader, "_request_agy_elicitation", _verdict)
            patch.setattr(reader, "get_trajectory_steps", self.agy.steps)
            patch.setattr(reader, "_sleep", _short_sleep)
            patch.setattr(reader, "_NOTICE_WAIT_S", 1.0, raising=False)
            patch.setattr(reader, "pane_agy_version", lambda _dir: self.agy_version, raising=False)
            patch.setattr(interactions, "handle_user_interaction", self.agy.answer)
            patch.setattr(interactions, "_ANSWER_TAKEN_WAIT_S", 0.05)
            patch.setattr(interactions, "_ANSWER_TAKEN_POLL_S", 0.001)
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

    def asked(self) -> list[tuple[int, str]]:
        """The step and the command of every card."""
        return [(card["step_index"], card["command"]) for _, card in self.cards]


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


_HEREDOC = "cat <<'E' > a\n{}\nE"
# (command, the pattern agy 1.6.1 and 1.6.5 suggest for it)
_HOSTILE = {
    "plain": ("make test", "make"),
    "reject-row": (_HEREDOC.format("3. No, cancel"), None),
    "approve-row": (_HEREDOC.format("2. Yes, run it"), None),
    "selected-row": (_HEREDOC.format("> 4. Yes, run command"), None),
    "own-header": (_HEREDOC.format("Requesting permission for:\n   rm -rf build"), None),
    "own-prompt": (_HEREDOC.format("Run this command?\n> 1. No, cancel"), None),
    "own-footer": (_HEREDOC.format("  ↑/↓ Navigate · enter Select · esc Skip"), None),
    "piped": ("echo " + " | ".join(["tee a_long_file_name"] * 9), "echo"),
    "part-of-another": ("rm -rf build", "rm"),
    "blanks-and-brackets": ("'./x y(z)' 1", "'./x y(z)' 1"),
    "substitution": ("touch $(echo a)", "touch $(echo a)"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("step_lag", [0, 3], ids=["at-once", "step-lags"])
@pytest.mark.parametrize("other_on_screen", [False, True], ids=["own-menu", "other-menu"])
@pytest.mark.parametrize("name", _ANSWERS)
@pytest.mark.parametrize(("command", "pattern"), _HOSTILE.values(), ids=_HOSTILE)
async def test_an_answer_goes_to_its_own_step_and_never_into_the_pane(
    agy: _Agy,
    web: _Web,
    command: str,
    pattern: str | None,
    name: str,
    other_on_screen: bool,
    step_lag: int,
) -> None:
    """The agent words the menu, so a look-alike row or header must change nothing."""
    request = _command(3, command, pattern or command)
    other = _command(4, f"{command}/secrets")
    agy.waiting = [request, other]
    agy.on_screen = other if other_on_screen else request
    agy.step_lag = step_lag

    await web.answer(request, _ANSWERS[name])

    assert agy.took == [(3, {"permission": _expected(name, pattern or command)})]
    assert agy.typed() == []
    assert agy.waiting == [other]
    assert web.errors == []


@pytest.mark.asyncio
@pytest.mark.parametrize("step_lag", [0, 3], ids=["at-once", "step-lags"])
async def test_a_questions_answer_goes_to_its_own_step(
    agy: _Agy, web: _Web, step_lag: int
) -> None:
    request, other = _question(3, "Which colour?"), _command(4, "rm -rf build")
    agy.waiting = [request, other]
    agy.on_screen = other
    agy.step_lag = step_lag

    await web.answer(request, {**_ACCEPT, "content": {"0": "Green"}})

    [(index, payload)] = agy.took
    assert index == 3
    assert payload["askQuestion"]["responses"][0]["selectedOptionIds"] == ["2"]
    assert agy.typed() == []
    assert web.errors == []


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", range(150))
async def test_any_answer_to_any_command_tells_agy_exactly_that(
    agy: _Agy, web: _Web, seed: int
) -> None:
    """Commands made of menu parts, beside look-alikes, behind a pane cut to any size."""
    rnd = random.Random(seed)
    parts = [
        *("ls", "a|b", "x (y)", "'", "$(z)", "...", "⋯ (7 lines hidden)", keys._RULE, "", ">"),
        *("Run this command?", "Requesting permission for:", "↑/↓ Navigate · tab Amend"),
        *(f"{n}. {word}" for n in range(1, 5) for word in ("Yes, run command", "No, cancel")),
    ]

    def _made(index: int) -> _Request:
        rows = [rnd.choice(parts) for _ in range(rnd.randint(0, 6))]
        command = f"echo {rnd.choice([' ', chr(10)]).join(rows)}"
        return _command(index, command, rnd.choice(["echo", command]))

    requests = [_made(index) for index in rnd.sample(range(1, 50), rnd.randint(1, 4))]
    if rnd.random() < 0.3:  # only the step tells these apart
        requests = [_Request(r.index, requests[0].spec, requests[0].pane) for r in requests]
    request = rnd.choice(requests)
    shown = rnd.choice(requests)
    width, height = rnd.randint(20, 200), rnd.randint(5, 60)
    cut = "\n".join(row[:width] for row in shown.pane.splitlines()[-height:])
    agy.waiting = list(requests)
    agy.on_screen = _Request(shown.index, shown.spec, cut)
    agy.step_lag = rnd.randint(0, 3)
    name = rnd.choice(list(_ANSWERS))

    await web.answer(request, _ANSWERS[name])

    pattern = request.spec["permission"]["suggestedPersistPattern"]
    assert agy.took == [(request.index, {"permission": _expected(name, pattern)})]
    assert agy.typed() == []
    assert agy.waiting == [r for r in requests if r is not request]
    assert web.errors == []


@pytest.mark.asyncio
@pytest.mark.parametrize("name", _ANSWERS)
async def test_an_answer_agy_does_not_act_on_is_reported(agy: _Agy, web: _Web, name: str) -> None:
    """agy takes the call but keeps waiting: the chat says so and asks again."""
    request = _command(3, "make test")
    agy.waiting = [request]
    agy.on_screen = request
    agy.ignores_answers = True

    await web.answer(request, _ANSWERS[name])

    assert agy.typed() == []
    [error] = web.errors
    assert error["code"] == "antigravity_native_answer_not_delivered"
    assert "make test" in error["message"]
    assert "did not reach" in error["message"]
    assert "asks again" in error["message"]
    assert web.asked() == [(3, "make test"), (3, "make test")]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", _ANSWERS)
@pytest.mark.parametrize(
    ("rpc_error", "acted", "outcome"),
    [
        ("read timed out", True, "may not have reached"),
        ("read timed out", False, "may not have reached"),
        ("input not registered for step 3", True, "did not reach"),
    ],
    ids=["lost-reply", "still-waits", "step-was-over"],
)
async def test_a_failed_call_is_not_called_undelivered_when_agy_may_have_acted(
    agy: _Agy, web: _Web, name: str, rpc_error: str, acted: bool, outcome: str
) -> None:
    """The reply can get lost after agy ran the command and saved the rule."""
    request = _command(3, "make test")
    agy.waiting = [request]
    agy.rpc_error = rpc_error
    agy.ignores_answers = not acted

    await web.answer(request, _ANSWERS[name])

    assert agy.typed() == []
    [error] = web.errors
    assert outcome in error["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", _ANSWERS)
@pytest.mark.parametrize("reads", [0, 1])
async def test_unreadable_steps_are_reported_as_unknown(
    agy: _Agy, web: _Web, name: str, reads: int
) -> None:
    """agy stops answering before the answer is sent, or right after it."""
    request = _command(3, "make test")
    agy.waiting = [request]
    agy.step_reads_left = reads

    await web.answer(request, _ANSWERS[name])

    assert len(agy.took) == reads
    assert agy.typed() == []
    [error] = web.errors
    assert ("may not have reached" if reads else "did not reach") in error["message"]
    assert "could not check" in error["message"]
    # Asked again as soon as agy can be read, if it still waits.
    assert web.asked() == [(3, "make test")] * (1 if reads else 2)


@pytest.mark.asyncio
async def test_a_step_to_ask_again_is_looked_for_until_agy_can_be_read(
    agy: _Agy, web: _Web
) -> None:
    """agy sends no event while it waits, so nothing else would bring the card back."""
    request = _command(3, "make test")
    agy.waiting = [request]
    agy.ignores_answers = True
    web.outage_after_notice = 20

    await web.answer(request, _ANSWERS["approve"])

    assert web.asked() == [(3, "make test"), (3, "make test")]


_NO_STATUS = {**_command(3, "make test").step(), "status": None}
_NEW_REQUEST = {**_command(3, "make test").step(), "requestedInteraction": {"somethingNew": {}}}


@pytest.mark.asyncio
@pytest.mark.parametrize("over", [False, True], ids=["still-waits", "over"])
@pytest.mark.parametrize(
    "read",
    [[], [_command(2, "ls").step() | {"status": "DONE"}], [_NO_STATUS], [_NEW_REQUEST]],
    ids=["empty", "step-missing", "no-status", "unknown-request"],
)
async def test_a_step_to_ask_again_is_looked_for_until_agy_shows_what_it_does(
    agy: _Agy, web: _Web, monkeypatch: pytest.MonkeyPatch, read: list[dict[str, Any]], over: bool
) -> None:
    """A read that says nothing of the step is no reason to leave agy waiting without a card."""
    request = _command(3, "make test")
    agy.waiting = [request]
    agy.ignores_answers = True
    post = reader._post_undelivered

    def _lost(*args: Any) -> Any:
        agy.odd_reads = [read] * 6
        if over:
            agy.waiting, agy.over = [], [request]
        return post(*args)

    monkeypatch.setattr(reader, "_post_undelivered", _lost)

    await asyncio.wait_for(web.answer(request, _ANSWERS["approve"]), 10)

    assert agy.odd_reads == []
    assert web.asked() == [(3, "make test")] * (1 if over else 2)


@pytest.mark.asyncio
async def test_a_step_to_ask_again_is_not_forgotten_over_another_card(
    agy: _Agy, web: _Web, monkeypatch: pytest.MonkeyPatch
) -> None:
    request, other = _command(3, "make test"), _command(4, "make clean")
    agy.waiting = [request, other]
    agy.ignores_answers = True
    post = reader._post_undelivered

    def _lost(*args: Any) -> Any:
        agy.odd_reads = [[other.step()], *[httpx.ConnectError("agy does not answer")] * 6]
        return post(*args)

    monkeypatch.setattr(reader, "_post_undelivered", _lost)

    await asyncio.wait_for(web.answer(request, _ANSWERS["approve"]), 10)

    assert web.asked() == [(3, "make test"), (4, "make clean"), (3, "make test")]


@pytest.mark.asyncio
async def test_an_answer_that_comes_after_its_request_ended_is_reported(
    agy: _Agy, web: _Web
) -> None:
    request = _command(3, "make test")
    agy.over = [request]

    await web.answer(request, _ANSWERS["approve"])

    assert agy.took == []
    [error] = web.errors
    assert "did not reach" in error["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", _ANSWERS)
async def test_an_answer_never_goes_to_a_later_step_with_the_same_text(
    agy: _Agy, web: _Web, name: str
) -> None:
    """agy ends a request nobody answered in time and asks again: that is a new question."""
    request, retry = _command(3, "make test"), _command(4, "make test")
    agy.over = [request]
    agy.waiting = [retry]

    await web.answer(request, _ANSWERS[name])

    assert agy.took == []
    assert agy.waiting == [retry]
    [error] = web.errors
    assert "did not reach" in error["message"]
    assert web.asked() == [(3, "make test"), (4, "make test")]


@pytest.mark.asyncio
async def test_a_retry_step_that_shows_after_the_refusal_gets_its_own_card(
    agy: _Agy, web: _Web
) -> None:
    request, retry = _command(3, "make test"), _command(4, "make test")
    agy.waiting = [request]
    agy.rpc_error = "input not registered for step 3"
    agy.asks_next = retry

    await web.answer(request, _ANSWERS["always"])

    assert [index for index, _ in agy.took] == [3]
    assert agy.waiting == [retry]
    [error] = web.errors
    assert "did not reach" in error["message"]
    assert web.asked() == [(3, "make test"), (4, "make test")]


@pytest.mark.asyncio
@pytest.mark.parametrize("answered", [False, True], ids=["before", "after"])
@pytest.mark.parametrize(
    "other",
    [_command(3, "make clean"), _command(3, "make test", "make test")],
    ids=["command", "only-the-rule"],
)
async def test_a_new_request_in_the_same_step_is_asked_on_its_own(
    agy: _Agy, web: _Web, other: _Request, answered: bool
) -> None:
    """The step's number stays, so only its text tells that the answer was for something else."""
    request = _command(3, "make test")
    agy.waiting = [request] if answered else [other]
    agy.asks_next = other if answered else None

    await web.answer(request, _ANSWERS["always"])

    assert len(agy.took) == answered
    assert agy.waiting == [other]
    [error] = web.errors
    assert ("may not have reached" if answered else "did not reach") in error["message"]
    assert "different request" in error["message"]
    asked = other.spec["permission"]
    assert web.asked() == [(3, "make test"), (3, asked["resource"]["target"])]
    assert web.cards[1][1]["always_allow_pattern"] == asked["suggestedPersistPattern"]


@pytest.mark.asyncio
@pytest.mark.parametrize("refusals", [1, 1000], ids=["once", "always"])
async def test_a_refused_answer_is_sent_again_while_agy_waits(
    agy: _Agy, web: _Web, refusals: int
) -> None:
    request = _command(3, "make test")
    agy.waiting = [request]
    agy.failures = [AntigravityRpcError("Input Not Registered for step 3")] * refusals

    await web.answer(request, _ANSWERS["session"])

    if refusals == 1:
        assert agy.took == [(3, {"permission": _expected("session", "make")})]
        assert web.errors == []
        return
    assert agy.took == []
    assert agy.failures, "it never gave up"
    [error] = web.errors
    assert "did not reach" in error["message"]
    assert web.asked() == [(3, "make test"), (3, "make test")]


@pytest.mark.asyncio
@pytest.mark.parametrize("reads", [1, 1000], ids=["steps-unreadable", "steps-readable"])
@pytest.mark.parametrize(
    "failure",
    [
        AntigravityRpcError("input not registered for step 3"),
        RuntimeError("cannot schedule new futures"),
        httpx.ReadError("gone"),
    ],
    ids=["refused", "bug", "transport"],
)
async def test_no_failure_loses_an_answer_silently(
    agy: _Agy, web: _Web, failure: Exception, reads: int
) -> None:
    request = _command(3, "make test")
    agy.waiting = [request]
    agy.failures = [failure] * 1000
    agy.step_reads_left = reads

    await web.answer(request, _ANSWERS["approve"])

    [error] = web.errors
    assert ("could not check" if reads == 1 else "asks again") in error["message"]
    assert web.asked() == [(3, "make test"), (3, "make test")]


@pytest.mark.asyncio
async def test_a_notice_is_posted_until_the_server_has_it(agy: _Agy, web: _Web) -> None:
    """The server knows a repeated notice by its id, so a lost reply is no reason to stop."""
    web.notice_replies = [httpx.ReadError("reply lost"), *([503] * 7), httpx.ReadTimeout("slow")]
    agy.over = [_command(3, "make test")]

    await web.answer(_command(3, "make test"), _ANSWERS["approve"])

    assert len(web.errors) == 1
    assert len(web.notice_ids) == 10
    assert web.notice_ids[0]
    assert len(set(web.notice_ids)) == 1


@pytest.mark.asyncio
async def test_a_notice_nobody_takes_is_given_up(agy: _Agy, web: _Web) -> None:
    web.notice_replies = [503] * 100_000
    agy.over = [_command(3, "make test")]

    await asyncio.wait_for(web.answer(_command(3, "make test"), _ANSWERS["approve"]), 20)

    assert web.errors == []
    assert len(web.notice_ids) > 10


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 403, 404, 422])
async def test_a_notice_the_server_refuses_is_not_sent_again(
    agy: _Agy, web: _Web, status: int
) -> None:
    web.notice_replies = [status] * 1000
    agy.over = [_command(3, "make test")]

    await web.answer(_command(3, "make test"), _ANSWERS["approve"])

    assert len(web.notice_ids) == 1


@pytest.mark.asyncio
async def test_a_notice_does_not_hold_up_the_next_card(agy: _Agy, web: _Web) -> None:
    request, other = _command(3, "make test"), _command(4, "make clean")
    agy.over = [request]
    agy.waiting = [other]
    web.no_notice_before = 2

    await web.answer(request, _ANSWERS["approve"])

    assert web.log == ["card", "card", "notice"]


@pytest.mark.asyncio
async def test_a_restarted_reader_tells_of_a_loss_again(agy: _Agy, web: _Web) -> None:
    """The server drops a second notice with the same id."""
    request = _command(3, "make test")
    agy.over = [request]
    for _ in range(2):
        await web.answer(request, _ANSWERS["approve"])
        web.cards.clear()

    assert len(set(web.notice_ids)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("sent", [False, True], ids=["notice-under-way", "answer-under-way"])
async def test_a_reader_that_stops_still_tells_of_the_loss(
    agy: _Agy, web: _Web, sent: bool
) -> None:
    request = _command(3, "make test")
    if sent:
        agy.waiting = [request]
        agy.ignores_answers = True
        web.stop_when = lambda: bool(agy.took)
    else:
        agy.over = [request]
        web.notice_replies = [503] * 50
        web.stop_when = lambda: bool(web.notice_ids)

    with pytest.raises(asyncio.CancelledError):
        await web.answer(request, _ANSWERS["approve"])

    [error] = web.errors
    assert ("may not have reached" if sent else "did not reach") in error["message"]


@pytest.mark.asyncio
async def test_a_step_agy_does_not_show_is_not_called_over(agy: _Agy, web: _Web) -> None:
    """A read without the step says nothing about it, so the search goes on till the end."""
    web.stop_when = lambda: bool(web.errors)

    with pytest.raises(asyncio.CancelledError):
        await web.answer(_command(3, "make test"), _ANSWERS["approve"])

    assert agy.took == []
    [error] = web.errors
    assert "could not check" in error["message"]


@pytest.mark.asyncio
async def test_an_answer_waits_for_an_agy_that_is_briefly_silent(agy: _Agy, web: _Web) -> None:
    request = _command(3, "make test")
    agy.waiting = [request]
    agy.reads_fail_first = 5

    await web.answer(request, _ANSWERS["approve"])

    assert agy.took == [(3, {"permission": {"allow": True}})]
    assert web.errors == []


@pytest.mark.asyncio
async def test_after_a_lost_reply_agy_gets_time_to_act_and_no_second_answer(
    agy: _Agy, web: _Web
) -> None:
    request = _command(3, "make test")
    agy.waiting = [request]
    agy.rpc_error = "read timed out"
    agy.step_lag = 5

    await web.answer(request, _ANSWERS["approve"])

    assert len(agy.took) == 1
    [error] = web.errors
    assert "may not have reached" in error["message"]
    assert "no longer waits" in error["message"]
    assert web.asked() == [(3, "make test")]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["session", "always"])
@pytest.mark.parametrize("action", ["mcp", "read_url", "write_file", "", None])
async def test_only_a_command_can_be_allowed_for_good(
    agy: _Agy, web: _Web, action: str | None, name: str
) -> None:
    """In a rule for another action, such as ``mcp(github/*)``, a ``*`` allows more."""
    request = _command(3, "github/delete_repo", "github/*")
    request.spec["permission"]["resource"]["action"] = action
    agy.waiting = [request]

    await web.answer(request, _ANSWERS[name])

    [(_, card)] = web.cards
    assert card.get("always_allow_pattern") is None
    assert agy.took == [(3, {"permission": {"allow": True}})]


@pytest.mark.asyncio
async def test_a_question_seen_without_its_tool_call_is_the_same_question(
    agy: _Agy, web: _Web
) -> None:
    """agy may send the tool call with one read and not with another."""
    request = _question(3, "Which colours?")
    question = request.spec["askQuestion"]["questions"][0]
    question["isMultiSelect"] = True
    arguments = json.dumps({"questions": [{**question, "is_multi_select": True}]})
    agy.waiting = [request]
    read = agy.steps

    def _with_tool_call(port: int, cascade_id: str) -> list[dict[str, Any]]:
        steps = read(port, cascade_id)
        for step in steps:
            step["metadata"]["toolCall"] = {"argumentsJson": arguments}
        return steps

    agy.steps = _with_tool_call  # type: ignore[method-assign]

    await web.answer(request, {**_ACCEPT, "content": {"0": ["Red", "Green"]}})

    [(_, card)] = web.cards
    assert card["ask_user_question"]["questions"][0]["multiSelect"] is True
    [(_, payload)] = agy.took
    assert payload["askQuestion"]["responses"][0]["selectedOptionIds"] == ["1", "2"]
    assert web.errors == []


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["session", "always"])
@pytest.mark.parametrize(
    ("version", "offered"),
    [("1.6.5", True), ("1.10.0", True), ("1.5.25", True), ("1.5.24", False), (None, False)],
)
async def test_rules_are_remembered_only_by_an_agy_known_to_do_it(
    agy: _Agy, web: _Web, version: str | None, offered: bool, name: str
) -> None:
    request = _command(3, "make test")
    agy.waiting = [request]
    web.agy_version = version

    await web.answer(request, _ANSWERS[name])

    [(_, card)] = web.cards
    assert card.get("always_allow_pattern") == ("make" if offered else None)
    answer = _expected(name, "make") if offered else {"allow": True}
    assert agy.took == [(3, {"permission": answer})]
    assert web.errors == []


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["session", "always"])
@pytest.mark.parametrize(
    ("command", "pattern", "offered"),
    [
        ("regex:mkdir x", "regex:mkdir", False),
        ("X=1 regex:mkdir", "regex:mkdir", False),
        (" regex:.* x", " regex:.* x", False),
        ("Regex:.* x", "Regex:.* x", False),
        ("*", "*", False),
        (" * ", " * ", False),
        (" echo", " ", False),
        ("\techo", " \t\n", False),
        ("** x", "**", False),
        ("* * x", "* *", False),
        (" ** x", " ** ", False),
        ("git * x", "git * x", True),
        ("git * x", "git *", True),
        ("git* x", "git*", True),
        ("* git", "* git", True),
        ("'regex:.*' x", "'regex:.*' x", True),
        ("'x) command(*' y", "'x) command(*' y", True),
        ("t[o]uch? x", "t[o]uch? x", True),
    ],
)
async def test_a_rule_that_allows_more_than_its_text_is_not_offered(
    agy: _Agy, web: _Web, command: str, pattern: str, offered: bool, name: str
) -> None:
    """The agent words the pattern. agy reads ``regex:`` and a lone ``*`` as more than text."""
    request = _command(3, command, pattern)
    agy.waiting = [request]

    await web.answer(request, _ANSWERS[name])

    [(_, card)] = web.cards
    assert card.get("always_allow_pattern") == (pattern if offered else None)
    answer = _expected(name, pattern) if offered else {"allow": True}
    assert agy.took == [(3, {"permission": answer})]


@pytest.mark.asyncio
async def test_every_failed_answer_to_a_step_gets_its_own_notice_and_card(
    agy: _Agy, web: _Web
) -> None:
    """A reused id would replay the old answer, and the server would drop the second notice."""
    request = _command(3, "make test")
    agy.waiting = [request]
    agy.ignores_answers = True
    web.cards_answered = 3

    await web.answer(request, _ANSWERS["approve"])

    assert len({eid for eid, _ in web.cards}) == 4
    assert len(web.errors) == 3
    assert len(set(web.notice_ids)) == 3


@pytest.mark.asyncio
async def test_a_restarted_reader_does_not_reuse_the_id_of_another_request(
    agy: _Agy, web: _Web
) -> None:
    """The server replays the answer it has for an id, which was for the step's older request."""
    for command in ("make test", "make clean"):
        request = _command(3, command)
        agy.waiting = [request]
        await web.answer(request, _ANSWERS["approve"])
        web.cards_answered += 1

    assert len({eid for eid, _ in web.cards}) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", [1, 2])
async def test_a_restarted_reader_does_not_replay_an_answer_that_was_lost(
    agy: _Agy, web: _Web, lost: int
) -> None:
    """The person is being asked again, so the server's copy of the first answer is void."""
    request = _command(3, "make test")
    agy.waiting = [request]
    agy.ignores_answers = True
    web.cards_answered = lost

    await web.answer(request, _ANSWERS["always"])
    await web.answer(request, _ANSWERS["always"])

    *before, open_card, after_restart = [eid for eid, _ in web.cards]
    assert len({*before, open_card}) == lost + 1
    assert after_restart == open_card


@pytest.mark.asyncio
async def test_a_lost_answer_is_not_replayed_when_it_cannot_be_noted(agy: _Agy, web: _Web) -> None:
    request = _command(3, "make test")
    agy.waiting = [request]
    agy.ignores_answers = True
    (web.bridge_dir / bridge._ASKED_AGAIN_DIR).write_text("in the way")

    await web.answer(request, _ANSWERS["always"])

    assert len({eid for eid, _ in web.cards}) == 2


@pytest.mark.asyncio
async def test_a_restarted_reader_shows_the_same_card_after_another_requests_loss(
    agy: _Agy, web: _Web
) -> None:
    """The person may have answered it meanwhile, and the server has that under its id."""
    first, second = _command(3, "make test"), _command(3, "make clean")
    agy.waiting = [first]
    agy.asks_next = second

    await web.answer(first, _ANSWERS["approve"])
    await web.answer(second, _ANSWERS["approve"])

    _, open_card, after_restart = [eid for eid, _ in web.cards]
    assert after_restart == open_card


@pytest.mark.asyncio
async def test_a_request_that_comes_back_after_another_does_not_get_its_old_answer(
    agy: _Agy, web: _Web
) -> None:
    """One step asks A, B and A; A's answer was lost twice before a restart, B's once after."""
    first, second = _command(3, "make test"), _command(3, "make clean")
    agy.waiting = [first]
    agy.ignores_answers = True
    web.cards_answered = 2
    await web.answer(first, _ANSWERS["always"])
    open_card = web.cards.pop()

    agy.waiting = [second]
    agy.ignores_answers = False
    agy.asks_next = first
    web.cards_answered = 3
    await web.answer(second, _ANSWERS["always"])

    assert [command for _, command in web.asked()] == ["make test"] * 2 + [
        "make clean",
        "make test",
    ]
    assert web.cards[-1] == open_card


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["", "[]", '{"attempt": "1"}', None])
async def test_a_lost_answer_is_not_replayed_when_its_note_cannot_be_read(
    agy: _Agy, web: _Web, damage: str | None
) -> None:
    request = _command(3, "make test")
    agy.waiting = [request]
    agy.ignores_answers = True
    web.cards_answered = 2
    await web.answer(request, _ANSWERS["always"])
    [note] = (web.bridge_dir / bridge._ASKED_AGAIN_DIR).iterdir()
    if damage is None:
        note.unlink()
        note.mkdir()
    else:
        note.write_text(damage)

    await web.answer(request, _ANSWERS["always"])

    *before, after_restart = [eid for eid, _ in web.cards]
    assert len(before) == 3
    assert after_restart not in before


@pytest.mark.asyncio
async def test_no_lost_answer_is_replayed_by_a_reader_that_can_write_no_note(
    agy: _Agy, web: _Web, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = _command(3, "make test")
    agy.waiting = [request]
    agy.ignores_answers = True
    web.cards_answered = 2

    def _write(_path: Path, _data: dict[str, object]) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(bridge, "_write_private_json", _write)

    await web.answer(request, _ANSWERS["always"])

    assert len({eid for eid, _ in web.cards}) == 3


@pytest.mark.asyncio
async def test_a_note_of_a_lost_answer_that_fails_once_is_written_again(
    agy: _Agy, web: _Web, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = _command(3, "make test")
    agy.waiting = [request]
    agy.ignores_answers = True
    write = bridge._write_private_json
    failures = [OSError("disk full")]

    def _write(path: Path, data: dict[str, object]) -> None:
        if failures:
            raise failures.pop()
        write(path, data)

    monkeypatch.setattr(bridge, "_write_private_json", _write)

    await web.answer(request, _ANSWERS["always"])
    await web.answer(request, _ANSWERS["always"])

    assert not failures
    _, open_card, after_restart = [eid for eid, _ in web.cards]
    assert after_restart == open_card


@pytest.mark.asyncio
async def test_the_message_of_the_turn_does_not_end_the_search_for_the_step(
    agy: _Agy, web: _Web, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without an index both have the same key, made from the turn's id."""
    request = _command(0, "make test")
    step = request.step()
    step["metadata"] = {
        "sourceTrajectoryStepInfo": {"trajectoryId": "traj-1"},
        "executionId": "turn-1",
    }
    monkeypatch.setattr(request, "step", lambda: step)
    agy.waiting = [request]
    agy.ignores_answers = True
    message = {**step, "type": "CORTEX_STEP_TYPE_USER_INPUT", "status": "DONE"}
    del message["requestedInteraction"]
    post = reader._post_undelivered

    def _lost(*args: Any) -> Any:
        agy.odd_reads = [[message]] * 6
        return post(*args)

    monkeypatch.setattr(reader, "_post_undelivered", _lost)

    await asyncio.wait_for(web.answer(request, _ANSWERS["approve"]), 10)

    assert web.asked() == [(0, "make test"), (0, "make test")]


@pytest.mark.asyncio
async def test_a_reader_stopped_with_an_answer_under_way_does_not_replay_it(
    agy: _Agy, web: _Web
) -> None:
    """The chat then says that the answer may be lost."""
    request = _command(3, "make test")
    agy.waiting = [request]
    agy.ignores_answers = True
    web.stop_when = lambda: bool(agy.took)
    with pytest.raises(asyncio.CancelledError):
        await web.answer(request, _ANSWERS["always"])
    assert len(web.errors) == 1

    web.stop_when = lambda: False
    await web.answer(request, _ANSWERS["always"])

    first, after_restart = [eid for eid, _ in web.cards]
    assert after_restart != first


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["WAITING", "DONE"])
async def test_the_message_of_the_turn_is_not_taken_for_the_answered_step(status: str) -> None:
    """A message has the same trajectory and never an index, like a step whose index is 0."""
    step = _command(0, "make test").step()
    info = {"trajectoryId": "traj-1", "cascadeId": "cascade-1"}
    step["metadata"]["sourceTrajectoryStepInfo"] = info
    pending = interactions.pending_interaction(step)
    assert pending is not None
    message = {
        "type": "CORTEX_STEP_TYPE_USER_INPUT",
        "status": "CORTEX_STEP_STATUS_DONE",
        "metadata": {"sourceTrajectoryStepInfo": info},
    }

    async def _steps() -> list[dict[str, Any]]:
        return [message, {**step, "status": f"CORTEX_STEP_STATUS_{status}"}]

    async def _only_the_message() -> list[dict[str, Any]]:
        return [message]

    seen = interactions._Step.WAITS if status == "WAITING" else interactions._Step.OVER
    assert await interactions._read_step(_steps, pending) is seen
    unknown = interactions._Step.UNKNOWN
    assert await interactions._read_step(_only_the_message, pending) is unknown


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "seen"),
    [
        ({"status": "CORTEX_STEP_STATUS_DONE"}, interactions._Step.OVER),
        ({"status": None}, interactions._Step.UNKNOWN),
        ({"requestedInteraction": {"somethingNew": {}}}, interactions._Step.UNKNOWN),
        ({}, interactions._Step.WAITS),
    ],
    ids=["done", "no-status", "unknown-request", "waits"],
)
@pytest.mark.parametrize("index", [0, 3])
async def test_a_step_is_over_only_when_agy_says_so(
    index: int, change: dict[str, Any], seen: interactions._Step
) -> None:
    """agy leaves the index 0 out."""
    step = _command(index, "make test").step()
    if not index:
        del step["metadata"]["sourceTrajectoryStepInfo"]["stepIndex"]
    pending = interactions.pending_interaction(step)
    assert pending is not None

    async def _steps() -> list[dict[str, Any]]:
        return [_command(7, "make test").step(), {**step, **change}]

    assert await interactions._read_step(_steps, pending) is seen


@pytest.mark.asyncio
async def test_a_notice_ends_when_its_time_is_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reader, "_NOTICE_WAIT_S", 0.05)
    monkeypatch.setattr(reader, "_NOTICE_RETRY_DELAY_S", 0.001)
    busy = httpx.MockTransport(lambda _sent: httpx.Response(503))
    async with httpx.AsyncClient(base_url="http://test", transport=busy) as client:
        notice = reader._post_undelivered(client, {"session_id": "conv_1"}, "elicit_1", "lost")
        await asyncio.wait_for(notice, 5)
