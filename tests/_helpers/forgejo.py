"""A Forgejo stand-in whose OAuth2 rules are those of the real 16.0.3 server."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import secrets
import threading
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest

from tests._helpers.https_server import enable_https

REDIRECT_URI = "https://omnigent.example.com/v1/connections/forgejo/callback"
APPLICATION = {"client_id": "forgejo-client", "client_secret": "forgejo-client-pass"}
CLIENT_PASS = APPLICATION["client_secret"]
SETTINGS = (
    "OMNIGENT_FORGEJO_URL",
    "OMNIGENT_FORGEJO_CLIENT_ID",
    "OMNIGENT_FORGEJO_CLIENT_SECRET",
    "OMNIGENT_FORGEJO_REDIRECT_URI",
)


def configure_forgejo_env(
    monkeypatch: pytest.MonkeyPatch, url: str, application: Mapping[str, str] = APPLICATION
) -> None:
    """Configure *application*, registered on the Forgejo at *url*, for a server."""
    values = (url, application["client_id"], application["client_secret"], REDIRECT_URI)
    for name, value in zip(SETTINGS, values, strict=True):
        monkeypatch.setenv(name, value)


@dataclass
class Received:
    """One request, with its form fields and the ``Authorization`` header it carried."""

    method: str
    path: str
    form: dict[str, str]
    authorization: str | None


@dataclass
class FakeForgejo:
    """Forgejo's OAuth2 endpoints and ``/api/v1/user`` over HTTPS on ``localhost``.

    A refresh token works once, and signing in again also ends the earlier ones.
    """

    host: str = ""
    login: str = "alice-on-forgejo"
    user_id: int = 7
    expires_in: int = 3600
    # Answers these paths with a redirect to the given origin instead.
    redirects: dict[str, str] = field(default_factory=dict)
    # Holds a refresh until a second one arrives, or for a second when none does.
    refresh_rivals: threading.Barrier | None = None
    # Holds the reply of a refresh that has taken effect, for a second at most.
    release_refresh_reply: threading.Event | None = None
    # Answers this many next requests for a path with an error status instead.
    outages: dict[str, tuple[int, int]] = field(default_factory=dict)
    # Refuses every refresh with this OAuth2 error, whatever its token.
    refresh_refusal: dict[str, str] | None = None
    # Answers the next refreshes with these, one each, without using up the token.
    refresh_faults: list[tuple[int, dict[str, object]]] = field(default_factory=list)
    received: list[Received] = field(default_factory=list)
    issued: list[str] = field(default_factory=list)
    _codes: dict[str, dict[str, str]] = field(default_factory=dict)
    _access: set[str] = field(default_factory=set)
    _refresh: str = ""
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def url(self) -> str:
        return f"https://{self.host}"

    def approve(self, authorize_url: str) -> str:
        """Sign in and consent as the user; return the callback path the browser gets."""
        query = dict(parse_qsl(urlsplit(authorize_url).query))
        assert query["client_id"] == APPLICATION["client_id"]
        assert query["redirect_uri"] == REDIRECT_URI
        assert query["response_type"] == "code"
        code = secrets.token_hex(8)
        self._codes[code] = query
        return f"{urlsplit(REDIRECT_URI).path}?code={code}&state={query['state']}"

    def accepts(self, token: str) -> bool:
        return token in self._access

    def sent_to(self, path: str) -> list[Received]:
        return [request for request in self.received if request.path == path]

    def _tokens(self) -> tuple[int, dict[str, object]]:
        access, self._refresh = (f"fj-{kind}-{secrets.token_hex(8)}" for kind in ("a", "r"))
        self._access.add(access)
        self.issued += [access, self._refresh]
        return 200, {
            "access_token": access,
            "token_type": "bearer",
            "expires_in": self.expires_in,
            "refresh_token": self._refresh,
        }

    def _token(self, form: dict[str, str]) -> tuple[int, dict[str, object]]:
        refused = {"error": "unauthorized_client"}
        if {key: form.get(key) for key in APPLICATION} != APPLICATION:
            if form.get("grant_type") == "refresh_token":
                refused = {"error": "invalid_client"}
            return 400, {**refused, "error_description": "invalid client secret"}
        if form.get("grant_type") == "refresh_token":
            if self.refresh_faults:
                return self.refresh_faults.pop(0)
            if self.refresh_refusal is not None:
                return 400, dict(self.refresh_refusal)
            if self.refresh_rivals is not None:
                with contextlib.suppress(threading.BrokenBarrierError):
                    self.refresh_rivals.wait(timeout=1)
            with self._lock:
                if form.get("refresh_token") != self._refresh:
                    return 400, {**refused, "error_description": "token was already used"}
                renewed = self._tokens()
            if self.release_refresh_reply is not None:
                self.release_refresh_reply.wait(timeout=1)
            return renewed
        with self._lock:
            asked = self._codes.pop(form.get("code", ""), None)
            if asked is None or form.get("redirect_uri") != asked["redirect_uri"]:
                return 400, {**refused, "error_description": "client is not authorized"}
            digest = hashlib.sha256(form.get("code_verifier", "").encode()).digest()
            challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
            if (asked.get("code_challenge_method"), asked.get("code_challenge")) != (
                "S256",
                challenge,
            ):
                return 400, {**refused, "error_description": "failed PKCE code challenge"}
            return self._tokens()

    def answer(self, request: Received) -> tuple[int, dict[str, object]]:
        status, remaining = self.outages.get(request.path, (0, 0))
        if remaining:
            self.outages[request.path] = (status, remaining - 1)
            return status, {"message": "unavailable"}
        if (request.method, request.path) == ("POST", "/login/oauth/access_token"):
            return self._token(request.form)
        if request.path == "/api/v1/user":
            _, _, token = (request.authorization or "").partition(" ")
            if not self.accepts(token):
                return 401, {"message": "user does not exist"}
            return 200, {"id": self.user_id, "login": self.login}
        return 404, {"message": "not found"}


@contextlib.contextmanager
def serve_forgejo(directory: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeForgejo]:
    """Run a :class:`FakeForgejo` whose certificate this process and its children trust."""
    forgejo = FakeForgejo()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def _serve(self) -> None:
            size = int(self.headers.get("Content-Length") or 0)
            form = dict(parse_qsl(self.rfile.read(size).decode()))
            path = urlsplit(self.path).path
            request = Received(self.command, path, form, self.headers.get("Authorization"))
            forgejo.received.append(request)
            if path in forgejo.redirects:
                self.send_response(307)
                self.send_header("Location", f"{forgejo.redirects[path]}{self.path}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status, body = forgejo.answer(request)
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = _serve

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    for name, value in enable_https(server, directory).items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    forgejo.host = f"localhost:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield forgejo
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
