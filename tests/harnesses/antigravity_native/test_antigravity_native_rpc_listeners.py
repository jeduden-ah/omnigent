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
import secrets
import shlex
import shutil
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

from omnigent.harnesses.antigravity_native import reader, rpc
from omnigent.harnesses.antigravity_native.bridge import (
    ANTIGRAVITY_NATIVE_REQUEST_SESSION_ID_ENV_VAR,
    agy_conversation_db,
    read_bridge_state,
    write_tmux_target,
)
from omnigent.harnesses.antigravity_native.interactions import bridge_interaction
from omnigent.harnesses.antigravity_native.steps import PendingInteraction, pending_interaction
from omnigent.inner.antigravity_native_executor import AntigravityNativeExecutor
from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult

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
import json, os, ssl, struct, sys, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

config = json.load(open(sys.argv[1]))
flags = dict(arg.split("=", 1) for arg in sys.argv[2:])
service = "/exa.language_server_pb.LanguageServerService/"
cascade = config["cascade_id"]
summary = {
    "trajectoryId": cascade,
    "status": "CASCADE_RUN_STATUS_IDLE",
    "trajectoryType": "CORTEX_TRAJECTORY_TYPE_CASCADE",
    "lastUserInputTime": "2026-12-25T12:35:29.232919Z",
    "lastModifiedTime": "2026-12-25T12:35:32.565300Z",
}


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
        if method == "StreamAgentStateUpdates":
            steps = {"mainTrajectoryUpdate": {"stepsUpdate": {"steps": config["steps"]}}}
            body = frame(0, {"update": steps}) + frame(2, {})
            return self.reply(200, body, "application/connect+json")
        if method == "GetConversationMetadata":
            if json.loads(raw).get("conversationId") != cascade:
                return self.reply(500, b'{"message":"trajectory not found"}')
            answer = {"metadata": {"rootConversationId": cascade}}
        else:
            answer = {
                "Heartbeat": {},
                "GetAllCascadeTrajectories": {"trajectorySummaries": {cascade: summary}},
                "GetCascadeTrajectorySteps": {"steps": config["steps"]},
                "GetAvailableModels": {"response": {"models": {}}},
                "HandleCascadeUserInteraction": {},
                "CancelCascadeSteps": {},
            }.get(method)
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
    ) -> _Agy:
        bridge_dir = root / f"bridge{len(sockets)}"
        bridge_dir.mkdir(mode=0o700)
        socket = root / f"tmux{len(sockets)}.sock"
        ready = bridge_dir / "ready.json"
        config = bridge_dir / "config.json"
        config.write_text(
            json.dumps(
                {
                    "listeners": listeners,
                    "cascade_id": cascade_id,
                    "steps": steps or [_planner_step()],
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
async def test_executor_interrupt_reaches_agy(
    start_agy: StartAgy, monkeypatch: pytest.MonkeyPatch, listeners: tuple[str, ...]
) -> None:
    """The executor's cancel request arrives; whether agy acts on it is not shown here."""
    agy = start_agy(listeners)
    (agy.bridge_dir / "state.json").write_text(
        json.dumps({"session_id": _SESSION_ID, "conversation_id": _CASCADE_ID})
    )
    monkeypatch.setenv(ANTIGRAVITY_NATIVE_REQUEST_SESSION_ID_ENV_VAR, _SESSION_ID)
    executor = AntigravityNativeExecutor(bridge_dir=agy.bridge_dir)

    assert await executor.interrupt_session("main") is True

    assert [call["cascadeId"] for call in agy.calls("CancelCascadeSteps")] == [_CASCADE_ID]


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
