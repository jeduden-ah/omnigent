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
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import yaml
from filelock import FileLock

from omnigent.cli_invocation import WRAPPER_COMMAND_ENV
from omnigent.git_providers.github import gh_config_dir
from omnigent.host.identity import HOST_TOKEN_ENV_VAR as _HOST_TOKEN_ENV_VAR
from omnigent.host.identity import MANAGED_HOST_TOKEN_HEADER
from omnigent.host.identity_env import HOST_GIT_CREDENTIALS_ENV_VAR, in_managed_sandbox
from omnigent.install_ledger import (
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
    operator's real ``~/.gitconfig`` and gives sessions the token, so there it needs the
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


def read_git_request() -> dict[str, str]:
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
    return _provider_url(server, host_id, "github")


def _provider_url(server: str, host_id: str, provider: str) -> str:
    return f"{server.rstrip('/')}/v1/hosts/{host_id}/credentials/{provider}"


def _fetch(server: str, host_id: str, host_token: str | None) -> dict | None:
    """Fetch the GitHub credential (see :func:`fetch_provider`)."""
    return fetch_provider(server, host_id, host_token, "github")


def fetch_provider(
    server: str, host_id: str, host_token: str | None, provider: str
) -> dict | None:
    """Fetch *provider*'s credential JSON, or ``None`` if the result is inconclusive.

    Without a *host_token* the owner's current login authenticates the request.

    Only the server's explicit no-provider 404 maps to ``connected: false``.
    A generic 404 from a proxy or missing route must not enable shared credentials.
    """
    auth_headers = _auth_headers(server, host_token)
    if auth_headers is None:
        return None
    try:
        resp = httpx.get(
            _provider_url(server, host_id, provider),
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


@dataclass(frozen=True)
class GitHelper:
    """One provider's credential helper in the operator's git config.

    :param module: The module that git runs. It also marks an entry as ours.
    :param host: The host it answers for, or ``None`` when the server names it. The
        helper is then told that host, and must refuse every other.
    """

    module: str
    host: str | None

    @property
    def section_pattern(self) -> str:
        """Matches the header line of a section we wrote for this helper."""
        host = r'[^"\n]+' if self.host is None else re.escape(self.host)
        return rf'\[credential "https://{host}"\]\n'


GITHUB_HELPER = GitHelper("omnigent.git_credential_github", "github.com")
FORGEJO_HELPER = GitHelper("omnigent.git_credential_forgejo", None)


def _git_quoted(value: str) -> str:
    """*value* as it appears between double quotes in a git config file."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _host_arguments(server_url: str, host_id: str) -> list[str]:
    """The arguments that make a helper entry belong to one host."""
    return ["--server", server_url.rstrip("/"), "--host-id", host_id]


def _without_helper(
    config: str, helper: GitHelper, host_arguments: list[str] | None = None
) -> str:
    """*config* minus one host's entry of *helper*, or every host's when none is named.

    An entry's section stays when the user added something to it.
    """
    owner = ""
    if host_arguments is not None:
        owner = re.escape(_git_quoted(shlex.join(host_arguments))) + r'(?=[ "])'
    entry_re = re.compile(
        # The section header we wrote, the empty value before our helper, and the helper.
        rf"^({helper.section_pattern})?"
        r"(?:[ \t]*helper[ \t]*=[ \t]*\n)?"
        rf"[ \t]*helper[ \t]*=.* -m {re.escape(helper.module)} {owner}.*(?:\n|\Z)",
        re.MULTILINE,
    )

    def _replacement(entry: re.Match[str]) -> str:
        section_is_empty = re.match(r"\s*(?:\[|\Z)", config[entry.end() :])
        return "" if section_is_empty else entry.group(1) or ""

    return entry_re.sub(_replacement, config)


def _with_helper(
    config: str, helper: GitHelper, git_host: str, command: str, host_arguments: list[str]
) -> str:
    """*config* with our entry after everything of the user's that could override it."""
    section = f'[credential "https://{git_host}"]\n'
    entry = f'{section}\thelper = \n\thelper = "{_git_quoted(command)}"\n'
    _, installed, rest = config.partition(entry)
    # Entries of other hosts and helpers do not count, or they would keep swapping places.
    for ours in (GITHUB_HELPER, FORGEJO_HELPER):
        rest = _without_helper(rest, ours)
    if installed and not re.search("credential|helper|include", rest, re.IGNORECASE):
        return config
    config = _without_helper(config, helper, host_arguments)
    separator = "\n" if config and not config.endswith("\n") else ""
    return f"{config}{separator}{entry}"


# Each host holds the lock of its own entry for as long as it runs.
_entry_locks: dict[Path, FileLock] = {}
_CLAIM_TIMEOUT_S = 2.0


def _entry_lock_dir() -> Path:
    return data_dir() / "run" / "git-credentials"


def _entry_lock_path(host_arguments: list[str]) -> Path:
    return _entry_lock_dir() / f"{sha256_text(shlex.join(host_arguments))[:32]}.lock"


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


def _without_leftovers(config: str, helper: GitHelper, host_arguments: list[str]) -> str:
    """*config* minus *helper* entries of this installation's hosts that no longer run.

    A new host id or server leaves the earlier identity's entry behind. The data
    directory tells it from an entry of another installation, which stays.
    """
    helper_re = re.compile(
        rf'^[ \t]*helper[ \t]*=[ \t]*"!(.* -m {re.escape(helper.module)} .*)"[ \t]*$',
        re.MULTILINE,
    )
    own_data_dir = ["--data-dir", str(data_dir().absolute())]
    for quoted in helper_re.findall(config):
        try:
            words = shlex.split(re.sub(r"\\(.)", r"\1", quoted))
        except ValueError:
            continue
        arguments = words[words.index(helper.module) + 1 :]
        other, rest = arguments[:4], arguments[4:]
        if (
            rest[-2:] == own_data_dir
            and other != host_arguments
            and not _is_running(_entry_lock_path(other))
        ):
            config = _without_helper(config, helper, other)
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


def _self_hosted_helper_command(
    helper: GitHelper, git_host: str, host_arguments: list[str]
) -> list[str] | None:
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
    command = [sys.executable, "-I", "-m", helper.module, *host_arguments]
    if helper.host is None:
        command += ["--git-host", git_host]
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


def update_self_hosted_git(
    server_url: str, host_id: str, data: dict, *, helper: GitHelper, git_host: str
) -> None:
    """Install or remove this host's *helper*, whichever the server confirmed.

    *git_host* goes into the config as it is, so the caller must have checked it. The
    user's own helpers stay in the file. The empty value before ours resets them only
    while ours is there.
    """
    host_arguments = _host_arguments(server_url, host_id)
    if not isinstance(data.get("connected"), bool):
        return
    try:
        command = (
            _self_hosted_helper_command(helper, git_host, host_arguments)
            if data["connected"]
            else None
        )
    except (OSError, subprocess.SubprocessError) as exc:
        _logger.warning("Left the git credential helper as it is: %s", exc)
        return
    if command is None:
        _edit_global_git_config(
            lambda config: _without_helper(
                _without_leftovers(config, helper, host_arguments), helper, host_arguments
            )
        )
        return
    _record_for_uninstall(
        ExternalConfigEntry(
            path=str(_global_git_config_path()),
            # One record per file stands for every helper in it.
            marker=GITHUB_HELPER.module,
            format=GIT_CREDENTIAL_HELPER_FORMAT,
        )
    )
    _edit_global_git_config(
        lambda config: _with_helper(
            _without_leftovers(config, helper, host_arguments),
            helper,
            git_host,
            f"!{shlex.join(command)}",
            host_arguments,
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
    The owner's Forgejo gets its own helper the same way, on such a host only.
    """
    if not _in_sandbox():
        if self_hosted_opt_in():
            with _never_raises():
                _sync_self_hosted(server_url, host_id, gh=False)
            with _never_raises():
                _sync_forgejo(server_url, host_id)
        return
    token = (os.environ.get(_HOST_TOKEN_ENV_VAR) or "").strip()
    if not token:
        return
    _apply_host_git(server_url, host_id, token, _fetch(server_url, host_id, token))


def _apply_host_git(server_url: str, host_id: str, token: str, data: dict | None) -> None:
    """Apply one broker response (``None`` when inconclusive) to the global git config."""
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
        _logger.warning("Git credential setup failed", exc_info=True)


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
            update_self_hosted_git(
                server_url, host_id, data, helper=GITHUB_HELPER, git_host="github.com"
            )
        if gh:
            _update_session_gh(_host_arguments(server_url, host_id), data)
        return True


def _sync_forgejo(server_url: str, host_id: str) -> bool:
    """The same for the owner's Forgejo, which only git uses."""
    from omnigent.git_credential_forgejo import sync_forgejo_helper

    with _self_hosted_sync_lock:
        _claim_entry(_host_arguments(server_url, host_id))
        return sync_forgejo_helper(server_url, host_id)


def start_self_hosted_setup(server_url: str, host_id: str) -> None:
    """Set up git and gh in the background, once the host has said hello to the server.

    The startup calls run before the tunnel opens, so for a host the server does
    not know yet, or whose opt-in is new, they get no usable answer. A no-op
    without the opt-in, and while an earlier setup is still retrying.
    """
    if not self_hosted_opt_in() or not _self_hosted_setup_running.acquire(blocking=False):
        return

    def _is_done(sync: Callable[[str, str], bool]) -> bool:
        with _never_raises():
            return sync(server_url, host_id)
        return True  # it failed on this machine, so asking the server again is no use

    def _setup() -> None:
        try:
            pending: list[Callable[[str, str], bool]] = [_sync_self_hosted, _sync_forgejo]
            for delay in _SETUP_RETRY_DELAYS_S:
                threading.Event().wait(delay)
                pending = [sync for sync in pending if not _is_done(sync)]
                if not pending:
                    return
        finally:
            _self_hosted_setup_running.release()

    threading.Thread(target=_setup, name="self-hosted-git-setup", daemon=True).start()


def _session_gh_dir(host_arguments: list[str]) -> Path:
    """The gh config dir of one self-hosted host's sessions, named like its entry's lock."""
    return data_dir().absolute() / "run" / "gh" / _entry_lock_path(host_arguments).stem


def session_gh_config_dir(server_url: str, host_id: str) -> str | None:
    """``GH_CONFIG_DIR`` for the sessions of this host, ``None`` to leave it alone.

    An opted-in self-hosted host always sets it, connected or not, because a session
    keeps its environment while the owner connects and disconnects GitHub. The
    exception is a machine where that directory cannot be made.
    """
    if not self_hosted_opt_in():
        return None
    directory = _prepare_session_gh_dir(_host_arguments(server_url, host_id))
    return str(directory) if directory else None


def _leave_session_gh_config() -> None:
    """Point a host that was started inside a session back at the user's gh config.

    Done once at startup, because the outer session's directory can go at any time.
    """
    inherited = Path(os.environ.get("GH_CONFIG_DIR", ""))
    if not re.fullmatch(r".*/run/gh/[0-9a-f]{32}", inherited.as_posix()):
        return
    del os.environ["GH_CONFIG_DIR"]
    with contextlib.suppress(OSError):  # its config links to the user's
        os.environ["GH_CONFIG_DIR"] = os.path.dirname(os.readlink(inherited / "config.yml"))


def _prepare_session_gh_dir(host_arguments: list[str]) -> Path | None:
    """The sessions' gh config dir with the user's settings, ``None`` if that fails."""
    directory = _session_gh_dir(host_arguments)
    try:
        users_dir = Path(gh_config_dir()).absolute()
        with contextlib.suppress(OSError):  # gh cannot save through a link into no directory
            users_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.mkdir(parents=True, exist_ok=True)
        directory.chmod(0o700)
        _link(directory / "config.yml", users_dir / "config.yml")
    except (OSError, RuntimeError) as exc:  # RuntimeError: the home directory is unknown
        _logger.warning("Sessions use your own gh login, not the owner's: %s", exc)
        return None
    return directory


def _link(path: Path, target: Path) -> None:
    """Make *path* a link to *target* in one step. A failure removes a file, not a link."""
    if path.is_symlink() and os.readlink(path) == str(target):
        return
    # A session launch and the refresher can both be here, so each has its own name.
    staged = path.with_name(f".{path.name}.{uuid.uuid4().hex}")
    try:
        staged.symlink_to(target)
        os.replace(staged, path)
    except OSError:
        staged.unlink(missing_ok=True)
        if not path.is_symlink():
            path.unlink(missing_ok=True)
        raise


def _delete_stopped_session_gh_dirs(own: Path | None = None) -> None:
    """Delete the gh logins of this data directory's hosts that no longer run."""
    for directory in (data_dir() / "run" / "gh").absolute().glob("*"):
        if directory == own:
            continue
        lock = _take_if_stopped(_entry_lock_dir() / f"{directory.name}.lock")
        if lock is not None:
            shutil.rmtree(directory, ignore_errors=True)
            lock.release()


def _users_gh_hosts(hosts_path: Path) -> dict:
    """The user's gh logins by host that can be copied, empty if they are unreadable."""
    try:
        hosts = dict(yaml.safe_load(hosts_path.read_text(encoding="utf-8")) or {})
    except FileNotFoundError:
        return {}
    except (OSError, TypeError, ValueError, yaml.YAMLError) as exc:
        _logger.warning("Sessions get no other gh logins from %s: %s", hosts_path, exc)
        return {}
    copied = {host: _without_renewed_accounts(entry) for host, entry in hosts.items()}
    if changed := [host for host in hosts if copied[host] != hosts[host] and host != "github.com"]:
        _logger.warning("Sessions lack the gh logins for %s that gh renews itself", changed)
    return {host: entry for host, entry in copied.items() if entry is not None}


def _without_renewed_accounts(entry: Any) -> Any:
    """A host's *entry* in ``hosts.yml``, ``None`` if its active account cannot be copied.

    gh renews some logins with a token that works once, so a copy would break them.
    """
    users = entry.get("users") if isinstance(entry, dict) else None
    if not isinstance(users, dict):
        return entry
    kept = {
        login: account
        for login, account in users.items()
        if not (isinstance(account, dict) and "refreshable_oauth_token" in account)
    }
    if len(kept) == len(users):
        return entry
    return {**entry, "users": kept} if entry.get("user") in kept else None


def _update_session_gh(host_arguments: list[str], data: dict | None) -> bool:
    """Bring the gh config of a self-hosted host's sessions in line with the server.

    The user's own gh files are only read. Sessions share the user's settings, and
    the user's logins too until the server vends one for github.com.

    :returns: ``True`` when sessions were signed in as the owner.
    """
    _delete_stopped_session_gh_dirs(_session_gh_dir(host_arguments))
    directory = _prepare_session_gh_dir(host_arguments)
    hosts_path = _session_gh_dir(host_arguments) / "hosts.yml"
    if directory is None:
        if not hosts_path.is_symlink() and hosts_path.is_file():
            try:
                hosts_path.unlink()
            except OSError as exc:
                _logger.warning("The GitHub token may still be in %s: %s", hosts_path, exc)
        return False
    users_hosts = Path(gh_config_dir()).absolute() / "hosts.yml"
    if vended := _vended_login(data):
        login, token = vended
        # gh auth logout and switch only know the accounts listed under "users".
        entry = {**_active_login(login, token), "users": {login: {"oauth_token": token}}}
        hosts = {**_users_gh_hosts(users_hosts), "github.com": entry}
        return _replace_gh_hosts(hosts_path, hosts)
    if (data and data.get("connected") is False) or not os.path.lexists(hosts_path):
        _link(hosts_path, users_hosts)
    return False


def _active_login(login: str, token: str) -> dict[str, str]:
    return {"oauth_token": token, "user": login, "git_protocol": "https"}


def _write_gh_hosts(login: str, token: str) -> bool:
    """Materialize the owner's ``github.com`` auth into gh's ``hosts.yml``.

    The gh CLI does not consult git's ``credential.helper`` for its own API
    calls (``gh api`` / ``gh pr`` / ``gh issue``); it reads ``oauth_token`` from
    ``hosts.yml`` (or ``GH_TOKEN``).

    Writes **only the** ``github.com`` **key, merging** into any existing
    document so other hosts survive (``hosts.yml`` is a multi-host map: a GitHub
    Enterprise entry, a second account). Mirrors the Databricks
    config writer in :mod:`omnigent.onboarding.setup`, which mutates one section
    of ``~/.databrickscfg`` and writes the rest back rather than truncating.

    Only a managed sandbox writes gh's own file. For a self-hosted host see
    :func:`_update_session_gh`.

    NB deliberately no ``gh auth setup-git``: that would register gh as a git
    credential helper and compete with the per-user broker, which must stay
    authoritative for github.com so git ops fetch the token fresh per op.

    :returns: ``True`` when written; ``False`` on any filesystem error.
    """
    hosts_path = Path(gh_config_dir()) / "hosts.yml"
    # Merge into the existing document so other hosts / accounts are preserved. A
    # missing, unreadable, or non-mapping file is treated as empty (never a
    # failure) — the worst case is starting a fresh map.
    hosts: dict = {}
    with contextlib.suppress(OSError, ValueError, yaml.YAMLError):
        loaded = yaml.safe_load(hosts_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            hosts = loaded
    entry = hosts.get("github.com")
    if not isinstance(entry, dict):
        entry = {}
    entry.update(_active_login(login, token))
    hosts["github.com"] = entry
    return _replace_gh_hosts(hosts_path, hosts)


def _replace_gh_hosts(hosts_path: Path, hosts: dict) -> bool:
    """Write *hosts* as gh's ``hosts.yml``; ``False`` on any filesystem error.

    Written via a fresh ``0600`` temp file + :func:`os.replace`, so the token is
    never briefly world-readable and a concurrent ``gh`` read never sees a
    partial file; :func:`yaml.safe_dump` quotes values correctly whatever they
    contain.
    """
    from omnigent.host.crash_reporting import exit_blocking_edit

    tmp: str | None = None
    with exit_blocking_edit:  # an exit halfway would leave a copy of the token behind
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


def _vended_login(data: dict | None) -> tuple[str, str] | None:
    """The login and token in the server's answer, ``None`` when there is no token."""
    if not data or not data.get("connected") or not data.get("token"):
        return None
    return str(data.get("login") or data.get("username") or "x-access-token"), str(data["token"])


def configure_host_gh(server_url: str, host_id: str) -> bool:
    """Authenticate gh as the session owner, on a self-hosted host only in its sessions.

    Companion to :func:`configure_host_git` (which wires git's per-op broker):
    the gh CLI has no per-op credential hook, so — like the Databricks config
    writer in :mod:`omnigent.onboarding.setup` materializes ``~/.databrickscfg``
    — the owner's brokered GitHub token is materialized into ``hosts.yml`` at
    host startup. The token is a short-lived, server-refreshed user token; it is
    re-fetched on each host launch, so a long-lived session should relaunch to
    refresh it.

    Best-effort: signs nobody in when credentials are not enabled for this host (see
    :func:`self_hosted_opt_in`), the broker is
    unreachable, or the owner hasn't linked GitHub (any ambient gh auth is left
    untouched). Never raises.

    :returns: ``True`` when gh was authenticated; ``False`` otherwise.
    """
    if _in_sandbox():
        token = (os.environ.get(_HOST_TOKEN_ENV_VAR) or "").strip() or None
        if token is None:
            return False
    else:
        with _never_raises():
            _leave_session_gh_config()
            if not self_hosted_opt_in():
                _delete_stopped_session_gh_dirs()
                return False
            host_arguments = _host_arguments(server_url, host_id)
            _claim_entry(host_arguments)
            return _update_session_gh(host_arguments, _fetch(server_url, host_id, None))
        return False
    return _apply_host_gh(_fetch(server_url, host_id, token))


def _apply_host_gh(data: dict | None) -> bool:
    """Write one broker response into gh's ``hosts.yml``; ``False`` unless connected."""
    vended = _vended_login(data)
    return vended is not None and _write_gh_hosts(*vended)


def begin_host_github_setup(server_url: str, host_id: str) -> Callable[[], None]:
    """Start fetching the owner's GitHub credential; the returned call applies it.

    Host startup equivalent of :func:`configure_host_git` followed by
    :func:`configure_host_gh`, from one broker request instead of two. The
    request runs on a background thread so the caller can do its other startup
    work meanwhile; the returned function waits for it and then writes the git
    and gh configuration on the calling thread. A no-op in a managed sandbox
    without a host token. On a self-hosted host the returned call runs those two
    functions, which follow that host's own rules.

    :returns: The function that finishes the setup. Call it exactly once.
    """
    if not _in_sandbox():

        def finish_self_hosted() -> None:
            configure_host_git(server_url, host_id)
            configure_host_gh(server_url, host_id)

        return finish_self_hosted
    token = (os.environ.get(_HOST_TOKEN_ENV_VAR) or "").strip()
    if not token:
        return lambda: None
    outcome: list[dict | Exception | None] = []

    def fetch() -> None:
        try:
            outcome.append(_fetch(server_url, host_id, token))
        except Exception as exc:  # noqa: BLE001 - re-raised by finish() on the caller's thread
            outcome.append(exc)

    thread = threading.Thread(target=fetch, name="github-credential-fetch", daemon=True)
    thread.start()

    def finish() -> None:
        thread.join()
        data = outcome[0]
        if isinstance(data, Exception):
            raise data
        _apply_host_git(server_url, host_id, token, data)
        _apply_host_gh(data)

    return finish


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
                else:  # git too, so that connecting and disconnecting take effect
                    _sync_self_hosted(server_url, host_id)
            if not _in_sandbox():
                with contextlib.suppress(Exception):
                    _sync_forgejo(server_url, host_id)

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
    from omnigent.runner.identity import drop_server_secrets

    # git may start this in a shell that exports them, and the login lookup starts a CLI.
    drop_server_secrets()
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

    request = read_git_request()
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
