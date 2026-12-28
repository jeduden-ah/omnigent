"""Git credential helper that fetches the host owner's Forgejo token from the server.

The Forgejo counterpart of :mod:`omnigent.git_credential_github`, for self-hosted hosts
with ``OMNIGENT_HOST_GIT_CREDENTIALS=1`` only. The token is fetched for each git
operation with the owner's ``omnigent login`` and is never written to disk.

The server names the Forgejo, and the installed entry keeps that name. The helper
answers only when git, the entry and the server's current answer all agree on the host,
so the token goes nowhere else when an address changes.

Run as: ``python -I -m omnigent.git_credential_forgejo --server <url> --host-id <id>
--git-host <host> --data-dir <dir>``.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys

from omnigent.forgejo_host import is_forgejo_host
from omnigent.git_credential_github import (
    FORGEJO_HELPER,
    fetch_provider,
    read_git_request,
    update_self_hosted_git,
)
from omnigent.process_logging import DATA_DIR_ENV_VAR

_logger = logging.getLogger(__name__)


def sync_forgejo_helper(server_url: str, host_id: str) -> bool:
    """Install or remove this host's Forgejo helper, whichever the server confirms.

    :returns: ``False`` when the answer was inconclusive and nothing changed.
    """
    data = fetch_provider(server_url, host_id, None, "forgejo")
    if data is None:
        return False
    git_host = data.get("host")
    if not data.get("connected"):
        git_host = ""  # removing an entry needs no host
    elif not is_forgejo_host(git_host):
        _logger.warning("Not installing the Forgejo credential helper: no usable host name")
        return True
    update_self_hosted_git(server_url, host_id, data, helper=FORGEJO_HELPER, git_host=git_host)
    return True


def main(argv: list[str] | None = None) -> int:
    from omnigent.runner.identity import drop_server_secrets

    # git may start this in a shell that exports them, and the login lookup starts a CLI.
    drop_server_secrets()
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--server", required=True)
    parser.add_argument("--host-id", required=True)
    parser.add_argument("--git-host", required=True)
    parser.add_argument("--data-dir", required=True)
    # git passes the operation (get/store/erase) as the first positional arg.
    parser.add_argument("operation", nargs="?", default="get")
    args, _ = parser.parse_known_args(argv)
    if args.operation != "get":
        return 0

    request = read_git_request()
    # git passes the host as the remote spells it; the entry's name has no default port.
    asked = request.get("host", "").lower().removesuffix(":443")
    if request.get("protocol") != "https" or asked != args.git_host:
        return 0  # decline before asking the server; git tries the next helper

    # The owner's login is in the host's data directory, not the session's.
    os.environ[DATA_DIR_ENV_VAR] = args.data_dir
    data = fetch_provider(args.server, args.host_id, None, "forgejo")
    if not data or not data.get("connected") or data.get("host") != args.git_host:
        return 0
    username, token = data.get("username"), data.get("token")
    if username and token:
        sys.stdout.write(f"username={username}\npassword={token}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
