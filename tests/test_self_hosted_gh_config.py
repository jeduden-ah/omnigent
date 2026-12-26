"""The gh config that sessions of an opted-in self-hosted host use instead of the user's."""

from __future__ import annotations

import ast
import logging
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

import omnigent.git_credential_github as h
from omnigent.host.connect import _build_runner_env
from tests import test_git_credential_github as fixtures
from tests import test_self_hosted_git_credentials as git_tests
from tests._helpers.polling import poll_until
from tests.test_agent_spawn_env_canary import SPAWN_ENV_BUILDERS

self_hosted_host = fixtures.self_hosted_host
opted_in_host = git_tests.opted_in_host
answers = git_tests.answers

_HOST = fixtures._SELF_HOSTED_ID
_OTHER_HOST = git_tests._OTHER_HOST
_ALICE = {**git_tests._CONNECTED, "token": "ghu_alice"}
_BOB = {**git_tests._CONNECTED, "login": "bob", "token": "ghu_bob"}
_DISCONNECTED = {"connected": False}
_USERS_LOGINS = """# mine
github.com:
    user: me
    oauth_token: gho_me
    users:
        me:
            oauth_token: gho_me
ghe.example.com:
    user: work
    oauth_token: gho_work
"""
# As gh writes it when the tokens are in the system keyring.
_KEYRING_LOGINS = "github.com:\n    users:\n        alice:\n    user: alice\n"


def _runner_env(
    server: str = "http://srv", host_id: str = _HOST, session_env: dict[str, str] | None = None
) -> dict[str, str]:
    return _build_runner_env(
        os.environ,
        server_url=server,
        runner_id="runner_1",
        binding_token="binding",
        workspace="/work",
        parent_pid=1,
        host_id=host_id,
        session_env=session_env,
    )


def _session_gh_dir(server: str = "http://srv", host_id: str = _HOST) -> Path:
    return Path(_runner_env(server, host_id)["GH_CONFIG_DIR"])


def _hosts(gh_dir: Path) -> dict[str, Any]:
    return yaml.safe_load((gh_dir / "hosts.yml").read_text())


def _write_users_gh(host: fixtures._SelfHostedHost, hosts: str = _USERS_LOGINS) -> Path:
    gh_dir = host.gh_hosts.parent
    gh_dir.mkdir(parents=True)
    (gh_dir / "hosts.yml").write_text(hosts)
    (gh_dir / "config.yml").write_text('version: "1"\naliases:\n    mine: api user\n')
    return gh_dir


def _snapshot(folder: Path) -> dict[str, tuple[bytes, int, int]]:
    return {
        path.name: (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ino)
        for path in folder.iterdir()
    }


@pytest.mark.parametrize("logins", [_USERS_LOGINS, _KEYRING_LOGINS, "github.com: [\n"])
def test_the_users_own_gh_files_never_change(
    opted_in_host: fixtures._SelfHostedHost, logins: str
) -> None:
    users_gh = _write_users_gh(opted_in_host, logins)
    before = _snapshot(users_gh)
    opted_in_host.start()
    assert opted_in_host.gh_token() == "ghu_first"
    assert _snapshot(users_gh) == before
    opted_in_host.connected = False
    opted_in_host.refresh_now.set()
    poll_until(opted_in_host.session_gh_hosts.is_symlink, timeout_s=15, interval_s=0.05)
    assert _snapshot(users_gh) == before


def test_sessions_get_the_owners_login_and_the_users_other_hosts(
    opted_in_host: fixtures._SelfHostedHost, answers: dict[str, dict[str, Any] | None]
) -> None:
    users_gh = _write_users_gh(opted_in_host)
    answers[_HOST] = _ALICE
    previous = os.umask(0)
    try:
        assert h.configure_host_gh("http://srv", _HOST)
    finally:
        os.umask(previous)
    gh_dir = _session_gh_dir()
    assert gh_dir != users_gh
    assert _hosts(gh_dir) == {
        "github.com": {
            "user": "alice",
            "oauth_token": "ghu_alice",
            "git_protocol": "https",
            "users": {"alice": {"oauth_token": "ghu_alice"}},
        },
        "ghe.example.com": {"user": "work", "oauth_token": "gho_work"},
    }
    assert gh_dir.stat().st_mode & 0o777 == 0o700
    assert (gh_dir / "hosts.yml").lstat().st_mode & 0o777 == 0o600

    # The next refresh follows the user's other hosts and another GitHub account.
    (users_gh / "hosts.yml").write_text("other.example.com:\n    oauth_token: new\n")
    answers[_HOST] = _BOB
    assert h.configure_host_gh("http://srv", _HOST)
    assert set(_hosts(gh_dir)) == {"github.com", "other.example.com"}
    assert _hosts(gh_dir)["github.com"]["users"] == {"bob": {"oauth_token": "ghu_bob"}}
    assert "ghu_alice" not in (gh_dir / "hosts.yml").read_text()


def test_disconnecting_gives_running_sessions_the_users_own_login(
    opted_in_host: fixtures._SelfHostedHost,
    answers: dict[str, dict[str, Any] | None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    users_gh = _write_users_gh(opted_in_host)
    answers[_HOST] = _ALICE
    h.configure_host_gh("http://srv", _HOST)
    hosts_yml = _session_gh_dir() / "hosts.yml"
    seen = []
    real_replace = os.replace

    def replace(source: Any, target: Any) -> None:
        if Path(target) == hosts_yml:
            seen.append(hosts_yml.exists())  # a gh that reads now must still find a file
        real_replace(source, target)

    monkeypatch.setattr(os, "replace", replace)
    answers[_HOST] = _DISCONNECTED
    assert not h.configure_host_gh("http://srv", _HOST)
    assert Path(os.readlink(hosts_yml)) == users_gh / "hosts.yml"
    assert hosts_yml.read_text() == _USERS_LOGINS
    answers[_HOST] = _ALICE
    assert h.configure_host_gh("http://srv", _HOST)
    assert not hosts_yml.is_symlink()
    assert (users_gh / "hosts.yml").read_text() == _USERS_LOGINS
    assert seen == [True, True]
    assert sorted(path.name for path in hosts_yml.parent.iterdir()) == ["config.yml", "hosts.yml"]


def test_token_goes_when_the_link_to_the_users_file_cannot_be_made(
    opted_in_host: fixtures._SelfHostedHost,
    answers: dict[str, dict[str, Any] | None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers[_HOST] = _ALICE
    h.configure_host_gh("http://srv", _HOST)
    gh_dir = _session_gh_dir()

    def fail(*args: object, **kwargs: object) -> None:
        raise OSError("no symlinks here")

    monkeypatch.setattr(os, "symlink", fail)
    monkeypatch.setattr(Path, "symlink_to", fail)
    answers[_HOST] = _DISCONNECTED
    h.configure_host_gh("http://srv", _HOST)
    assert not (gh_dir / "hosts.yml").exists()


@pytest.mark.parametrize("answer", [None, {"connected": True}])
def test_answer_without_a_login_leaves_sessions_as_they_are(
    opted_in_host: fixtures._SelfHostedHost,
    answers: dict[str, dict[str, Any] | None],
    answer: dict[str, Any] | None,
) -> None:
    users_gh = _write_users_gh(opted_in_host)
    answers[_HOST] = answer
    assert not h.configure_host_gh("http://srv", _HOST)
    hosts_yml = _session_gh_dir() / "hosts.yml"
    assert Path(os.readlink(hosts_yml)) == users_gh / "hosts.yml"  # nothing was there yet
    answers[_HOST] = _ALICE
    assert h.configure_host_gh("http://srv", _HOST)
    signed_in = hosts_yml.read_text()
    answers[_HOST] = answer
    assert not h.configure_host_gh("http://srv", _HOST)
    assert hosts_yml.read_text() == signed_in


def test_host_that_could_not_take_its_lock_keeps_its_own_login(
    opted_in_host: fixtures._SelfHostedHost,
    answers: dict[str, dict[str, Any] | None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(h, "_claim_entry", lambda arguments: None)
    answers[_HOST] = _ALICE
    h.configure_host_gh("http://srv", _HOST)
    answers[_HOST] = None
    h.configure_host_gh("http://srv", _HOST)
    assert _hosts(_session_gh_dir())["github.com"]["user"] == "alice"


@pytest.mark.parametrize("obstacle", ["not yaml", "a list", "not text", "unreadable"])
def test_owner_is_signed_in_when_the_users_file_cannot_be_used(
    opted_in_host: fixtures._SelfHostedHost, caplog: pytest.LogCaptureFixture, obstacle: str
) -> None:
    users_file = _write_users_gh(opted_in_host) / "hosts.yml"
    content = {"not yaml": b"github.com: [\n", "a list": b"- a\n", "not text": b"\xff\xfe\x00"}
    if obstacle == "unreadable":
        if os.geteuid() == 0:
            pytest.skip("root reads every file")
        users_file.chmod(0)
    else:
        users_file.write_bytes(content[obstacle])
    with caplog.at_level(logging.WARNING, logger=h.__name__):
        opted_in_host.start()
    assert opted_in_host.gh_token() == "ghu_first"
    assert str(users_file) in caplog.text


@pytest.mark.parametrize("where", ["GH_CONFIG_DIR", "relative", "XDG_CONFIG_HOME", "HOME"])
def test_users_settings_come_from_where_the_hosts_own_environment_says(
    opted_in_host: fixtures._SelfHostedHost,
    answers: dict[str, dict[str, Any] | None],
    monkeypatch: pytest.MonkeyPatch,
    where: str,
) -> None:
    users_gh = opted_in_host.home / "gh"
    if where == "relative":
        monkeypatch.chdir(opted_in_host.home)
        monkeypatch.setenv("GH_CONFIG_DIR", "gh")
    elif where != "GH_CONFIG_DIR":
        monkeypatch.delenv("GH_CONFIG_DIR")
        users_gh = opted_in_host.home / "xdg" / "gh"
        if where == "HOME":
            monkeypatch.delenv("XDG_CONFIG_HOME")
            users_gh = opted_in_host.home / ".config" / "gh"
    answers[_HOST] = _DISCONNECTED
    h.configure_host_gh("http://srv", _HOST)
    gh_dir = _session_gh_dir()
    for name in ("config.yml", "hosts.yml"):
        assert Path(os.readlink(gh_dir / name)) == users_gh / name


@pytest.mark.parametrize("same_data_dir", [True, False])
@pytest.mark.parametrize("gone", [False, True])
def test_host_started_inside_a_session_uses_the_users_config_and_not_the_sessions(
    opted_in_host: fixtures._SelfHostedHost,
    answers: dict[str, dict[str, Any] | None],
    monkeypatch: pytest.MonkeyPatch,
    same_data_dir: bool,
    gone: bool,
) -> None:
    users_gh = _write_users_gh(opted_in_host)
    answers.update({_HOST: _ALICE, _OTHER_HOST: _DISCONNECTED})
    h.configure_host_gh("http://srv", _HOST)
    session_gh = _session_gh_dir()
    monkeypatch.setenv("GH_CONFIG_DIR", str(session_gh))
    if gone:
        shutil.rmtree(session_gh)
        users_gh = opted_in_host.home / "xdg" / "gh"  # all that is left to go by
    if not same_data_dir:
        monkeypatch.setenv("OMNIGENT_DATA_DIR", str(opted_in_host.home / "data 2"))
    for host_id in (_HOST, _OTHER_HOST):
        answers[host_id] = _DISCONNECTED
        h.configure_host_gh("http://srv", host_id)
        gh_dir = _session_gh_dir(host_id=host_id)
        assert Path(os.readlink(gh_dir / "hosts.yml")) == users_gh / "hosts.yml"
        assert Path(os.readlink(gh_dir / "config.yml")) == users_gh / "config.yml"


def test_users_own_symlinked_config_is_not_taken_for_a_sessions(
    opted_in_host: fixtures._SelfHostedHost, answers: dict[str, dict[str, Any] | None]
) -> None:
    users_gh = _write_users_gh(opted_in_host)
    dotfiles = opted_in_host.home / "dotfiles"
    dotfiles.mkdir()
    (users_gh / "config.yml").rename(dotfiles / "config.yml")
    (users_gh / "config.yml").symlink_to(dotfiles / "config.yml")
    answers[_HOST] = _ALICE
    h.configure_host_gh("http://srv", _HOST)
    assert "ghe.example.com" in _hosts(_session_gh_dir())


_GH_WITHOUT_NETWORK = {
    "HTTPS_PROXY": "http://127.0.0.1:9",
    "DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent",
}


@pytest.mark.skipif(shutil.which("gh") is None, reason="needs the gh CLI")
def test_gh_in_a_session_acts_as_the_owner_with_the_users_settings(
    opted_in_host: fixtures._SelfHostedHost, answers: dict[str, dict[str, Any] | None]
) -> None:
    users_gh = _write_users_gh(opted_in_host)
    before = _snapshot(users_gh)
    answers[_HOST] = _ALICE
    h.configure_host_gh("http://srv", _HOST)

    def gh(*args: str, gh_dir: Path | None = None) -> str:
        env = {**_runner_env(), **_GH_WITHOUT_NETWORK}
        if gh_dir is not None:
            env["GH_CONFIG_DIR"] = str(gh_dir)
        done = subprocess.run(["gh", *args], env=env, capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    assert gh("auth", "token") == "ghu_alice"
    assert gh("auth", "token", "--hostname", "ghe.example.com") == "gho_work"
    assert gh("alias", "list") == "mine: api user"
    assert gh("auth", "token", gh_dir=users_gh) == "gho_me"
    gh("auth", "logout", "--hostname", "github.com")
    assert "ghu_alice" not in (_session_gh_dir() / "hosts.yml").read_text()
    answers[_HOST] = _DISCONNECTED
    h.configure_host_gh("http://srv", _HOST)
    assert gh("auth", "token") == "gho_me"
    assert _snapshot(users_gh) == before


def test_two_hosts_do_not_share_a_gh_login(
    opted_in_host: fixtures._SelfHostedHost, answers: dict[str, dict[str, Any] | None]
) -> None:
    answers.update({_HOST: _ALICE, _OTHER_HOST: _BOB})
    for host_id in (_HOST, _OTHER_HOST, _HOST):
        assert h.configure_host_gh("http://srv", host_id)
    # The same host id on another server is another host.
    assert h.configure_host_gh("http://elsewhere", _HOST)
    logins = [
        _hosts(_session_gh_dir(*entry))["github.com"]["user"]
        for entry in (("http://srv", _HOST), ("http://srv", _OTHER_HOST))
    ]
    assert logins == ["alice", "bob"]
    folders = {_session_gh_dir(), _session_gh_dir(host_id=_OTHER_HOST)}
    assert len(folders | {_session_gh_dir("http://elsewhere")}) == 3
    assert _session_gh_dir("http://srv/") == _session_gh_dir("http://srv")


@pytest.mark.parametrize("answer", [_BOB, _DISCONNECTED, None])
def test_next_host_deletes_the_gh_login_of_a_stopped_one(
    opted_in_host: fixtures._SelfHostedHost,
    answers: dict[str, dict[str, Any] | None],
    answer: dict[str, Any] | None,
) -> None:
    users_gh = _write_users_gh(opted_in_host)
    before = _snapshot(users_gh)
    script = (
        "import sys, omnigent.git_credential_github as h\n"
        f"h._fetch = lambda *args: {_ALICE!r}\n"
        "assert h.configure_host_gh(*sys.argv[1:])\n"
    )
    stopped = "5" * 32
    for data_dir in ("data", "data 2"):
        env = {**os.environ, "OMNIGENT_DATA_DIR": str(opted_in_host.home / data_dir)}
        command = [sys.executable, "-c", script, "http://srv", stopped]
        subprocess.run(command, env=env, check=True)
    answers.update({_OTHER_HOST: _ALICE, _HOST: answer})
    h.configure_host_gh("http://srv", _OTHER_HOST)
    h.configure_host_gh("http://srv", _HOST)
    left = {path.parent for path in opted_in_host.home.glob("*/run/gh/*/hosts.yml")}
    other_installation = opted_in_host.home / "data 2" / "run" / "gh"
    assert {path for path in left if path.parent != other_installation} == {
        _session_gh_dir(),
        _session_gh_dir(host_id=_OTHER_HOST),  # still running
    }
    assert len(left) == 3
    assert _snapshot(users_gh) == before


def _login_of_a_stopped_host(host_id: str, data_dir: Path) -> Path:
    """The gh config dir that a host left behind in *data_dir*."""
    script = (
        "import sys, omnigent.git_credential_github as h\n"
        f"h._fetch = lambda *args: {_ALICE!r}\n"
        "assert h.configure_host_gh(*sys.argv[1:])\n"
        "print(h.session_gh_config_dir(*sys.argv[1:]))\n"
    )
    env = {**os.environ, "OMNIGENT_DATA_DIR": str(data_dir), fixtures._OPT_IN_ENV_VAR: "1"}
    command = [sys.executable, "-c", script, "http://srv", host_id]
    return Path(
        subprocess.run(command, env=env, check=True, capture_output=True, text=True).stdout.strip()
    )


@pytest.mark.parametrize("stopped_host", [_HOST, "5" * 32])
def test_host_without_the_opt_in_deletes_the_gh_login_of_a_stopped_host(
    opted_in_host: fixtures._SelfHostedHost,
    answers: dict[str, dict[str, Any] | None],
    monkeypatch: pytest.MonkeyPatch,
    stopped_host: str,
) -> None:
    answers[_OTHER_HOST] = _ALICE
    h.configure_host_gh("http://srv", _OTHER_HOST)
    running = _session_gh_dir(host_id=_OTHER_HOST)
    stopped = _login_of_a_stopped_host(stopped_host, opted_in_host.home / "data")
    assert stopped.parent == running.parent
    assert stopped.exists()
    monkeypatch.delenv(fixtures._OPT_IN_ENV_VAR)
    assert not h.configure_host_gh("http://srv", _HOST)
    assert not stopped.exists()
    assert _hosts(running)["github.com"]["user"] == "alice"


@pytest.mark.parametrize("opted_in", [True, False])
def test_host_started_inside_a_session_keeps_the_users_config_when_that_session_is_gone(
    opted_in_host: fixtures._SelfHostedHost,
    answers: dict[str, dict[str, Any] | None],
    monkeypatch: pytest.MonkeyPatch,
    opted_in: bool,
) -> None:
    users_gh = _write_users_gh(opted_in_host)
    outer = _login_of_a_stopped_host("5" * 32, opted_in_host.home / "data 2")
    monkeypatch.setenv("GH_CONFIG_DIR", str(outer))
    if not opted_in:
        monkeypatch.delenv(fixtures._OPT_IN_ENV_VAR)
    answers[_HOST] = _DISCONNECTED
    h.configure_host_gh("http://srv", _HOST)
    shutil.rmtree(outer)
    h.configure_host_gh("http://srv", _HOST)
    session_gh = _session_gh_dir()
    assert (session_gh == users_gh) is not opted_in
    assert (session_gh / "hosts.yml").resolve() == users_gh / "hosts.yml"


def test_gh_can_save_settings_and_logins_when_the_user_never_ran_it(
    opted_in_host: fixtures._SelfHostedHost, answers: dict[str, dict[str, Any] | None]
) -> None:
    users_gh = opted_in_host.gh_hosts.parent
    assert not users_gh.exists()
    answers[_HOST] = _DISCONNECTED
    previous = os.umask(0)
    try:
        h.configure_host_gh("http://srv", _HOST)
    finally:
        os.umask(previous)
    assert users_gh.stat().st_mode & 0o777 == 0o700
    assert list(users_gh.iterdir()) == []
    for name in ("config.yml", "hosts.yml"):
        (_session_gh_dir() / name).write_text("saved")
        assert (users_gh / name).read_text() == "saved"


def test_login_that_gh_renews_itself_is_not_copied(
    opted_in_host: fixtures._SelfHostedHost,
    answers: dict[str, dict[str, Any] | None],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Its refresh token works once, so gh could use only one of two copies."""
    renewed = """renewed.example.com:
    user: me
    users:
        me:
            refreshable_oauth_token:
                access_token: gho_short
                refresh_token: ghr_once
                expires_at: "2026-12-26T08:00:00Z"
"""
    _write_users_gh(opted_in_host, _USERS_LOGINS + renewed)
    answers[_HOST] = _ALICE
    with caplog.at_level(logging.WARNING, logger=h.__name__):
        assert h.configure_host_gh("http://srv", _HOST)
    assert set(_hosts(_session_gh_dir())) == {"github.com", "ghe.example.com"}
    assert "renewed.example.com" in caplog.text
    assert "gho_short" not in caplog.text
    assert "ghr_once" not in caplog.text


@pytest.mark.parametrize(
    ("active", "left"), [("plain", {"plain": {"oauth_token": "gho_plain"}}), ("renewed", None)]
)
def test_only_the_accounts_that_gh_renews_itself_are_left_out(
    opted_in_host: fixtures._SelfHostedHost,
    answers: dict[str, dict[str, Any] | None],
    active: str,
    left: dict[str, Any] | None,
) -> None:
    accounts = {
        "plain": {"oauth_token": "gho_plain"},
        "renewed": {"refreshable_oauth_token": {"access_token": "a", "refresh_token": "ghr_once"}},
    }
    _write_users_gh(
        opted_in_host, yaml.safe_dump({"two.example.com": {"user": active, "users": accounts}})
    )
    answers[_HOST] = _ALICE
    assert h.configure_host_gh("http://srv", _HOST)
    copied = _hosts(_session_gh_dir()).get("two.example.com")
    assert copied == (left and {"user": active, "users": left})


@pytest.mark.parametrize("answer", [_DISCONNECTED, _ALICE])
def test_token_goes_when_sessions_can_no_longer_have_their_own_config(
    opted_in_host: fixtures._SelfHostedHost,
    answers: dict[str, dict[str, Any] | None],
    monkeypatch: pytest.MonkeyPatch,
    answer: dict[str, Any],
) -> None:
    answers[_HOST] = _ALICE
    assert h.configure_host_gh("http://srv", _HOST)
    session_gh = _session_gh_dir()

    def fail(*args: object, **kwargs: object) -> None:
        raise OSError("no")

    monkeypatch.setattr(h, "_link", fail)
    answers[_HOST] = answer
    assert not h.configure_host_gh("http://srv", _HOST)
    assert not (session_gh / "hosts.yml").exists()


def test_host_names_the_file_when_a_token_cannot_be_deleted(
    opted_in_host: fixtures._SelfHostedHost,
    answers: dict[str, dict[str, Any] | None],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    answers[_HOST] = _ALICE
    assert h.configure_host_gh("http://srv", _HOST)
    hosts_yml = _session_gh_dir() / "hosts.yml"

    def fail(*args: object, **kwargs: object) -> None:
        raise OSError("no")

    monkeypatch.setattr(h, "_link", fail)
    monkeypatch.setattr(Path, "unlink", fail)
    with caplog.at_level(logging.WARNING, logger=h.__name__):
        assert not h.configure_host_gh("http://srv", _HOST)
    [warning] = [r for r in caplog.records if str(hosts_yml) in r.getMessage()]
    assert warning.exc_info is None


def test_launch_during_a_refresh_does_not_break_the_sessions_config(
    opted_in_host: fixtures._SelfHostedHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    users_gh = _write_users_gh(opted_in_host)
    real_replace = os.replace
    launched: list[Path] = []

    def replace(source: Any, target: Any) -> None:
        if not launched:  # the other thread gets in between our two steps
            launched.append(Path())
            launched[0] = _session_gh_dir()
        real_replace(source, target)

    monkeypatch.setattr(os, "replace", replace)
    session_gh = _session_gh_dir()
    assert launched == [session_gh]
    assert session_gh != users_gh
    assert Path(os.readlink(session_gh / "config.yml")) == users_gh / "config.yml"
    assert [path.name for path in session_gh.iterdir()] == ["config.yml"]


def test_failed_relink_keeps_the_link_that_is_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    link = tmp_path / "config.yml"
    link.symlink_to(tmp_path / "earlier")

    def fail(*args: object) -> None:
        raise OSError("no")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError, match="no"):
        h._link(link, tmp_path / "now")
    assert Path(os.readlink(link)) == tmp_path / "earlier"
    assert list(tmp_path.iterdir()) == [link]


def test_users_config_is_where_gh_looks_for_it_on_this_platform(
    opted_in_host: fixtures._SelfHostedHost,
    answers: dict[str, dict[str, Any] | None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    users_gh = opted_in_host.home / "AppData" / "GitHub CLI"
    monkeypatch.setattr(h, "gh_config_dir", lambda: str(users_gh), raising=False)
    answers[_HOST] = _DISCONNECTED
    h.configure_host_gh("http://srv", _HOST)
    assert Path(os.readlink(_session_gh_dir() / "config.yml")) == users_gh / "config.yml"


@pytest.mark.parametrize("obstacle", ["no links", "no directory", "no home"])
def test_sessions_use_the_users_gh_when_their_own_config_cannot_be_made(
    opted_in_host: fixtures._SelfHostedHost,
    answers: dict[str, dict[str, Any] | None],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    obstacle: str,
) -> None:
    users_gh = _write_users_gh(opted_in_host)
    before = _snapshot(users_gh)

    def fail(*args: object, **kwargs: object) -> None:
        raise OSError("no symlinks here")

    if obstacle == "no links":
        monkeypatch.setattr(Path, "symlink_to", fail)
    elif obstacle == "no home":
        monkeypatch.setattr(h, "gh_config_dir", lambda: Path("~nobody-here").expanduser())
    else:
        (opted_in_host.home / "data").mkdir(exist_ok=True)
        (opted_in_host.home / "data" / "run").write_text("in the way")
    answers[_HOST] = _ALICE
    with caplog.at_level(logging.WARNING, logger=h.__name__):
        assert not h.configure_host_gh("http://srv", _HOST)
    assert _session_gh_dir() == users_gh
    assert "use your own gh login" in caplog.text
    assert _snapshot(users_gh) == before
    assert not git_tests._files_with(opted_in_host, "ghu_alice")


@pytest.mark.parametrize("command", ["echo $GH_CONFIG_DIR", None])
def test_credential_command_of_a_sandboxed_agent_gets_the_sessions_gh_config(
    opted_in_host: fixtures._SelfHostedHost,
    monkeypatch: pytest.MonkeyPatch,
    command: str | None,
) -> None:
    from omnigent.inner.credential_proxy import _resolve_secret
    from omnigent.inner.datamodel import (
        CredentialProxyEntry,
        CredentialProxySpec,
        CredentialSourceSpec,
    )
    from omnigent.inner.os_env import _build_credential_proxy_parent_env

    monkeypatch.setattr("os.environ", _runner_env())
    source = (
        CredentialSourceSpec(kind="command", command=command)
        if command
        else CredentialSourceSpec(kind="file", path="/token")
    )
    entry = CredentialProxyEntry(host="github.com", scheme="bearer", source=source)
    helper_env = {"PATH": os.environ["PATH"]}  # what an active sandbox lets through
    env = _build_credential_proxy_parent_env(
        helper_env=helper_env, parent_env=os.environ, spec=CredentialProxySpec(entries=[entry])
    )
    assert "GH_CONFIG_DIR" not in helper_env
    if command:
        assert _resolve_secret(source, parent_env=env) == os.environ["GH_CONFIG_DIR"]
    else:
        assert "GH_CONFIG_DIR" not in env


def test_only_sessions_of_an_opted_in_host_get_another_gh_config(
    self_hosted_host: fixtures._SelfHostedHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    users_gh = str(self_hosted_host.gh_hosts.parent)
    assert _runner_env()["GH_CONFIG_DIR"] == users_gh
    monkeypatch.setenv(fixtures._OPT_IN_ENV_VAR, "1")
    session_gh = _runner_env()["GH_CONFIG_DIR"]
    assert session_gh != users_gh
    assert os.path.isabs(session_gh)
    monkeypatch.delenv("GH_CONFIG_DIR")
    assert _runner_env()["GH_CONFIG_DIR"] == session_gh
    # What the CLI forwards for one session wins.
    assert _runner_env(session_env={"GH_CONFIG_DIR": "/own"})["GH_CONFIG_DIR"] == "/own"
    monkeypatch.setenv("IS_SANDBOX", "1")
    assert "GH_CONFIG_DIR" not in _runner_env()


def _harness_env(_tmp_path: Path) -> dict[str, str]:
    from omnigent.runtime.harnesses.process_manager import _build_harness_spawn_env

    return _build_harness_spawn_env(None)


def _terminal_env(_tmp_path: Path) -> dict[str, str]:
    from omnigent.inner.terminal import terminal_pane_environment

    return terminal_pane_environment(inherit_env=True, env={}, env_unset=[])


def _helper_env(tmp_path: Path) -> dict[str, str]:
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
    from omnigent.inner.os_env import build_helper_env
    from omnigent.inner.sandbox import resolve_sandbox

    spec = OSEnvSpec(type="caller_process", sandbox=OSEnvSandboxSpec(type="none"))
    return build_helper_env(os.environ, resolve_sandbox(spec, tmp_path))


def _opencode_env(tmp_path: Path) -> dict[str, str]:
    from omnigent.harnesses.opencode_native.app_server import filtered_server_env

    return filtered_server_env(bridge_dir=tmp_path, auth_secret="secret")


def _devin_env(_tmp_path: Path) -> dict[str, str]:
    from omnigent.harnesses.devin_native.bridge import build_devin_native_terminal_env

    return build_devin_native_terminal_env("conv_gh_config")


def _kiro_env(_tmp_path: Path) -> dict[str, str]:
    from omnigent.harnesses.kiro_native.bridge import build_kiro_native_terminal_env

    return build_kiro_native_terminal_env("conv_gh_config")


_ENV_BUILDERS = {
    **{name: lambda _tmp, build=build: build() for name, build in SPAWN_ENV_BUILDERS.items()},
    "any harness": _harness_env,
    "terminal": _terminal_env,
    "helper": _helper_env,
    "opencode": _opencode_env,
    "devin": _devin_env,
    "kiro": _kiro_env,
}


@pytest.mark.parametrize("builder", sorted(_ENV_BUILDERS))
def test_every_session_process_gets_the_sessions_gh_config(
    opted_in_host: fixtures._SelfHostedHost,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    builder: str,
) -> None:
    runner_env = _runner_env()
    assert runner_env["GH_CONFIG_DIR"] != str(opted_in_host.gh_hosts.parent)
    monkeypatch.setattr("os.environ", runner_env)
    env = _ENV_BUILDERS[builder](tmp_path)
    assert env.get("GH_CONFIG_DIR") == runner_env["GH_CONFIG_DIR"]


# Lists of variables with HOME that do not need GH_CONFIG_DIR, and why.
_NO_GH_CONFIG_NEEDED = {
    "harnesses/antigravity_native/bridge.py:build_mcp_config": "Omnigent's own MCP relay",
    "harnesses/claude_native/settings_validation.py:validate_caller_settings": (
        "checks settings in an empty home, without a session"
    ),
    "harnesses/devin_native/main.py:_TMUX_ATTACH_ENV_ALLOWLIST": "only attaches to the pane",
    "harnesses/kiro_native/main.py:_TMUX_ATTACH_ENV_ALLOWLIST": "only attaches to the pane",
    "harnesses/opencode_native/app_server.py:_ENV_PASSTHROUGH_KEYS": "its builder adds it",
    "host/workspace_git/runner.py:_INHERITED_VARIABLES": "the host's own git",
    "inner/codex_executor.py:_populate_codex_home_config": "lists models without network",
    "inner/model_auth.py:_auth_env": "gets a model token",
    "inner/model_signer.py:SubprocessModelSigner": "signs model requests",
    "inner/os_env.py:_DEFAULT_ENV_PASSTHROUGH": "active sandbox, which cannot read the file",
    "inner/pi_executor.py:_PI_ENV_ALLOW_EXACT": "added to the shared list, which has it",
    "onboarding/sandboxes/kubernetes.py:_RESERVED_ENV_NAMES": "managed sandbox",
    "onboarding/sandboxes/openshell.py:_OpenShellClient": "managed sandbox",
    "policies/builtins/gitlab.py:_CLI_ENVIRONMENT": "names a policy looks for in commands",
    "sandbox/build_bootstrap.py:_builder": "image build daemon in its own home",
    "sandbox/build_bootstrap.py:rootless_launch": "image build daemon in its own home",
    "sandbox/build_oci_guard.py:main": "container runtime in its own home",
    "spec/pi_skill_sources.py:_run_discovery_helper": "adds to the whole inherited environment",
}


def _variable_lists_without_gh_config() -> Iterator[str]:
    package = Path(h.__file__).parent
    for path in sorted(package.rglob("*.py")):
        for statement in ast.parse(path.read_text(encoding="utf-8")).body:
            targets = getattr(statement, "targets", [getattr(statement, "target", None)])
            name = getattr(statement, "name", None) or getattr(targets[0], "id", "")
            for node in ast.walk(statement):
                items = getattr(node, "elts", None) or getattr(node, "keys", None)
                names = {i.value for i in items or () if isinstance(i, ast.Constant)}
                if "HOME" in names and "GH_CONFIG_DIR" not in names:
                    yield f"{path.relative_to(package).as_posix()}:{name}"


def test_new_list_of_variables_for_a_process_includes_the_gh_config() -> None:
    """A process without it silently uses the user's own GitHub account.

    Add ``GH_CONFIG_DIR`` to the new list and its builder to ``_ENV_BUILDERS``, or
    say in ``_NO_GH_CONFIG_NEEDED`` why the process never runs gh for a session.
    """
    assert set(_variable_lists_without_gh_config()) == set(_NO_GH_CONFIG_NEEDED)
