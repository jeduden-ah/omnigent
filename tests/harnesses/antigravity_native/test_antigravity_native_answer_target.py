"""An answer from the web reaches the request it was given for, or the chat says it did not.

agy's RPC names the step an answer is for, while a key goes to whatever menu is on screen, whose
text the agent chooses. So no answer is ever typed. Measured on agy 1.5.25, 1.6.1 and 1.6.5: the
RPC also carries the rule that agy's own always-allow rows send.
The tests run the reader's own wiring, with agy's screen, its RPC steps and the server faked.
"""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.harnesses.antigravity_native import bridge, interactions, reader
from omnigent.harnesses.antigravity_native.rpc import AntigravityRpcError
from omnigent.harnesses.antigravity_native.steps import pending_interaction
from omnigent.server.schemas import ElicitationResult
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
    """What agy must be told, as its own menu tells it (``always`` into another file)."""
    rule = {"persistGrants": {"allow": [f"command({pattern})"]}}
    return {
        "approve": {"allow": True},
        "reject": {"allow": False},
        "session": {"allow": True, **rule},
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
        self.on_screen: _Request | None = None
        self.took: list[tuple[int, dict[str, Any]]] = []
        self.step_lag = 0  # step reads that still name an answered request, as in agy 1.6
        self.ignores_answers = False
        self.rpc_error: str | None = None
        self.step_reads_left = 1000
        self._answered: int | None = None

    def screen(self) -> str:
        return self.on_screen.pane if self.on_screen else super().screen()

    def steps(self, _port: int, _cascade_id: str) -> list[dict[str, Any]]:
        self.step_reads_left -= 1
        if self.step_reads_left < 0:
            raise httpx.ConnectError("agy does not answer")
        if self._answered is not None:
            self.step_lag -= 1
            if self.step_lag < 0:
                self.waiting = [r for r in self.waiting if r.index != self._answered]
        return [request.step() for request in self.waiting]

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

    async def answer(self, request: _Request, result: dict[str, Any]) -> None:
        """Answer *request* the way the web does."""
        pending = pending_interaction(request.step())
        assert pending is not None

        def _server(sent: httpx.Request) -> httpx.Response:
            event = json.loads(sent.content)
            assert event["data"]["item_type"] == "error"
            self.errors.append(event["data"]["item_data"])
            return httpx.Response(200, json={})

        async def _supervise(*_args: object, **kwargs: Any) -> None:
            await kwargs["on_pending_interaction"]("cascade-1", 1234, pending)

        async def _verdict(*_args: object, **_kwargs: object) -> ElicitationResult:
            return ElicitationResult.model_validate(result)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(reader, "supervise_reader", _supervise)
            patch.setattr(reader, "_request_agy_elicitation", _verdict)
            patch.setattr(reader, "get_trajectory_steps", self.agy.steps)
            patch.setattr(interactions, "handle_user_interaction", self.agy.answer)
            patch.setattr(interactions, "_ANSWER_TAKEN_WAIT_S", 0.05, raising=False)
            patch.setattr(interactions, "_ANSWER_TAKEN_POLL_S", 0.001, raising=False)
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
    """agy takes the call but keeps waiting: the person is sent to the Terminal, not typed for."""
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
    assert "answer it in the Terminal" in error["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", _ANSWERS)
@pytest.mark.parametrize(
    ("rpc_error", "acted", "outcome"),
    [
        ("read timed out", True, "may not have reached"),
        ("read timed out", False, "did not reach"),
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


@pytest.mark.asyncio
async def test_an_answer_that_comes_after_its_request_ended_is_reported(
    agy: _Agy, web: _Web
) -> None:
    await web.answer(_command(3, "make test"), _ANSWERS["approve"])

    assert agy.took == []
    [error] = web.errors
    assert "did not reach" in error["message"]
