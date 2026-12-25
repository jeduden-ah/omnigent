"""Git credential helper that fetches the session's GitHub token from the server.

Installed in a managed sandbox, or on a self-hosted host whose operator set
``OMNIGENT_HOST_GIT_CREDENTIALS=1``, as git's ``credential.helper`` for
``github.com``. On each HTTPS auth challenge git runs this with ``get`` and the
request on stdin; the helper calls the server's host-facing credential endpoint
(:mod:`omnigent.server.routes.host_credentials`, with ``provider=github``) over
the host's existing authenticated channel and prints back ``username`` /
``password``.

Why this shape:
- For **git**, the **GitHub token is never persisted** on the host — it's
  fetched fresh per git operation and lives only in this short-lived process's
  stdout. (The gh CLI has no per-op credential hook, so
  :func:`configure_host_gh` does materialize the token into gh's ``hosts.yml``
  at launch — a within-sandbox persistence the threat model below already
  admits, matching how ``~/.databrickscfg`` is written — and
  :func:`start_host_gh_refresh` re-writes it on an interval so gh stays fresh
  across the ~8h token expiry the git broker otherwise handles per-op.)
- It is **executor-agnostic**: every executor already starts the managed host
  with a server URL + launch token, so nothing GitHub-specific is injected per
  executor. The host bakes the endpoint coordinates (server URL, host id, launch
  token) into the ``credential.helper`` invocation, so the helper works
  regardless of whether the process running git inherited the runner's env.

The launch token *does* live in the git config (a lesser, host-scoped,
expiring credential already present in this disposable sandbox); the user's
GitHub token does not.

A **self-hosted** host has no launch token. Its helper sends the owner's current
``omnigent login`` bearer, looked up on every call, so no Omnigent credential is
written to the git config either. That config belongs to the operator, so only
this module's own helper entry is ever added to it or removed from it.

Threat model: this removes the GitHub token from disk/env, not the ability of
in-sandbox code to request one. Any process that can read the launch token (git
config / argv) can call the endpoint and obtain the owner's full-scope user
token for its lifetime; teardown stops future fetches but does not revoke an
already-fetched token. The trust boundary is the sandbox, not this helper. On a
self-hosted host it is the operator's account: any process that can read the
``omnigent login`` token can do the same.

Run as: ``git credential.helper`` →
``python -m omnigent.git_credential_github --server <url> --host-id <id>
--host-token <tok>``, or with ``--data-dir <dir>`` in place of the token on a
self-hosted host.
"""

from __future__ import annotations

import argparse
import contextlib
import logging
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path

import httpx
import yaml
from filelock import FileLock

from omnigent.cli_invocation import WRAPPER_COMMAND_ENV
from omnigent.host.identity import HOST_TOKEN_ENV_VAR as _HOST_TOKEN_ENV_VAR
from omnigent.host.identity import MANAGED_HOST_TOKEN_HEADER
from omnigent.host.identity_env import HOST_GIT_CREDENTIALS_ENV_VAR, in_managed_sandbox
from omnigent.install_ledger import (
    GH_TOKEN_FORMAT,
    GIT_CREDENTIAL_HELPER_FORMAT,
    ExternalConfigEntry,
    record_external_config,
    sha256_text,
)
from omnigent.process_logging import DATA_DIR_ENV_VAR, data_dir
from omnigent.telemetry.request_headers import client_identity_headers

_logger = logging.getLogger(__name__)

_TIMEOUT_S = 15.0
_HELPER_CHECK_TIMEOUT_S = 60.0


def _in_sandbox() -> bool:
    """Whether we're running inside a managed sandbox (host image sets ``IS_SANDBOX=1``).

    The broker host integrations auto-materialize the owner's credentials into
    the host's git / gh config. In a managed sandbox, a disposable per-session
    filesystem, that is always wanted. A self-hosted ``omnigent host`` shares the
    operator's real ``~/.gitconfig`` / ``~/.config/gh``, so there it needs the
    opt-in (see :func:`self_hosted_opt_in`). ``IS_SANDBOX=1`` is baked into
    the managed host image and the k8s pod spec; it is absent on a local host.
    """
    return in_managed_sandbox()


def self_hosted_opt_in() -> bool:
    """Whether this is a self-hosted host whose operator opted in to brokered credentials."""
    return not _in_sandbox() and os.environ.get(HOST_GIT_CREDENTIALS_ENV_VAR) == "1"


def _auth_headers(server: str, host_token: str | None) -> dict[str, str] | None:
    """Authenticate with the launch token, else with the owner's current login."""
    if host_token:
        return {MANAGED_HOST_TOKEN_HEADER: host_token}
    from omnigent.runner._entry import _make_auth_token_factory

    bearer = None
    with contextlib.suppress(ValueError, OSError, ImportError):
        # A session's environment can carry a runner token, which the server refuses.
        factory = _make_auth_token_factory(
            server_url=server, _allow_initial_token=False, _allow_delegated_mint=False
        )
        bearer = factory() if factory is not None else None
    return {"Authorization": f"Bearer {bearer}"} if bearer else None


def _read_git_request() -> dict[str, str]:
    """Parse git's ``key=value`` credential request from stdin (blank-line terminated)."""
    fields: dict[str, str] = {}
    for line in sys.stdin:
        line = line.rstrip("\n")
        if not line:
            break
        key, _, value = line.partition("=")
        fields[key] = value
    return fields


def _credential_url(server: str, host_id: str) -> str:
    return f"{server.rstrip('/')}/v1/hosts/{host_id}/credentials/github"


def _fetch(server: str, host_id: str, host_token: str | None) -> dict | None:
    """Fetch the credential endpoint JSON, or ``None`` if the result is inconclusive.

    Without a *host_token* the owner's current login authenticates the request.

    Only the server's explicit no-provider 404 maps to ``connected: false``.
    A generic 404 from a proxy or missing route must not enable shared credentials.
    """
    auth_headers = _auth_headers(server, host_token)
    if auth_headers is None:
        return None
    try:
        resp = httpx.get(
            _credential_url(server, host_id),
            headers={**client_identity_headers(), **auth_headers},
            timeout=_TIMEOUT_S,
        )
    except httpx.HTTPError:
        return None
    if resp.status_code not in (200, 404):
        return None
    try:
        data = resp.json()
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    if resp.status_code == 404:
        if data.get("detail") != "unknown credential provider":
            return None
        return {"connected": False}
    return data


def _fetch_credential(server: str, host_id: str, host_token: str | None) -> tuple[str, str] | None:
    """Fetch ``(username, token)`` from the server, or ``None`` if unavailable."""
    data = _fetch(server, host_id, host_token)
    if not data or not data.get("connected") or not data.get("token"):
        return None
    return str(data.get("username") or "x-access-token"), str(data["token"])


def _git_config(*args: str) -> None:
    """Run ``git config --global`` best-effort (never raises; git may be absent)."""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(
            ["git", "config", "--global", *args],
            check=False,
            capture_output=True,
            timeout=_TIMEOUT_S,
        )


def _operator_git_config(*args: str) -> str | None:
    """What git reads from the operator's own config, included files too.

    :returns: ``""`` when git confirms the key is unset, ``None`` when it cannot say.
    """
    try:
        done = subprocess.run(
            ["git", "config", *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=_TIMEOUT_S,
            # Not --global, which skips includes; no repository's config either.
            env={**os.environ, "GIT_DIR": os.devnull},
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if done.returncode == 0:
        return done.stdout
    return "" if done.returncode == 1 else None


def _may_fill_in_identity(key: str) -> bool:
    """Whether git confirms that nothing in the operator's config decides *key*."""
    # A value we append would also beat one they include per directory.
    decided = _operator_git_config("--get-regexp", rf"^({re.escape(key)}$|includeif\.)")
    config_only = _operator_git_config("--type=bool", "--get", "user.useConfigOnly")
    return decided == "" and config_only is not None and config_only.strip() != "true"


def _global_git_config_path() -> Path:
    """The file ``git config --global`` writes, with symlinks resolved."""
    override = os.environ.get("GIT_CONFIG_GLOBAL")
    if override is not None:
        return Path(os.path.realpath(override))
    path = Path.home() / ".gitconfig"
    if not path.exists():
        xdg_home = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
        xdg_path = Path(xdg_home) / "git" / "config"
        if xdg_path.exists():
            path = xdg_path
    return Path(os.path.realpath(path))


_HELPER_SECTION = '[credential "https://github.com"]\n'
_HELPER_MODULE = "omnigent.git_credential_github"


def _git_quoted(value: str) -> str:
    """*value* as it appears between double quotes in a git config file."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _host_arguments(server_url: str, host_id: str) -> list[str]:
    """The arguments that make a helper entry belong to one host."""
    return ["--server", server_url.rstrip("/"), "--host-id", host_id]


def _without_helper(config: str, host_arguments: list[str] | None = None) -> str:
    """*config* minus one host's entry, or every host's when none is named.

    An entry's section stays when the user added something to it.
    """
    owner = ""
    if host_arguments is not None:
        owner = re.escape(_git_quoted(shlex.join(host_arguments))) + r'(?=[ "])'
    entry_re = re.compile(
        # The section header we wrote, the empty value before our helper, and the helper.
        rf"^({re.escape(_HELPER_SECTION)})?"
        r"(?:[ \t]*helper[ \t]*=[ \t]*\n)?"
        rf"[ \t]*helper[ \t]*=.* -m {re.escape(_HELPER_MODULE)} {owner}.*(?:\n|\Z)",
        re.MULTILINE,
    )

    def _replacement(entry: re.Match[str]) -> str:
        section_is_empty = re.match(r"\s*(?:\[|\Z)", config[entry.end() :])
        return "" if section_is_empty else entry.group(1) or ""

    return entry_re.sub(_replacement, config)


def _with_helper(config: str, helper: str, host_arguments: list[str]) -> str:
    """*config* with our entry after everything of the user's that could override it."""
    entry = f'{_HELPER_SECTION}\thelper = \n\thelper = "{_git_quoted(helper)}"\n'
    _, installed, rest = config.partition(entry)
    # Other hosts' entries do not count, or two hosts would keep swapping places.
    if installed and not re.search(
        "credential|helper|include", _without_helper(rest), re.IGNORECASE
    ):
        return config
    config = _without_helper(config, host_arguments)
    separator = "\n" if config and not config.endswith("\n") else ""
    return f"{config}{separator}{entry}"


# Each host holds the lock of its own entry for as long as it runs.
_entry_locks: dict[Path, FileLock] = {}
_CLAIM_TIMEOUT_S = 2.0


def _entry_lock_path(host_arguments: list[str]) -> Path:
    name = sha256_text(shlex.join(host_arguments))[:32]
    return data_dir() / "run" / "git-credentials" / f"{name}.lock"


def _entry_lock(path: Path) -> FileLock:
    path.parent.mkdir(parents=True, exist_ok=True)
    return _entry_locks.setdefault(
        path, FileLock(str(path), timeout=0, mode=0o600, thread_local=False)
    )


def _claim_entry(host_arguments: list[str]) -> None:
    """Show other hosts of this installation that this one is running."""
    with contextlib.suppress(OSError):
        lock = _entry_lock(_entry_lock_path(host_arguments))
        if not lock.is_locked:
            lock.acquire(timeout=_CLAIM_TIMEOUT_S)  # another host may be checking it


def _take_if_stopped(lock_path: Path) -> FileLock | None:
    """The acquired lock of an entry, or ``None`` when its host runs or that is unclear."""
    try:
        lock = _entry_lock(lock_path)
        if lock.is_locked:
            return None
        lock.acquire()
    except OSError:
        return None
    return lock


def _is_running(lock_path: Path) -> bool:
    """Whether a host holds the lock of its entry, or that cannot be told."""
    lock = _take_if_stopped(lock_path)
    if lock is None:
        return True
    lock.release()
    return False


def _gh_logins_note(host_arguments: list[str]) -> Path:
    """Where a host notes the GitHub accounts it signs gh in to. Tokens do not go there."""
    return _entry_lock_path(host_arguments).with_suffix(".gh-logins")


def _noted_gh_logins(note: Path) -> set[str]:
    try:
        return set(note.read_text(encoding="utf-8").splitlines())
    except (OSError, ValueError):
        return set()


def _note_gh_logins(note: Path, logins: set[str]) -> bool:
    """Write *logins* to *note*; ``False`` when that failed."""
    if logins == _noted_gh_logins(note):
        return True
    try:
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text("\n".join(sorted(logins)), encoding="utf-8")
    except OSError as exc:
        _logger.warning("Could not note which GitHub account gh is signed in to: %s", exc)
        return False
    return True


# Follows an account in a note that gh knew before, with its token in the keyring.
_KEYRING_MARK = " keyring"


def _account_names(noted: Iterable[str]) -> set[str]:
    return {account.removesuffix(_KEYRING_MARK) for account in noted}


@contextlib.contextmanager
def _other_gh_logins(own: Path) -> Iterator[tuple[set[str], dict[Path, set[str]]]]:
    """The accounts of this data directory's other hosts.

    Yields those of running hosts, and those of stopped ones by note. A stopped host
    that starts meanwhile waits in :func:`_claim_entry` until the caller is done.
    """
    running: set[str] = set()
    stopped = {}
    with contextlib.ExitStack() as held:
        for note in set(own.parent.glob("*.gh-logins")) - {own}:
            lock = _take_if_stopped(note.with_suffix(".lock"))
            if lock is None:
                running |= _noted_gh_logins(note)
            else:
                held.callback(lock.release)
                stopped[note] = _noted_gh_logins(note)
        yield running, stopped


def _delete_notes(notes: Iterable[Path]) -> None:
    for note in notes:
        with contextlib.suppress(OSError):
            note.unlink()


def _without_leftovers(config: str, host_arguments: list[str]) -> str:
    """*config* minus entries of this installation's hosts that no longer run.

    A new host id or server leaves the earlier identity's entry behind. The data
    directory tells it from an entry of another installation, which stays.
    """
    helper_re = re.compile(
        rf'^[ \t]*helper[ \t]*=[ \t]*"!(.* -m {re.escape(_HELPER_MODULE)} .*)"[ \t]*$',
        re.MULTILINE,
    )
    own_data_dir = ["--data-dir", str(data_dir().absolute())]
    for quoted in helper_re.findall(config):
        try:
            words = shlex.split(re.sub(r"\\(.)", r"\1", quoted))
        except ValueError:
            continue
        arguments = words[words.index(_HELPER_MODULE) + 1 :]
        other, rest = arguments[:4], arguments[4:]
        if (
            rest == own_data_dir
            and other != host_arguments
            and not _is_running(_entry_lock_path(other))
        ):
            config = _without_helper(config, other)
    return config


def _edit_global_git_config(edit: Callable[[str], str]) -> None:
    """Apply *edit* to the operator's global git config, if that changes it.

    Several ``git config`` calls could be interrupted with the user's helper
    missing, so this makes one atomic replacement under git's own lock.
    """
    from omnigent.host.crash_reporting import exit_blocking_edit

    path = _global_git_config_path()
    if path.exists() and not path.is_file():
        return  # e.g. GIT_CONFIG_GLOBAL=/dev/null
    try:
        current, updated = _edited(path, edit)
    except OSError as exc:
        _logger.warning("Left %s unchanged: %s", path, exc)
        return
    if updated != current:
        with exit_blocking_edit:
            _replace_git_config(path, edit)


def _edited(path: Path, edit: Callable[[str], str]) -> tuple[bytes, bytes]:
    """The content of *path* before and after *edit*."""
    current = path.read_bytes() if path.exists() else b""
    updated = edit(current.decode("utf-8", "surrogateescape"))
    return current, updated.encode("utf-8", "surrogateescape")


def _replace_git_config(path: Path, edit: Callable[[str], str]) -> None:
    """Write the edited *path* under git's lock, from what it contains by then."""
    lock = path.with_name(f"{path.name}.lock")
    try:
        lock_fd = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError as exc:
        _logger.warning("Left %s unchanged: cannot create %s (%s)", path, lock, exc)
        return
    holds_lock = True
    try:
        with os.fdopen(lock_fd, "wb") as handle:
            current, updated = _edited(path, edit)
            handle.write(updated)
            handle.flush()
            os.fsync(handle.fileno())
        if updated != current:
            if path.exists():
                os.chmod(lock, path.stat().st_mode & 0o777)
            os.replace(lock, path)
            holds_lock = False  # a lock there now belongs to another git process
    except OSError as exc:
        _logger.warning("Left %s unchanged: %s", path, exc)
    finally:
        if holds_lock:
            with contextlib.suppress(OSError):
                os.unlink(lock)


def _self_hosted_helper_command(host_arguments: list[str]) -> list[str] | None:
    """The helper's command line, or ``None`` when it would not keep working.

    :raises OSError: When the machine could not run the check at the moment.
    :raises subprocess.SubprocessError: When the check took too long or was killed.
    """
    wrapper = (os.environ.get(WRAPPER_COMMAND_ENV) or "").strip()
    if wrapper:
        _logger.warning(
            "Not installing the git credential helper: %s is set, and the Python environment "
            "behind a wrapper can disappear while git still points at it",
            WRAPPER_COMMAND_ENV,
        )
        return None
    # Sessions run git inside repos the operator does not trust: name the
    # interpreter that has omnigent, and -I keeps cwd and PYTHONPATH off its path.
    command = [sys.executable, "-I", "-m", _HELPER_MODULE, *host_arguments]
    command += ["--data-dir", str(data_dir().absolute())]
    try:
        # git's own "erase" operation, for which the helper does nothing.
        done = subprocess.run(
            [*command, "erase"],
            check=False,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=_HELPER_CHECK_TIMEOUT_S,
        )
        if done.returncode < 0:  # a signal, which says nothing about the helper
            done.check_returncode()
        problem = done.stderr.strip()[-500:] if done.returncode else None
    except (FileNotFoundError, NotADirectoryError, PermissionError) as exc:
        problem = str(exc)
    if problem is not None:
        _logger.warning(
            "Not installing the git credential helper: %s cannot run it (%s)",
            sys.executable,
            problem,
        )
        return None
    return command


def _record_for_uninstall(entry: ExternalConfigEntry) -> None:
    """Let ``omnigent uninstall`` find what we wrote into the operator's config."""
    try:
        record_external_config(entry)
    except Exception:  # the setup is worth more than its record
        _logger.warning("Could not record %s for uninstall", entry.path, exc_info=True)


def _update_self_hosted_git(server_url: str, host_id: str, data: dict) -> None:
    """Install or remove this host's helper, whichever the server confirmed.

    The user's own helpers stay in the file. The empty value before ours resets
    them only while ours is there.
    """
    host_arguments = _host_arguments(server_url, host_id)
    if not isinstance(data.get("connected"), bool):
        return
    try:
        command = _self_hosted_helper_command(host_arguments) if data["connected"] else None
    except (OSError, subprocess.SubprocessError) as exc:
        _logger.warning("Left the git credential helper as it is: %s", exc)
        return
    if command is None:
        _edit_global_git_config(
            lambda config: _without_helper(
                _without_leftovers(config, host_arguments), host_arguments
            )
        )
        return
    helper = f"!{shlex.join(command)}"
    _record_for_uninstall(
        ExternalConfigEntry(
            path=str(_global_git_config_path()),
            marker=_HELPER_MODULE,
            format=GIT_CREDENTIAL_HELPER_FORMAT,
        )
    )
    _edit_global_git_config(
        lambda config: _with_helper(
            _without_leftovers(config, host_arguments), helper, host_arguments
        )
    )
    for key, value in _commit_identity(data).items():
        if _may_fill_in_identity(key):
            _git_config(key, value)


def _commit_identity(data: dict) -> dict[str, str]:
    """The owner's git author settings, empty when the owner is not an email address."""
    owner = str(data.get("owner") or "")
    if "@" not in owner:
        return {}
    return {"user.email": owner, "user.name": str(data.get("login") or owner.split("@", 1)[0])}


def _install_broker_helper(server_url: str, host_id: str, token: str) -> None:
    """Make the per-user broker the sole github.com credential helper in a managed sandbox.

    Bakes the (lesser, expiring) launch token into the helper invocation so it
    works regardless of whether the agent's process inherited the env; the GitHub
    token itself is fetched per-op and never stored. Resets the github.com helper
    chain first: git accumulates credential helpers across scopes and runs them in
    parse order (system → global), stopping at the first that returns a full
    credential. A managed image installs a wider-scope helper that answers
    github.com from a shared ``$GIT_TOKEN``; parsed before this --global entry it
    would vend first and silently bypass the per-user broker. An empty value
    clears the inherited chain for github.com, so only the broker remains.

    Idempotent by ``--replace-all``: the workspace-prep init container and the
    host both wire the broker into the same shared ~/.gitconfig (and the host
    re-runs on every resume). A plain set can't overwrite the 2+ values that
    leaves, so without ``--replace-all`` broker entries would pile up.
    """
    helper = (
        "!python3 -m omnigent.git_credential_github "
        f"--server {shlex.quote(server_url)} --host-id {shlex.quote(host_id)} "
        f"--host-token {shlex.quote(token)}"
    )
    _git_config("--replace-all", "credential.https://github.com.helper", "")
    _git_config("--add", "credential.https://github.com.helper", helper)


def configure_host_git(server_url: str, host_id: str) -> None:
    """Configure git on this host to use the GitHub credential broker.

    Called by ``omnigent host`` at startup — executor-agnostic, since the host
    runs in every executor and holds ``$OMNIGENT_HOST_TOKEN``. When the owner has
    GitHub connected (the per-user Connect model), makes the broker the
    authoritative github.com ``credential.helper`` (fetching the owner's token
    from the server per git op; never written to disk) and sets the commit author
    to them. Best-effort: never raises (git may be absent, or GitHub not
    configured on the server).

    Connected-gated, mirroring :func:`configure_clone_credentials`: a confirmed
    ``connected: false`` means the owner hasn't linked GitHub (a shared-
    ``$GIT_TOKEN`` or local deployment). Installing the broker would reset the
    github.com chain (clearing a shared ``$GIT_TOKEN`` helper) and then decline,
    breaking in-session git — so that path instead **clears** any broker helper a
    prior (inconclusive) clone probe may have installed, restoring the ambient
    helper. Only a connected owner, or an inconclusive probe (``None``,
    fail-closed like the clone), takes over github.com.

    A self-hosted host follows other rules, because its git config is the
    operator's. Without the opt-in (:func:`self_hosted_opt_in`) nothing happens.
    With it, only a confirmed answer changes anything, only this installation's
    entries are added or removed, and the author is filled in only where none is set.
    """
    if not _in_sandbox():
        if self_hosted_opt_in():
            with _never_raises():
                _sync_self_hosted(server_url, host_id, gh=False)
        return
    token = (os.environ.get(_HOST_TOKEN_ENV_VAR) or "").strip()
    if not token:
        return
    data = _fetch(server_url, host_id, token)
    if data is not None and not data.get("connected"):
        # Confirmed not linked: actively clear any broker helper a prior
        # (inconclusive) clone probe installed. Just returning would leave that
        # helper — and the chain reset it wrote — in place, stranding in-session
        # git behind a broker that now declines. Unsetting restores the ambient
        # shared-``$GIT_TOKEN`` helper.
        _git_config("--unset-all", "credential.https://github.com.helper")
        return
    _install_broker_helper(server_url, host_id, token)
    if data and data.get("connected"):
        for key, value in _commit_identity(data).items():
            _git_config(key, value)


# The startup call, the setup after registration and the refresher can overlap.
_self_hosted_sync_lock = threading.Lock()
_self_hosted_setup_running = threading.Lock()

# The server knows a new host only once it has handled the hello, so ask again.
_SETUP_RETRY_DELAYS_S: tuple[float, ...] = (0.0, 1.0, 2.0, 5.0, 10.0, 30.0)


@contextlib.contextmanager
def _never_raises() -> Iterator[None]:
    """Log a failure of the setup, which must not take the host down."""
    try:
        yield
    except Exception:
        _logger.warning("GitHub credential setup failed", exc_info=True)


def _sync_self_hosted(server_url: str, host_id: str, *, git: bool = True, gh: bool = True) -> bool:
    """Bring a self-hosted host's git and gh config in line with the server's answer.

    :returns: ``False`` when the answer was inconclusive and nothing changed.
    """
    with _self_hosted_sync_lock:
        _claim_entry(_host_arguments(server_url, host_id))
        data = _fetch(server_url, host_id, None)
        if data is None:
            return False
        if git:
            _update_self_hosted_git(server_url, host_id, data)
        if gh:
            _update_self_hosted_gh(_host_arguments(server_url, host_id), data)
        return True


def start_self_hosted_setup(server_url: str, host_id: str) -> None:
    """Set up git and gh in the background, once the host has said hello to the server.

    The startup calls run before the tunnel opens, so for a host the server does
    not know yet, or whose opt-in is new, they get no usable answer. A no-op
    without the opt-in, and while an earlier setup is still retrying.
    """
    if not self_hosted_opt_in() or not _self_hosted_setup_running.acquire(blocking=False):
        return

    def _setup() -> None:
        try:
            with _never_raises():
                for delay in _SETUP_RETRY_DELAYS_S:
                    threading.Event().wait(delay)
                    if _sync_self_hosted(server_url, host_id):
                        return
        finally:
            _self_hosted_setup_running.release()

    threading.Thread(target=_setup, name="self-hosted-git-setup", daemon=True).start()


def _gh_config_dir() -> Path:
    """The gh CLI config dir (``GH_CONFIG_DIR`` override, else ``~/.config/gh``)."""
    override = (os.environ.get("GH_CONFIG_DIR") or "").strip()
    if override:
        return Path(override)
    return Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")) / "gh"


def _gh_hosts_path() -> Path:
    """gh's ``hosts.yml``, or the file it links to, so that an edit keeps the link."""
    return Path(os.path.realpath(_gh_config_dir() / "hosts.yml"))


# Only GitHub Apps issue these. gh's own login and personal tokens start differently.
_APP_USER_TOKEN_PREFIX = "ghu_"


def _write_gh_hosts(login: str, token: str, host_arguments: list[str] | None = None) -> bool:
    """Materialize the owner's ``github.com`` auth into gh's ``hosts.yml``.

    The gh CLI does not consult git's ``credential.helper`` for its own API
    calls (``gh api`` / ``gh pr`` / ``gh issue``); it reads ``oauth_token`` from
    ``hosts.yml`` (or ``GH_TOKEN``).

    Writes **only the** ``github.com`` **key, merging** into any existing
    document so a user's other hosts survive (``hosts.yml`` is a multi-host map —
    a GitHub Enterprise entry, a second account). This matters because the host's
    ``GH_CONFIG_DIR`` is not always a throwaway sandbox one: an opted-in
    self-hosted host resolves it to the real ``~/.config/gh``, where truncating
    would destroy the operator's config on every refresh. Mirrors the Databricks
    config writer in :mod:`omnigent.onboarding.setup`, which mutates one section
    of ``~/.databrickscfg`` and writes the rest back rather than truncating.

    Written via a fresh ``0600`` temp file + :func:`os.replace`, so the token is
    never briefly world-readable and a concurrent ``gh`` read never sees a
    partial file; :func:`yaml.safe_dump` quotes values correctly whatever they
    contain.

    NB deliberately no ``gh auth setup-git``: that would register gh as a git
    credential helper and compete with the per-user broker, which must stay
    authoritative for github.com so git ops fetch the token fresh per op.

    On a self-hosted host a file that exists but cannot be read or parsed is left
    alone, because writing it would drop the operator's other logins.
    *host_arguments* names that host, ``None`` in a sandbox.

    :returns: ``True`` when written; ``False`` on any filesystem error, or when a
        self-hosted host's file was left alone.
    """
    if host_arguments is not None:
        return _sign_in_self_hosted(host_arguments, login, token)

    def edit(hosts: dict) -> bool:
        entry = hosts.get("github.com")
        hosts["github.com"] = entry if isinstance(entry, dict) else {}
        hosts["github.com"].update(_active_login(login, token))
        return True

    return _edit_gh_hosts(_gh_hosts_path(), edit, self_hosted=False)


def _active_login(login: str, token: str) -> dict[str, str]:
    return {"oauth_token": token, "user": login, "git_protocol": "https"}


def _sign_in_self_hosted(host_arguments: list[str], login: str, token: str) -> bool:
    """Sign gh in as *login*, and out of the accounts only this or a stopped host used."""
    hosts_path = _gh_hosts_path()
    # Before the file is read, because this can wait for another process, and before
    # the token is written, so that a stop in between leaves nothing unrecorded.
    _record_for_uninstall(
        ExternalConfigEntry(path=str(hosts_path), marker="github.com", format=GH_TOKEN_FORMAT)
    )
    own = _gh_logins_note(host_arguments)
    with _other_gh_logins(own) as (running, stopped):
        noted = _noted_gh_logins(own).union(*stopped.values())
        in_keyring = login + _KEYRING_MARK
        account = in_keyring if in_keyring in noted | running else login
        if _note_gh_logins(own, noted | {account}):
            _delete_notes(stopped)

        def edit(hosts: dict) -> bool:
            nonlocal account
            entry = hosts.get("github.com")
            entry = entry if isinstance(entry, dict) else {}
            # gh auth logout and switch only know the accounts listed under "users".
            users = entry.get("users")
            users = dict(users) if isinstance(users, dict) else {}
            if isinstance(entry.get("user"), str) and not entry.get("oauth_token"):
                users.setdefault(entry["user"], {})
            if login in users and not _gh_token(users[login]):
                account = in_keyring
                _note_gh_logins(own, noted | {account})
            entry["users"] = users
            _sign_out(entry, noted, keep=_account_names(running) | {login})
            known = users.get(login)
            users[login] = {**(known if isinstance(known, dict) else {}), "oauth_token": token}
            entry.update(_active_login(login, token))
            hosts["github.com"] = entry
            return True

        written = _edit_gh_hosts(hosts_path, edit, self_hosted=True)
        if written:
            _note_gh_logins(own, {account})
    return written


def _gh_token(account: object) -> str:
    """The token in a gh account entry, empty when gh keeps it in the keyring."""
    return str(account.get("oauth_token") or "") if isinstance(account, dict) else ""


def _sign_out(entry: dict, noted: set[str], *, keep: set[str]) -> bool:
    """Remove the brokered tokens of the *noted* accounts from gh's ``github.com`` entry.

    An account that gh knew before stays without the token, and gh uses the keyring
    again. If the active account goes, another one becomes active.

    :returns: Whether anything was removed.
    """

    def is_brokered(account: object) -> bool:
        return _gh_token(account).startswith(_APP_USER_TOKEN_PREFIX)

    users = entry.get("users")
    users = users if isinstance(users, dict) else {}
    changed = False
    for login in _account_names(noted) - keep:
        if is_brokered(users.get(login)):
            changed = True
            del users[login]["oauth_token"]
            if login + _KEYRING_MARK not in noted:
                del users[login]
        if entry.get("user") == login and is_brokered(entry):
            changed = True
            del entry["user"], entry["oauth_token"]
            # The same account from the keyring, else one of the user's own, else any.
            others = sorted(users, key=lambda name: (name != login, is_brokered(users[name])))
            if others:
                entry["user"] = others[0]
            if others and _gh_token(users[others[0]]):
                entry["oauth_token"] = _gh_token(users[others[0]])
    return changed


def _sign_out_stopped_hosts(host_arguments: list[str]) -> None:
    """Sign gh out of the accounts of this data directory's hosts that no longer run.

    This host's own account stays until its token expires.
    """
    own = _gh_logins_note(host_arguments)
    with _other_gh_logins(own) as (running, stopped):
        noted = set().union(*stopped.values())
        keep = _account_names(running | _noted_gh_logins(own))

        def edit(hosts: dict) -> bool:
            entry = hosts.get("github.com")
            if not isinstance(entry, dict) or not _sign_out(entry, noted, keep=keep):
                return False
            if not any(entry.get(key) for key in ("users", "user", "oauth_token")):
                del hosts["github.com"]
            return True

        if stopped and _edit_gh_hosts(_gh_hosts_path(), edit, self_hosted=True):
            _delete_notes(stopped)


def _edit_gh_hosts(hosts_path: Path, edit: Callable[[dict], bool], *, self_hosted: bool) -> bool:
    """Apply *edit*, which says whether it changed anything, to gh's ``hosts.yml``.

    :returns: ``False`` when the file could not be read or written.
    """
    from omnigent.host.crash_reporting import exit_blocking_edit

    # Merge into the existing document so other hosts / accounts are preserved.
    # In a sandbox a missing, unreadable, or non-mapping file is treated as empty
    # (never a failure) — the worst case is starting a fresh map.
    hosts: dict = {}
    tmp: str | None = None
    with exit_blocking_edit:  # an exit halfway would leave a copy of the token behind
        try:
            loaded = yaml.safe_load(hosts_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                hosts = loaded
            elif loaded is not None:
                raise ValueError("not a mapping of hosts")
        except FileNotFoundError:
            pass
        except (OSError, ValueError, yaml.YAMLError) as exc:
            if self_hosted:
                _logger.warning("Left the gh logins in %s unchanged: %s", hosts_path, exc)
                return False
        if not edit(hosts):
            return True
        try:
            hosts_path.parent.mkdir(parents=True, exist_ok=True)
            # mkstemp creates the file 0600 (owner-only, umask-independent), so the
            # credential never has a world-readable window; os.replace swaps it in
            # atomically, so a concurrent gh read never sees a partial file.
            fd, tmp = tempfile.mkstemp(dir=hosts_path.parent, prefix=".hosts.", suffix=".yml")
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                yaml.safe_dump(hosts, handle, default_flow_style=False, sort_keys=True)
            os.replace(tmp, hosts_path)
        except (OSError, yaml.YAMLError):
            if tmp is not None:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
            return False
    return True


def configure_host_gh(server_url: str, host_id: str) -> bool:
    """Authenticate the host's gh CLI as the session owner.

    Companion to :func:`configure_host_git` (which wires git's per-op broker):
    the gh CLI has no per-op credential hook, so — like the Databricks config
    writer in :mod:`omnigent.onboarding.setup` materializes ``~/.databrickscfg``
    — the owner's brokered GitHub token is materialized into ``hosts.yml`` at
    host startup. The token is a short-lived, server-refreshed user token; it is
    re-fetched on each host launch, so a long-lived session should relaunch to
    refresh it.

    Best-effort: a no-op when credentials are not enabled for this host (see
    :func:`self_hosted_opt_in`), the broker is
    unreachable, or the owner hasn't linked GitHub (any ambient gh auth is left
    untouched). Never raises.

    :returns: ``True`` when gh was authenticated; ``False`` otherwise.
    """
    if _in_sandbox():
        token = (os.environ.get(_HOST_TOKEN_ENV_VAR) or "").strip() or None
        if token is None:
            return False
    elif self_hosted_opt_in():
        with _never_raises():
            host_arguments = _host_arguments(server_url, host_id)
            _claim_entry(host_arguments)
            return _update_self_hosted_gh(host_arguments, _fetch(server_url, host_id, None))
        return False
    else:
        return False
    return _write_gh_login(_fetch(server_url, host_id, token))


def _update_self_hosted_gh(host_arguments: list[str], data: dict | None) -> bool:
    """Bring gh in line with the server's answer; ``True`` when it was signed in."""
    if data and data.get("connected") is False:
        _sign_out_stopped_hosts(host_arguments)
    return _write_gh_login(data, host_arguments)


def _write_gh_login(data: dict | None, host_arguments: list[str] | None = None) -> bool:
    """Sign gh in with a vended credential; ``False`` when there is none to write."""
    if not data or not data.get("connected") or not data.get("token"):
        return False
    gh_token = str(data["token"])
    login = str(data.get("login") or data.get("username") or "x-access-token")
    return _write_gh_hosts(login, gh_token, host_arguments)


# How often the background refresher re-materializes gh's hosts.yml, in seconds.
# NB the name deliberately avoids a TOKEN/KEY/SECRET/PASSWORD/CREDENTIAL segment:
# the managed-sandbox launcher rejects env-passthrough names that look like a
# credential (they would land in the Pod spec/etcd), and this is a plain integer.
_GH_REFRESH_INTERVAL_ENV_VAR: str = "OMNIGENT_GH_REFRESH_INTERVAL_S"
_GH_REFRESH_DEFAULT_S: int = 1800


def _gh_refresh_interval_s() -> int:
    """Resolve the gh-token refresh interval (env override, else 30 min).

    Non-positive disables the refresher.
    """
    raw = (os.environ.get(_GH_REFRESH_INTERVAL_ENV_VAR) or "").strip()
    if not raw:
        return _GH_REFRESH_DEFAULT_S
    try:
        return int(raw)
    except ValueError:
        return _GH_REFRESH_DEFAULT_S


def start_host_gh_refresh(server_url: str, host_id: str) -> threading.Thread | None:
    """Keep the gh CLI's ``hosts.yml`` token fresh over a long-lived host.

    Unlike git (whose per-op broker helper re-fetches the server-refreshed
    token on every operation), the gh CLI reads a **static** ``hosts.yml``, so
    the token :func:`configure_host_gh` writes at startup goes stale when the
    GitHub App user token expires (~8h) and the server rotates it — a
    long-running session would then hit ``gh api`` 401s. This best-effort daemon
    thread re-materializes ``hosts.yml`` on an interval well under the token
    lifetime, so gh stays authenticated for the life of the host. (An
    agent-sandbox resume already refreshes it by re-running host startup; this
    covers a session that stays live without ever suspending.)

    :returns: The started daemon thread, or ``None`` when disabled (a
        non-positive interval, or a self-hosted host without the opt-in) — mainly for tests.
    """
    if not _in_sandbox() and not self_hosted_opt_in():
        return None
    interval = _gh_refresh_interval_s()
    if interval <= 0:
        return None

    def _loop() -> None:
        while True:
            time.sleep(interval)
            with contextlib.suppress(Exception):
                if _in_sandbox():
                    configure_host_gh(server_url, host_id)
                else:  # git too, so that connecting and disconnecting GitHub take effect
                    _sync_self_hosted(server_url, host_id)

    thread = threading.Thread(target=_loop, name="gh-token-refresh", daemon=True)
    thread.start()
    return thread


def configure_clone_credentials(server_url: str, host_id: str) -> bool:
    """Wire the per-user broker for the initial workspace clone.

    Called by the managed-sandbox ``workspace-prep`` init container BEFORE it
    clones the workspace repo. Like :func:`configure_host_git`, this is
    connected-gated: it keeps the ambient credential chain — notably the image's
    shared ``$GIT_TOKEN`` helper — when the owner is *definitively* not linked, so
    a shared-token clone still works for them.

    Fails closed on an ambiguous probe: :func:`_fetch` returns ``None`` on any
    transient fault (timeout, 5xx, bad JSON), which is indistinguishable from
    "not linked". Treating that as unlinked would silently clone a *linked*
    owner's private repo under the shared image identity, defeating the per-user
    contract. So only a **definitive** negative — a ``connected: false``, or the
    endpoint's explicit 404 "unknown credential provider" — keeps the shared fallback; a
    connected owner — or an unresolved probe — installs the broker, so the clone
    authenticates per-user or fails visibly instead of quietly falling back to
    the shared token. Best-effort: never raises.

    :returns: ``True`` when the broker was wired (owner connected, or the probe
        was inconclusive); ``False`` only when the owner is confirmed not linked.
    """
    token = (os.environ.get(_HOST_TOKEN_ENV_VAR) or "").strip()
    if not token:
        return False
    data = _fetch(server_url, host_id, token)
    if data is not None and not data.get("connected"):
        return False
    _install_broker_helper(server_url, host_id, token)
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--server", required=True)
    parser.add_argument("--host-id", required=True)
    parser.add_argument("--host-token", default=None)
    parser.add_argument("--data-dir", default=None)
    # git passes the operation (get/store/erase) as the first positional arg.
    parser.add_argument("operation", nargs="?", default="get")
    args, _ = parser.parse_known_args(argv)

    # Only ``get`` returns credentials; ``store``/``erase`` are no-ops (nothing
    # is persisted — the token is re-fetched next time).
    if args.operation != "get":
        return 0

    request = _read_git_request()
    # Fail closed: only vend for github.com over https. A missing/empty host, a
    # different host, or a non-https protocol declines (return 0, no output) so
    # git falls through to the next helper — the brokered token can never leak
    # to another host even if this is ever wired as a global credential helper.
    if request.get("host") != "github.com" or request.get("protocol") != "https":
        return 0

    if args.data_dir:
        # The owner's login is in the host's data directory, not the session's.
        os.environ[DATA_DIR_ENV_VAR] = args.data_dir
    cred = _fetch_credential(args.server, args.host_id, args.host_token)
    if cred is None:
        return 0  # decline; git tries the next helper / prompts
    username, token = cred
    sys.stdout.write(f"username={username}\npassword={token}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
