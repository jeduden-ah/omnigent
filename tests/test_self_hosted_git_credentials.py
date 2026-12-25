"""How an opted-in self-hosted host keeps its operator's git and gh config."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

import omnigent.git_credential_github as h
from omnigent import install_ledger
from omnigent.cli import _write_uninstall_manifest
from omnigent.cli_invocation import WRAPPER_COMMAND_ENV
from omnigent.host import connect as host_connect
from omnigent.host.frames import HostHelloFrame, decode_host_frame
from omnigent.host.identity import HostIdentity
from tests import test_git_credential_github as fixtures
from tests._helpers.polling import poll_until

self_hosted_host = fixtures.self_hosted_host

_HOST = fixtures._SELF_HOSTED_ID
_OTHER_HOST = "44444444444444444444444444444444"
_HELPER_KEY = fixtures._HELPER_KEY
_PERSONAL = fixtures._PERSONAL_HELPER
_CONNECTED = {"connected": True, "owner": "alice@example.com", "login": "alice", "token": "T"}


@pytest.fixture
def opted_in_host(
    monkeypatch: pytest.MonkeyPatch, self_hosted_host: fixtures._SelfHostedHost
) -> fixtures._SelfHostedHost:
    monkeypatch.setenv(fixtures._OPT_IN_ENV_VAR, "1")
    monkeypatch.delenv(WRAPPER_COMMAND_ENV, raising=False)
    return self_hosted_host


def _add_personal_helper(host: fixtures._SelfHostedHost) -> str:
    host.git("config", "--global", "--add", _HELPER_KEY, _PERSONAL)
    return host.gitconfig.read_text()


def _helpers(host: fixtures._SelfHostedHost) -> list[str]:
    return host.git("config", "--global", "--get-all", _HELPER_KEY).stdout.splitlines()


@pytest.mark.parametrize("reason", ["server-error", "not-registered", "unusable", "no-login"])
def test_first_start_without_a_confirmed_connection_changes_nothing(
    opted_in_host: fixtures._SelfHostedHost, reason: str
) -> None:
    before = _add_personal_helper(opted_in_host)
    if reason == "no-login":
        (opted_in_host.home / "data" / "auth_tokens.json").unlink()
    else:
        opted_in_host.outage = {
            "server-error": (500, {"detail": "boom"}),
            "not-registered": (404, {"detail": "host not found"}),
            "unusable": (503, {"detail": "credential temporarily unavailable"}),
        }[reason]
    opted_in_host.start()
    assert opted_in_host.gitconfig.read_text() == before
    assert opted_in_host.git_password() == "personal"


class _RegisteringTunnel:
    """A tunnel whose server knows the host only some time after its hello arrives."""

    def __init__(self, host: fixtures._SelfHostedHost) -> None:
        self.host = host
        self.hello: HostHelloFrame | None = None

    async def send(self, data: str) -> None:
        frame = decode_host_frame(data)
        if isinstance(frame, HostHelloFrame):
            self.hello = frame

    async def recv(self) -> str:
        import asyncio

        asked = len(self.host.requests)
        for _ in range(500):  # until setup has been refused at least once
            if len(self.host.requests) > asked:
                break
            await asyncio.sleep(0.01)
        self.host.outage = None
        raise ConnectionError("test disconnect")


async def test_new_host_is_set_up_once_its_registration_is_done(
    opted_in_host: fixtures._SelfHostedHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(h, "_SETUP_RETRY_DELAYS_S", (0.0, 0.2, 0.2, 0.2, 0.2), raising=False)
    opted_in_host.outage = (404, {"detail": "host not found"})
    process = host_connect.HostProcess(HostIdentity(_HOST, "workstation"), opted_in_host.url)
    monkeypatch.setattr(process, "_start_capability_discovery", lambda: None)
    monkeypatch.setattr(process, "_ensure_model_options_prewarm", lambda: None)
    tunnel = _RegisteringTunnel(opted_in_host)
    with pytest.raises(ConnectionError, match="test disconnect"):
        await process._serve_frames(tunnel)  # type: ignore[arg-type]
    poll_until(lambda: opted_in_host.git_password() == "ghu_first", timeout_s=15, interval_s=0.1)
    poll_until(lambda: opted_in_host.gh_token() == "ghu_first", timeout_s=15, interval_s=0.1)


@pytest.mark.parametrize("opt_in", ["1", "0"])
@pytest.mark.parametrize("managed", [False, True])
async def test_hello_declares_the_opt_in_of_a_self_hosted_host(
    self_hosted_host: fixtures._SelfHostedHost,
    monkeypatch: pytest.MonkeyPatch,
    opt_in: str,
    managed: bool,
) -> None:
    monkeypatch.setenv(fixtures._OPT_IN_ENV_VAR, opt_in)
    if managed:
        monkeypatch.setenv("IS_SANDBOX", "1")
    process = host_connect.HostProcess(HostIdentity(_HOST, "workstation"), self_hosted_host.url)
    monkeypatch.setattr(process, "_start_capability_discovery", lambda: None)
    monkeypatch.setattr(process, "_ensure_model_options_prewarm", lambda: None)
    tunnel = _RegisteringTunnel(self_hosted_host)
    self_hosted_host.requests.append("no wait")
    monkeypatch.setattr(tunnel, "recv", _disconnect)
    with pytest.raises(ConnectionError):
        await process._serve_frames(tunnel)  # type: ignore[arg-type]
    assert tunnel.hello is not None
    assert tunnel.hello.git_credentials_opt_in is (opt_in == "1" and not managed)


async def _disconnect() -> str:
    raise ConnectionError("test disconnect")


@pytest.mark.parametrize("connects", [True, False])
def test_running_host_follows_github_being_connected_and_disconnected(
    opted_in_host: fixtures._SelfHostedHost, connects: bool
) -> None:
    before = _add_personal_helper(opted_in_host)
    opted_in_host.connected = not connects
    opted_in_host.start()
    assert opted_in_host.git_password() == ("personal" if connects else "ghu_first")
    opted_in_host.connected = connects
    opted_in_host.refresh_now.set()
    expected = "ghu_first" if connects else "personal"
    poll_until(lambda: opted_in_host.git_password() == expected, timeout_s=15, interval_s=0.1)
    if not connects:
        config = opted_in_host.gitconfig.read_text()
        assert config.startswith(before)
        assert "omnigent" not in config


@pytest.fixture
def answers(monkeypatch: pytest.MonkeyPatch) -> dict[str, dict[str, Any] | None]:
    """What the server says about each host id; ``None`` is an inconclusive answer."""
    by_host: dict[str, dict[str, Any] | None] = {}
    monkeypatch.setattr(h, "_fetch", lambda _server, host_id, _token: by_host.get(host_id))
    return by_host


def test_two_hosts_on_one_machine_keep_their_own_entries(
    opted_in_host: fixtures._SelfHostedHost, answers: dict[str, dict[str, Any] | None]
) -> None:
    before = _add_personal_helper(opted_in_host)
    answers.update({_HOST: _CONNECTED, _OTHER_HOST: _CONNECTED})
    h.configure_host_git("http://srv", _HOST)
    h.configure_host_git("http://srv", _OTHER_HOST)
    both = opted_in_host.gitconfig.read_text()
    assert _HOST in both
    assert _OTHER_HOST in both
    # Refreshing either one must not make the two swap places again and again.
    h.configure_host_git("http://srv", _HOST)
    h.configure_host_git("http://srv", _OTHER_HOST)
    assert opted_in_host.gitconfig.read_text() == both

    answers[_OTHER_HOST] = None
    h.configure_host_git("http://srv", _OTHER_HOST)
    assert opted_in_host.gitconfig.read_text() == both
    answers[_OTHER_HOST] = {"connected": False}
    h.configure_host_git("http://srv", _OTHER_HOST)
    assert _HOST in _helpers(opted_in_host)[-1]
    assert _OTHER_HOST not in opted_in_host.gitconfig.read_text()
    # The same host id on another server is another host.
    answers[_HOST] = {"connected": False}
    h.configure_host_git("http://elsewhere", _HOST)
    assert _HOST in opted_in_host.gitconfig.read_text()
    h.configure_host_git("http://srv/", _HOST)
    config = opted_in_host.gitconfig.read_text()
    assert config.startswith(before)
    assert "omnigent" not in config


@pytest.mark.parametrize("obstacle", ["cannot-import", "wrapper"])
def test_helper_that_would_not_keep_working_is_not_installed(
    opted_in_host: fixtures._SelfHostedHost,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    obstacle: str,
) -> None:
    before = _add_personal_helper(opted_in_host)
    if obstacle == "wrapper":
        monkeypatch.setenv(WRAPPER_COMMAND_ENV, "omni-wrapper run")
        reason = WRAPPER_COMMAND_ENV
    else:
        # As with a user-site or PYTHONPATH install: the interpreter runs, -I hides omnigent.
        python = opted_in_host.home / "python"
        python.write_text(f'#!/bin/sh\nexec "{sys.executable}" -S "$@"\n')
        python.chmod(0o755)
        monkeypatch.setattr(sys, "executable", str(python))
        reason = str(python)
    with caplog.at_level(logging.WARNING, logger=h.__name__):
        opted_in_host.start()
    assert opted_in_host.gitconfig.read_text() == before
    assert reason in caplog.text
    assert opted_in_host.gh_token() == "ghu_first"


def test_helper_finds_the_login_without_the_hosts_environment(
    opted_in_host: fixtures._SelfHostedHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    opted_in_host.start()
    monkeypatch.delenv("OMNIGENT_DATA_DIR")
    assert opted_in_host.git_password() == "ghu_first"


def test_helper_in_a_session_uses_the_login_and_not_the_runners_token(
    opted_in_host: fixtures._SelfHostedHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    opted_in_host.start()
    monkeypatch.setenv("OMNIGENT_RUNNER_INITIAL_AUTH_TOKEN", "runner-token")
    assert opted_in_host.git_password() == "ghu_first"


def test_git_config_content_is_never_more_readable_than_the_original(
    opted_in_host: fixtures._SelfHostedHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_personal_helper(opted_in_host)
    opted_in_host.gitconfig.chmod(0o600)
    lock = opted_in_host.gitconfig.with_name("gitconfig.lock")
    modes = []
    real_fsync = os.fsync

    def fsync(descriptor: int) -> None:
        if lock.exists():
            assert lock.stat().st_size > 0
            modes.append(lock.stat().st_mode & 0o777)
        real_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", fsync)
    previous = os.umask(0o022)
    try:
        opted_in_host.start()
    finally:
        os.umask(previous)
    assert modes == [0o600]
    assert opted_in_host.gitconfig.stat().st_mode & 0o777 == 0o600


def test_another_git_process_keeps_its_lock(
    opted_in_host: fixtures._SelfHostedHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_personal_helper(opted_in_host)
    lock = opted_in_host.gitconfig.with_name("gitconfig.lock")
    real_replace = os.replace

    def replace(source: str | Path, target: str | Path) -> None:
        real_replace(source, target)
        if Path(target) == opted_in_host.gitconfig:
            lock.write_text("another git process")

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(h, "_git_config", lambda *args: None)  # it would wait for the lock
    opted_in_host.start()
    assert opted_in_host.git_password() == "ghu_first"
    assert lock.read_text() == "another git process"


@pytest.mark.parametrize("value", ["true", "false"])
def test_identity_respects_use_config_only(
    opted_in_host: fixtures._SelfHostedHost, value: str
) -> None:
    opted_in_host.git("config", "--global", "user.useConfigOnly", value)
    opted_in_host.start()
    assert opted_in_host.git_password() == "ghu_first"
    filled = [line for line in opted_in_host.global_config() if line.startswith("user.email")]
    assert filled == ([] if value == "true" else ["user.email=alice@example.com"])


@pytest.mark.parametrize("fault", ["timeout", "os-error", "git-error"])
def test_identity_is_left_alone_when_git_cannot_say_whether_it_is_set(
    opted_in_host: fixtures._SelfHostedHost, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    opted_in_host.git("config", "--global", "user.email", "someone@example.com")
    real_run = subprocess.run

    def run(args: Any, *rest: Any, **kwargs: Any) -> Any:
        if args[:2] == ["git", "config"] and any(arg.startswith("--get") for arg in args):
            if fault == "timeout":
                raise subprocess.TimeoutExpired(args, 1)
            if fault == "os-error":
                raise OSError("too many open files")
            return subprocess.CompletedProcess(args, 3, b"", b"bad config")
        return real_run(args, *rest, **kwargs)

    monkeypatch.setattr(h.subprocess, "run", run)
    opted_in_host.start()
    monkeypatch.setattr(h.subprocess, "run", real_run)
    assert opted_in_host.git_password() == "ghu_first"
    identity = [line for line in opted_in_host.global_config() if line.startswith("user.")]
    assert identity == ["user.email=someone@example.com"]


def _hosts_yml(host: fixtures._SelfHostedHost) -> dict[str, Any]:
    return yaml.safe_load(host.gh_hosts.read_text())


def test_gh_login_is_written_through_a_symlink(opted_in_host: fixtures._SelfHostedHost) -> None:
    dotfile = opted_in_host.home / "dotfiles" / "hosts.yml"
    dotfile.parent.mkdir()
    dotfile.write_text("ghe.example.com:\n    oauth_token: work\n    user: someone\n")
    opted_in_host.gh_hosts.parent.mkdir()
    opted_in_host.gh_hosts.symlink_to(dotfile)
    opted_in_host.start()
    assert opted_in_host.gh_hosts.is_symlink()
    written = yaml.safe_load(dotfile.read_text())
    assert written["github.com"]["oauth_token"] == "ghu_first"
    assert written["ghe.example.com"]["oauth_token"] == "work"


@pytest.mark.parametrize("content", [b"github.com: [unclosed\n", b"- a list\n", b"\xff\xfe\x00"])
def test_gh_file_that_cannot_be_parsed_is_left_alone(
    opted_in_host: fixtures._SelfHostedHost, content: bytes
) -> None:
    opted_in_host.gh_hosts.parent.mkdir()
    opted_in_host.gh_hosts.write_bytes(content)
    opted_in_host.start()
    assert opted_in_host.git_password() == "ghu_first"
    assert opted_in_host.gh_hosts.read_bytes() == content


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")
def test_gh_file_that_cannot_be_read_is_left_alone(
    opted_in_host: fixtures._SelfHostedHost,
) -> None:
    content = "ghe.example.com:\n    oauth_token: work\n"
    opted_in_host.gh_hosts.parent.mkdir()
    opted_in_host.gh_hosts.write_text(content)
    opted_in_host.gh_hosts.chmod(0)
    opted_in_host.start()
    opted_in_host.gh_hosts.chmod(0o600)
    assert opted_in_host.gh_hosts.read_text() == content


def test_gh_knows_the_account_it_is_signed_in_as(opted_in_host: fixtures._SelfHostedHost) -> None:
    """`gh auth logout` and `gh auth switch` look accounts up under ``users``."""
    opted_in_host.gh_hosts.parent.mkdir()
    opted_in_host.gh_hosts.write_text(
        "github.com:\n    oauth_token: gho_me\n    user: me\n"
        "    users:\n        me:\n            oauth_token: gho_me\n"
    )
    opted_in_host.start()
    github = _hosts_yml(opted_in_host)["github.com"]
    assert github["user"] == "alice"
    assert github["users"] == {
        "alice": {"oauth_token": "ghu_first"},
        "me": {"oauth_token": "gho_me"},
    }


@pytest.mark.skipif(shutil.which("gh") is None, reason="needs the gh CLI")
def test_gh_auth_logout_removes_the_brokered_login(
    opted_in_host: fixtures._SelfHostedHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    opted_in_host.start()
    for name in ("GH_TOKEN", "GITHUB_TOKEN", "GH_HOST"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")  # nothing may leave this machine
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/nonexistent")
    done = subprocess.run(
        ["gh", "auth", "logout", "--hostname", "github.com"], capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    assert "ghu_first" not in opted_in_host.gh_hosts.read_text()


def _uninstall(host: fixtures._SelfHostedHost, *args: str) -> list[dict[str, Any]]:
    ledger = install_ledger.resolve_uninstall_ledger()
    assert ledger is not None
    manifest = _write_uninstall_manifest(ledger)
    fake_bin = host.home / "bin"
    fake_bin.mkdir(exist_ok=True)
    (fake_bin / "uv").write_text("#!/bin/sh\nexit 0\n")
    (fake_bin / "uv").chmod(0o755)
    script = Path(__file__).parents[1] / "scripts" / "uninstall_oss.sh"
    done = subprocess.run(
        ["sh", str(script), "cli", "--json", *args],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
            "OMNIGENT_UNINSTALL_LEDGER_SOURCE": ledger.ledger_source,
            "OMNIGENT_UNINSTALL_LEDGER_MANIFEST": str(manifest),
        },
    )
    manifest.unlink()
    assert done.returncode == 0, done.stdout + done.stderr
    return json.loads(done.stdout)["actions"]


def test_uninstall_removes_the_helper_and_the_brokered_token(
    opted_in_host: fixtures._SelfHostedHost,
) -> None:
    before = (
        _add_personal_helper(opted_in_host) + "[user]\n\tname = Me\n\temail = me@example.com\n"
    )
    opted_in_host.gitconfig.write_text(before)
    opted_in_host.gitconfig.chmod(0o640)
    opted_in_host.gh_hosts.parent.mkdir()
    opted_in_host.gh_hosts.write_text("ghe.example.com:\n    oauth_token: work\n")
    opted_in_host.start()
    installed = opted_in_host.gitconfig.read_text()
    opted_in_host.github_token = "ghu_second"  # the refresher replaced the first token
    opted_in_host.start()
    ledger_files = list((opted_in_host.home / "data").glob("install_ledger*"))
    assert ledger_files
    assert all("ghu_" not in path.read_text() for path in ledger_files)

    _uninstall(opted_in_host, "--dry-run")
    assert opted_in_host.gitconfig.read_text() == installed
    assert opted_in_host.gh_token() == "ghu_second"

    _uninstall(opted_in_host, "--yes")
    assert opted_in_host.gitconfig.read_text() == before
    assert opted_in_host.gitconfig.stat().st_mode & 0o777 == 0o640
    assert opted_in_host.git_password() == "personal"
    assert "ghu_second" not in opted_in_host.gh_hosts.read_text()
    assert _hosts_yml(opted_in_host)["ghe.example.com"] == {"oauth_token": "work"}
    leftovers = [*opted_in_host.home.rglob("*.lock"), *opted_in_host.home.rglob("*.omnigent.*")]
    assert not [path for path in leftovers if "ghu_" in path.read_text() or path.suffix == ".lock"]

    actions = _uninstall(opted_in_host, "--yes")
    assert not [action for action in actions if action["status"] == "failed"]
    assert opted_in_host.gitconfig.read_text() == before


def test_uninstall_keeps_what_the_user_put_there_since(
    opted_in_host: fixtures._SelfHostedHost,
) -> None:
    opted_in_host.start()
    _add_personal_helper(opted_in_host)  # git adds it to our section
    opted_in_host.gh_hosts.write_text("github.com:\n    oauth_token: gho_own\n    user: me\n")
    _uninstall(opted_in_host, "--yes")
    assert _helpers(opted_in_host) == [_PERSONAL]
    assert opted_in_host.gh_token() == "gho_own"


def test_uninstall_leaves_a_locked_git_config(opted_in_host: fixtures._SelfHostedHost) -> None:
    opted_in_host.start()
    config = opted_in_host.gitconfig.read_text()
    lock = opted_in_host.gitconfig.with_name("gitconfig.lock")
    lock.write_text("another git process")
    with pytest.raises(AssertionError, match="gitconfig"):  # reported as failed, exit code 1
        _uninstall(opted_in_host, "--yes")
    assert opted_in_host.gitconfig.read_text() == config
    assert lock.read_text() == "another git process"


def test_ledger_entries_survive_later_cli_runs_and_a_reinstall(
    opted_in_host: fixtures._SelfHostedHost,
) -> None:
    data = opted_in_host.home / "data"
    (data / "installation_id").write_text("install-1\n")
    opted_in_host.start()
    recorded = {str(opted_in_host.gitconfig), str(opted_in_host.gh_hosts)}

    def paths() -> set[str]:
        ledger = install_ledger.resolve_uninstall_ledger()
        assert ledger is not None
        return {entry.path for entry in ledger.entries.injected_external_config}

    assert paths() == recorded
    install_ledger.backfill_install_ledger(deep=False)
    assert paths() == recorded
    install_ledger.write_install_ledger_from_env()
    assert paths() == recorded
    opted_in_host.github_token = "ghu_second"
    opted_in_host.start()
    assert paths() == recorded
    ledger = install_ledger.resolve_uninstall_ledger()
    assert ledger is not None
    assert len(ledger.entries.injected_external_config) == 2  # the old token's entry is gone


def test_uninstall_keeps_the_files_when_the_edit_fails_halfway(
    opted_in_host: fixtures._SelfHostedHost,
) -> None:
    opted_in_host.start()
    config = opted_in_host.gitconfig.read_text()
    hosts = opted_in_host.gh_hosts.read_text()
    fake_awk = opted_in_host.home / "bin" / "awk"
    fake_awk.parent.mkdir()
    # Fails only on the two edits, the only programs that print whole files.
    fake_awk.write_text(
        '#!/bin/sh\ncase "$*" in *"print line[i]"* | *BROKERED_TOKEN*) exit 2 ;; esac\n'
        f'exec "{shutil.which("awk")}" "$@"\n'
    )
    fake_awk.chmod(0o755)
    with pytest.raises(AssertionError, match="failed"):
        _uninstall(opted_in_host, "--yes")
    assert opted_in_host.gitconfig.read_text() == config
    assert opted_in_host.gh_hosts.read_text() == hosts
    assert not list(opted_in_host.home.rglob("*.lock"))
