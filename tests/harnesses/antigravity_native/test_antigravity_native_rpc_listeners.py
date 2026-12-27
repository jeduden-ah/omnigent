"""agy replies must reach the chat whichever RPC listeners agy opens.

agy 1.5.25 opened two loopback ports, "HTTPS (gRPC)" (the connect-RPC surface)
and "HTTP". agy 1.6.1 opens one, "HTTP", and serves the connect-RPC there. An agy
that opens only the HTTPS port is covered as well. These
tests run a stand-in agy as a real process in a real tmux pane, so pane lookup,
port attribution, the CSRF token and the transport are all the production code.
Only Omnigent's own HTTP server is mocked. The two-listener cases are controls:
the same stand-in and assertions, with the listeners the reader already handles.
"""

from __future__ import annotations

import asyncio
import datetime
import ipaddress
import json
import logging
import os
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from omnigent.entities.session_resources import SessionResourceView
from omnigent.harnesses.antigravity_native import bridge, interrupt, reader, rpc
from omnigent.harnesses.antigravity_native.bridge import (
    AntigravityNativeBridgeState,
    agy_conversation_db,
    bridge_dir_for_bridge_id,
    interrupt_turn_via_tui,
    read_bridge_state,
    write_bridge_state,
    write_tmux_target,
)
from omnigent.harnesses.antigravity_native.interactions import bridge_interaction
from omnigent.harnesses.antigravity_native.steps import PendingInteraction, pending_interaction
from omnigent.runner import create_runner_app
from omnigent.runner.app import _session_event_queues_ref
from omnigent.runner.native import interrupt as native_interrupt
from omnigent.runner.native import orchestration
from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult
from tests.runner.conftest import (
    _build_app_for_spec,
    _FakeProcessManager,
    _runner_client,
    _ScriptedHarnessClient,
)
from tests.runner.helpers import NullServerClient
from tests.runner.native_helpers import _harness_spec

pytestmark = [
    pytest.mark.posix_only,
    pytest.mark.skipif(shutil.which("tmux") is None, reason="needs tmux"),
]

_STEPS = Path(__file__).parents[2] / "fixtures" / "antigravity" / "steps"
_SESSION_ID = "conv_rpc_listeners"
_CASCADE_ID = "efb134b2-d69f-43de-bb54-c9ece346d8a3"
_OTHER_CASCADE_ID = "157ecef6-43aa-4a37-ad16-cb4f40e04b95"

# Which ports agy opens, as its launch log names them.
_LISTENERS = [
    pytest.param(("HTTPS (gRPC)", "HTTP"), id="agy-1.5.25-https-and-http"),
    pytest.param(("HTTP",), id="agy-1.6.1-http-only"),
    pytest.param(("HTTPS (gRPC)",), id="https-only"),
]

# Stand-in agy. When it opens a TLS port the connect-RPC is there and the plain
# port 404s; when it opens only a plain port the connect-RPC is on that one.
_FAKE_AGY = r"""
import datetime, json, os, ssl, struct, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

config = json.load(open(sys.argv[1]))
flags = dict(arg.split("=", 1) for arg in sys.argv[2:])
service = "/exa.language_server_pb.LanguageServerService/"
cascade = config["cascade_id"]
summaries = {
    cascade: {
        "trajectoryId": cascade,
        "status": "CASCADE_RUN_STATUS_" + ("RUNNING" if config["running"] else "IDLE"),
        "trajectoryType": "CORTEX_TRAJECTORY_TYPE_CASCADE",
        "lastUserInputTime": "2026-12-25T12:35:29.232919Z",
        "lastModifiedTime": "2026-12-25T12:35:32.565300Z",
    }
}
if config["also_running"]:
    other = dict(summaries[cascade], trajectoryId=config["also_running"])
    summaries[config["also_running"]] = other
if config["running_sub_agent"]:
    child = dict(summaries[cascade], trajectoryId=config["running_sub_agent"])
    child["status"] = "CASCADE_RUN_STATUS_RUNNING"
    child["trajectoryMetadata"] = {"parentConversationId": cascade, "rootConversationId": cascade}
    summaries[config["running_sub_agent"]] = child
if config["never_typed_into"]:
    unused = dict(summaries[cascade], trajectoryId=config["never_typed_into"])
    unused["status"] = "CASCADE_RUN_STATUS_IDLE"
    del unused["lastUserInputTime"]
    summaries[config["never_typed_into"]] = unused


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")


def frame(flag, body):
    data = json.dumps(body).encode()
    return struct.pack(">BI", flag, len(data)) + data


class Handler(BaseHTTPRequestHandler):
    serves_rpc = True

    def log_message(self, *args):
        pass

    def reply(self, status, body, content_type="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if not self.serves_rpc or not self.path.startswith(service):
            return self.reply(404, b"404 page not found")
        if self.headers.get("x-codeium-csrf-token") != flags["--csrf_token"]:
            return self.reply(401, b'{"code":"unauthenticated"}')
        method = self.path[len(service):]
        with open(config["calls"], "a") as calls:
            calls.write(json.dumps([method, raw.decode("latin-1")]) + "\n")
        fault = config["faults"].get(method)
        if fault and fault.get("spares", 0) > 0:
            fault["spares"] -= 1  # this call is still answered as usual
        elif fault and fault.get("cascadeId") in (None, json.loads(raw).get("cascadeId")):
            time.sleep(fault.get("delay", 0))
            if "body" in fault:
                return self.reply(fault.get("status", 200), fault["body"].encode())
        if method == "StreamAgentStateUpdates":
            steps = {"mainTrajectoryUpdate": {"stepsUpdate": {"steps": config["steps"]}}}
            body = frame(0, {"update": steps}) + frame(2, {})
            return self.reply(200, body, "application/connect+json")
        if method == "GetConversationMetadata":
            asked = json.loads(raw).get("conversationId")
            if asked not in summaries:
                return self.reply(500, b'{"message":"trajectory not found"}')
            answer = {"metadata": {"rootConversationId": asked}}
        else:
            answer = {
                "Heartbeat": {},
                "GetAllCascadeTrajectories": {"trajectorySummaries": summaries},
                "GetCascadeTrajectorySteps": {"steps": config["steps"]},
                "GetAvailableModels": {"response": {"models": {}}},
                "HandleCascadeUserInteraction": {},
                "CancelCascadeSteps": {},
                "CancelCascadeInvocation": {},
                "SendUserCascadeMessage": {},
            }.get(method)
        if method == "SendUserCascadeMessage":
            typed_into = summaries[json.loads(raw)["cascadeId"]]
            typed_into["status"] = "CASCADE_RUN_STATUS_RUNNING"
            typed_into["lastUserInputTime"] = now()
        if method == "CancelCascadeInvocation":
            cancelled = summaries.get(json.loads(raw).get("cascadeId"), {})
            cancelled["status"] = "CASCADE_RUN_STATUS_IDLE"
            if starts := config.pop("starts_on_cancel", None):
                started = summaries.setdefault(starts, dict(cancelled, trajectoryId=starts))
                started["status"] = "CASCADE_RUN_STATUS_RUNNING"
                started["lastUserInputTime"] = now()
                if starts != cascade:  # a sub-agent
                    started["trajectoryMetadata"] = {
                        "parentConversationId": cascade, "rootConversationId": cascade
                    }
        if answer is None:
            return self.reply(404, b"{}")
        self.reply(200, json.dumps(answer).encode())


prefix = "I1225 13:34:43.940672      19 server.go:"
lines = [prefix + "3993] Starting language server process with pid %d" % os.getpid()]
ports = {}
has_tls = "HTTPS (gRPC)" in config["listeners"]
for listener in config["listeners"]:
    tls = listener != "HTTP"
    handler = type("H", (Handler,), {"serves_rpc": tls or not has_tls})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    if tls:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(config["cert"])
        server.socket = context.wrap_socket(
            server.socket, server_side=True, do_handshake_on_connect=False
        )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    ports[listener] = server.server_port
    lines.append(
        prefix + "1841] Language server listening on random port at %d for %s"
        % (server.server_port, listener)
    )
with open(flags["--log-file"], "w") as log:
    log.write("\n".join(lines) + "\n")
with open(config["ready"] + ".tmp", "w") as out:
    json.dump({"pid": os.getpid(), "ports": ports}, out)
os.rename(config["ready"] + ".tmp", config["ready"])
threading.Event().wait()
"""


class _Agy:
    """One session's agy: a tmux pane, its bridge dir, and the port its RPC is on."""

    def __init__(
        self, bridge_dir: Path, socket: Path, pid: int, rpc_port: int, csrf_token: str
    ) -> None:
        self.bridge_dir = bridge_dir
        self.socket = socket
        self.pid = pid
        self.rpc_port = rpc_port
        self.csrf_token = csrf_token

    def calls(self, method: str) -> list[dict[str, Any]]:
        """The bodies of the authorized requests agy received for ``method``."""
        path = self.bridge_dir / "calls"
        lines = path.read_text().splitlines() if path.exists() else []
        return [json.loads(raw) for name, raw in map(json.loads, lines) if name == method]

    def bind(self, cascade_id: str = _CASCADE_ID) -> None:
        """Record the session's conversation id, as the cold start and the reader do."""
        state = AntigravityNativeBridgeState(session_id=_SESSION_ID, conversation_id=cascade_id)
        write_bridge_state(self.bridge_dir, state)

    def is_running(self, cascade_id: str = _CASCADE_ID) -> bool:
        """Whether agy itself says that conversation's turn is still going."""
        assert rpc.resolve_language_server_port(_CASCADE_ID) == self.rpc_port
        summaries = rpc.get_all_cascade_trajectories(self.rpc_port)["trajectorySummaries"]
        assert isinstance(summaries, dict)
        return summaries[cascade_id]["status"] == "CASCADE_RUN_STATUS_RUNNING"

    def tmux(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["tmux", "-S", str(self.socket), *args], capture_output=True, text=True, timeout=10
        )

    def exit(self, *, keep_pane: bool = False) -> None:
        """agy ends on its own; its pane closes with it unless tmux is told to keep it."""
        if keep_pane:
            assert self.tmux("set-option", "-g", "remain-on-exit", "on").returncode == 0
        os.kill(self.pid, signal.SIGKILL)
        deadline = time.monotonic() + 10
        while True:
            pane = self.tmux("display-message", "-p", "-t", "main", "#{pane_dead}")
            if pane.stdout.strip() == "1" if keep_pane else pane.returncode != 0:
                return
            assert time.monotonic() < deadline, "the pane outlived agy"
            time.sleep(0.02)

    def pane_text(self) -> str:
        """What the pane shows; the stand-in reads no input, so typed keys are echoed there."""
        return subprocess.run(
            ["tmux", "-S", str(self.socket), "capture-pane", "-p", "-t", "main"],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        ).stdout.strip()


StartAgy = Callable[..., _Agy]


def _self_signed_pem() -> bytes:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ) + cert.public_bytes(serialization.Encoding.PEM)


def _step(name: str) -> dict[str, Any]:
    step: dict[str, Any] = json.loads((_STEPS / f"{name}.json").read_text())
    return step


def _planner_step() -> dict[str, Any]:
    return _step("planner_response_text")


@pytest.fixture
def start_agy(monkeypatch: pytest.MonkeyPatch) -> Iterator[StartAgy]:
    """Start stand-in agys in tmux; discovery sees these and no other agy on the machine."""
    # A tmux socket path must stay under ~108 bytes, which tmp_path can exceed.
    root = Path(tempfile.mkdtemp(prefix="agy-", dir="/tmp"))
    started: list[_Agy] = []
    sockets: list[Path] = []
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", root / "bridges")
    monkeypatch.setattr(rpc, "_RPC_PORT_OWNERS", OrderedDict())
    list_agy_pids = rpc._list_agy_pids
    monkeypatch.setattr(
        rpc,
        "_list_agy_pids",
        lambda: [pid for pid in list_agy_pids() if pid in {agy.pid for agy in started}],
    )
    (root / "bin").mkdir()
    executable = root / "bin" / "agy"  # discovery matches argv[0] ending in /bin/agy
    executable.symlink_to(sys.executable)
    script = root / "server.py"
    script.write_text(_FAKE_AGY)
    cert = root / "cert.pem"
    cert.write_bytes(_self_signed_pem())

    def start(
        listeners: tuple[str, ...],
        cascade_id: str = _CASCADE_ID,
        steps: list[dict[str, Any]] | None = None,
        running: bool = False,
        never_typed_into: str | None = None,
        also_running: str | None = None,
        running_sub_agent: str | None = None,
        starts_on_cancel: str | None = None,
        faults: dict[str, dict[str, Any]] | None = None,
    ) -> _Agy:
        # The first agy is the session's own, where the runner looks for it.
        bridge_dir = bridge_dir_for_bridge_id(
            _SESSION_ID if not sockets else f"other{len(sockets)}"
        )
        bridge_dir.mkdir(mode=0o700, parents=True)
        socket = root / f"tmux{len(sockets)}.sock"
        ready = bridge_dir / "ready.json"
        config = bridge_dir / "config.json"
        config.write_text(
            json.dumps(
                {
                    "listeners": listeners,
                    "cascade_id": cascade_id,
                    "steps": steps or [_planner_step()],
                    "running": running,
                    "never_typed_into": never_typed_into,
                    "also_running": also_running,
                    "running_sub_agent": running_sub_agent,
                    "starts_on_cancel": starts_on_cancel,
                    "faults": faults or {},
                    "calls": str(bridge_dir / "calls"),
                    "cert": str(cert),
                    "ready": str(ready),
                }
            )
        )
        csrf_token = secrets.token_urlsafe(32)
        command = shlex.join(
            [
                str(executable),
                str(script),
                str(config),
                f"--csrf_token={csrf_token}",
                f"--log-file={bridge_dir / 'agy.log'}",
            ]
        )
        sockets.append(socket)
        subprocess.run(
            [
                *("tmux", "-S", str(socket), "-f", "/dev/null"),
                *("new-session", "-d", "-s", "main"),
                f"exec {command} 2>{shlex.quote(str(bridge_dir / 'stderr'))}",
            ],
            check=True,
            timeout=10,
        )
        deadline = time.monotonic() + 20
        while not ready.exists():
            if time.monotonic() > deadline:
                stderr = bridge_dir / "stderr"
                pytest.fail(f"agy never started: {stderr.read_text() if stderr.exists() else ''}")
            time.sleep(0.02)
        info = json.loads(ready.read_text())
        agy = _Agy(bridge_dir, socket, info["pid"], info["ports"][listeners[0]], csrf_token)
        started.append(agy)
        write_tmux_target(bridge_dir, socket_path=socket, tmux_target="main")
        return agy

    try:
        yield start
    finally:
        for socket in sockets:
            subprocess.run(
                ["tmux", "-S", str(socket), "kill-server"], capture_output=True, timeout=10
            )
        shutil.rmtree(root, ignore_errors=True)


@pytest.mark.parametrize("listeners", _LISTENERS)
async def test_reply_to_a_typed_turn_reaches_the_chat(
    start_agy: StartAgy, monkeypatch: pytest.MonkeyPatch, listeners: tuple[str, ...]
) -> None:
    """Cold-start gave up, the turn went in through the TUI, and agy answered it."""
    agy = start_agy(listeners)
    (agy.bridge_dir / "state.json").write_text(
        json.dumps({"session_id": _SESSION_ID, "conversation_id": "agy_conv_placeholder"})
    )
    db = agy_conversation_db(agy.bridge_dir, _CASCADE_ID)
    db.parent.mkdir(parents=True)
    db.touch()
    monkeypatch.setattr(reader, "_PLACEHOLDER_RECOVERY_INTERVAL_S", 0.05)

    chat: list[str] = []

    def omnigent_server(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        data = body.get("data") or {}
        item = data.get("item_data") or {}
        if data.get("item_type") == "message" and item.get("role") == "assistant":
            chat.extend(part["text"] for part in item["content"])
        return httpx.Response(200, json={})

    async def no_interaction(_cascade: str, _port: int, _pending: PendingInteraction) -> None:
        raise AssertionError("the scripted turn asks nothing")

    deadline = time.monotonic() + 10
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(omnigent_server), base_url="http://omnigent.test"
    ) as client:
        await reader.supervise_reader(
            agy.bridge_dir,
            _SESSION_ID,
            client=client,
            on_pending_interaction=no_interaction,
            poll_interval_s=0.05,
            stop=lambda: bool(chat) or time.monotonic() > deadline,
        )

    assert chat == [_planner_step()["plannerResponse"]["modifiedResponse"]]
    state = read_bridge_state(agy.bridge_dir)
    assert state is not None
    assert state.conversation_id == _CASCADE_ID


@pytest.mark.parametrize("listeners", _LISTENERS)
def test_cold_start_finds_each_sessions_own_agy(
    start_agy: StartAgy, listeners: tuple[str, ...]
) -> None:
    """With several agys running, each session resolves its own pane's RPC port and can call it."""
    agys = [start_agy(listeners), start_agy(listeners, _OTHER_CASCADE_ID)]

    resolved = [rpc.resolve_cold_start_agy_rpc_port(agy.socket, "main") for agy in agys]

    assert resolved == [agy.rpc_port for agy in agys]
    for agy, cascade_id in zip(agys, (_CASCADE_ID, _OTHER_CASCADE_ID), strict=True):
        assert rpc.get_available_models(agy.rpc_port) == {"models": {}}
        assert rpc.resolve_language_server_port(cascade_id) == agy.rpc_port


@pytest.mark.parametrize("listeners", _LISTENERS)
def test_launch_log_names_the_rpc_port_when_sockets_are_unattributable(
    start_agy: StartAgy, monkeypatch: pytest.MonkeyPatch, listeners: tuple[str, ...]
) -> None:
    """Where /proc hides agy's sockets, its launch log is the only source for the port."""
    agy = start_agy(listeners)
    monkeypatch.setattr(rpc, "_pid_listen_ports", lambda pid: [])

    assert rpc.discover_language_server_port(agy.pid) == agy.rpc_port


@pytest.mark.parametrize("listeners", _LISTENERS)
@pytest.mark.parametrize(("action", "allow"), [("accept", True), ("decline", False)])
async def test_approval_verdict_reaches_agy(
    start_agy: StartAgy, listeners: tuple[str, ...], action: str, allow: bool
) -> None:
    """A web verdict on a waiting command is delivered to the agy that asked."""
    agy = start_agy(listeners, steps=[_step("run_command_waiting")])
    port = agy.rpc_port
    assert rpc.resolve_language_server_port(_CASCADE_ID) == port

    async def get_steps() -> list[dict[str, object]]:
        return await asyncio.to_thread(rpc.get_trajectory_steps, port, _CASCADE_ID)

    pending = pending_interaction((await get_steps())[0])
    assert pending is not None

    async def verdict(_eid: str, _params: ElicitationRequestParams) -> ElicitationResult:
        return ElicitationResult.model_validate({"action": action})

    async def no_pane_menu(_keys: list[str]) -> None:
        pass

    await bridge_interaction(
        _CASCADE_ID,
        pending,
        port=port,
        get_steps=get_steps,
        request_elicitation=verdict,
        inject_tui=no_pane_menu,
    )

    [delivered] = agy.calls("HandleCascadeUserInteraction")
    assert delivered["cascadeId"] == _CASCADE_ID
    assert delivered["interaction"]["permission"] == {"allow": allow}


@pytest.mark.parametrize("listeners", _LISTENERS)
def test_stop_reaches_a_running_agy(start_agy: StartAgy, listeners: tuple[str, ...]) -> None:
    """The cancel request arrives, and agy reporting itself idle afterwards confirms the stop."""
    agy = start_agy(listeners, running=True)
    (agy.bridge_dir / "state.json").write_text(
        json.dumps({"session_id": _SESSION_ID, "conversation_id": _CASCADE_ID})
    )

    assert interrupt_turn_via_tui(agy.bridge_dir, timeout_s=10) is True

    assert [c["cascadeId"] for c in agy.calls("CancelCascadeInvocation")] == [_CASCADE_ID]


def test_stop_does_not_wait_for_another_sessions_agy(start_agy: StartAgy) -> None:
    """A stop has a few seconds at most, and other sessions' agys may be busy."""
    agy = start_agy(("HTTP",), running=True)
    agy.bind()
    start_agy(
        ("HTTP",),
        cascade_id=_OTHER_CASCADE_ID,
        faults={"Heartbeat": {"delay": 5, "body": "{}"}},
    )

    stopped = interrupt.stop_running_agy_turn(
        agy.bridge_dir, deadline=time.monotonic() + 1.5, idle_stop_confirmed=True
    )

    assert stopped is not None and stopped.root is not None
    assert stopped.root[0] == _CASCADE_ID


@pytest.fixture
def agy_pane_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    """The runner's own agy launch is replaced: ``start_agy`` already started this session's."""

    async def launched(session_id: str, *_args: Any, **_kwargs: Any) -> SessionResourceView:
        return SessionResourceView(
            id="terminal_antigravity_main",
            type="terminal",
            session_id=session_id,
            name="Antigravity",
        )

    async def looked_up(**_kwargs: Any) -> dict[str, str]:
        return {"omnigent.wrapper": "antigravity-native-ui"}

    monkeypatch.setattr(orchestration, "_auto_create_antigravity_terminal", launched)
    monkeypatch.setattr(native_interrupt, "_session_labels_or_none", looked_up)
    _session_event_queues_ref.pop(_SESSION_ID, None)  # shared by every app in the process


async def _create_runner_session(client: httpx.AsyncClient) -> None:
    created = await client.post(
        "/v1/sessions", json={"session_id": _SESSION_ID, "agent_id": "agent_agy"}
    )
    assert created.status_code == 201, created.text


_STOPS = ["interrupt", "stop_session"]


async def _post_runner_event(client: httpx.AsyncClient, event: dict[str, Any]) -> httpx.Response:
    return await client.post(f"/v1/sessions/{_SESSION_ID}/events", json=event)


@pytest.mark.usefixtures("agy_pane_exists")
@pytest.mark.parametrize("event_type", ["interrupt", "stop_session"])
@pytest.mark.parametrize("listeners", _LISTENERS)
async def test_runner_stop_ends_a_turn_it_does_not_track(
    start_agy: StartAgy, listeners: tuple[str, ...], event_type: str
) -> None:
    """Every agy turn is typed into its terminal, so while agy works the runner has no turn."""
    agy = start_agy(listeners, running=True)
    agy.bind()
    app, _ = await _build_app_for_spec(_harness_spec("antigravity-native"))
    async with _runner_client(app) as client:
        await _create_runner_session(client)
        assert agy.is_running()

        response = await _post_runner_event(client, {"type": event_type})

    assert response.is_success, response.text
    assert not agy.is_running(), "agy is still generating after Stop"


@pytest.mark.usefixtures("agy_pane_exists")
async def test_runner_stop_ends_the_first_turn_before_the_reader_has_found_it(
    start_agy: StartAgy,
) -> None:
    """agy puts the first turn in a new conversation, which the reader learns seconds later.

    Until then the recorded id is the unused conversation the cold start made, and
    cancelling that one succeeds without stopping anything.
    """
    agy = start_agy(("HTTP",), running=True, never_typed_into=_OTHER_CASCADE_ID)
    agy.bind(_OTHER_CASCADE_ID)
    app, _ = await _build_app_for_spec(_harness_spec("antigravity-native"))
    async with _runner_client(app) as client:
        await _create_runner_session(client)
        assert agy.is_running()

        response = await _post_runner_event(client, {"type": "interrupt"})

    assert response.is_success, response.text
    assert not agy.is_running(), "agy is still generating after Stop"


_SILENT = {"status": 500, "body": "{}"}


def _summaries(**statuses: str | None) -> dict[str, dict[str, Any]]:
    """A fault that makes agy list the bound conversation and one named ``other``."""
    ids = {"bound": _CASCADE_ID, "other": _OTHER_CASCADE_ID}
    entries = {
        ids[name]: {"trajectoryType": "CORTEX_TRAJECTORY_TYPE_CASCADE"}
        | ({"status": f"CASCADE_RUN_STATUS_{status}"} if status else {})
        for name, status in statuses.items()
    }
    return {"GetAllCascadeTrajectories": {"body": json.dumps({"trajectorySummaries": entries})}}


@pytest.mark.usefixtures("agy_pane_exists")
@pytest.mark.parametrize("event_type", _STOPS)
@pytest.mark.parametrize(
    "faults",
    [
        pytest.param({"Heartbeat": _SILENT}, id="agy-not-found"),
        pytest.param(_summaries(bound=None, other="IDLE"), id="bound-one-unreadable"),
        pytest.param(_summaries(other="IDLE"), id="bound-one-missing"),
        pytest.param({"GetAllCascadeTrajectories": {"status": 500, "body": "{}"}}, id="list-500"),
        pytest.param({"GetAllCascadeTrajectories": {"body": "not json"}}, id="list-not-json"),
        pytest.param({"GetAllCascadeTrajectories": {"body": "[]"}}, id="list-not-an-object"),
        pytest.param({"GetAllCascadeTrajectories": {"body": "{}"}}, id="list-empty"),
        pytest.param(
            {"GetAllCascadeTrajectories": {"body": '{"trajectorySummaries": [1]}'}},
            id="summaries-not-an-object",
        ),
        pytest.param(
            {"GetAllCascadeTrajectories": {"body": '{"trajectorySummaries": {"a": null}}'}},
            id="summary-not-an-object",
        ),
        pytest.param(
            {
                "GetAllCascadeTrajectories": {
                    "body": '{"trajectorySummaries": {"a": {"trajectoryType":'
                    ' "CORTEX_TRAJECTORY_TYPE_CASCADE"}}}'
                }
            },
            id="summary-without-status",
        ),
        pytest.param({"CancelCascadeInvocation": {"status": 500, "body": "{}"}}, id="cancel-500"),
    ],
)
async def test_runner_stop_reports_an_error_when_agy_does_not_stop(
    start_agy: StartAgy, faults: dict[str, dict[str, Any]], event_type: str
) -> None:
    """A turn that agy still runs is not stopped, but that only counts when its runner stays."""
    agy = start_agy(("HTTP",), running=True, faults=faults)
    agy.bind()
    app, _ = await _build_app_for_spec(_harness_spec("antigravity-native"))
    async with _runner_client(app) as client:
        await _create_runner_session(client)
        response = await _post_runner_event(client, {"type": event_type})

    assert response.status_code == 503, response.text
    assert response.json()["error"] == "antigravity_native_interrupt_failed"


@pytest.mark.usefixtures("agy_pane_exists")
@pytest.mark.parametrize(("event_type", "expected"), [("interrupt", 503), ("stop_session", 503)])
async def test_runner_stop_answers_before_the_server_gives_up_on_it(
    start_agy: StartAgy, event_type: str, expected: int
) -> None:
    """The server waits 5 seconds for the runner's answer."""
    agy = start_agy(
        ("HTTP",), running=True, faults={"GetAllCascadeTrajectories": {"delay": 30, "body": "{}"}}
    )
    agy.bind()
    app, _ = await _build_app_for_spec(_harness_spec("antigravity-native"))
    async with _runner_client(app) as client:
        await _create_runner_session(client)
        began = time.monotonic()
        response = await _post_runner_event(client, {"type": event_type})
        elapsed = time.monotonic() - began

    assert response.status_code == expected, response.text
    assert elapsed < 5


async def _until(check: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not check():
            await asyncio.sleep(0.02)


def _published_statuses() -> list[str]:
    """The session statuses the runner sent to the server."""
    queue = _session_event_queues_ref.get(_SESSION_ID)
    events = [queue.get_nowait() for _ in range(queue.qsize())] if queue is not None else []
    return [
        str(event["status"]) for event in events if event and event["type"] == "session.status"
    ]


async def _stop_over_http(event_type: str) -> httpx.Response:
    app, _ = await _build_app_for_spec(_harness_spec("antigravity-native"))
    async with _runner_client(app) as client:
        await _create_runner_session(client)
        return await _post_runner_event(client, {"type": event_type})


@pytest.mark.usefixtures("agy_pane_exists")
@pytest.mark.parametrize("event_type", ["interrupt", "stop_session"])
@pytest.mark.parametrize("conversation_id", [_CASCADE_ID, "agy_conv_placeholder"])
@pytest.mark.parametrize("keep_pane", [False, True], ids=["pane-closed", "pane-dead"])
async def test_runner_stop_succeeds_when_agy_has_exited(
    start_agy: StartAgy, keep_pane: bool, conversation_id: str, event_type: str
) -> None:
    """Nothing runs anymore, and the server stops the session's runner only after a success."""
    agy = start_agy(("HTTP",))
    agy.bind(conversation_id)
    agy.exit(keep_pane=keep_pane)

    response = await _stop_over_http(event_type)

    assert response.is_success, response.text  # 200: there was nothing left to cancel
    assert _published_statuses()[-1:] == ["idle"], "the session still shows as running"


@pytest.mark.usefixtures("agy_pane_exists", "start_agy")
@pytest.mark.parametrize(
    ("harness", "expected"),
    [
        ("antigravity-native", ["approval"]),
        ("claude-native", ["interrupt", "approval"]),  # control
    ],
)
async def test_declining_an_approval_does_not_interrupt_agy(
    harness: str, expected: list[str]
) -> None:
    """agy gets the refusal and goes on; an interrupt would cancel its whole turn."""
    app, processes = await _build_app_for_spec(_harness_spec(harness))
    async with _runner_client(app) as client:
        if harness == "antigravity-native":
            await _create_runner_session(client)
        await _post_runner_event(
            client,
            {"type": "approval", "data": {"elicitation_id": "elicit_x", "action": "decline"}},
        )

    assert [event["type"] for event in processes._client.patched_events] == expected


@pytest.mark.usefixtures("agy_pane_exists")
async def test_a_second_stop_ends_a_turn_that_started_after_the_first(
    start_agy: StartAgy,
) -> None:
    """The documented gap: the first Stop finds agy idle, just before it takes the message."""
    agy = start_agy(("HTTP",))
    agy.bind()
    assert (await _stop_over_http("interrupt")).is_success
    rpc.send_user_cascade_message(agy.rpc_port, _CASCADE_ID, "typed before", plan_model="m")
    assert agy.is_running()

    assert (await _stop_over_http("interrupt")).status_code == 204

    assert not agy.is_running(), "agy is still generating after the second Stop"


@pytest.mark.xfail(
    strict=True,
    reason="gap 11: Stop fails when agy stops answering after it accepted the cancel",
    raises=AssertionError,
)
@pytest.mark.usefixtures("agy_pane_exists")
@pytest.mark.parametrize("answer", [{"status": 500, "body": "{}"}, {"body": "not json"}])
async def test_stop_succeeds_when_agy_fails_after_an_accepted_cancel(
    start_agy: StartAgy, answer: dict[str, Any]
) -> None:
    faults = {"GetAllCascadeTrajectories": {"spares": 1} | answer}
    agy = start_agy(("HTTP",), running=True, faults=faults)
    agy.bind()

    assert (await _stop_over_http("interrupt")).status_code == 204
    assert agy.calls("CancelCascadeInvocation") == [{"cascadeId": _CASCADE_ID}]


@pytest.mark.xfail(
    strict=True,
    reason="gap 9: Stop fails while the session changes its agent",
    raises=AssertionError,
)
@pytest.mark.usefixtures("agy_pane_exists")
@pytest.mark.parametrize("event_type", ["interrupt", "stop_session"])
async def test_runner_stop_while_the_session_changes_its_agent(
    start_agy: StartAgy, event_type: str
) -> None:
    """The first message can do that, and until the new spec is loaded the harness is unknown."""
    agy = start_agy(("HTTP",), running=True)
    agy.bind()
    spec = _harness_spec("antigravity-native")
    loading, load = asyncio.Event(), asyncio.Event()

    async def resolve(agent_id: str, _session_id: str | None = None) -> Any:
        if agent_id == "agent_new":
            loading.set()
            await load.wait()
        return spec

    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=resolve,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    async with _runner_client(app) as client:
        await _create_runner_session(client)
        message = {
            "type": "message",
            "role": "user",
            "agent_id": "agent_new",
            "content": [{"type": "input_text", "text": "hi"}],
        }
        assert (await _post_runner_event(client, message)).status_code == 202
        await asyncio.wait_for(loading.wait(), 5)

        stop = asyncio.create_task(_post_runner_event(client, {"type": event_type}))
        await asyncio.sleep(0.2)
        load.set()
        response = await stop

    assert response.status_code == 204, response.text
    assert not agy.is_running(), "agy is still generating after Stop"


@pytest.mark.xfail(
    strict=True, reason="gap 8: a stopped turn is reported as failed", raises=AssertionError
)
async def test_a_stopped_turn_is_not_reported_as_failed(start_agy: StartAgy) -> None:
    """agy records a stopped reply as an ERROR step that says the user cancelled it."""
    agy = start_agy(("HTTP",), steps=[_step("user_input"), _step("planner_response_cancelled")])
    agy.bind()
    statuses: list[str] = []
    chat: list[str] = []

    def omnigent_server(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        data = body.get("data") or {}
        if body.get("type") == "external_session_status":
            statuses.append(data["status"])
        item = data.get("item_data") or {}
        if data.get("item_type") == "message" and item.get("role") == "assistant":
            chat.extend(part["text"] for part in item["content"])
        return httpx.Response(200, json={})

    async def no_interaction(_cascade: str, _port: int, _pending: PendingInteraction) -> None:
        raise AssertionError("the scripted turn asks nothing")

    deadline = time.monotonic() + 10
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(omnigent_server), base_url="http://omnigent.test"
    ) as client:
        await reader.supervise_reader(
            agy.bridge_dir,
            _SESSION_ID,
            client=client,
            on_pending_interaction=no_interaction,
            poll_interval_s=0.05,
            stop=lambda: len(statuses) > 1 or time.monotonic() > deadline,
        )

    assert statuses == ["running", "idle"]
    assert chat == ["Working on it"], "the part agy had already written is lost"


@pytest.mark.usefixtures("agy_pane_exists")
@pytest.mark.parametrize("running", [True, False], ids=["running", "idle"])
async def test_runner_takes_a_message_after_stop(start_agy: StartAgy, running: bool) -> None:
    """Stop types nothing into agy, idle or not, and the next message still gets through."""
    agy = start_agy(("HTTP",), running=running)
    agy.bind()
    app, processes = await _build_app_for_spec(_harness_spec("antigravity-native"))
    async with _runner_client(app) as client:
        await _create_runner_session(client)

        stopped = await _post_runner_event(client, {"type": "interrupt"})
        assert stopped.is_success, stopped.text
        assert agy.pane_text() == "", "Stop typed into agy's pane"
        assert not agy.is_running(), "agy is still generating after Stop"

        message = {
            "type": "message",
            "role": "user",
            "agent_id": "agent_agy",
            "content": [{"type": "input_text", "text": "after stop"}],
        }
        accepted = await _post_runner_event(client, message)
        assert accepted.status_code == 202, accepted.text
        harness = processes.registered_client
        deadline = time.monotonic() + 5
        while (sent := harness(_SESSION_ID)) is None or not sent.posted_bodies:
            assert time.monotonic() < deadline, "the message never reached the harness"
            await asyncio.sleep(0.02)

    assert "after stop" in json.dumps(sent.posted_bodies)
    assert _SESSION_ID not in app.state.interrupted_sessions, "Stop would cancel the new turn"


@pytest.mark.usefixtures("agy_pane_exists")
@pytest.mark.parametrize("event_type", _STOPS)
@pytest.mark.parametrize("running", [True, False], ids=["root-running", "root-idle"])
async def test_stop_ends_running_sub_agents(
    start_agy: StartAgy, running: bool, event_type: str
) -> None:
    """Cancelling the root leaves its sub-agents running, as the real agy does."""
    agy = start_agy(("HTTP",), running=running, running_sub_agent=_OTHER_CASCADE_ID)
    agy.bind()

    response = await _stop_over_http(event_type)

    assert not agy.is_running()
    assert not agy.is_running(_OTHER_CASCADE_ID), f"it still runs; Stop: {response.status_code}"


@pytest.mark.usefixtures("agy_pane_exists")
async def test_stop_ends_a_sub_agent_that_starts_meanwhile(start_agy: StartAgy) -> None:
    agy = start_agy(("HTTP",), running=True, starts_on_cancel=_OTHER_CASCADE_ID)
    agy.bind()

    response = await _stop_over_http("interrupt")

    assert not agy.is_running(_OTHER_CASCADE_ID), f"it runs; Stop: {response.status_code}"


@pytest.mark.usefixtures("agy_pane_exists")
async def test_one_stop_leaves_the_message_agy_had_queued(start_agy: StartAgy) -> None:
    """The real agy starts it in the same conversation, right after the cancel."""
    agy = start_agy(("HTTP",), running=True, starts_on_cancel=_CASCADE_ID)
    agy.bind()

    first = await _stop_over_http("interrupt")
    assert agy.is_running(), "one Stop ended the queued message too"
    second = await _stop_over_http("interrupt")
    assert not agy.is_running()

    assert (first.status_code, second.status_code) == (204, 204)


@pytest.mark.usefixtures("agy_pane_exists")
@pytest.mark.parametrize("event_type", _STOPS)
async def test_stop_of_the_session_before_clear_spares_the_new_one(
    start_agy: StartAgy, event_type: str
) -> None:
    """After /clear another session has the bridge. Stopping the old one must not touch it.

    A stop_session has to fail: success would end the runner, which the new session uses.
    """
    agy = start_agy(("HTTP",), running=True)
    write_bridge_state(
        agy.bridge_dir, AntigravityNativeBridgeState("conv_after_clear", _CASCADE_ID)
    )

    response = await _stop_over_http(event_type)

    assert agy.is_running(), "Stop cancelled the new session's turn"
    assert agy.calls("CancelCascadeInvocation") == []
    if event_type == "stop_session":
        assert response.status_code == 503


@pytest.mark.usefixtures("agy_pane_exists")
async def test_stop_while_the_reader_adopts_the_first_conversation(
    start_agy: StartAgy, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reader records the first turn's conversation some time after the turn began."""
    agy = start_agy(("HTTP",), running=True, never_typed_into=_OTHER_CASCADE_ID)
    agy.bind(_OTHER_CASCADE_ID)
    list_cascades = interrupt.get_all_cascade_trajectories

    def adopted_meanwhile(*args: Any, **kwargs: Any) -> dict[str, object]:
        answer = list_cascades(*args, **kwargs)
        agy.bind()
        return answer

    monkeypatch.setattr(interrupt, "get_all_cascade_trajectories", adopted_meanwhile)

    response = await _stop_over_http("interrupt")

    assert not agy.is_running(), f"agy still runs the turn; Stop: {response.status_code}"
    assert response.status_code == 204, response.text


@pytest.mark.parametrize("listeners", _LISTENERS)
async def test_rpc_ignores_proxies_and_never_logs_the_csrf_token(
    start_agy: StartAgy,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
    listeners: tuple[str, ...],
) -> None:
    """A proxy would see the token of a plain HTTP request, and a log would keep it."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
        monkeypatch.setenv(name.lower(), "http://127.0.0.1:9")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    caplog.set_level(logging.DEBUG)
    for name in ("httpx", "httpcore", rpc.__name__):
        caplog.set_level(logging.DEBUG, logger=name)
    agy = start_agy(listeners)

    assert rpc.resolve_cold_start_agy_rpc_port(agy.socket, "main") == agy.rpc_port
    assert rpc.get_trajectory_steps(agy.rpc_port, _CASCADE_ID)
    assert [f async for f in rpc.stream_agent_state_updates(agy.rpc_port, _CASCADE_ID)]
    with pytest.raises(rpc.AntigravityRpcError):
        rpc._post_rpc_raising(agy.rpc_port, "NoSuchMethod", {})

    assert "send_request_headers" in caplog.text, "the requests themselves were not logged"
    # A bare bool, so a failure cannot print the token either.
    leaked = agy.csrf_token in caplog.text or agy.csrf_token in "".join(capfd.readouterr())
    assert not leaked


def test_unattributed_ports_are_never_probed_over_plain_http(
    start_agy: StartAgy, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A port no agy is known to own may be any local service, so it gets TLS probes only."""
    agy = start_agy(("HTTP",))
    monkeypatch.setattr(rpc, "_pid_rpc_ports", lambda pid: [])
    monkeypatch.setattr(rpc, "_list_loopback_listen_ports", lambda: [agy.rpc_port])
    schemes: list[str] = []
    heartbeat_ok = rpc._heartbeat_ok

    def record(port: int, scheme: str = "https") -> bool:
        schemes.append(scheme)
        return heartbeat_ok(port, scheme)

    monkeypatch.setattr(rpc, "_heartbeat_ok", record)

    assert rpc._candidate_agy_rpc_ports() == []
    assert schemes == ["https"]


@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize("host", ["10.0.0.1", "192.168.1.5", "agy.example.com", "[2001:db8::1]"])
def test_rpc_is_refused_off_loopback(scheme: str, host: str) -> None:
    with pytest.raises(ValueError, match="non-loopback"):
        rpc._assert_loopback_url(f"{scheme}://{host}:1234/svc/Method")
    assert rpc._rpc_url(1234, "Heartbeat", scheme).startswith(f"{scheme}://127.0.0.1:1234/")
