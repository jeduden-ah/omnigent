"""Web approvals against the real ``agy``, through the server, runner and tmux.

A local mock Gemini server asks agy to run a harmless command, so no credentials
are needed::

    OMNIGENT_E2E_ANTIGRAVITY=mock uv run --no-sync pytest --ui-skip-build -v \
        tests/e2e_ui/shells/test_antigravity_native_controls.py

The command's own effect is asserted, not only what Omnigent reports.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from omnigent.harnesses.antigravity_native.bridge import _AGY_IDLE_MARKER, read_tmux_info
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


@pytest.fixture
def mock_model(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """Serve a Gemini that answers ``Touch <path>.`` with a command to run."""

    class GeminiHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            streaming = ":streamGenerateContent" in self.path
            if not streaming and ":generateContent" not in self.path:
                self.send_error(404)
                return
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            part: dict[str, object] = {"text": "Ready."}
            if request.get("tools"):
                contents = request.get("contents", [])
                answered = any(
                    "functionResponse" in item for item in contents[-1].get("parts", [])
                )
                text = "\n".join(
                    item.get("text", "") for content in contents for item in content["parts"]
                )
                if answered:
                    part = {"text": "Command settled."}
                elif touch := re.search(r"Touch (/\S+)\.", text):
                    part = {
                        "functionCall": {
                            "name": "run_command",
                            "args": {
                                "CommandLine": f"touch {touch[1]}",
                                "WaitMsBeforeAsync": 2000,
                                "toolSummary": "Touch a file",
                            },
                        }
                    }
            reply = {
                "candidates": [
                    {
                        "content": {"role": "model", "parts": [part]},
                        "finishReason": "STOP",
                        "index": 0,
                    }
                ],
                "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5},
            }
            payload = json.dumps(reply)
            body = (f"data: {payload}\n\n" if streaming else payload).encode()
            self.send_response(200)
            self.send_header(
                "Content-Type", "text/event-stream" if streaming else "application/json"
            )
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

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
            yield
        finally:
            server.shutdown()
            thread.join(timeout=5)


@pytest.fixture
def session(tmp_path: Path, mock_model: None) -> Iterator[AntigravitySession]:
    assert shutil.which("agy"), "install agy before running this test"
    with _antigravity_stack(tmp_path) as stack:
        _wait_until(lambda: read_tmux_info(stack.bridge_dir) is not None, "no agy pane", 60)
        _wait_until(lambda: _AGY_IDLE_MARKER in _pane(stack), "agy never became ready", 120)
        yield stack
        _assert_no_csrf_token_in_logs(stack)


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


def _send(session: AntigravitySession, text: str) -> None:
    content = [{"type": "input_text", "text": text}]
    _post_event(session, {"type": "message", "data": {"role": "user", "content": content}})


def _chat_text(session: AntigravitySession) -> str:
    response = httpx.get(f"{session.base_url}/v1/sessions/{session.session_id}/items", timeout=10)
    response.raise_for_status()
    return json.dumps(
        [item for item in response.json()["data"] if item.get("role") == "assistant"]
    )


def _assert_no_csrf_token_in_logs(session: AntigravitySession) -> None:
    pid = session.tmux_command(
        "display-message", "-p", "-t", session.pane()["tmux_target"], "#{pane_pid}"
    ).stdout.strip()
    argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    tokens = [arg.partition(b"=")[2] for arg in argv if arg.startswith(b"--csrf_token=")]
    assert len(tokens) == 1, "agy was not launched with a token"
    logs = list(session.directory.rglob("*.log"))
    assert logs
    leaking = [path.name for path in logs if tokens[0] in path.read_bytes()]
    assert not leaking, f"agy's CSRF token is in {leaking}"


@pytest.mark.parametrize("action", ["accept", "decline"])
def test_web_approval_decides_whether_agy_runs_the_command(
    session: AntigravitySession, tmp_path: Path, action: str
) -> None:
    marker = tmp_path / "agy-ran-this"
    _send(session, f"Touch {marker}.")
    _wait_until(
        lambda: bool(_snapshot(session).get("pending_elicitations")), "no approval card", 90
    )
    assert not marker.exists(), "agy ran the command before the approval"
    pending = _snapshot(session)["pending_elicitations"][0]

    response = httpx.post(
        f"{session.base_url}/v1/sessions/{session.session_id}"
        f"/elicitations/{pending['elicitation_id']}/resolve",
        json={"action": action},
        timeout=10,
    )
    response.raise_for_status()

    if action == "accept":
        _wait_until(marker.exists, "agy did not run the approved command", 30)
        _wait_until(lambda: "Command settled." in _chat_text(session), "no reply after it", 30)
    _wait_until(lambda: _snapshot(session)["status"] == "idle", "the turn never ended", 30)
    assert not _snapshot(session).get("pending_elicitations")
    assert marker.exists() is (action == "accept")
