"""How an opted-in self-hosted host gives git its owner's Forgejo token, and nobody else."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from omnigent.host.identity import HOST_TOKEN_ENV_VAR
from tests import test_git_credential_github as github_fixtures
from tests import test_self_hosted_git_credentials as self_hosted_fixtures
from tests._helpers.https_server import enable_https

self_hosted_host = github_fixtures.self_hosted_host
opted_in_host = self_hosted_fixtures.opted_in_host

_HOST = "git.example.com"
_KEY = f"credential.https://{_HOST}.helper"
_TOKEN = "fj-owner-token"
_PERSONAL = "!f() { echo username=me; echo password=personal; }; f"
_FORGEJO_PATH = f"/v1/hosts/{github_fixtures._SELF_HOSTED_ID}/credentials/forgejo"


def _forgejo_answer(host: str = _HOST) -> dict[str, Any]:
    return {
        "connected": True,
        "owner": "alice@example.com",
        "login": "alice",
        "username": "alice",
        "token": _TOKEN,
        "host": host,
    }


@dataclass
class _Broker:
    """A signed-in host whose server vends a Forgejo and a GitHub token."""

    host: github_fixtures._SelfHostedHost
    forgejo: dict[str, Any] = field(default_factory=_forgejo_answer)
    requests: list[str] = field(default_factory=list)

    def start(self) -> None:
        self.host.start()

    def password(self, request: str) -> str | None:
        """The password git ends up with for a ``git credential`` *request*."""
        for line in self.host.git("credential", "fill", stdin=f"{request}\n\n").stdout.split("\n"):
            if line.startswith("password="):
                return line.removeprefix("password=")
        return None

    def helper(self) -> str:
        installed = self.host.git("config", "--global", "--get-all", _KEY).stdout.split("\n")
        ours = [line for line in installed if line.startswith("!") and line != _PERSONAL]
        assert len(ours) == 1, f"no credential helper installed for https://{_HOST}"
        return ours[0]

    def ask_helper(self, request: str) -> str:
        """Run the helper with a request that git's own URL scoping might withhold."""
        return subprocess.run(
            ["sh", "-c", f"{self.helper()[1:]} get"],
            input=f"{request}\n\n",
            cwd=self.host.home,
            text=True,
            capture_output=True,
            timeout=60,
        ).stdout


@pytest.fixture
def broker(opted_in_host: github_fixtures._SelfHostedHost) -> Iterator[_Broker]:
    """Point the opted-in host at a server that also knows Forgejo."""
    running = _Broker(opted_in_host)
    github = {**_forgejo_answer(), "token": "ghu_owner", "username": "x-access-token"}
    del github["host"]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            running.requests.append(self.path)
            answers = {_FORGEJO_PATH: running.forgejo, _FORGEJO_PATH[:-7] + "github": github}
            signed_in = self.headers.get("Authorization") == f"Bearer {opted_in_host.login}"
            answer = answers.get(self.path) if signed_in else None
            self.send_response(200 if answer else 401)
            self.end_headers()
            self.wfile.write(json.dumps(answer or {"detail": "no"}).encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    opted_in_host.url = f"http://127.0.0.1:{server.server_port}"
    opted_in_host.sign_in("login-forgejo")
    try:
        yield running
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_git_gets_the_owners_token_for_the_forgejo_host(broker: _Broker) -> None:
    broker.start()
    assert broker.password(f"protocol=https\nhost={_HOST}") == _TOKEN
    assert _TOKEN not in broker.host.gitconfig.read_text()
    # The next operation asks again, so a renewed token needs no new setup.
    broker.forgejo["token"] = "fj-renewed"
    assert broker.password(f"protocol=https\nhost={_HOST}") == "fj-renewed"


@pytest.mark.parametrize(
    "request_fields",
    [
        f"protocol=https\nhost={_HOST}.evil.test",
        f"protocol=https\nhost=evil{_HOST}",
        "protocol=https\nhost=git-example.com",
        "protocol=https\nhost=example.com",
        f"protocol=https\nhost=sub.{_HOST}",
        f"protocol=https\nhost={_HOST}:8443",
        f"protocol=http\nhost={_HOST}",
        f"protocol=http\nhost={_HOST}:443",
        f"protocol=https\nhost=evil.test\nusername={_HOST}",
        f"protocol=https\nhost={_HOST}@evil.test",
        f"protocol=https\nhost=evil.test\npath={_HOST}/a/b.git",
        "protocol=https\nhost=github.com",
        "protocol=https",
        f"host={_HOST}",
    ],
)
def test_helper_gives_no_other_host_the_token(broker: _Broker, request_fields: str) -> None:
    broker.start()
    assert _TOKEN in broker.ask_helper(f"protocol=https\nhost={_HOST}")
    broker.requests.clear()
    assert broker.ask_helper(request_fields) == ""
    assert broker.requests == []


@pytest.mark.parametrize(
    "url",
    [
        f"https://{_HOST}@evil.test/a/b.git",
        f"https://{_HOST}:pw@evil.test/a/b.git",
        f"https://{_HOST}.evil.test/a/b.git",
        f"https://evil.test/{_HOST}/a/b.git",
        f"https://{_HOST}:8443/a/b.git",
        f"http://{_HOST}/a/b.git",
    ],
)
def test_git_asks_for_no_token_for_a_look_alike_url(broker: _Broker, url: str) -> None:
    broker.start()
    assert broker.password(f"url=https://{_HOST}/a/b.git") == _TOKEN
    broker.requests.clear()
    assert broker.password(f"url={url}") != _TOKEN
    assert broker.requests == []


@pytest.mark.parametrize("host", ["GIT.Example.COM", f"{_HOST}:443", "Git.Example.com:443"])
def test_other_spellings_of_the_same_host_get_the_token(broker: _Broker, host: str) -> None:
    broker.start()
    assert broker.password(f"url=https://{host}/a/b.git") == _TOKEN


@pytest.mark.parametrize("host", [f"{_HOST}:4430", f"{_HOST}:0443", f"{_HOST}:443:443"])
def test_only_the_default_port_is_left_out(broker: _Broker, host: str) -> None:
    broker.start()
    assert _TOKEN in broker.ask_helper(f"protocol=https\nhost={_HOST}")
    broker.requests.clear()
    assert broker.ask_helper(f"protocol=https\nhost={host}") == ""
    assert broker.requests == []


def test_helper_stays_with_the_host_it_was_installed_for(broker: _Broker) -> None:
    """The server may move to another Forgejo while git still has the old entry."""
    broker.start()
    assert _TOKEN in broker.ask_helper(f"protocol=https\nhost={_HOST}")
    broker.forgejo = _forgejo_answer("git.other.test")
    assert broker.ask_helper(f"protocol=https\nhost={_HOST}") == ""
    assert broker.ask_helper("protocol=https\nhost=git.other.test") == ""


@pytest.mark.parametrize(
    "host", ["git.example.com/x", "me@git.example.com", '"]\n[core]\n\tpager = "x', "", None]
)
def test_answer_without_a_plain_host_installs_nothing(broker: _Broker, host: str | None) -> None:
    broker.forgejo = {**_forgejo_answer(), "host": host}
    broker.start()
    assert _FORGEJO_PATH in broker.requests
    added = {line.split("=")[0].rpartition(".")[0] for line in broker.host.global_config()}
    assert added <= {"credential.https://github.com", "user"}, added
    broker.forgejo = _forgejo_answer()
    broker.start()
    assert broker.password(f"protocol=https\nhost={_HOST}") == _TOKEN


@pytest.mark.parametrize("reason", ["no-opt-in", "managed-sandbox"])
def test_other_hosts_never_ask_for_the_forgejo_token(
    broker: _Broker, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    with monkeypatch.context() as other:
        if reason == "no-opt-in":
            other.delenv(github_fixtures._OPT_IN_ENV_VAR)
        else:
            other.setenv("IS_SANDBOX", "1")
            other.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
        broker.start()
        assert _FORGEJO_PATH not in broker.requests
        assert broker.password(f"protocol=https\nhost={_HOST}") is None
    broker.start()
    assert _FORGEJO_PATH in broker.requests


def test_disconnecting_forgejo_leaves_github_and_personal_helpers(broker: _Broker) -> None:
    broker.host.git("config", "--global", "--add", _KEY, _PERSONAL)
    broker.start()
    forgejo, github = (f"protocol=https\nhost={host}" for host in (_HOST, "github.com"))
    assert (broker.password(forgejo), broker.password(github)) == (_TOKEN, "ghu_owner")
    broker.forgejo = {"connected": False}
    broker.start()
    assert (broker.password(forgejo), broker.password(github)) == ("personal", "ghu_owner")


def test_starting_again_leaves_the_git_config_as_it_is(broker: _Broker) -> None:
    broker.start()
    assert broker.password(f"protocol=https\nhost={_HOST}") == _TOKEN
    installed = broker.host.gitconfig.read_text()
    broker.start()  # the GitHub and Forgejo entries must not keep swapping places
    assert broker.host.gitconfig.read_text() == installed


def test_a_new_forgejo_address_replaces_the_old_entry(broker: _Broker) -> None:
    broker.start()
    assert broker.password(f"protocol=https\nhost={_HOST}") == _TOKEN
    broker.forgejo = _forgejo_answer("git.other.test")
    broker.start()
    assert broker.password("protocol=https\nhost=git.other.test") == _TOKEN
    assert _HOST not in broker.host.gitconfig.read_text()


def test_uninstall_removes_the_forgejo_helper(broker: _Broker) -> None:
    broker.host.git("config", "--global", "--add", _KEY, _PERSONAL)
    broker.host.git("config", "--global", "user.name", "Me")
    broker.host.git("config", "--global", "user.email", "me@example.com")
    before = broker.host.gitconfig.read_text()
    broker.start()
    assert broker.password(f"protocol=https\nhost={_HOST}") == _TOKEN
    self_hosted_fixtures._uninstall(broker.host, "--yes")
    assert broker.host.gitconfig.read_text() == before


class _GitServer:
    """A private repository over HTTPS on ``localhost``, recording what clients send."""

    def __init__(self, root: Path, ca: Path, name: str) -> None:
        self.authorizations: list[str | None] = []
        self.redirect_to: str | None = None
        site = root / name
        seed = root / f"{name}-seed"
        env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull}
        author = ("-c", "user.name=a", "-c", "user.email=a@example.com")
        for args in (
            ["init", "-q", "-b", "main", str(seed)],
            ["-C", str(seed), *author, "commit", "-q", "--allow-empty", "-m", "first"],
            ["clone", "-q", "--bare", str(seed), str(site / "repo.git")],
            ["-C", str(site / "repo.git"), "update-server-info"],
        ):
            subprocess.run(["git", *args], check=True, env=env, timeout=60)
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def _answer(self, status: int, file: Path | None = None, **headers: str) -> None:
                body = file.read_bytes() if file is not None and file.is_file() else b""
                self.send_response(status)
                for name, value in {**headers, "content_length": str(len(body))}.items():
                    self.send_header(name.replace("_", "-"), value)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                sent = self.headers.get("Authorization")
                outer.authorizations.append(sent)
                if outer.redirect_to is not None:
                    self._answer(302, location=outer.redirect_to + self.path)
                    return
                if sent is None:
                    self._answer(401, www_authenticate='Basic realm="Gitea"')
                    return
                file = site / self.path.split("?")[0].lstrip("/")
                self._answer(200 if file.is_file() else 404, file)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.trust = enable_https(self.server, ca)
        self.host = f"localhost:{self.server.server_port}"
        self.url = f"https://{self.host}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


@pytest.fixture
def git_servers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[_GitServer, _GitServer]]:
    servers = [_GitServer(tmp_path, tmp_path / "ca", name) for name in ("forgejo", "other")]
    monkeypatch.setenv("GIT_SSL_CAINFO", servers[0].trust["SSL_CERT_FILE"])
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    try:
        yield servers[0], servers[1]
    finally:
        for server in servers:
            server.close()


def test_git_follows_a_redirect_without_the_token(
    broker: _Broker, git_servers: tuple[_GitServer, _GitServer], tmp_path: Path
) -> None:
    forgejo, other = git_servers
    broker.forgejo = _forgejo_answer(forgejo.host)
    broker.start()
    done = broker.host.git("clone", f"{forgejo.url}/repo.git", str(tmp_path / "clone"))
    assert done.returncode == 0, done.stderr
    assert [sent for sent in forgejo.authorizations if sent]

    forgejo.redirect_to = other.url
    moved = broker.host.git("clone", f"{forgejo.url}/repo.git", str(tmp_path / "moved"))
    assert moved.returncode != 0
    assert other.authorizations  # git did follow
    assert not [sent for sent in other.authorizations if sent]


def test_clone_leaves_no_token_in_argv_config_or_logs(
    broker: _Broker,
    git_servers: tuple[_GitServer, _GitServer],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    forgejo, _ = git_servers
    broker.forgejo = _forgejo_answer(forgejo.host)
    broker.start()
    trace = tmp_path / "trace"  # every command line that git runs
    monkeypatch.setenv("GIT_TRACE", str(trace))
    done = broker.host.git("clone", f"{forgejo.url}/repo.git", str(tmp_path / "clone"))
    assert done.returncode == 0, done.stderr
    assert github_fixtures._SELF_HOSTED_ID in trace.read_text()  # the helper's own
    assert _TOKEN not in trace.read_text() + done.stdout + done.stderr + caplog.text
    holders = [path for path in tmp_path.rglob("*") if path.is_file()]
    assert tmp_path / "clone" / ".git" / "config" in holders
    assert not [path for path in holders if _TOKEN.encode() in path.read_bytes()]
