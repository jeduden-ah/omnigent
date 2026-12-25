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
--host-token <tok>``, or without ``--host-token`` on a self-hosted host.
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
from pathlib import Path

import httpx
import yaml

from omnigent.host.identity import HOST_TOKEN_ENV_VAR as _HOST_TOKEN_ENV_VAR
from omnigent.host.identity import MANAGED_HOST_TOKEN_HEADER
from omnigent.host.identity_env import HOST_GIT_CREDENTIALS_ENV_VAR, in_managed_sandbox
from omnigent.telemetry.request_headers import client_identity_headers

_logger = logging.getLogger(__name__)

_TIMEOUT_S = 15.0


def _in_sandbox() -> bool:
    """Whether we're running inside a managed sandbox (host image sets ``IS_SANDBOX=1``).

    The broker host integrations auto-materialize the owner's credentials into
    the host's git / gh config. In a managed sandbox, a disposable per-session
    filesystem, that is always wanted. A self-hosted ``omnigent host`` shares the
    operator's real ``~/.gitconfig`` / ``~/.config/gh``, so there it needs the
    opt-in (see :func:`_host_credentials_enabled`). ``IS_SANDBOX=1`` is baked into
    the managed host image and the k8s pod spec; it is absent on a local host.
    """
    return in_managed_sandbox()


def _self_hosted_opt_in() -> bool:
    """Whether the operator of a self-hosted host opted in to brokered credentials."""
    return os.environ.get(HOST_GIT_CREDENTIALS_ENV_VAR) == "1"


def _host_credentials_enabled() -> bool:
    """Whether startup may write this host's git / gh config."""
    if _in_sandbox():
        return bool((os.environ.get(_HOST_TOKEN_ENV_VAR) or "").strip())
    return _self_hosted_opt_in()


def _startup_host_token() -> str | None:
    """The launch token in a managed sandbox; ``None`` means use the owner's login."""
    if not _in_sandbox():
        return None
    return (os.environ.get(_HOST_TOKEN_ENV_VAR) or "").strip() or None


def _auth_headers(server: str, host_token: str | None) -> dict[str, str] | None:
    """Authenticate with the launch token, else with the owner's current login."""
    if host_token:
        return {MANAGED_HOST_TOKEN_HEADER: host_token}
    from omnigent.runner._entry import _make_auth_token_factory

    bearer = None
    with contextlib.suppress(ValueError, OSError, ImportError):
        factory = _make_auth_token_factory(server_url=server)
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


def _user_sets_git_config(key_pattern: str) -> bool:
    """Whether the operator's own config, included files too, sets a matching key."""
    try:
        done = subprocess.run(
            ["git", "config", "--get-regexp", key_pattern],
            check=False,
            capture_output=True,
            timeout=_TIMEOUT_S,
            # Not --global, which skips includes; no repository's config either.
            env={**os.environ, "GIT_DIR": os.devnull},
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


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
# Our helper and the empty value before it; group 1 is the section header we wrote.
_SELF_HOSTED_HELPER_RE = re.compile(
    rf"^({re.escape(_HELPER_SECTION)})?"
    r"(?:[ \t]*helper[ \t]*=[ \t]*\n)?"
    r"[ \t]*helper[ \t]*=.* -m omnigent\.git_credential_github .*(?:\n|\Z)",
    re.MULTILINE,
)


def _without_self_hosted_helper(config: str) -> str:
    """*config* minus our entry, keeping its section if the user added to it."""

    def _replacement(entry: re.Match[str]) -> str:
        section_is_empty = re.match(r"\s*(?:\[|\Z)", config[entry.end() :])
        return "" if section_is_empty else entry.group(1) or ""

    return _SELF_HOSTED_HELPER_RE.sub(_replacement, config)


def _with_self_hosted_helper(config: str, helper: str) -> str:
    """*config* with our entry after everything that could override it."""
    quoted = helper.replace("\\", "\\\\").replace('"', '\\"')
    entry = f'{_HELPER_SECTION}\thelper = \n\thelper = "{quoted}"\n'
    _, installed, rest = config.partition(entry)
    if installed and not re.search("credential|helper|include", rest, re.IGNORECASE):
        return config
    config = _without_self_hosted_helper(config)
    separator = "\n" if config and not config.endswith("\n") else ""
    return f"{config}{separator}{entry}"


def _set_self_hosted_helper(helper: str | None) -> None:
    """Put our helper last in the operator's global git config, or remove it.

    The empty value before ours resets the user's helpers only while ours is
    there. Several ``git config`` calls could be interrupted with the user's
    helper missing, so this makes one atomic replacement under git's own lock.
    """
    path = _global_git_config_path()
    if path.exists() and not path.is_file():
        return  # e.g. GIT_CONFIG_GLOBAL=/dev/null
    lock = path.with_name(f"{path.name}.lock")
    try:
        lock_fd = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    except OSError as exc:
        _logger.warning("Left %s unchanged: cannot create %s (%s)", path, lock, exc)
        return
    try:
        with os.fdopen(lock_fd, "wb") as handle:
            current = path.read_bytes() if path.exists() else b""
            config = current.decode("utf-8", "surrogateescape")
            config = (
                _without_self_hosted_helper(config)
                if helper is None
                else _with_self_hosted_helper(config, helper)
            )
            updated = config.encode("utf-8", "surrogateescape")
            handle.write(updated)
            handle.flush()
            os.fsync(handle.fileno())
        if updated != current:
            if path.exists():
                os.chmod(lock, path.stat().st_mode & 0o777)
            os.replace(lock, path)
    except OSError as exc:
        _logger.warning("Left %s unchanged: %s", path, exc)
    finally:
        # Gone already after a successful replace.
        with contextlib.suppress(OSError):
            os.unlink(lock)


def _install_broker_helper(server_url: str, host_id: str, token: str | None) -> None:
    """Make the per-user broker the sole github.com credential helper.

    In a managed sandbox, bakes the (lesser, expiring) launch token into the
    helper invocation so it works regardless of whether the agent's process
    inherited the env; the GitHub token itself is fetched per-op and never stored.
    Resets the github.com helper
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

    :param token: The launch token, or ``None`` on a self-hosted host, whose
        helper uses the owner's login and leaves the user's own helpers in the file.
    """
    arguments = (
        "-m omnigent.git_credential_github "
        f"--server {shlex.quote(server_url)} --host-id {shlex.quote(host_id)}"
    )
    if token is None:
        # Sessions run git inside repos the operator does not trust: name the
        # interpreter that has omnigent, and -I keeps cwd and PYTHONPATH off its path.
        _set_self_hosted_helper(f"!{shlex.quote(sys.executable)} -I {arguments}")
        return
    helper = f"!python3 {arguments} --host-token {shlex.quote(token)}"
    _git_config("--replace-all", "credential.https://github.com.helper", "")
    _git_config("--add", "credential.https://github.com.helper", helper)


def configure_host_git(server_url: str, host_id: str) -> None:
    """Configure git on this host to use the GitHub credential broker.

    Called by ``omnigent host`` at startup — executor-agnostic, since the host
    runs in every executor and holds ``$OMNIGENT_HOST_TOKEN`` or, when
    self-hosted, its owner's login. When the owner has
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

    A self-hosted host needs the opt-in (see :func:`_host_credentials_enabled`);
    without it a local ``omnigent host`` never touches the real ``~/.gitconfig``.
    With it, only our own helper entry is added or cleared, and the commit author
    is filled in only where the operator has not set one.
    """
    if not _host_credentials_enabled():
        return
    token = _startup_host_token()
    data = _fetch(server_url, host_id, token)
    if data is not None and not data.get("connected"):
        if token is None:
            _set_self_hosted_helper(None)
            return
        # Confirmed not linked: actively clear any broker helper a prior
        # (inconclusive) clone probe installed. Just returning would leave that
        # helper — and the chain reset it wrote — in place, stranding in-session
        # git behind a broker that now declines. Unsetting restores the ambient
        # shared-``$GIT_TOKEN`` helper.
        _git_config("--unset-all", "credential.https://github.com.helper")
        return
    _install_broker_helper(server_url, host_id, token)
    owner = str((data or {}).get("owner") or "")
    if data and data.get("connected") and "@" in owner:
        login = data.get("login")
        identity = {
            "user.email": owner,
            "user.name": str(login) if login else owner.split("@", 1)[0],
        }
        for key, value in identity.items():
            # A self-hosted host's identity is the operator's; only fill gaps. A value
            # appended here would also beat one they include per directory.
            if token is None and _user_sets_git_config(rf"^({re.escape(key)}$|includeif\.)"):
                continue
            _git_config(key, value)


def _gh_config_dir() -> Path:
    """The gh CLI config dir (``GH_CONFIG_DIR`` override, else ``~/.config/gh``)."""
    override = (os.environ.get("GH_CONFIG_DIR") or "").strip()
    if override:
        return Path(override)
    return Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")) / "gh"


def _write_gh_hosts(login: str, token: str) -> bool:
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

    :returns: ``True`` when written; ``False`` on any filesystem error.
    """
    hosts_path = _gh_config_dir() / "hosts.yml"
    # Merge into the existing document so other hosts / accounts are preserved. A
    # missing, unreadable, or non-mapping file is treated as empty (never a
    # failure) — the worst case is starting a fresh map.
    hosts: dict = {}
    with contextlib.suppress(OSError, yaml.YAMLError):
        loaded = yaml.safe_load(hosts_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            hosts = loaded
    entry = hosts.get("github.com")
    if not isinstance(entry, dict):
        entry = {}
    entry.update({"oauth_token": token, "user": login, "git_protocol": "https"})
    hosts["github.com"] = entry

    tmp: str | None = None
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
    :func:`_host_credentials_enabled`), the broker is
    unreachable, or the owner hasn't linked GitHub (any ambient gh auth is left
    untouched). Never raises.

    :returns: ``True`` when gh was authenticated; ``False`` otherwise.
    """
    if not _host_credentials_enabled():
        return False
    token = _startup_host_token()
    data = _fetch(server_url, host_id, token)
    if not data or not data.get("connected") or not data.get("token"):
        return False
    gh_token = str(data["token"])
    login = str(data.get("login") or data.get("username") or "x-access-token")
    return _write_gh_hosts(login, gh_token)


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
    if not _in_sandbox() and not _self_hosted_opt_in():
        return None
    interval = _gh_refresh_interval_s()
    if interval <= 0:
        return None

    def _loop() -> None:
        while True:
            time.sleep(interval)
            with contextlib.suppress(Exception):
                configure_host_gh(server_url, host_id)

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

    cred = _fetch_credential(args.server, args.host_id, args.host_token)
    if cred is None:
        return 0  # decline; git tries the next helper / prompts
    username, token = cred
    sys.stdout.write(f"username={username}\npassword={token}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
