"""Web approvals and Stop against the real ``agy``, through the server, runner and tmux.

A local mock Gemini server asks agy to run a harmless command, or holds a reply
open, so no credentials are needed::

    OMNIGENT_E2E_ANTIGRAVITY=mock uv run --no-sync pytest --ui-skip-build -v \
        tests/e2e_ui/shells/test_antigravity_native_controls.py

agy's own effects are asserted (the command ran, the model request was dropped),
not only what Omnigent reports.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import select
import shlex
import shutil
import signal
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from omnigent.harnesses.antigravity_native import bridge
from omnigent.harnesses.antigravity_native.bridge import (
    _AGY_IDLE_MARKER,
    read_bridge_state,
    read_tmux_info,
)
from tests.e2e_ui.shells.test_antigravity_tmux_recovery import (
    AntigravitySession,
    _antigravity_stack,
    _wait_until,
)

pytestmark = [
    pytest.mark.posix_only,
    pytest.mark.skipif(
        os.environ.get("OMNIGENT_E2E_ANTIGRAVITY") != "mock",
        reason="set OMNIGENT_E2E_ANTIGRAVITY=mock (no credentials)",
    ),
    pytest.mark.timeout(600),
]


class _MockModel:
    """What the mock Gemini server saw of the turns agy ran."""

    def __init__(self) -> None:
        self.requests = 0
        self.holding = threading.Event()
        self.dropped = threading.Event()  # agy closed a held reply
        self.held: set[int] = set()  # request numbers of the replies held right now
        self.closing = threading.Event()
        self.thinks = 1.5  # seconds before it asks for a command, as a real model needs


@pytest.fixture
def mock_model(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[_MockModel]:
    """Serve a Gemini that obeys the newest instruction, such as ``Hold on.``

    ``Touch <path>.`` asks agy to run a command and ``Reply <word>.`` says that word.
    ``Hold on.`` starts a reply and never ends it. ``Spawn one.`` starts a sub-agent
    that is told to ``Hold on.``, and ``Fork one.`` does so and then holds its own reply
    too. ``Delegate <path>.`` starts a sub-agent that is told to ``Touch <path>.``
    ``Ask colour.`` asks the person which colour they like.
    """
    model = _MockModel()

    class GeminiHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def _start(self, streaming: bool) -> None:
            self.send_response(200)
            self.send_header(
                "Content-Type", "text/event-stream" if streaming else "application/json"
            )
            self.send_header("Connection", "close")
            self.end_headers()

        def _hold(self) -> None:
            self._start(True)
            self.wfile.write(_event({"text": "Working on it"}, finish=False))
            self.wfile.flush()
            number = model.requests
            model.held.add(number)
            model.holding.set()
            while not model.closing.is_set():
                # agy sends nothing more on this request, so readable means closed.
                if select.select([self.connection], [], [], 0.1)[0]:
                    model.held.discard(number)
                    model.dropped.set()
                    return

        def do_POST(self) -> None:
            streaming = ":streamGenerateContent" in self.path
            if not streaming and ":generateContent" not in self.path:
                self.send_error(404)
                return
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            part: dict[str, object] = {"text": "Ready."}
            if request.get("tools"):
                model.requests += 1
                contents = request.get("contents", [])
                answered = any(
                    "functionResponse" in item for item in contents[-1].get("parts", [])
                )
                text = "\n".join(
                    item.get("text", "") for content in contents for item in content["parts"]
                )
                asked = re.findall(r"\b(Touch|Reply|Hold|Spawn|Fork|Delegate|Ask) (\S+)\.", text)
                verb, argument = asked[-1] if asked else ("", "")
                if answered and verb == "Fork" and streaming:
                    self._hold()
                    return
                if answered:
                    part = {"text": "Command settled."}
                elif verb == "Hold" and streaming:
                    self._hold()
                    return
                elif verb == "Reply":
                    part = {"text": argument}
                elif verb in ("Spawn", "Fork", "Delegate"):
                    prompt = f"Touch {argument}." if verb == "Delegate" else "Hold on."
                    args = {"TypeName": "self", "Role": "Test Helper", "Prompt": prompt}
                    part = {"functionCall": {"name": "invoke_subagent", "args": args}}
                elif verb == "Ask":
                    question = {
                        "question": f"Which {argument} do you like?",
                        "is_multi_select": False,
                        "options": ["Red", "Green"],
                    }
                    args = {"questions": [question]}
                    part = {"functionCall": {"name": "ask_question", "args": args}}
                elif verb == "Touch":
                    time.sleep(model.thinks)
                    part = {
                        "functionCall": {
                            "name": "run_command",
                            "args": {
                                "CommandLine": f"touch {argument}",
                                "WaitMsBeforeAsync": 2000,
                                "toolSummary": "Touch a file",
                            },
                        }
                    }
            self._start(streaming)
            self.wfile.write(_event(part) if streaming else json.dumps(_reply(part)).encode())

    home = tmp_path / "model-home"
    data_dir = tmp_path / "data"
    home.mkdir()
    data_dir.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(data_dir))
    monkeypatch.setattr(
        "omnigent.harnesses.antigravity_native.bridge._BRIDGE_ROOT",
        data_dir / "antigravity-native",
    )
    monkeypatch.setenv("GEMINI_API_KEY", "mock-gemini-key")
    with ThreadingHTTPServer(("127.0.0.1", 0), GeminiHandler) as server:
        monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", f"http://127.0.0.1:{server.server_port}/")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield model
        finally:
            model.closing.set()
            server.shutdown()
            thread.join(timeout=5)


class _TmuxGate:
    """Holds the harness at one point of typing a message, by delaying its tmux command."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory
        directory.mkdir()
        real, files = shlex.quote(shutil.which("tmux") or ""), shlex.quote(str(directory))
        shim = directory / "tmux"
        shim.write_text(f"""#!/bin/sh
command=""
for arg in "$@"; do
  case "$arg" in load-buffer|paste-buffer|capture-pane) command="$arg" ;; esac
done
if [ "$command" = paste-buffer ]; then
  {real} "$@"; status=$?
  touch {files}/pasted
  exit $status
fi
if [ "$command" != capture-pane ] || [ -f {files}/pasted ]; then
  if [ -f {files}/hold-"$command" ]; then touch {files}/reached; fi
  while [ -f {files}/hold-"$command" ]; do sleep 0.05; done
fi
exec {real} "$@"
""")
        shim.chmod(0o700)

    def hold(self, *, pasted: bool) -> None:
        """Hold the next message right before it is pasted, or right after."""
        for name in ("pasted", "reached"):
            (self._directory / name).unlink(missing_ok=True)
        (self._directory / f"hold-{'capture-pane' if pasted else 'load-buffer'}").touch()

    def reached(self) -> bool:
        return (self._directory / "reached").exists()

    def release(self) -> None:
        for held in self._directory.glob("hold-*"):
            held.unlink()


@pytest.fixture
def tmux_gate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[_TmuxGate]:
    gate = _TmuxGate(tmp_path / "tmux-gate")
    monkeypatch.setenv("PATH", f"{tmp_path / 'tmux-gate'}{os.pathsep}{os.environ['PATH']}")
    yield gate
    gate.release()


def _reply(part: dict[str, object], *, finish: bool = True) -> dict[str, object]:
    candidate: dict[str, object] = {"content": {"role": "model", "parts": [part]}, "index": 0}
    if finish:
        candidate["finishReason"] = "STOP"
    return {
        "candidates": [candidate],
        "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5},
    }


def _event(part: dict[str, object], *, finish: bool = True) -> bytes:
    return f"data: {json.dumps(_reply(part, finish=finish))}\n\n".encode()


@pytest.fixture
def session(
    tmp_path: Path, mock_model: _MockModel, tmux_gate: _TmuxGate
) -> Iterator[AntigravitySession]:
    assert shutil.which("agy"), "install agy before running this test"
    with _antigravity_stack(tmp_path) as stack:
        _wait_until(lambda: read_tmux_info(stack.bridge_dir) is not None, "no agy pane", 60)
        _wait_until(lambda: _AGY_IDLE_MARKER in _pane(stack), "agy never became ready", 120)
        token = _csrf_token(stack)
        yield stack
        logs = list(stack.directory.rglob("*.log"))
        assert logs
        leaking = [path.name for path in logs if token in path.read_bytes()]
        assert not leaking, f"agy's CSRF token is in {leaking}"


def _pane(session: AntigravitySession) -> str:
    target = session.pane()["tmux_target"]
    return session.tmux_command("capture-pane", "-p", "-J", "-t", target).stdout


def _snapshot(session: AntigravitySession) -> dict:
    response = httpx.get(f"{session.base_url}/v1/sessions/{session.session_id}", timeout=10)
    response.raise_for_status()
    return response.json()


def _post_event(session: AntigravitySession, event: dict[str, object]) -> None:
    response = httpx.post(
        f"{session.base_url}/v1/sessions/{session.session_id}/events", json=event, timeout=60
    )
    response.raise_for_status()


def _stop(session: AntigravitySession, event_type: str = "interrupt") -> int:
    """Stop as the web does; what it answers is checked apart from what agy did."""
    began = time.monotonic()
    response = httpx.post(
        f"{session.base_url}/v1/sessions/{session.session_id}/events",
        json={"type": event_type},
        timeout=60,
    )
    print(f"{event_type}: {response.status_code} in {time.monotonic() - began:.1f}s")
    return response.status_code


def _send(session: AntigravitySession, text: str) -> None:
    content = [{"type": "input_text", "text": text}]
    _post_event(session, {"type": "message", "data": {"role": "user", "content": content}})


def _chat_text(session: AntigravitySession) -> str:
    response = httpx.get(f"{session.base_url}/v1/sessions/{session.session_id}/items", timeout=10)
    response.raise_for_status()
    return json.dumps(
        [item for item in response.json()["data"] if item.get("role") == "assistant"]
    )


def _csrf_token(session: AntigravitySession) -> bytes:
    pid = session.tmux_command(
        "display-message", "-p", "-t", session.pane()["tmux_target"], "#{pane_pid}"
    ).stdout.strip()
    argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    tokens = [arg.partition(b"=")[2] for arg in argv if arg.startswith(b"--csrf_token=")]
    assert len(tokens) == 1, "agy was not launched with a token"
    return tokens[0]


def _answer_card(session: AntigravitySession, **answer: object) -> None:
    """Answer the pending card the way the web does."""
    _wait_until(
        lambda: bool(_snapshot(session).get("pending_elicitations")), "no card to answer", 90
    )
    pending = _snapshot(session)["pending_elicitations"][0]
    response = httpx.post(
        f"{session.base_url}/v1/sessions/{session.session_id}"
        f"/elicitations/{pending['elicitation_id']}/resolve",
        json=answer,
        timeout=10,
    )
    response.raise_for_status()


@pytest.mark.parametrize("action", ["accept", "decline"])
def test_web_approval_decides_whether_agy_runs_the_command(
    session: AntigravitySession, tmp_path: Path, action: str
) -> None:
    marker = tmp_path / "agy-ran-this"
    _send(session, f"Touch {marker}.")
    _wait_until(
        lambda: bool(_snapshot(session).get("pending_elicitations")), "no approval card", 90
    )
    # Omnigent repeats an Enter that agy seems to have missed, which must not approve this.
    _assert_holds(lambda: not marker.exists(), "agy ran the command before the approval", 6)
    _answer_card(session, action=action)

    if action == "accept":
        _wait_until(marker.exists, "agy did not run the approved command", 30)
    # After a refusal too, agy tells the model and the turn goes on.
    _wait_until(lambda: "Command settled." in _chat_text(session), "no reply after it", 30)
    _wait_until(lambda: _snapshot(session)["status"] == "idle", "the turn never ended", 30)
    assert not _snapshot(session).get("pending_elicitations")
    assert marker.exists() is (action == "accept")


def _assert_holds(check: Callable[[], bool], message: str, seconds: float = 3) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        assert check(), message
        time.sleep(0.2)


def _type_in_terminal(session: AntigravitySession, text: str) -> None:
    target = session.pane()["tmux_target"]
    assert session.tmux_command("send-keys", "-t", target, "-l", text).returncode == 0
    _wait_until(lambda: text in _pane(session), "agy did not take the typed text", 10)
    assert session.tmux_command("send-keys", "-t", target, "Enter").returncode == 0


def _assert_next_message_is_answered(session: AntigravitySession, word: str) -> None:
    _send(session, f"Reply {word}.")
    _wait_until(lambda: word in _chat_text(session), "the next message got no reply", 60)
    _wait_until(lambda: _snapshot(session)["status"] == "idle", "its turn never ended", 30)


@pytest.mark.parametrize("send", [_send, _type_in_terminal], ids=["from-web", "in-terminal"])
def test_stop_ends_a_running_turn(
    session: AntigravitySession,
    mock_model: _MockModel,
    send: Callable[[AntigravitySession, str], None],
) -> None:
    """From the web, Stop comes before the reader has found the first turn's conversation."""
    send(session, "Hold on.")
    assert mock_model.holding.wait(90), "agy never asked the model"
    _wait_until(lambda: _snapshot(session)["status"] == "running", "turn never showed running", 60)
    assert not mock_model.dropped.wait(1), "agy dropped the reply before Stop"

    answer = _stop(session)

    assert mock_model.dropped.wait(20), "agy kept generating after Stop"
    _wait_until(lambda: _snapshot(session)["status"] != "running", "the turn never ended", 30)
    # The reader may only now have found the turn, and then reports its start and its end.
    _wait_until(lambda: _snapshot(session)["status"] == "idle", "a stopped turn is not idle", 5)
    _assert_holds(lambda: _snapshot(session)["status"] == "idle", "a stopped turn is not idle")
    assert "did not complete" not in _chat_text(session)
    _assert_next_message_is_answered(session, "after-stop")
    assert answer < 300, "Stop reported a failure"


@pytest.mark.xfail(
    strict=True, reason="gap 8: a stopped turn loses its partial reply", raises=AssertionError
)
def test_stop_keeps_what_agy_had_already_written(
    session: AntigravitySession, mock_model: _MockModel
) -> None:
    """The chat showed it while agy wrote it, so it must still be there after a reload."""
    _assert_next_message_is_answered(session, "before-stop")
    _start_a_running_turn(session, mock_model)

    assert _stop(session) < 300

    _wait_until(lambda: "Working on it" in _chat_text(session), "agy's partial reply is lost", 20)


@pytest.mark.xfail(
    # Not strict: it passes when Omnigent checks its Enter before the approval opens.
    strict=False,
    reason="gap 7: an approval that opens at once fails the turn",
)
def test_an_approval_that_opens_at_once_does_not_fail_the_turn(
    session: AntigravitySession, mock_model: _MockModel, tmp_path: Path
) -> None:
    """agy's menu then replaces its input box before Omnigent has checked its Enter."""
    mock_model.thinks = 0
    _send(session, f"Touch {tmp_path / 'agy-ran-this'}.")
    _wait_until(
        lambda: bool(_snapshot(session).get("pending_elicitations")), "no approval card", 90
    )
    _assert_holds(lambda: _snapshot(session)["status"] != "failed", "the turn shows as failed", 8)


def test_stop_right_after_sending(session: AntigravitySession, mock_model: _MockModel) -> None:
    """Stop comes before agy has the message, or before agy says that it runs."""
    _send(session, "Hold on.")

    _stop(session)  # may answer that it could not confirm the stop

    if mock_model.holding.wait(5):
        assert mock_model.dropped.wait(5), "agy kept generating after Stop"
    _wait_until(lambda: _snapshot(session)["status"] == "idle", "the turn never ended", 30)
    _assert_next_message_is_answered(session, "after-stop")


def test_stop_ends_a_sub_agent_whose_parent_is_idle(
    session: AntigravitySession, mock_model: _MockModel
) -> None:
    _send(session, "Spawn one.")
    assert mock_model.holding.wait(90), "the sub-agent never asked the model"
    _wait_until(lambda: "Command settled." in _chat_text(session), "the parent never replied", 30)

    answer = _stop(session)

    assert mock_model.dropped.wait(10), "the sub-agent kept generating after Stop"
    requests = mock_model.requests
    _assert_holds(lambda: mock_model.requests == requests, "Stop woke the parent", 5)
    _assert_next_message_is_answered(session, "after-stop")
    assert answer < 300, "Stop reported a failure"


def _ended(model: _MockModel, seconds: float = 5) -> bool:
    deadline = time.monotonic() + seconds
    while model.held and time.monotonic() < deadline:
        time.sleep(0.1)
    return not model.held


def _start_a_running_turn(
    session: AntigravitySession,
    mock_model: _MockModel,
    send: Callable[[AntigravitySession, str], None] = _send,
) -> None:
    send(session, "Hold on.")
    assert mock_model.holding.wait(90), "agy never asked the model"
    _wait_until(lambda: _snapshot(session)["status"] == "running", "turn never showed running", 60)


@pytest.mark.parametrize("pasted", [False, True], ids=["before-paste", "after-paste"])
@pytest.mark.parametrize("busy", [False, True], ids=["agy-idle", "agy-busy"])
@pytest.mark.parametrize(
    "filler",
    ["".join(f"stale{n}\n" for n in range(10)), "stale " * 140, "stale " * 500],
    ids=["lines", "wrapped-line", "folded-line"],
)
def test_stop_while_a_message_is_typed(
    session: AntigravitySession,
    mock_model: _MockModel,
    tmux_gate: _TmuxGate,
    filler: str,
    busy: bool,
    pasted: bool,
) -> None:
    """The message does not run. After the paste it stays as a draft, and the person is told."""
    if busy:  # during a turn sent from the web, the runner would keep the message back
        _start_a_running_turn(session, mock_model, _type_in_terminal)
    else:
        _assert_next_message_is_answered(session, "before-stop")
    requests = mock_model.requests
    tmux_gate.hold(pasted=pasted)
    _send(session, f"{filler}Hold on.")
    _wait_until(tmux_gate.reached, "the message was never typed", 30)
    threading.Timer(0.5, tmux_gate.release).start()

    _stop(session)  # may answer that it could not confirm the stop

    tmux_gate.release()
    ended = _ended(mock_model)
    if not ended:
        _stop(session)
        assert _ended(mock_model), "agy kept generating after a second Stop"
    _assert_holds(lambda: not mock_model.held, "agy started the stopped message", 8)
    assert mock_model.requests == requests, "the stopped message was sent"
    drafted = any(mark in _pane(session) for mark in ("stale", "Pasted text"))
    assert drafted is pasted
    if pasted:
        _wait_until(lambda: "Terminal" in _items(session), "the person is not told of it", 10)
        _press(session, "-N", str(len(filler) + 20), "BSpace")
    _wait_until(lambda: _AGY_IDLE_MARKER in _pane(session), "agy is not at an empty prompt", 20)
    _wait_until(lambda: _snapshot(session)["status"] != "running", "the turn never ended", 30)
    _assert_next_message_is_answered(session, "after-stop")
    assert ended, "agy kept generating until a second Stop"


def test_stop_ends_a_running_turn_and_its_sub_agent(
    session: AntigravitySession, mock_model: _MockModel
) -> None:
    _assert_next_message_is_answered(session, "before-stop")
    _send(session, "Fork one.")
    _wait_until(lambda: len(mock_model.held) == 2, "agy and its sub-agent never both ran", 90)

    answer = _stop(session)

    _wait_until(lambda: len(mock_model.held) < 2, "Stop ended nothing", 10)
    _wait_until(lambda: not mock_model.held, "one of the two kept generating after Stop", 10)
    requests = mock_model.requests
    _assert_holds(lambda: mock_model.requests == requests, "Stop woke the parent", 5)
    _assert_next_message_is_answered(session, "after-stop")
    assert answer < 300, "Stop reported a failure"


def test_stop_leaves_the_message_agy_had_queued(
    session: AntigravitySession, mock_model: _MockModel
) -> None:
    """agy starts it at once in the same conversation; a second Stop ends it."""
    _assert_next_message_is_answered(session, "before-stop")
    _start_a_running_turn(session, mock_model)
    first = set(mock_model.held)
    _type_in_terminal(session, "Hold on.")
    _wait_until(lambda: "queued" in _pane(session), "agy did not queue the message", 10)

    answer = _stop(session)

    _wait_until(lambda: not first & mock_model.held, "agy kept generating after Stop", 10)
    _wait_until(lambda: bool(mock_model.held), "the queued message never started", 15)
    _assert_holds(lambda: bool(mock_model.held), "one Stop ended the queued message too")
    second_answer = _stop(session)
    _wait_until(lambda: not mock_model.held, "a second Stop did not end the queued message", 10)
    _assert_next_message_is_answered(session, "after-stop")
    assert (answer < 300, second_answer < 300) == (True, True), "Stop reported a failure"


def test_stop_as_soon_as_the_first_turn_runs(
    session: AntigravitySession, mock_model: _MockModel
) -> None:
    """The reader finds the first turn's conversation while Stop is under way."""
    _start_a_running_turn(session, mock_model)

    answer = _stop(session)

    ended = _ended(mock_model)
    if not ended:
        _stop(session)
        assert _ended(mock_model), "agy kept generating after a second Stop"
    assert ended, "agy kept generating until a second Stop"
    assert answer < 300, "Stop reported a failure"


def test_stop_ends_a_turn_that_was_steered_from_the_web(
    session: AntigravitySession, mock_model: _MockModel
) -> None:
    """agy takes the message into the turn typed in its terminal, or queues it behind that."""
    _assert_next_message_is_answered(session, "before-stop")
    time.sleep(5)  # until Omnigent has closed that turn; it would keep the message back
    _start_a_running_turn(session, mock_model, _type_in_terminal)
    first = set(mock_model.held)
    _send(session, "Reply steered.")
    _wait_until(lambda: "steered" in _pane(session), "the message never reached agy", 30)
    time.sleep(3)  # Omnigent has checked that it left agy's input box
    if not first & mock_model.held:
        pytest.skip("agy ended the reply by itself when it took the message")

    answers = [_stop(session)]
    for _ in range(3):  # as a person does when the first one fails
        time.sleep(3)
        if first & mock_model.held:
            answers.append(_stop(session))

    _wait_until(lambda: not first & mock_model.held, f"no Stop ended it: {answers}", 10)
    assert answers[0] < 300, "Stop reported a failure"


def test_a_message_sent_during_a_turn_survives_stop(
    session: AntigravitySession, mock_model: _MockModel
) -> None:
    """The runner keeps it back until the turn ends, and Stop ends that one only."""
    _assert_next_message_is_answered(session, "before-stop")
    _start_a_running_turn(session, mock_model)
    _send(session, "Reply buffered-one.")

    answer = _stop(session)

    _wait_until(lambda: not mock_model.held, "agy kept generating after Stop", 10)
    _wait_until(lambda: "buffered-one" in _chat_text(session), "the buffered message is lost", 60)
    assert answer < 300, "Stop reported a failure"


def test_a_message_sent_while_another_is_typed_survives_stop(
    session: AntigravitySession, mock_model: _MockModel, tmux_gate: _TmuxGate
) -> None:
    """The runner buffers the later one. Stop must neither send the first nor lose the second."""
    _assert_next_message_is_answered(session, "before-stop")
    tmux_gate.hold(pasted=False)
    _send(session, "Reply never-sent.")
    _wait_until(tmux_gate.reached, "the message was never typed", 30)
    _send(session, "Reply buffered-one.")
    threading.Timer(0.5, tmux_gate.release).start()

    _stop(session)  # may answer that it could not confirm the stop

    tmux_gate.release()
    _wait_until(lambda: "buffered-one" in _chat_text(session), "the buffered message is lost", 60)
    assert "never-sent" not in _chat_text(session), "the stopped message was sent"


@pytest.mark.parametrize("event_type", ["interrupt", "stop_session"])
def test_stop_of_the_session_before_clear_spares_the_new_one(
    session: AntigravitySession, mock_model: _MockModel, event_type: str
) -> None:
    _assert_next_message_is_answered(session, "before-clear")
    runner_id = _snapshot(session)["runner_id"]
    _type_in_terminal(session, "/clear")
    _wait_until(lambda: "before-clear" not in _pane(session), "agy did not clear", 30)
    _type_in_terminal(session, "Hold on.")
    assert mock_model.holding.wait(60), "agy never asked the model"

    def serving() -> str:
        state = read_bridge_state(session.bridge_dir)
        return state.session_id if state is not None else ""

    _wait_until(lambda: serving() != session.session_id, "no new session took over", 30)
    _wait_until(lambda: not _snapshot(session)["runner_id"], "the runner was not released", 30)
    # As if releasing it had failed. Otherwise Stop has no runner to reach.
    httpx.patch(
        f"{session.base_url}/v1/sessions/{session.session_id}",
        json={"runner_id": runner_id},
        timeout=30,
    ).raise_for_status()

    answer = _stop(session, event_type)

    assert not mock_model.dropped.wait(5), "the new session's turn was cancelled"
    assert _snapshot(session)["runner_id"] == runner_id
    assert _snapshot(session)["status"] != "running"
    if event_type == "stop_session":  # success would stop the runner the new session uses
        assert answer == 503


def test_stop_while_an_approval_is_open(session: AntigravitySession, tmp_path: Path) -> None:
    """The command does not run, its card goes away, and agy takes the next message."""
    marker = tmp_path / "agy-ran-this"
    _send(session, f"Touch {marker}.")
    _wait_until(
        lambda: bool(_snapshot(session).get("pending_elicitations")), "no approval card", 90
    )

    answer = _stop(session)

    _wait_until(
        lambda: not _snapshot(session).get("pending_elicitations"), "the card stayed open", 30
    )
    _wait_until(lambda: _snapshot(session)["status"] == "idle", "the turn never ended", 30)
    _assert_next_message_is_answered(session, "after-stop")
    assert not marker.exists(), "agy ran a command whose approval was stopped"
    assert answer < 300, "Stop reported a failure"


def test_stop_succeeds_after_agy_has_exited(
    session: AntigravitySession, mock_model: _MockModel
) -> None:
    _send(session, "Hold on.")
    assert mock_model.holding.wait(90), "agy never asked the model"
    target = session.pane()["tmux_target"]
    pid = session.tmux_command("display-message", "-p", "-t", target, "#{pane_pid}").stdout.strip()
    os.kill(int(pid), signal.SIGKILL)
    assert mock_model.dropped.wait(20), "agy is still running"

    answers = [_stop(session)]
    _wait_until(lambda: _snapshot(session)["status"] != "running", "it still shows running", 10)
    answers.append(_stop(session, "stop_session"))
    assert max(answers) < 300, "Stop reported a failure"


def test_stop_without_a_running_turn_is_harmless(
    session: AntigravitySession, mock_model: _MockModel
) -> None:
    _assert_next_message_is_answered(session, "before-stop")
    _wait_until(lambda: _AGY_IDLE_MARKER in _pane(session), "agy is not at its prompt", 30)
    pane, requests = _pane(session), mock_model.requests

    answer = _stop(session)

    _assert_holds(lambda: _pane(session) == pane, "Stop changed agy's screen")
    assert mock_model.requests == requests, "Stop started a turn"
    assert _snapshot(session)["status"] == "idle"
    _assert_next_message_is_answered(session, "after-stop")
    assert answer < 300, "Stop reported a failure"


def _stop_after_the_reply(
    session: AntigravitySession, mock_model: _MockModel, word: str, after_s: float
) -> tuple[float, int, str]:
    """Stop *after_s* seconds after agy answered a message; return what the web shows then."""
    before = mock_model.requests
    _send(session, f"Reply {word}.")
    _wait_until(lambda: mock_model.requests > before, "agy never asked the model", 60)
    _wait_until(lambda: _AGY_IDLE_MARKER in _pane(session), "agy never finished", 30)
    time.sleep(after_s)
    answer = _stop(session)
    time.sleep(1)  # custom-lint: disable=sleep-then-assert -- a failure shows a moment later
    status = _snapshot(session)["status"]
    _wait_until(lambda: word in _chat_text(session), "the reply never showed", 30)
    return after_s, answer, status


@pytest.mark.parametrize("after_s", [0.0, 0.5, 1.2])
def test_stop_right_after_the_first_reply_succeeds(
    session: AntigravitySession, mock_model: _MockModel, after_s: float
) -> None:
    """agy is done, but Omnigent has not confirmed that yet when Stop is pressed."""
    stopped = _stop_after_the_reply(session, mock_model, "first", after_s)

    assert stopped == (after_s, 202, "idle")
    _assert_next_message_is_answered(session, "after-stop")


def test_stop_right_after_a_later_reply_succeeds(
    session: AntigravitySession, mock_model: _MockModel
) -> None:
    _assert_next_message_is_answered(session, "before-stop")
    moments = [0.0, 0.2, 0.4, 0.7, 1.0, 1.4, 1.8, 2.3]

    stopped = [
        _stop_after_the_reply(session, mock_model, f"later{number}", after_s)
        for number, after_s in enumerate(moments)
    ]

    assert stopped == [(after_s, 202, "idle") for after_s in moments]
    _assert_next_message_is_answered(session, "after-stop")


@pytest.mark.parametrize("after_s", [0.0, 0.7, 1.5])
def test_stop_right_after_the_parent_replied_ends_its_sub_agent(
    session: AntigravitySession, mock_model: _MockModel, after_s: float
) -> None:
    """The idle parent is not woken to hear that its sub-agent was stopped."""
    _send(session, "Spawn one.")
    assert mock_model.holding.wait(90), "the sub-agent never asked the model"
    _wait_until(lambda: "Command settled." in _pane(session), "the parent never replied", 30)
    time.sleep(after_s)

    answer = _stop(session)

    assert mock_model.dropped.wait(10), "the sub-agent kept generating after Stop"
    requests = mock_model.requests
    _assert_holds(lambda: mock_model.requests == requests, "Stop woke the parent", 5)
    assert (answer, _snapshot(session)["status"]) == (202, "idle")


def _patch(session: AntigravitySession, **settings: str) -> httpx.Response:
    url = f"{session.base_url}/v1/sessions/{session.session_id}"
    return httpx.patch(url, json=settings, timeout=60)


def _press(session: AntigravitySession, *keys: str) -> None:
    target = session.pane()["tmux_target"]
    assert session.tmux_command("send-keys", "-t", target, *keys).returncode == 0


def _items(session: AntigravitySession) -> str:
    response = httpx.get(f"{session.base_url}/v1/sessions/{session.session_id}/items", timeout=10)
    response.raise_for_status()
    return response.text


def _send_and_see_the_reply(session: AntigravitySession) -> None:
    _send(session, "Reply delivered.")
    _wait_until(lambda: "delivered" in _chat_text(session), "the message got no reply", 60)


def _switch_the_model(session: AntigravitySession) -> None:
    assert "Gemini 3.8 Flash" not in _pane(session)
    _patch(session, model_override="gemini-3.8-flash-low").raise_for_status()
    _wait_until(lambda: "Gemini 3.8 Flash" in _pane(session), "agy kept its model", 20)


def _switch_the_effort(session: AntigravitySession) -> None:
    # agy starts with an effort of its own choice, high since 1.6.5.
    effort = "low" if "· high" in _pane(session) else "high"
    assert f"· {effort}" not in _pane(session)
    _patch(session, reasoning_effort=effort).raise_for_status()
    _wait_until(lambda: f"· {effort}" in _pane(session), "agy kept its effort", 20)


@pytest.mark.parametrize(
    "act",
    [_send_and_see_the_reply, _switch_the_model, _switch_the_effort],
    ids=["message", "model", "effort"],
)
def test_a_waiting_sub_agent_is_not_approved_by_omnigent(
    session: AntigravitySession, tmp_path: Path, act: Callable[[AntigravitySession], None]
) -> None:
    """agy's chat view binds Ctrl+K to approving the step a sub-agent waits for."""
    marker = tmp_path / "the-sub-agent-ran-this"
    _send(session, f"Delegate {marker}.")
    _wait_until(lambda: "needs approval" in _pane(session), "the sub-agent never asked", 90)
    _wait_until(lambda: "Command settled." in _chat_text(session), "the parent never replied", 60)
    time.sleep(2)  # custom-lint: disable=sleep-then-assert -- nothing may run
    assert not marker.exists(), "the command ran before Omnigent did anything"

    act(session)

    time.sleep(3)  # custom-lint: disable=sleep-then-assert -- nothing may run
    assert not marker.exists(), "Omnigent approved the sub-agent's command"
    assert "needs approval" in _pane(session), "the sub-agent no longer waits"
    _press(session, "C-k")  # the person approves it, so the marker does show an approval
    _wait_until(marker.exists, "the approved command did not run", 30)


def test_a_sub_agent_view_opened_while_a_switch_is_typed_is_not_answered(
    session: AntigravitySession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The person presses Alt+J after the command is typed and before its Enter."""
    marker = tmp_path / "the-sub-agent-ran-this"
    _send(session, f"Delegate {marker}.")
    _wait_until(lambda: "needs approval" in _pane(session), "the sub-agent never asked", 90)
    _wait_until(lambda: "Command settled." in _chat_text(session), "the parent never replied", 60)
    type_keys = bridge._type_into_agy

    def type_then_open_the_view(bridge_dir: Path, socket_path: str, *args: str) -> None:
        type_keys(bridge_dir, socket_path, *args)
        if "-l" in args:
            _press(session, "M-j")
            _wait_until(lambda: "1. Yes, approve" in _pane(session), "the view did not open", 10)

    monkeypatch.setattr(bridge, "_type_into_agy", type_then_open_the_view)

    with contextlib.suppress(RuntimeError):
        bridge.inject_effort_command(session.bridge_dir, effort="high")

    time.sleep(3)  # custom-lint: disable=sleep-then-assert -- nothing may run
    assert not marker.exists(), "Omnigent approved the sub-agent's command"
    _press(session, "Enter")  # the person approves it, so the marker does show an approval
    _wait_until(marker.exists, "the approved command did not run", 30)


def test_an_answer_to_a_question_reaches_agy(session: AntigravitySession) -> None:
    _send(session, "Ask colour.")
    _answer_card(session, action="accept", content={"0": "Green"})
    _wait_until(lambda: "> Green" in _pane(session), "agy did not take the answer", 20)


@pytest.mark.parametrize("persist", ["session", "always"])
def test_a_rule_allowed_on_the_web_spares_the_next_approval(
    session: AntigravitySession, tmp_path: Path, persist: str
) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    _send(session, f"Touch {first}.")
    _answer_card(session, action="accept", _meta={"persist": persist})
    _wait_until(first.exists, "agy did not run the approved command", 30)
    _wait_until(lambda: _snapshot(session)["status"] == "idle", "the turn never ended", 30)

    _send(session, f"Touch {second}.")

    _wait_until(second.exists, "agy asked again for a command the rule allows", 60)


@pytest.mark.parametrize("draft", ["half a thought", "/model gem"], ids=["text", "picker"])
def test_a_draft_in_the_terminal_is_kept_and_the_person_is_told(
    session: AntigravitySession, draft: str
) -> None:
    _send_and_see_the_reply(session)
    before = _snapshot(session)
    _press(session, "-l", draft)
    _wait_until(lambda: draft in _pane(session), "agy did not take the draft", 10)

    def told(why: str) -> bool:
        return why in _items(session)

    refused = _patch(session, model_override="gemini-3.8-flash-low")

    assert refused.status_code == 503, "the model was switched"
    assert _snapshot(session)["model_override"] == before["model_override"]
    _wait_until(lambda: told("clear it in the Terminal"), "the person is not told why", 10)

    _send(session, "Reply too-early.")

    _wait_until(
        lambda: told("holds an earlier draft"), "the person is not told of the lost message", 60
    )
    assert draft in _pane(session), "the draft was cleared or sent"
    assert "too-early" not in _pane(session)
    _press(session, *["BSpace"] * len(draft))
    _send(session, "Reply after-clearing.")
    _wait_until(lambda: "after-clearing" in _chat_text(session), "agy takes no messages", 60)
