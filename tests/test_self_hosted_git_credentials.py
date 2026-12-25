"""How an opted-in self-hosted host keeps its operator's git and gh config."""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

import omnigent.git_credential_github as h
from omnigent import install_ledger
from omnigent.cli import _write_uninstall_manifest
from omnigent.cli_invocation import WRAPPER_COMMAND_ENV
from omnigent.host import connect as host_connect
from omnigent.host.daemon_lifecycle import (
    HostDaemonRecord,
    daemon_record_path,
    write_daemon_record,
)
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
_BOB = {**_CONNECTED, "login": "bob", "token": "ghu_bob"}
# As gh writes it when the tokens are in the system keyring.
_KEYRING_LOGIN = """github.com:
    git_protocol: https
    users:
        aaron: {}
        alice:
    user: alice
"""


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
    # The setup would keep retrying during later tests, in their data directories.
    monkeypatch.setattr(h, "_SETUP_RETRY_DELAYS_S", ())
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


def _uninstall(
    host: fixtures._SelfHostedHost,
    *args: str,
    target: str = "cli",
    standalone: bool = False,
    returncode: int = 0,
) -> list[dict[str, Any]]:
    """Run the uninstaller, *standalone* as a user does when the CLI no longer starts."""
    ledger_env = {}
    if not standalone:
        ledger = install_ledger.resolve_uninstall_ledger()
        assert ledger is not None
        ledger_env = {
            "OMNIGENT_UNINSTALL_LEDGER_SOURCE": ledger.ledger_source,
            "OMNIGENT_UNINSTALL_LEDGER_MANIFEST": str(_write_uninstall_manifest(ledger)),
        }
    fake_bin = host.home / "bin"
    fake_bin.mkdir(exist_ok=True)
    for program in ("uv", "systemctl", "launchctl"):  # never the real ones
        (fake_bin / program).write_text("#!/bin/sh\nexit 0\n")
        (fake_bin / program).chmod(0o755)
    script = Path(__file__).parents[1] / "scripts" / "uninstall_oss.sh"
    done = subprocess.run(
        ["sh", str(script), target, "--json", *args],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
            "XDG_CONFIG_HOME": str(host.home / "xdg"),
            **ledger_env,
        },
    )
    if ledger_env:
        os.unlink(ledger_env["OMNIGENT_UNINSTALL_LEDGER_MANIFEST"])
    assert done.returncode == returncode, done.stdout + done.stderr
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
    assert not list(opted_in_host.home.rglob("gitconfig.lock"))
    leftovers = opted_in_host.home.rglob("*.omnigent.*")
    assert not [path for path in leftovers if "ghu_" in path.read_text()]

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
        '#!/bin/sh\ncase "$*" in *"print line[i]"* | *ghu_*) exit 2 ;; esac\n'
        f'exec "{shutil.which("awk")}" "$@"\n'
    )
    fake_awk.chmod(0o755)
    with pytest.raises(AssertionError, match="failed"):
        _uninstall(opted_in_host, "--yes")
    assert opted_in_host.gitconfig.read_text() == config
    assert opted_in_host.gh_hosts.read_text() == hosts
    assert not list(opted_in_host.home.rglob("gitconfig.lock"))


def _standalone_install(host: fixtures._SelfHostedHost) -> None:
    """Give the uninstaller something to detect without the CLI's help."""
    (host.home / "bin").mkdir(exist_ok=True)
    (host.home / "bin" / "omnigent").write_text("#!/bin/sh\nexit 1\n")
    (host.home / "bin" / "omnigent").chmod(0o755)


@pytest.mark.parametrize("default_paths", [False, True])
def test_standalone_uninstall_removes_the_helper_and_the_token(
    opted_in_host: fixtures._SelfHostedHost, monkeypatch: pytest.MonkeyPatch, default_paths: bool
) -> None:
    before = _add_personal_helper(opted_in_host)
    before += "[user]\n\tname = Me\n\temail = me@example.com\n"
    config, gh_hosts = opted_in_host.gitconfig, opted_in_host.gh_hosts
    if default_paths:
        monkeypatch.delenv("GIT_CONFIG_GLOBAL")
        monkeypatch.delenv("GH_CONFIG_DIR")
        config = opted_in_host.home / "xdg" / "git" / "config"
        gh_hosts = opted_in_host.home / "xdg" / "gh" / "hosts.yml"
        config.parent.mkdir(parents=True)
    config.write_text(before)
    opted_in_host.start()
    assert "omnigent" in config.read_text()
    assert "ghu_first" in gh_hosts.read_text()
    _standalone_install(opted_in_host)
    _uninstall(opted_in_host, "--yes", standalone=True)
    assert config.read_text() == before
    assert "ghu_first" not in gh_hosts.read_text()


def test_standalone_uninstall_without_a_ledger_removes_the_token(
    opted_in_host: fixtures._SelfHostedHost,
) -> None:
    opted_in_host.start()
    for ledger in (opted_in_host.home / "data").glob("install_ledger*"):
        ledger.unlink()
    _standalone_install(opted_in_host)
    _uninstall(opted_in_host, "--yes", standalone=True)
    assert "omnigent" not in opted_in_host.gitconfig.read_text()
    assert "ghu_first" not in opted_in_host.gh_hosts.read_text()

    own_login = "github.com:\n    oauth_token: gho_own\n    user: me\n"
    opted_in_host.gh_hosts.write_text(own_login)
    _uninstall(opted_in_host, "--yes", standalone=True)
    assert opted_in_host.gh_hosts.read_text() == own_login


@pytest.mark.parametrize("standalone", [False, True])
def test_uninstall_removes_every_app_token_for_github_and_no_other(
    opted_in_host: fixtures._SelfHostedHost, standalone: bool
) -> None:
    opted_in_host.start()
    _standalone_install(opted_in_host)
    hosts = {
        "ghe.example.com": {"oauth_token": "ghu_work", "user": "me"},
        "github.com": {
            "oauth_token": "ghu_unrecorded",
            "user": "alice",
            "users": {
                "alice": {"oauth_token": "ghu_unrecorded"},
                "bob": {"oauth_token": "ghu_earlier"},
                "me": {"oauth_token": "gho_own"},
                "work": {"oauth_token": "github_pat_own"},
            },
        },
    }
    opted_in_host.gh_hosts.write_text(yaml.safe_dump(hosts))
    actions = _uninstall(opted_in_host, "--yes", standalone=standalone)
    left = _hosts_yml(opted_in_host)
    assert left["ghe.example.com"] == hosts["ghe.example.com"]
    assert "oauth_token" not in left["github.com"]
    assert left["github.com"]["users"] == {
        "alice": None,
        "bob": None,
        "me": {"oauth_token": "gho_own"},
        "work": {"oauth_token": "github_pat_own"},
    }
    assert [a["status"] for a in actions if a["artifact"] == "gh_token"] == ["done"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every file")
def test_uninstall_says_which_file_it_could_not_read(
    opted_in_host: fixtures._SelfHostedHost,
) -> None:
    opted_in_host.start()
    opted_in_host.gh_hosts.chmod(0)
    actions = _uninstall(opted_in_host, "--yes")
    [report] = [action for action in actions if action["artifact"] == "gh_token"]
    assert report["path"] == str(opted_in_host.gh_hosts)
    assert (report["status"], report["detail"]) == ("skipped", "cannot read the file")


@pytest.mark.parametrize("standalone", [False, True])
def test_uninstall_finds_recorded_files_with_a_non_ascii_path(
    opted_in_host: fixtures._SelfHostedHost, monkeypatch: pytest.MonkeyPatch, standalone: bool
) -> None:
    folder = opted_in_host.home / "caf\u00e9 \u6771"
    folder.mkdir()
    with monkeypatch.context() as while_installing:
        while_installing.setenv("GIT_CONFIG_GLOBAL", str(folder / "gitconfig"))
        while_installing.setenv("GH_CONFIG_DIR", str(folder))
        opted_in_host.start()
    assert "ghu_first" in (folder / "hosts.yml").read_text()
    _standalone_install(opted_in_host)
    _uninstall(opted_in_host, "--yes", standalone=standalone)
    assert "omnigent" not in (folder / "gitconfig").read_text()
    assert "ghu_first" not in (folder / "hosts.yml").read_text()


@pytest.mark.parametrize("standalone", [False, True])
def test_purging_the_state_removes_the_helper_and_the_token_first(
    opted_in_host: fixtures._SelfHostedHost, standalone: bool
) -> None:
    before = _add_personal_helper(opted_in_host)
    opted_in_host.start()
    _standalone_install(opted_in_host)
    installed = opted_in_host.gitconfig.read_text()
    _uninstall(opted_in_host, "--yes", target="state", standalone=standalone)
    assert opted_in_host.gitconfig.read_text() == installed  # nothing is purged
    actions = _uninstall(
        opted_in_host, "--purge", "--no-backup", "--yes", target="state", standalone=standalone
    )
    assert not (opted_in_host.home / "data").exists()
    assert opted_in_host.gitconfig.read_text().startswith(before)
    assert "omnigent" not in opted_in_host.gitconfig.read_text()
    assert "ghu_first" not in opted_in_host.gh_hosts.read_text()
    assert not [action for action in actions if action["artifact"] == "wheel"]


@pytest.mark.parametrize("standalone", [False, True])
@pytest.mark.parametrize(
    "name", ["data", "data//", "./data", "data/././x/.", 'my "d\'ata" \\ \u00e9']
)
def test_purging_the_state_keeps_the_helper_of_another_data_directory(
    opted_in_host: fixtures._SelfHostedHost,
    monkeypatch: pytest.MonkeyPatch,
    standalone: bool,
    name: str,
) -> None:
    data_dir = Path(f"{opted_in_host.home}/{name}")
    other_data_dir = data_dir.with_name(f"{data_dir.name} 2")
    monkeypatch.setenv("OMNIGENT_DATA_DIR", f"{opted_in_host.home}/{name}")
    opted_in_host.sign_in("login-1")
    _install_from_a_host_that_has_stopped("http://srv", _OTHER_HOST, other_data_dir)
    opted_in_host.start()
    assert len(_helpers(opted_in_host)) == 4
    _standalone_install(opted_in_host)
    _uninstall(
        opted_in_host, "--purge", "--no-backup", "--yes", target="state", standalone=standalone
    )
    [_, left] = _helpers(opted_in_host)
    assert _OTHER_HOST in left

    data_dir.mkdir()
    _uninstall(opted_in_host, "--yes", standalone=True)
    assert "omnigent" not in opted_in_host.gitconfig.read_text()


@pytest.mark.parametrize("spelling", ["data", "./data", "~/data"])
def test_purging_a_data_directory_that_is_not_an_absolute_path(
    opted_in_host: fixtures._SelfHostedHost, monkeypatch: pytest.MonkeyPatch, spelling: str
) -> None:
    monkeypatch.chdir(opted_in_host.home)
    monkeypatch.setenv("HOME", str(opted_in_host.home))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", spelling)
    opted_in_host.start()
    assert len(_helpers(opted_in_host)) == 2
    _standalone_install(opted_in_host)
    _uninstall(opted_in_host, "--purge", "--no-backup", "--yes", target="state", standalone=True)
    assert _helpers(opted_in_host) == []
    assert not (opted_in_host.home / "data").exists()


def _host_warnings(actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [action for action in actions if action["artifact"] == "host"]


@pytest.mark.parametrize(
    ("target", "args"),
    [("cli", ()), ("state", ("--purge", "--no-backup")), ("cli", ("--dry-run",))],
)
@pytest.mark.parametrize("left", ["helper", "token"])
def test_uninstall_warns_about_a_host_that_may_still_run(
    opted_in_host: fixtures._SelfHostedHost, target: str, args: tuple[str, ...], left: str
) -> None:
    opted_in_host.start()
    if left == "helper":
        opted_in_host.gh_hosts.unlink()
    else:
        opted_in_host.gitconfig.unlink()
    _standalone_install(opted_in_host)
    host = subprocess.Popen(["sleep", "120"])
    gone = subprocess.Popen(["true"])
    gone.wait()
    try:
        for process, server in ((host, "http://srv"), (gone, "http://gone")):
            record = HostDaemonRecord(
                pid=process.pid,
                target=server,
                mode="server",
                server_url=server,
                log_path=None,
                started_at=0,
            )
            write_daemon_record(record, base_dir=opted_in_host.home / "data")
        actions = _uninstall(opted_in_host, *args, "--yes", target=target, standalone=True)
        assert host.poll() is None
    finally:
        host.kill()
        host.wait()
    [warning] = _host_warnings(actions)
    assert warning["path"] == str(
        daemon_record_path("http://srv", base_dir=opted_in_host.home / "data")
    )
    assert warning["status"] == "reported"
    for part in (
        f"pid {host.pid} may be",
        "write the GitHub token back",
        "run the uninstall again",
    ):
        assert part in warning["detail"]


@pytest.mark.parametrize("sign", ["failed removal", "note", "ledger"])
def test_uninstall_warns_when_this_run_removed_nothing(
    opted_in_host: fixtures._SelfHostedHost, sign: str
) -> None:
    opted_in_host.start()
    data_dir = opted_in_host.home / "data"
    if sign != "note":
        for note in data_dir.rglob("*.gh-logins"):
            note.unlink()
    if sign != "ledger":
        for ledger in data_dir.glob("install_ledger*.json"):
            ledger.unlink()
    opted_in_host.gh_hosts.unlink()
    if sign == "failed removal":
        opted_in_host.gitconfig.with_name("gitconfig.lock").write_text("another git process")
    else:
        opted_in_host.gitconfig.unlink()
    record = HostDaemonRecord(
        pid=os.getpid(),
        target="local",
        mode="local",
        server_url=None,
        log_path=None,
        started_at=0,
    )
    write_daemon_record(record, base_dir=data_dir)
    _standalone_install(opted_in_host)
    failed = sign == "failed removal"
    actions = _uninstall(opted_in_host, "--yes", standalone=True, returncode=int(failed))
    assert [a["status"] for a in actions if a["artifact"] == "git_credential_helper"] == (
        ["failed"] if failed else []
    )
    assert len(_host_warnings(actions)) == 1


@pytest.mark.parametrize(
    ("unit", "command"),
    [
        ("xdg/systemd/user/omnigent-host.service", "systemctl --user disable --now"),
        ("Library/LaunchAgents/ai.omnigent.host.plist", "launchctl bootout"),
    ],
)
def test_uninstall_reports_a_host_service_it_leaves_behind(
    opted_in_host: fixtures._SelfHostedHost, unit: str, command: str
) -> None:
    _standalone_install(opted_in_host)
    path = opted_in_host.home / unit
    path.parent.mkdir(parents=True)
    path.write_text("unit")
    actions = _uninstall(opted_in_host, "--yes", standalone=True)
    [report] = [a for a in actions if a["artifact"] == "launch_agent"]
    assert (report["path"], report["status"]) == (str(path), "reported")
    assert command in report["detail"]
    assert f"rm '{path}'" in report["detail"]
    assert path.read_text() == "unit"
    actions = _uninstall(opted_in_host, "--yes", "--purge", target="state", standalone=True)
    assert not [a for a in actions if a["artifact"] == "launch_agent"]


def test_uninstall_keeps_accounts_whose_token_is_in_the_keyring(
    opted_in_host: fixtures._SelfHostedHost,
) -> None:
    opted_in_host.gh_hosts.parent.mkdir()
    opted_in_host.gh_hosts.write_text(_KEYRING_LOGIN)
    opted_in_host.start()
    _uninstall(opted_in_host, "--yes")
    github = _hosts_yml(opted_in_host)["github.com"]
    assert "ghu_first" not in opted_in_host.gh_hosts.read_text()
    assert set(github["users"]) == {"aaron", "alice"}


def test_uninstall_does_not_warn_when_there_is_nothing_of_ours_to_remove(
    self_hosted_host: fixtures._SelfHostedHost,
) -> None:
    self_hosted_host.start()  # not opted in
    _add_personal_helper(self_hosted_host)
    _standalone_install(self_hosted_host)
    record = HostDaemonRecord(
        pid=os.getpid(),
        target="local",
        mode="local",
        server_url=None,
        log_path=None,
        started_at=0,
    )
    write_daemon_record(record, base_dir=self_hosted_host.home / "data")
    assert _host_warnings(_uninstall(self_hosted_host, "--yes", standalone=True)) == []


def test_profile_that_is_not_utf8_does_not_stop_the_host(
    opted_in_host: fixtures._SelfHostedHost,
) -> None:
    block = f"{install_ledger.PROFILE_MARKER_BEGIN}\nx=1 # caf\xe9\n"
    block += f"{install_ledger.PROFILE_MARKER_END}\n"
    profile = opted_in_host.home / ".bashrc"
    profile.write_bytes(b"# na\xefve\n" + block.encode("latin-1"))
    opted_in_host.start()
    assert opted_in_host.git_password() == "ghu_first"
    ledger = install_ledger.resolve_uninstall_ledger()
    assert ledger is not None
    [entry] = [e for e in ledger.entries.profiles if e.path == str(profile)]
    assert entry.line_range == [2, 4]
    assert entry.block_sha256 == hashlib.sha256(block.encode("latin-1")).hexdigest()
    assert len(ledger.entries.injected_external_config) == 2


@pytest.mark.parametrize("broken", ["_fetch", "record_external_config", "_edit_global_git_config"])
def test_setup_never_stops_the_host(
    opted_in_host: fixtures._SelfHostedHost, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(h, broken, fail)
    opted_in_host.start()
    if broken == "record_external_config":  # the setup is worth more than its record
        assert opted_in_host.git_password() == "ghu_first"


def _install_from_a_host_that_has_stopped(server: str, host_id: str, data_dir: Path) -> None:
    script = (
        "import sys, omnigent.git_credential_github as h\n"
        f"h._fetch = lambda *args: {_CONNECTED!r}\n"
        "h.configure_host_git(*sys.argv[1:])\n"
    )
    env = {**os.environ, "OMNIGENT_DATA_DIR": str(data_dir)}
    subprocess.run([sys.executable, "-c", script, server, host_id], env=env, check=True)


@pytest.mark.parametrize("earlier", [("http://srv", _OTHER_HOST), ("http://old-server", _HOST)])
@pytest.mark.parametrize("connected", [True, False])
def test_entry_of_this_installations_earlier_identity_is_removed(
    opted_in_host: fixtures._SelfHostedHost,
    answers: dict[str, dict[str, Any] | None],
    earlier: tuple[str, str],
    connected: bool,
) -> None:
    _add_personal_helper(opted_in_host)
    data_dir = opted_in_host.home / "data"
    _install_from_a_host_that_has_stopped(*earlier, data_dir)
    assert len(_helpers(opted_in_host)) == 3
    before = opted_in_host.gitconfig.read_text()

    h.configure_host_git("http://srv", _HOST)  # no confirmed answer yet
    assert opted_in_host.gitconfig.read_text() == before
    answers[_HOST] = _CONNECTED if connected else {"connected": False}
    h.configure_host_git("http://srv", _HOST)
    helpers = _helpers(opted_in_host)
    assert helpers[0] == _PERSONAL
    assert len(helpers) == (3 if connected else 1)
    assert not [e for e in helpers if f"--server {earlier[0]} --host-id {earlier[1]} " in e]


def test_entry_of_another_installation_is_kept_while_its_host_is_down(
    opted_in_host: fixtures._SelfHostedHost, answers: dict[str, dict[str, Any] | None]
) -> None:
    _install_from_a_host_that_has_stopped(
        "http://srv", _OTHER_HOST, opted_in_host.home / "other data"
    )
    answers[_HOST] = _CONNECTED
    h.configure_host_git("http://srv", _HOST)
    assert _OTHER_HOST in opted_in_host.gitconfig.read_text()


@pytest.mark.parametrize("obstacle", ["wrapper", "interpreter-gone"])
def test_entry_is_removed_once_its_helper_no_longer_works(
    opted_in_host: fixtures._SelfHostedHost, monkeypatch: pytest.MonkeyPatch, obstacle: str
) -> None:
    before = _add_personal_helper(opted_in_host)
    opted_in_host.start()
    if obstacle == "wrapper":
        monkeypatch.setenv(WRAPPER_COMMAND_ENV, "omni-wrapper run")
    else:
        monkeypatch.setattr(sys, "executable", str(opted_in_host.home / "gone" / "python"))
    opted_in_host.start()
    assert opted_in_host.git_password() == "personal"
    assert opted_in_host.gitconfig.read_text().startswith(before)
    assert "omnigent" not in opted_in_host.gitconfig.read_text()


@pytest.mark.parametrize(
    "outcome",
    [
        subprocess.TimeoutExpired("helper", 1),
        OSError(errno.EAGAIN, "no more processes"),
        OSError(errno.ENOMEM, "no memory"),
        -signal.SIGKILL,
    ],
    ids=["timeout", "no-processes", "no-memory", "killed"],
)
def test_entry_stays_when_its_check_fails_for_another_reason(
    opted_in_host: fixtures._SelfHostedHost,
    monkeypatch: pytest.MonkeyPatch,
    outcome: Exception | int,
) -> None:
    opted_in_host.start()
    installed = opted_in_host.gitconfig.read_text()
    real_run = subprocess.run

    def run(args: Any, *rest: Any, **kwargs: Any) -> Any:
        if args[-1] != "erase":
            return real_run(args, *rest, **kwargs)
        if isinstance(outcome, Exception):
            raise outcome
        return subprocess.CompletedProcess(args, outcome, "", "")

    with monkeypatch.context() as while_busy:
        while_busy.setattr(subprocess, "run", run)
        opted_in_host.github_token = "ghu_second"
        assert h._sync_self_hosted(opted_in_host.url, _HOST)
    assert opted_in_host.gitconfig.read_text() == installed
    assert opted_in_host.gh_token() == "ghu_second"


def test_git_config_that_needs_no_change_is_not_locked(
    opted_in_host: fixtures._SelfHostedHost, caplog: pytest.LogCaptureFixture
) -> None:
    opted_in_host.start()
    opted_in_host.gitconfig.with_name("gitconfig.lock").write_text("another git process")
    with caplog.at_level(logging.WARNING, logger=h.__name__):
        opted_in_host.start()
    assert "gitconfig" not in caplog.text


_EXIT_DURING_EDIT = """
import os, signal, sys, threading, time
import omnigent.git_credential_github as h
from omnigent.host import crash_reporting

how, delay = sys.argv[1], float(sys.argv[2])
writing = threading.Event()
real_fsync = os.fsync

def slow_fsync(descriptor):
    writing.set()
    time.sleep(delay)
    real_fsync(descriptor)

crash_reporting.install_host_signal_handlers()
os.fsync = slow_fsync
edit = lambda config: config + "[edited]\\n\\tyes = 1\\n"
threading.Thread(target=h._edit_global_git_config, args=(edit,), daemon=True).start()
writing.wait()
if how == "signal":
    os.kill(os.getpid(), signal.SIGTERM)
    time.sleep(60)
"""


@pytest.mark.parametrize("how", ["return", "signal"])
@pytest.mark.parametrize("stuck", [False, True])
def test_host_that_exits_finishes_a_running_git_config_edit(
    opted_in_host: fixtures._SelfHostedHost, how: str, stuck: bool
) -> None:
    before = _add_personal_helper(opted_in_host)
    started = time.monotonic()
    done = subprocess.run(
        [sys.executable, "-c", _EXIT_DURING_EDIT, how, "120" if stuck else "0.5"], timeout=90
    )
    assert done.returncode == (-signal.SIGTERM if how == "signal" else 0)
    lock = opted_in_host.gitconfig.with_name("gitconfig.lock")
    if stuck:
        assert time.monotonic() - started < 45
        assert opted_in_host.gitconfig.read_text() == before
    else:
        assert opted_in_host.gitconfig.read_text() == before + "[edited]\n\tyes = 1\n"
        assert not lock.exists()


@pytest.mark.parametrize("own_login", [False, True])
def test_linking_another_github_account_drops_the_earlier_token(
    opted_in_host: fixtures._SelfHostedHost,
    answers: dict[str, dict[str, Any] | None],
    own_login: bool,
) -> None:
    answers[_HOST] = {**_CONNECTED, "token": "ghu_alice"}
    assert h.configure_host_gh("http://srv", _HOST)
    if own_login:  # the user signed in to that account again, with a token of their own
        hosts = _hosts_yml(opted_in_host)
        hosts["github.com"]["users"]["alice"]["oauth_token"] = "gho_own"
        opted_in_host.gh_hosts.write_text(yaml.safe_dump(hosts))
    answers[_HOST] = _BOB
    assert h.configure_host_gh("http://srv", _HOST)
    github = _hosts_yml(opted_in_host)["github.com"]
    assert (github["user"], github["oauth_token"]) == ("bob", "ghu_bob")
    kept = {"alice": {"oauth_token": "gho_own"}} if own_login else {}
    assert github["users"] == {"bob": {"oauth_token": "ghu_bob"}, **kept}


def test_hosts_with_different_github_accounts_keep_each_others_login(
    opted_in_host: fixtures._SelfHostedHost, answers: dict[str, dict[str, Any] | None]
) -> None:
    answers.update({_HOST: {**_CONNECTED, "token": "ghu_alice"}, _OTHER_HOST: _BOB})
    for host_id in (_HOST, _OTHER_HOST, _HOST):
        assert h.configure_host_gh("http://srv", host_id)
        github = _hosts_yml(opted_in_host)["github.com"]
        assert github["user"] == ("alice" if host_id == _HOST else "bob")
    assert github["users"] == {
        "alice": {"oauth_token": "ghu_alice"},
        "bob": {"oauth_token": "ghu_bob"},
    }
    # The two swap accounts: what a host used before is no longer its own to remove.
    answers.update({_HOST: _BOB, _OTHER_HOST: {**_CONNECTED, "token": "ghu_alice"}})
    for host_id in (_HOST, _OTHER_HOST, _HOST, _OTHER_HOST):
        assert h.configure_host_gh("http://srv", host_id)
    assert set(_hosts_yml(opted_in_host)["github.com"]["users"]) == {"alice", "bob"}


def _sign_in_from_a_host_that_has_stopped(server: str, host_id: str, data_dir: Path) -> None:
    script = (
        "import sys, omnigent.git_credential_github as h\n"
        f"h._fetch = lambda *args: { ({**_CONNECTED, 'token': 'ghu_alice'})!r}\n"
        "assert h.configure_host_gh(*sys.argv[1:])\n"
    )
    env = {**os.environ, "OMNIGENT_DATA_DIR": str(data_dir)}
    subprocess.run([sys.executable, "-c", script, server, host_id], env=env, check=True)


@pytest.mark.parametrize("earlier", [("http://srv", _OTHER_HOST), ("http://old-server", _HOST)])
@pytest.mark.parametrize("kept_by", [None, "running host", "other installation", "user"])
def test_account_of_this_installations_earlier_identity_is_signed_out(
    opted_in_host: fixtures._SelfHostedHost,
    answers: dict[str, dict[str, Any] | None],
    earlier: tuple[str, str],
    kept_by: str | None,
) -> None:
    data_dir = opted_in_host.home / "data"
    if kept_by == "running host":
        answers["5" * 32] = {**_CONNECTED, "token": "ghu_alice"}
        assert h.configure_host_gh("http://srv", "5" * 32)
    elif kept_by == "other installation":
        data_dir = opted_in_host.home / "data 2"
    _sign_in_from_a_host_that_has_stopped(*earlier, data_dir)
    notes = data_dir / "run" / "git-credentials"
    before = set(notes.glob("*.gh-logins"))
    if kept_by == "user":
        hosts = _hosts_yml(opted_in_host)
        hosts["github.com"]["users"]["alice"]["oauth_token"] = "gho_own"
        opted_in_host.gh_hosts.write_text(yaml.safe_dump(hosts))
    answers[_HOST] = _BOB
    assert h.configure_host_gh("http://srv", _HOST)
    users = _hosts_yml(opted_in_host)["github.com"]["users"]
    assert set(users) == ({"alice", "bob"} if kept_by else {"bob"})
    gone = before - set(notes.glob("*.gh-logins"))
    assert len(gone) == (0 if kept_by == "other installation" else 1)


@pytest.mark.parametrize("at_startup", [True, False])
@pytest.mark.parametrize("kept_by", [None, "running host", "this host", "other installation"])
def test_disconnecting_signs_out_the_accounts_of_stopped_hosts(
    opted_in_host: fixtures._SelfHostedHost,
    answers: dict[str, dict[str, Any] | None],
    at_startup: bool,
    kept_by: str | None,
) -> None:
    data_dir = opted_in_host.home / ("data 2" if kept_by == "other installation" else "data")
    account = {**_CONNECTED, "token": "ghu_alice"}
    if kept_by in ("running host", "this host"):
        host_id = _HOST if kept_by == "this host" else "5" * 32
        answers[host_id] = account
        assert h.configure_host_gh("http://srv", host_id)
    _sign_in_from_a_host_that_has_stopped("http://srv", _OTHER_HOST, data_dir)
    before = opted_in_host.gh_hosts.read_text()

    def ask() -> None:
        if at_startup:
            h.configure_host_gh("http://srv", _HOST)
        else:
            h._sync_self_hosted("http://srv", _HOST)

    answers[_HOST] = None
    ask()
    assert opted_in_host.gh_hosts.read_text() == before
    answers[_HOST] = {"connected": False}
    ask()
    if kept_by:
        assert opted_in_host.gh_hosts.read_text() == before
    else:
        assert "ghu_alice" not in opted_in_host.gh_hosts.read_text()
        assert _hosts_yml(opted_in_host) == {}
    notes = {path.stem for path in data_dir.rglob("*.gh-logins")}
    stopped = h._gh_logins_note(h._host_arguments("http://srv", _OTHER_HOST)).stem
    assert (stopped in notes) is (kept_by == "other installation")


@pytest.mark.parametrize("own_token", [False, True])
def test_disconnecting_leaves_gh_signed_in_as_another_account(
    opted_in_host: fixtures._SelfHostedHost,
    answers: dict[str, dict[str, Any] | None],
    own_token: bool,
) -> None:
    _sign_in_from_a_host_that_has_stopped("http://srv", _OTHER_HOST, opted_in_host.home / "data")
    hosts = _hosts_yml(opted_in_host)
    hosts["ghe.example.com"] = {"oauth_token": "work"}
    github = hosts["github.com"]
    if own_token:  # the user signed in to the same account
        github["oauth_token"] = github["users"]["alice"]["oauth_token"] = "gho_own"
    else:
        github["users"]["me"] = {"oauth_token": "gho_me"}
    opted_in_host.gh_hosts.write_text(yaml.safe_dump(hosts))
    answers[_HOST] = {"connected": False}
    h.configure_host_gh("http://srv", _HOST)
    login, token = ("alice", "gho_own") if own_token else ("me", "gho_me")
    left = _hosts_yml(opted_in_host)
    assert left["ghe.example.com"] == {"oauth_token": "work"}
    assert (left["github.com"]["user"], left["github.com"]["oauth_token"]) == (login, token)
    assert left["github.com"]["users"] == {login: {"oauth_token": token}}


@pytest.mark.parametrize("entry", [None, {}])
@pytest.mark.parametrize("active", ["me", "alice"])
def test_signing_out_keeps_an_account_whose_token_is_in_the_keyring(
    opted_in_host: fixtures._SelfHostedHost,
    answers: dict[str, dict[str, Any] | None],
    entry: dict[str, Any] | None,
    active: str,
) -> None:
    _sign_in_from_a_host_that_has_stopped("http://srv", _OTHER_HOST, opted_in_host.home / "data")
    hosts = _hosts_yml(opted_in_host)
    github = hosts["github.com"]
    github["users"]["me"] = entry
    github["git_protocol"] = "ssh"
    if active == "me":  # as after gh auth switch
        github["user"] = "me"
        del github["oauth_token"]
    opted_in_host.gh_hosts.write_text(yaml.safe_dump(hosts))
    answers[_HOST] = {"connected": False}
    h.configure_host_gh("http://srv", _HOST)
    assert _hosts_yml(opted_in_host) == {
        "github.com": {"user": "me", "git_protocol": "ssh", "users": {"me": entry}}
    }


@pytest.mark.parametrize("disconnects", [False, True])
def test_signing_out_keeps_the_users_own_keyring_login_to_the_same_account(
    opted_in_host: fixtures._SelfHostedHost,
    answers: dict[str, dict[str, Any] | None],
    disconnects: bool,
) -> None:
    opted_in_host.gh_hosts.parent.mkdir()
    opted_in_host.gh_hosts.write_text(_KEYRING_LOGIN)
    for _ in range(2):  # the refresher finds the token of the first run there
        _sign_in_from_a_host_that_has_stopped(
            "http://srv", _OTHER_HOST, opted_in_host.home / "data"
        )
    assert opted_in_host.gh_token() == "ghu_alice"
    answers[_HOST] = {"connected": False} if disconnects else _BOB
    h.configure_host_gh("http://srv", _HOST)
    github = _hosts_yml(opted_in_host)["github.com"]
    assert not github["users"]["alice"]
    assert "ghu_alice" not in opted_in_host.gh_hosts.read_text()
    assert set(github["users"]) == {"aaron", "alice"} | (set() if disconnects else {"bob"})
    assert github["user"] == ("alice" if disconnects else "bob")
    assert github.get("oauth_token") == (None if disconnects else "ghu_bob")


def test_signing_out_keeps_a_token_of_the_user_that_names_no_account(
    opted_in_host: fixtures._SelfHostedHost, answers: dict[str, dict[str, Any] | None]
) -> None:
    _sign_in_from_a_host_that_has_stopped("http://srv", _OTHER_HOST, opted_in_host.home / "data")
    hosts = _hosts_yml(opted_in_host)
    del hosts["github.com"]["user"]
    hosts["github.com"]["oauth_token"] = "gho_own"
    opted_in_host.gh_hosts.write_text(yaml.safe_dump(hosts))
    answers[_HOST] = {"connected": False}
    h.configure_host_gh("http://srv", _HOST)
    assert opted_in_host.gh_token() == "gho_own"
    assert "ghu_alice" not in opted_in_host.gh_hosts.read_text()


def test_signing_in_keeps_a_keyring_login_that_is_not_listed_under_users(
    opted_in_host: fixtures._SelfHostedHost,
) -> None:
    opted_in_host.gh_hosts.parent.mkdir()
    opted_in_host.gh_hosts.write_text("github.com:\n    user: me\n    git_protocol: https\n")
    opted_in_host.start()
    assert set(_hosts_yml(opted_in_host)["github.com"]["users"]) == {"alice", "me"}


_TRY_LOCK = """
import sys
from filelock import FileLock
try:
    FileLock(sys.argv[1], timeout=0).acquire()
except OSError:
    print("held")
"""


@pytest.mark.parametrize("connected", [False, True])
def test_host_that_starts_during_a_sign_out_waits_for_it(
    opted_in_host: fixtures._SelfHostedHost,
    answers: dict[str, dict[str, Any] | None],
    monkeypatch: pytest.MonkeyPatch,
    connected: bool,
) -> None:
    _sign_in_from_a_host_that_has_stopped("http://srv", _OTHER_HOST, opted_in_host.home / "data")
    lock = h._entry_lock_path(h._host_arguments("http://srv", _OTHER_HOST))

    def tried_by_another_process() -> str:
        command = [sys.executable, "-c", _TRY_LOCK, str(lock)]
        return subprocess.run(command, capture_output=True, text=True, check=True).stdout.strip()

    seen = []
    edit, delete = h._edit_gh_hosts, h._delete_notes

    def edit_gh_hosts(*args: Any, **kwargs: Any) -> bool:
        seen.append(tried_by_another_process())
        return edit(*args, **kwargs)

    def delete_notes(notes: Any) -> None:
        seen.append(tried_by_another_process())
        delete(notes)

    monkeypatch.setattr(h, "_edit_gh_hosts", edit_gh_hosts)
    monkeypatch.setattr(h, "_delete_notes", delete_notes)
    answers[_HOST] = _BOB if connected else {"connected": False}
    h.configure_host_gh("http://srv", _HOST)
    assert seen == ["held", "held"]
    assert tried_by_another_process() == ""


_HOLD_LOCK_BRIEFLY = """
import sys, time
from filelock import FileLock
with FileLock(sys.argv[1]):
    print("held", flush=True)
    time.sleep(0.5)
"""


def test_starting_host_claims_an_entry_that_is_briefly_locked(
    opted_in_host: fixtures._SelfHostedHost,
) -> None:
    arguments = h._host_arguments("http://srv", _HOST)
    path = h._entry_lock_path(arguments)
    path.parent.mkdir(parents=True)
    command = [sys.executable, "-c", _HOLD_LOCK_BRIEFLY, str(path)]
    with subprocess.Popen(command, stdout=subprocess.PIPE) as other:
        assert other.stdout is not None
        assert other.stdout.readline() == b"held\n"
        h._claim_entry(arguments)
    assert h._entry_lock(path).is_locked


def test_disconnecting_does_not_touch_a_gh_file_without_our_tokens(
    opted_in_host: fixtures._SelfHostedHost, answers: dict[str, dict[str, Any] | None]
) -> None:
    _sign_in_from_a_host_that_has_stopped("http://srv", _OTHER_HOST, opted_in_host.home / "data")
    # The user signed in to the same account with a gh that knows no "users" yet.
    own_login = "# mine\ngithub.com:\n    user: alice\n    oauth_token: gho_own\n"
    opted_in_host.gh_hosts.write_text(own_login)
    answers[_HOST] = {"connected": False}
    h.configure_host_gh("http://srv", _HOST)
    assert opted_in_host.gh_hosts.read_text() == own_login


def test_connected_answer_without_a_token_signs_nobody_out(
    opted_in_host: fixtures._SelfHostedHost, answers: dict[str, dict[str, Any] | None]
) -> None:
    _sign_in_from_a_host_that_has_stopped("http://srv", _OTHER_HOST, opted_in_host.home / "data")
    before = opted_in_host.gh_hosts.read_text()
    answers[_HOST] = {"connected": True}
    h.configure_host_gh("http://srv", _HOST)
    assert opted_in_host.gh_hosts.read_text() == before


def test_accounts_are_signed_out_later_when_the_gh_file_could_not_be_parsed(
    opted_in_host: fixtures._SelfHostedHost, answers: dict[str, dict[str, Any] | None]
) -> None:
    _sign_in_from_a_host_that_has_stopped("http://srv", _OTHER_HOST, opted_in_host.home / "data")
    signed_in = opted_in_host.gh_hosts.read_text()
    answers[_HOST] = {"connected": False}
    opted_in_host.gh_hosts.write_text("github.com: [\n")
    h.configure_host_gh("http://srv", _HOST)
    assert opted_in_host.gh_hosts.read_text() == "github.com: [\n"
    opted_in_host.gh_hosts.write_text(signed_in)
    h.configure_host_gh("http://srv", _HOST)
    assert "ghu_alice" not in opted_in_host.gh_hosts.read_text()


def test_gh_login_made_while_waiting_for_the_ledger_is_kept(
    opted_in_host: fixtures._SelfHostedHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    def user_signs_in(entry: install_ledger.ExternalConfigEntry) -> None:
        if entry.format != install_ledger.GH_TOKEN_FORMAT:
            return
        opted_in_host.gh_hosts.parent.mkdir(exist_ok=True)
        opted_in_host.gh_hosts.write_text(
            "github.com:\n    users:\n        me:\n            oauth_token: gho_own\n"
            "ghe.example.com:\n    oauth_token: work\n"
        )

    monkeypatch.setattr(h, "record_external_config", user_signs_in)
    opted_in_host.start()
    hosts = _hosts_yml(opted_in_host)
    assert hosts["ghe.example.com"] == {"oauth_token": "work"}
    assert hosts["github.com"]["users"]["me"] == {"oauth_token": "gho_own"}
    assert hosts["github.com"]["oauth_token"] == "ghu_first"


_KILLED_AFTER_SIGN_IN = """
import os, sys
import omnigent.git_credential_github as h

real_replace = os.replace

def replace(source, target):
    real_replace(source, target)
    if str(target).endswith("hosts.yml"):
        os._exit(9)

os.replace = replace
h._fetch = lambda *args: {"connected": True, "login": "alice", "token": "ghu_alice"}
h.configure_host_gh(*sys.argv[1:])
"""


def test_token_is_recognised_after_a_host_was_killed_right_after_writing_it(
    opted_in_host: fixtures._SelfHostedHost, answers: dict[str, dict[str, Any] | None]
) -> None:
    killed = subprocess.run([sys.executable, "-c", _KILLED_AFTER_SIGN_IN, "http://srv", _HOST])
    assert killed.returncode == 9
    assert opted_in_host.gh_token() == "ghu_alice"
    answers[_HOST] = _BOB
    assert h.configure_host_gh("http://srv", _HOST)
    assert list(_hosts_yml(opted_in_host)["github.com"]["users"]) == ["bob"]


def test_unreadable_ledger_does_not_stop_the_gh_login(
    opted_in_host: fixtures._SelfHostedHost, caplog: pytest.LogCaptureFixture
) -> None:
    opted_in_host.start()
    ledgers = list((opted_in_host.home / "data").glob("install_ledger*.json"))
    assert ledgers
    for ledger in ledgers:
        ledger.unlink()
        ledger.mkdir()  # unreadable for root too
    opted_in_host.github_token = "ghu_second"
    with caplog.at_level(logging.WARNING, logger=h.__name__):
        opted_in_host.start()
    assert opted_in_host.gh_token() == "ghu_second"
    assert "for uninstall" in caplog.text
