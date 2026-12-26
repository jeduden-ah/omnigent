"""Tests for the sandbox-side GitHub credential helper + host git setup."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Literal
from unittest.mock import AsyncMock

import httpx
import pytest
import yaml

import omnigent.git_credential_github as h
from omnigent.cli_auth import store_token
from omnigent.host import connect as host_connect
from omnigent.host.identity import HOST_TOKEN_ENV_VAR
from tests._helpers.polling import poll_until


@pytest.fixture(autouse=True)
def _force_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    # The broker host integrations are sandbox-only; default every test to the
    # in-sandbox path. The not-in-sandbox no-op test clears IS_SANDBOX explicitly.
    monkeypatch.setenv("IS_SANDBOX", "1")


def test_get_prints_credentials_for_github(monkeypatch: pytest.MonkeyPatch) -> None:
    cred = {"connected": True, "username": "x-access-token", "token": "T"}
    monkeypatch.setattr(h, "_fetch", lambda *a, **k: cred)
    monkeypatch.setattr(sys, "stdin", io.StringIO("protocol=https\nhost=github.com\n\n"))
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    rc = h.main(["--server", "http://s", "--host-id", "hid", "--host-token", "tok", "get"])
    assert rc == 0
    assert "username=x-access-token" in out.getvalue()
    assert "password=T" in out.getvalue()


def test_get_declines_for_non_github_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO("protocol=https\nhost=gitlab.com\n\n"))
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    rc = h.main(["--server", "http://s", "--host-id", "hid", "--host-token", "tok", "get"])
    assert rc == 0 and out.getvalue() == ""  # declined → git falls through


def test_get_fails_closed_on_missing_host_or_non_https(monkeypatch: pytest.MonkeyPatch) -> None:
    # Fail closed: an empty/missing host or a non-https protocol must decline
    # (no output) so the brokered token never leaks to an unintended host.
    for stdin in ("protocol=https\n\n", "protocol=http\nhost=github.com\n\n", "\n"):
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
        out = io.StringIO()
        monkeypatch.setattr(sys, "stdout", out)
        rc = h.main(["--server", "http://s", "--host-id", "h", "--host-token", "t", "get"])
        assert rc == 0 and out.getvalue() == ""


def test_store_and_erase_are_noops(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    for op in ("store", "erase"):
        assert h.main(["--server", "http://s", "--host-id", "h", "--host-token", "t", op]) == 0


def test_configure_host_git_resets_then_adds_broker_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    monkeypatch.setenv("GIT_TOKEN", "shared-test-token")
    calls: list[list[str]] = []
    monkeypatch.setattr(h.subprocess, "run", lambda args, **k: calls.append(args) or None)
    cred = {"connected": True, "owner": "alice@example.com", "login": "octo"}
    monkeypatch.setattr(h, "_fetch", lambda *a, **k: cred)
    h.configure_host_git("http://srv", "host1")

    # The github.com helper chain is reset (empty value) BEFORE the broker helper
    # is --add'ed, so a wider-scope $GIT_TOKEN helper cannot shadow the broker.
    key = "credential.https://github.com.helper"
    reset_idx = next(
        i
        for i, c in enumerate(calls)
        if c[:5] == ["git", "config", "--global", "--replace-all", key] and c[-1] == ""
    )
    add_idx = next(
        i
        for i, c in enumerate(calls)
        if c[:5] == ["git", "config", "--global", "--add", key] and "host1" in c[-1]
    )
    assert reset_idx < add_idx
    # Commit identity attributed to the connected owner.
    flat = [" ".join(c) for c in calls]
    assert any("user.email alice@example.com" in c for c in flat)
    assert any("user.name octo" in c for c in flat)


def test_configure_host_git_noop_without_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(HOST_TOKEN_ENV_VAR, raising=False)
    calls: list[object] = []
    monkeypatch.setattr(h.subprocess, "run", lambda *a, **k: calls.append(a))
    h.configure_host_git("http://srv", "host1")
    assert calls == []  # no token → nothing configured


def test_configure_host_git_clears_stale_broker_when_not_connected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Scoping: a confirmed not-connected owner (shared-$GIT_TOKEN / local model)
    # must NOT install the broker. It must also CLEAR any stale broker a prior
    # (inconclusive) clone probe installed — otherwise the reset it left strands
    # in-session git behind a declining broker. So the one and only write is the
    # unset that restores the ambient/shared helper; no --add, no identity.
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    calls: list[list[str]] = []
    monkeypatch.setattr(h.subprocess, "run", lambda args, **k: calls.append(args) or None)
    monkeypatch.setattr(h, "_fetch", lambda *a, **k: {"connected": False})
    h.configure_host_git("http://srv", "host1")
    key = "credential.https://github.com.helper"
    assert calls == [["git", "config", "--global", "--unset-all", key]]
    flat = [" ".join(c) for c in calls]
    assert not any("--add" in c for c in flat)
    assert not any("user.email" in c for c in flat)


def test_credential_url_targets_the_generic_provider_path() -> None:
    # The helper hits the provider-generic broker with provider=github.
    assert h._credential_url("http://s", "hid") == "http://s/v1/hosts/hid/credentials/github"
    assert h._credential_url("http://s/", "hid") == "http://s/v1/hosts/hid/credentials/github"


def test_fetch_sends_launch_token_as_header_not_url(monkeypatch: pytest.MonkeyPatch) -> None:
    # Exercise the real request construction (the other tests stub _fetch): the
    # launch token must ride the header so it can't land in server access logs.
    seen: dict = {}

    class _Resp:
        status_code = 200

        def json(self) -> dict:
            return {"connected": True, "token": "T", "username": "x-access-token"}

    def fake_get(url: str, headers: dict, timeout: float) -> _Resp:
        seen["url"], seen["headers"] = url, headers
        return _Resp()

    monkeypatch.setattr(h.httpx, "get", fake_get)
    data = h._fetch("http://s", "hid", "launch-tok")
    assert data is not None and data["token"] == "T"
    assert seen["url"] == "http://s/v1/hosts/hid/credentials/github"
    assert seen["headers"][h.MANAGED_HOST_TOKEN_HEADER] == "launch-tok"
    assert "launch-tok" not in seen["url"]


def test_configure_clone_credentials_wires_broker_when_connected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    monkeypatch.setenv("GIT_TOKEN", "shared-test-token")
    calls: list[list[str]] = []
    monkeypatch.setattr(h.subprocess, "run", lambda args, **k: calls.append(args) or None)
    monkeypatch.setattr(h, "_fetch", lambda *a, **k: {"connected": True, "owner": "a@b.com"})
    assert h.configure_clone_credentials("http://srv", "host1") is True
    key = "credential.https://github.com.helper"
    reset_idx = next(
        i
        for i, c in enumerate(calls)
        if c[:5] == ["git", "config", "--global", "--replace-all", key] and c[-1] == ""
    )
    add_idx = next(
        i
        for i, c in enumerate(calls)
        if c[:5] == ["git", "config", "--global", "--add", key] and "host1" in c[-1]
    )
    assert reset_idx < add_idx


def test_configure_clone_credentials_noop_when_not_connected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Not connected → leave the ambient (image GIT_TOKEN) helper intact; no git config.
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    calls: list[list[str]] = []
    monkeypatch.setattr(h.subprocess, "run", lambda args, **k: calls.append(args) or None)
    monkeypatch.setattr(h, "_fetch", lambda *a, **k: {"connected": False})
    assert h.configure_clone_credentials("http://srv", "host1") is False
    assert calls == []


def test_configure_clone_credentials_noop_without_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(HOST_TOKEN_ENV_VAR, raising=False)
    calls: list[object] = []
    monkeypatch.setattr(h.subprocess, "run", lambda *a, **k: calls.append(a))
    assert h.configure_clone_credentials("http://srv", "host1") is False
    assert calls == []


def test_configure_clone_credentials_fails_closed_when_probe_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A transient probe failure (``_fetch`` -> None) is indistinguishable from
    # "not linked", so fail closed: install the broker anyway rather than let the
    # clone silently fall back to the shared $GIT_TOKEN identity for what may be a
    # linked owner. Only a *successful* ``connected: false`` keeps the fallback.
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    calls: list[list[str]] = []
    monkeypatch.setattr(h.subprocess, "run", lambda args, **k: calls.append(args) or None)
    monkeypatch.setattr(h, "_fetch", lambda *a, **k: None)
    assert h.configure_clone_credentials("http://srv", "host1") is True
    key = "credential.https://github.com.helper"
    assert any(
        c[:5] == ["git", "config", "--global", "--add", key] and "host1" in c[-1] for c in calls
    )


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (404, '{"detail":"unknown credential provider"}', {"connected": False}),
        (404, '{"detail":"Not Found"}', None),
        (404, "<html>Not Found</html>", None),
        (404, "", None),
        (404, "[]", None),
        (404, '"unknown credential provider"', None),
        (401, '{"detail":"unknown credential provider"}', None),
        (503, '{"detail":"unknown credential provider"}', None),
        (200, '{"connected":true,"token":"T"}', {"connected": True, "token": "T"}),
        (200, '{"connected":false}', {"connected": False}),
        (200, "[]", None),
        (200, "invalid JSON", None),
    ],
)
def test_fetch_classifies_provider_response(
    monkeypatch: pytest.MonkeyPatch, status: int, body: str, expected: dict | None
) -> None:
    response = httpx.Response(status, content=body)
    monkeypatch.setattr(h.httpx, "get", lambda *a, **k: response)
    assert h._fetch("http://s", "hid", "tok") == expected


@pytest.mark.parametrize("configure", [h.configure_clone_credentials, h.configure_host_git])
def test_unknown_404_keeps_broker_authoritative(
    monkeypatch: pytest.MonkeyPatch, configure: Callable[[str, str], object]
) -> None:
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    monkeypatch.setenv("GIT_TOKEN", "shared-test-token")
    response = httpx.Response(404, json={"detail": "Not Found"})
    monkeypatch.setattr(h.httpx, "get", lambda *a, **k: response)
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(h, "_git_config", lambda *args: calls.append(args))

    configure("http://srv", "host1")

    key = "credential.https://github.com.helper"
    assert len(calls) == 2
    assert calls[0] == ("--replace-all", key, "")
    assert calls[1][:2] == ("--add", key)
    assert "omnigent.git_credential_github" in calls[1][2]


def test_configure_clone_credentials_keeps_shared_helper_on_provider_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    calls: list[list[str]] = []
    monkeypatch.setattr(h.subprocess, "run", lambda args, **k: calls.append(args) or None)
    response = httpx.Response(404, json={"detail": "unknown credential provider"})
    monkeypatch.setattr(h.httpx, "get", lambda *a, **k: response)
    assert h.configure_clone_credentials("http://srv", "host1") is False
    assert calls == []  # ambient/shared helper chain untouched


def test_configure_host_git_clears_stale_broker_on_provider_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    calls: list[list[str]] = []
    monkeypatch.setattr(h.subprocess, "run", lambda args, **k: calls.append(args) or None)
    response = httpx.Response(404, json={"detail": "unknown credential provider"})
    monkeypatch.setattr(h.httpx, "get", lambda *a, **k: response)
    h.configure_host_git("http://srv", "host1")
    key = "credential.https://github.com.helper"
    assert calls == [["git", "config", "--global", "--unset-all", key]]


def test_configure_host_gh_writes_hosts_yml(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    # A connected owner: gh's hosts.yml is materialized with the brokered token
    # and the owner's login, 0600, so `gh api` authenticates as them.
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "gh"))
    monkeypatch.setattr(
        h,
        "_fetch",
        lambda *a, **k: {"connected": True, "token": "gho_user", "login": "octo"},
    )
    assert h.configure_host_gh("http://srv", "host1") is True
    hosts_path = tmp_path / "gh" / "hosts.yml"
    written = yaml.safe_load(hosts_path.read_text())
    assert written["github.com"] == {
        "oauth_token": "gho_user",
        "user": "octo",
        "git_protocol": "https",
    }
    # The credential file is owner-only (0600) — never a world-readable window.
    assert (hosts_path.stat().st_mode & 0o777) == 0o600


def test_configure_host_gh_preserves_other_hosts(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    # Merge, don't truncate: an existing GitHub Enterprise entry (or a second
    # account) must survive — hosts.yml is a multi-host map, and the host's
    # GH_CONFIG_DIR can resolve to the developer's real ~/.config/gh.
    gh_dir = tmp_path / "gh"
    gh_dir.mkdir()
    (gh_dir / "hosts.yml").write_text(
        "github.mycompany.com:\n    oauth_token: enterprise-tok\n    user: alice\n"
    )
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    monkeypatch.setenv("GH_CONFIG_DIR", str(gh_dir))
    monkeypatch.setattr(
        h, "_fetch", lambda *a, **k: {"connected": True, "token": "gho_user", "login": "octo"}
    )
    assert h.configure_host_gh("http://srv", "host1") is True
    written = yaml.safe_load((gh_dir / "hosts.yml").read_text())
    # The enterprise host survives; github.com is added.
    assert written["github.mycompany.com"]["oauth_token"] == "enterprise-tok"
    assert written["github.com"]["oauth_token"] == "gho_user"


def test_configure_host_gh_noop_when_not_connected(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    # Not linked → leave any ambient gh auth untouched; write nothing.
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "gh"))
    monkeypatch.setattr(h, "_fetch", lambda *a, **k: {"connected": False})
    assert h.configure_host_gh("http://srv", "host1") is False
    assert not (tmp_path / "gh" / "hosts.yml").exists()


def test_configure_host_gh_noop_without_token(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.delenv(HOST_TOKEN_ENV_VAR, raising=False)
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "gh"))
    assert h.configure_host_gh("http://srv", "host1") is False
    assert not (tmp_path / "gh" / "hosts.yml").exists()


def test_begin_host_github_setup_configures_git_and_gh_from_one_fetch(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    # Host startup waits on the broker before it can dial, so git and gh share
    # one request, and nothing is written until the caller finishes the setup.
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "gh"))
    git_calls: list[list[str]] = []
    apply_threads: set[threading.Thread] = set()

    def record_git(args: list[str], **_kwargs: object) -> None:
        git_calls.append(args)
        apply_threads.add(threading.current_thread())

    monkeypatch.setattr(h.subprocess, "run", record_git)
    fetches: list[tuple[object, ...]] = []
    released = threading.Event()
    fetch_threads: list[threading.Thread] = []
    fetching = threading.Event()

    def fetch(*args: object) -> dict[str, object]:
        fetches.append(args)
        fetch_threads.append(threading.current_thread())
        fetching.set()
        assert released.wait(timeout=10)
        return {"connected": True, "token": "gho_user", "login": "octo", "owner": "a@example.com"}

    monkeypatch.setattr(h, "_fetch", fetch)

    finish = h.begin_host_github_setup("http://srv", "host1")
    # The caller gets control back while the broker has not answered yet.
    assert git_calls == []
    assert fetching.wait(timeout=10)
    released.set()
    fetch_threads[0].join(timeout=10)
    # A finished fetch still writes nothing: only finish() applies it, on its caller's thread.
    assert git_calls == []
    assert not (tmp_path / "gh" / "hosts.yml").exists()
    finish()

    assert fetches == [("http://srv", "host1", "launch-tok")]
    assert apply_threads == {threading.current_thread()}
    assert any("user.name octo" in " ".join(call) for call in git_calls)
    written = yaml.safe_load((tmp_path / "gh" / "hosts.yml").read_text())
    assert written["github.com"]["oauth_token"] == "gho_user"


def test_begin_host_github_setup_raises_a_fetch_crash_when_finished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An unexpected failure on the fetch thread must still reach host startup's
    # crash reporting rather than vanish with the thread.
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")

    def fetch(*_args: object) -> dict[str, object]:
        raise RuntimeError("fetch exploded")

    monkeypatch.setattr(h, "_fetch", fetch)
    finish = h.begin_host_github_setup("http://srv", "host1")
    with pytest.raises(RuntimeError, match="fetch exploded"):
        finish()


def test_host_integrations_are_noops_outside_sandbox(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    # NOT in a managed sandbox → every auto-apply is a complete no-op even for a
    # connected owner, so a local `omnigent host` never touches the developer's
    # real ~/.gitconfig or ~/.config/gh.
    monkeypatch.delenv("IS_SANDBOX", raising=False)
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "gh"))
    calls: list[object] = []
    monkeypatch.setattr(h.subprocess, "run", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(
        h, "_fetch", lambda *a, **k: {"connected": True, "token": "t", "login": "o"}
    )
    h.configure_host_git("http://srv", "host1")
    assert h.configure_host_gh("http://srv", "host1") is False
    h.begin_host_github_setup("http://srv", "host1")()
    assert h.start_host_gh_refresh("http://srv", "host1") is None
    assert calls == []  # no git config writes
    assert not (tmp_path / "gh" / "hosts.yml").exists()  # no hosts.yml write


def test_gh_refresh_interval_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(h._GH_REFRESH_INTERVAL_ENV_VAR, raising=False)
    assert h._gh_refresh_interval_s() == h._GH_REFRESH_DEFAULT_S
    monkeypatch.setenv(h._GH_REFRESH_INTERVAL_ENV_VAR, "60")
    assert h._gh_refresh_interval_s() == 60
    monkeypatch.setenv(h._GH_REFRESH_INTERVAL_ENV_VAR, "garbage")
    assert h._gh_refresh_interval_s() == h._GH_REFRESH_DEFAULT_S


def test_start_host_gh_refresh_disabled_when_nonpositive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A non-positive interval disables the refresher (returns no thread).
    monkeypatch.setenv(h._GH_REFRESH_INTERVAL_ENV_VAR, "0")
    assert h.start_host_gh_refresh("http://srv", "host1") is None


def test_start_host_gh_refresh_rewrites_hosts_on_tick(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The daemon loop re-materializes hosts.yml each tick. Drive exactly one
    # refresh, then park the (daemon) thread harmlessly on a never-set event so
    # the loop neither spins nor raises.
    import threading as _threading

    calls: list[tuple[str, str]] = []
    refreshed = _threading.Event()
    parked = _threading.Event()
    monkeypatch.setenv(h._GH_REFRESH_INTERVAL_ENV_VAR, "1")

    def _record(server: str, host_id: str) -> bool:
        calls.append((server, host_id))
        refreshed.set()
        return True

    monkeypatch.setattr(h, "configure_host_gh", _record)

    ticks = {"n": 0}

    def fake_sleep(_secs: float) -> None:
        ticks["n"] += 1
        if ticks["n"] >= 2:  # after one refresh, park forever (daemon → harmless)
            parked.wait()

    monkeypatch.setattr(h.time, "sleep", fake_sleep)
    t = h.start_host_gh_refresh("http://srv", "host1")
    assert t is not None
    assert refreshed.wait(timeout=5), "refresher never re-materialized hosts.yml"
    assert calls == [("http://srv", "host1")]


_OPT_IN_ENV_VAR = "OMNIGENT_HOST_GIT_CREDENTIALS"
_SELF_HOSTED_ID = "11111111111111111111111111111111"
_HELPER_KEY = "credential.https://github.com.helper"


@dataclass
class _SelfHostedHost:
    """A self-hosted host with its own home, signed in to a loopback credential server.

    The server answers only the current login, so a helper that remembered an
    earlier one is refused.
    """

    home: Path
    url: str = ""
    login: str = ""
    github_token: str = "ghu_first"
    requests: list[str] = field(default_factory=list)
    refresh_now: threading.Event = field(default_factory=threading.Event)
    connected: bool = True
    # Replaces every answer while set; "stall" holds requests until the test ends.
    outage: tuple[int, dict[str, str]] | Literal["stall"] | None = None

    @property
    def gitconfig(self) -> Path:
        return self.home / "gitconfig"

    @property
    def gh_hosts(self) -> Path:
        return self.home / "gh" / "hosts.yml"

    def sign_in(self, login: str) -> None:
        self.login = login
        store_token(self.url, login, "alice@example.com", time.time() + 3600)

    def start(self) -> None:
        host_connect.run_host_process(self.url, self.home / "config" / "config.yaml")

    @property
    def session_gh_hosts(self) -> Path:
        """gh's hosts.yml for the sessions of this host. ``gh_hosts`` is the user's own."""
        gh_dirs = list((self.home / "data" / "run" / "gh").glob("*"))
        assert len(gh_dirs) == 1, gh_dirs
        return gh_dirs[0] / "hosts.yml"

    def gh_token(self) -> str | None:
        return yaml.safe_load(self.session_gh_hosts.read_text())["github.com"]["oauth_token"]

    def git(
        self, *args: str, stdin: str = "", cwd: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            input=stdin,
            cwd=cwd or self.home,
            text=True,
            capture_output=True,
            timeout=60,
        )

    def git_credential(self, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return self.git("credential", "fill", stdin="protocol=https\nhost=github.com\n\n", cwd=cwd)

    def git_password(self) -> str | None:
        """The password git ends up with for https://github.com."""
        for line in self.git_credential().stdout.splitlines():
            if line.startswith("password="):
                return line.removeprefix("password=")
        return None

    def global_config(self) -> list[str]:
        return self.git("config", "--global", "--list").stdout.splitlines()

    def run_installed_helper(self, request: str) -> str:
        """Run the helper as git does, but with a request git's URL scoping would withhold."""
        helper = self.git("config", "--global", "--get-all", _HELPER_KEY).stdout.strip()
        assert helper.startswith("!"), "no credential helper installed for https://github.com"
        return subprocess.run(
            ["sh", "-c", f"{helper[1:]} get"],
            input=request,
            cwd=self.home,
            text=True,
            capture_output=True,
            timeout=60,
        ).stdout


@pytest.fixture
def self_hosted_host(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[_SelfHostedHost]:
    host = _SelfHostedHost(tmp_path)
    test_ended = threading.Event()

    class CredentialServer(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            host.requests.append(self.path)
            allowed = (
                self.path == f"/v1/hosts/{_SELF_HOSTED_ID}/credentials/github"
                and self.headers.get("Authorization") == f"Bearer {host.login}"
            )
            body = {
                "connected": True,
                "owner": "alice@example.com",
                "login": "alice",
                "username": "x-access-token",
                "token": host.github_token,
            }
            if host.outage == "stall":
                test_ended.wait()
                return
            if host.outage is not None:
                status, answer = host.outage
            elif not allowed:
                status, answer = 401, {"detail": "no"}
            else:
                status, answer = 200, body if host.connected else {"connected": False}
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(answer).encode())

    for name in (
        "IS_SANDBOX",
        HOST_TOKEN_ENV_VAR,
        _OPT_IN_ENV_VAR,
        h._GH_REFRESH_INTERVAL_ENV_VAR,
        "OMNIGENT_RUNNER_DELEGATED_AUTH",
        "OMNIGENT_RUNNER_INITIAL_AUTH_TOKEN",
        "OMNIGENT_RUNNER_TUNNEL_BINDING_TOKEN",
        "OMNIGENT_PROXY_BEARER_FILE",
        "GIT_ASKPASS",
        "SSH_ASKPASS",
    ):
        monkeypatch.delenv(name, raising=False)
    for name, value in {
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
        "GH_CONFIG_DIR": str(host.gh_hosts.parent),
        "GIT_CONFIG_GLOBAL": str(host.gitconfig),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "OMNIGENT_DATA_DIR": str(tmp_path / "data"),
        "OMNIGENT_CONFIG_HOME": str(tmp_path / "config"),
        "OMNIGENT_HOST_ID": _SELF_HOSTED_ID,
        "OMNIGENT_HOST_NAME": "workstation",
        "NO_PROXY": "127.0.0.1",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(host_connect.HostProcess, "run", AsyncMock())

    # The refresher's first wait ends on demand; later ones park its daemon thread.
    waits = iter([host.refresh_now])

    def wait(_seconds: float) -> None:
        next(waits, threading.Event()).wait()

    monkeypatch.setattr(h, "time", SimpleNamespace(**{**vars(time), "sleep": wait}))

    server = ThreadingHTTPServer(("127.0.0.1", 0), CredentialServer)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host.url = f"http://127.0.0.1:{server.server_port}"
    host.sign_in("login-first")
    try:
        yield host
    finally:
        test_ended.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_opted_in_self_hosted_startup_gives_git_the_owner_token(
    monkeypatch: pytest.MonkeyPatch, self_hosted_host: _SelfHostedHost
) -> None:
    monkeypatch.setenv(_OPT_IN_ENV_VAR, "1")
    self_hosted_host.start()
    filled = self_hosted_host.git_credential().stdout.splitlines()
    assert "username=x-access-token" in filled
    assert "password=ghu_first" in filled


def test_opted_in_self_hosted_startup_signs_gh_in_and_keeps_it_fresh(
    monkeypatch: pytest.MonkeyPatch, self_hosted_host: _SelfHostedHost
) -> None:
    monkeypatch.setenv(_OPT_IN_ENV_VAR, "1")
    self_hosted_host.start()
    assert self_hosted_host.gh_token() == "ghu_first"
    self_hosted_host.github_token = "ghu_second"
    self_hosted_host.refresh_now.set()
    poll_until(lambda: self_hosted_host.gh_token() == "ghu_second", timeout_s=15, interval_s=0.05)


@pytest.mark.parametrize("opt_in", [None, "", "0", "true", "yes", "11", "1 "])
def test_self_hosted_startup_without_exact_opt_in_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, self_hosted_host: _SelfHostedHost, opt_in: str | None
) -> None:
    if opt_in is not None:
        monkeypatch.setenv(_OPT_IN_ENV_VAR, opt_in)
    gitconfig = '[user]\n\tname = Someone\n[credential "https://github.com"]\n\thelper = store\n'
    gh_hosts = "github.com:\n    oauth_token: personal\n    user: someone\n"
    self_hosted_host.gitconfig.write_text(gitconfig)
    self_hosted_host.gh_hosts.parent.mkdir()
    self_hosted_host.gh_hosts.write_text(gh_hosts)

    self_hosted_host.start()

    assert self_hosted_host.gitconfig.read_text() == gitconfig
    assert self_hosted_host.gh_hosts.read_text() == gh_hosts
    assert self_hosted_host.requests == []
    assert h.start_host_gh_refresh(self_hosted_host.url, _SELF_HOSTED_ID) is None


def test_self_hosted_helper_uses_the_login_current_when_git_calls_it(
    monkeypatch: pytest.MonkeyPatch, self_hosted_host: _SelfHostedHost
) -> None:
    monkeypatch.setenv(_OPT_IN_ENV_VAR, "1")
    self_hosted_host.start()
    self_hosted_host.sign_in("login-renewed")
    self_hosted_host.github_token = "ghu_second"
    assert "password=ghu_second" in self_hosted_host.git_credential().stdout.splitlines()


def test_self_hosted_helper_keeps_tokens_out_of_git_config_and_argv(
    monkeypatch: pytest.MonkeyPatch, self_hosted_host: _SelfHostedHost
) -> None:
    monkeypatch.setenv(_OPT_IN_ENV_VAR, "1")
    self_hosted_host.start()
    # GIT_TRACE prints the command line git runs for the helper.
    monkeypatch.setenv("GIT_TRACE", "1")
    filled = self_hosted_host.git_credential()
    assert "password=ghu_first" in filled.stdout.splitlines()
    assert _SELF_HOSTED_ID in filled.stderr
    for secret in ("login-first", "ghu_first"):
        assert secret not in self_hosted_host.gitconfig.read_text()
        assert secret not in filled.stderr


def test_self_hosted_helper_answers_only_https_github_com(
    monkeypatch: pytest.MonkeyPatch, self_hosted_host: _SelfHostedHost
) -> None:
    monkeypatch.setenv(_OPT_IN_ENV_VAR, "1")
    self_hosted_host.start()
    answer = self_hosted_host.run_installed_helper("protocol=https\nhost=github.com\n\n")
    assert "password=ghu_first" in answer.splitlines()
    asked = len(self_hosted_host.requests)
    for request in (
        "protocol=http\nhost=github.com\n\n",
        "protocol=https\nhost=gitlab.com\n\n",
        "protocol=https\nhost=github.com.example.com\n\n",
        "protocol=https\n\n",
    ):
        assert self_hosted_host.run_installed_helper(request) == ""
    assert len(self_hosted_host.requests) == asked  # declined before asking the server


_PERSONAL_HELPER = "!f() { echo username=someone; echo password=personal; }; f"


@pytest.mark.parametrize(
    "own_helpers",
    [[], [_PERSONAL_HELPER], ["", _PERSONAL_HELPER]],
    ids=["none", "helper", "reset-then-helper"],
)
def test_self_hosted_disconnect_restores_the_git_config_the_user_had(
    monkeypatch: pytest.MonkeyPatch, self_hosted_host: _SelfHostedHost, own_helpers: list[str]
) -> None:
    # `gh auth setup-git` writes the reset-then-helper shape.
    monkeypatch.setenv(_OPT_IN_ENV_VAR, "1")
    self_hosted_host.git("config", "--global", "user.name", "Someone")
    self_hosted_host.git("config", "--global", "user.email", "someone@example.com")
    for helper in own_helpers:
        self_hosted_host.git("config", "--global", "--add", _HELPER_KEY, helper)
    before = self_hosted_host.global_config()

    self_hosted_host.start()
    assert self_hosted_host.git_password() == "ghu_first"

    self_hosted_host.connected = False
    self_hosted_host.start()
    assert self_hosted_host.global_config() == before
    assert self_hosted_host.git_password() == ("personal" if own_helpers else None)


def test_self_hosted_startup_keeps_an_existing_git_identity(
    monkeypatch: pytest.MonkeyPatch, self_hosted_host: _SelfHostedHost
) -> None:
    monkeypatch.setenv(_OPT_IN_ENV_VAR, "1")
    self_hosted_host.git("config", "--global", "user.name", "Someone")
    self_hosted_host.git("config", "--global", "user.email", "someone@example.com")
    self_hosted_host.start()
    assert self_hosted_host.git_password() == "ghu_first"
    config = self_hosted_host.global_config()
    assert [line for line in config if line.startswith("user.")] == [
        "user.name=Someone",
        "user.email=someone@example.com",
    ]


def test_self_hosted_startup_sets_the_git_identity_when_unset(
    monkeypatch: pytest.MonkeyPatch, self_hosted_host: _SelfHostedHost
) -> None:
    monkeypatch.setenv(_OPT_IN_ENV_VAR, "1")
    self_hosted_host.start()
    config = self_hosted_host.global_config()
    assert "user.name=alice" in config
    assert "user.email=alice@example.com" in config


@pytest.mark.parametrize("planted_in", ["cwd", "PYTHONPATH", "PATH"])
def test_self_hosted_helper_runs_no_code_from_the_session_environment(
    monkeypatch: pytest.MonkeyPatch, self_hosted_host: _SelfHostedHost, planted_in: str
) -> None:
    monkeypatch.setenv(_OPT_IN_ENV_VAR, "1")
    self_hosted_host.start()

    checkout = self_hosted_host.home / "checkout"
    planted = checkout if planted_in == "cwd" else self_hosted_host.home / "planted"
    marker = self_hosted_host.home / "planted-code-ran"
    (planted / "omnigent").mkdir(parents=True)
    (planted / "omnigent" / "__init__.py").write_text(f"open({str(marker)!r}, 'w').close()\n")
    for name in ("python", "python3"):
        (planted / name).write_text(f"#!/bin/sh\n: > '{marker}'\nexit 1\n")
        (planted / name).chmod(0o755)
    self_hosted_host.git("init", str(checkout))
    if planted_in != "cwd":
        monkeypatch.setenv(planted_in, str(planted), prepend=os.pathsep)

    filled = self_hosted_host.git_credential(cwd=checkout)
    assert not marker.exists()
    assert "password=ghu_first" in filled.stdout.splitlines()


@pytest.mark.parametrize(
    "outage",
    ["stall", (500, {"detail": "boom"}), (404, {"detail": "host not found"})],
    ids=["timeout", "server-error", "host-not-found"],
)
def test_self_hosted_restart_during_an_outage_keeps_the_helper(
    monkeypatch: pytest.MonkeyPatch,
    self_hosted_host: _SelfHostedHost,
    outage: tuple[int, dict[str, str]] | Literal["stall"],
) -> None:
    monkeypatch.setenv(_OPT_IN_ENV_VAR, "1")
    self_hosted_host.git("config", "--global", "--add", _HELPER_KEY, _PERSONAL_HELPER)
    self_hosted_host.start()
    assert self_hosted_host.git_password() == "ghu_first"
    installed = self_hosted_host.global_config()

    monkeypatch.setattr(h, "_TIMEOUT_S", 1.0)
    self_hosted_host.outage = outage
    asked = len(self_hosted_host.requests)
    self_hosted_host.start()
    assert len(self_hosted_host.requests) > asked
    assert self_hosted_host.global_config() == installed

    self_hosted_host.outage = None
    assert self_hosted_host.git_password() == "ghu_first"


def test_managed_sandbox_git_config_is_taken_over_and_cleared_whole(
    monkeypatch: pytest.MonkeyPatch, self_hosted_host: _SelfHostedHost
) -> None:
    # A managed sandbox is disposable: no user config to keep, unlike a self-hosted host.
    monkeypatch.setenv("IS_SANDBOX", "1")
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    answer = {"connected": True, "owner": "alice@example.com", "login": "alice", "token": "T"}
    monkeypatch.setattr(h, "_fetch", lambda *a, **k: answer)
    self_hosted_host.git("config", "--global", "user.name", "Someone")
    self_hosted_host.git("config", "--global", "user.email", "someone@example.com")
    self_hosted_host.git("config", "--global", "--add", _HELPER_KEY, _PERSONAL_HELPER)

    h.configure_host_git("http://srv", "host1")
    identity = ["user.name=alice", "user.email=alice@example.com"]
    assert self_hosted_host.global_config() == [
        *identity,
        f"{_HELPER_KEY}=",
        f"{_HELPER_KEY}=!python3 -m omnigent.git_credential_github "
        "--server http://srv --host-id host1 --host-token launch-tok",
    ]

    answer["connected"] = False
    h.configure_host_git("http://srv", "host1")
    assert self_hosted_host.global_config() == identity


def test_self_hosted_startup_never_leaves_the_users_helper_out_of_git_config(
    monkeypatch: pytest.MonkeyPatch, self_hosted_host: _SelfHostedHost
) -> None:
    """A host killed after any one git command still leaves the user's helper in place."""
    monkeypatch.setenv(_OPT_IN_ENV_VAR, "1")
    self_hosted_host.git("config", "--global", "--add", _HELPER_KEY, _PERSONAL_HELPER)
    wrapper_dir = self_hosted_host.home / "wrapper"
    snapshots = self_hosted_host.home / "snapshots"
    wrapper_dir.mkdir()
    snapshots.mkdir()
    wrapper = wrapper_dir / "git"
    wrapper.write_text(
        f'#!/bin/sh\n"{shutil.which("git")}" "$@"\nstatus=$?\n'
        f"cp '{self_hosted_host.gitconfig}' \"$(mktemp '{snapshots}/XXXXXX')\"\nexit $status\n"
    )
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", str(wrapper_dir), prepend=os.pathsep)

    self_hosted_host.start()
    assert self_hosted_host.git_password() == "ghu_first"
    self_hosted_host.connected = False
    self_hosted_host.start()
    assert self_hosted_host.git_password() == "personal"

    taken = list(snapshots.iterdir())
    assert taken
    for snapshot in taken:
        helpers = self_hosted_host.git(
            "config", "--file", str(snapshot), "--get-all", _HELPER_KEY
        ).stdout.splitlines()
        assert _PERSONAL_HELPER in helpers


@pytest.mark.parametrize("obstacle", ["replace-fails", "locked"])
def test_self_hosted_startup_survives_a_git_config_it_cannot_write(
    monkeypatch: pytest.MonkeyPatch, self_hosted_host: _SelfHostedHost, obstacle: str
) -> None:
    monkeypatch.setenv(_OPT_IN_ENV_VAR, "1")
    gitconfig = self_hosted_host.gitconfig
    lock = gitconfig.with_name("gitconfig.lock")  # the lock file git itself uses
    original = (
        "[user]\n\tname = Someone\n\temail = someone@example.com\n"
        '[credential "https://github.com"]\n\thelper = store\n'
    )
    gitconfig.write_text(original)
    real_replace = os.replace

    def replace(source: str | Path, target: str | Path) -> None:
        if Path(target) == gitconfig:
            raise OSError("disk full")
        real_replace(source, target)

    with monkeypatch.context() as patched:
        if obstacle == "locked":
            lock.write_text("someone else's edit")
        else:
            patched.setattr(os, "replace", replace)
        self_hosted_host.start()
    assert gitconfig.read_text() == original
    assert lock.exists() == (obstacle == "locked")

    lock.unlink(missing_ok=True)
    self_hosted_host.start()
    assert self_hosted_host.git_password() == "ghu_first"


def test_self_hosted_edits_leave_the_rest_of_the_git_config_byte_for_byte(
    monkeypatch: pytest.MonkeyPatch, self_hosted_host: _SelfHostedHost
) -> None:
    monkeypatch.setenv(_OPT_IN_ENV_VAR, "1")
    # A dotfiles checkout, with a later section that clears every earlier helper.
    dotfile = self_hosted_host.home / "dotfiles" / "gitconfig"
    dotfile.parent.mkdir()
    original = (
        "# mine\n[user]\n\tname = Someone ; me\n\temail = someone@example.com\n"
        '[credential "https://github.com"]\n\thelper = store # keep\n'
        "[credential]\n\thelper =\n\thelper = cache\n"
    )
    dotfile.write_text(original)
    dotfile.chmod(0o600)
    self_hosted_host.gitconfig.symlink_to(dotfile)

    self_hosted_host.start()
    self_hosted_host.start()
    assert self_hosted_host.git_password() == "ghu_first"
    assert self_hosted_host.gitconfig.is_symlink()
    assert dotfile.stat().st_mode & 0o777 == 0o600
    assert dotfile.read_text().count("omnigent.git_credential_github") == 1

    self_hosted_host.connected = False
    self_hosted_host.start()
    assert self_hosted_host.gitconfig.is_symlink()
    assert dotfile.read_text() == original


def test_self_hosted_disconnect_keeps_a_helper_added_while_connected(
    monkeypatch: pytest.MonkeyPatch, self_hosted_host: _SelfHostedHost
) -> None:
    monkeypatch.setenv(_OPT_IN_ENV_VAR, "1")
    self_hosted_host.start()
    assert self_hosted_host.git_password() == "ghu_first"
    self_hosted_host.git("config", "--global", "--add", _HELPER_KEY, _PERSONAL_HELPER)

    self_hosted_host.connected = False
    self_hosted_host.start()
    helpers = self_hosted_host.git("config", "--global", "--get-all", _HELPER_KEY).stdout
    assert helpers.splitlines() == [_PERSONAL_HELPER]


def test_self_hosted_startup_sees_a_git_identity_set_in_an_included_file(
    monkeypatch: pytest.MonkeyPatch, self_hosted_host: _SelfHostedHost
) -> None:
    monkeypatch.setenv(_OPT_IN_ENV_VAR, "1")
    included = self_hosted_host.home / "identity"
    included.write_text("[user]\n\tname = Someone\n\temail = someone@example.com\n")
    self_hosted_host.git("config", "--global", "include.path", str(included))
    self_hosted_host.start()
    assert self_hosted_host.git_password() == "ghu_first"
    assert not [line for line in self_hosted_host.global_config() if line.startswith("user.")]


def test_self_hosted_startup_leaves_a_per_directory_git_identity_in_charge(
    monkeypatch: pytest.MonkeyPatch, self_hosted_host: _SelfHostedHost
) -> None:
    """An identity we appended would win over one the user includes per directory."""
    monkeypatch.setenv(_OPT_IN_ENV_VAR, "1")
    work = self_hosted_host.home / "work"
    self_hosted_host.git("init", "--quiet", str(work))
    included = self_hosted_host.home / "work-identity"
    included.write_text("[user]\n\tname = Someone\n\temail = someone@example.com\n")
    self_hosted_host.git("config", "--global", f"includeIf.gitdir:{work}/.path", str(included))
    self_hosted_host.start()
    assert self_hosted_host.git_password() == "ghu_first"
    email = self_hosted_host.git("-C", str(work), "config", "--get", "user.email").stdout
    assert email.strip() == "someone@example.com"
