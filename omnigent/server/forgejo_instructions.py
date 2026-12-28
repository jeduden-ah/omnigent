"""Tell a session how to open pull requests on Forgejo, which ``gh`` cannot reach."""

from __future__ import annotations

from typing import TYPE_CHECKING

from omnigent.host.frames import CAP_FORGEJO_GIT_CREDENTIALS
from omnigent.runner.routing import ROUTING_LABEL_KEYS, routing_host_session

if TYPE_CHECKING:
    from omnigent.connections.forgejo import ForgejoConnectionStore
    from omnigent.entities import Conversation
    from omnigent.server.host_registry import HostRegistry
    from omnigent.stores.conversation_store import ConversationStore
    from omnigent.stores.host_store import HostStore

_INSTRUCTIONS = """\
## Pull requests on {host}
`git` is signed in to https://{host} on this machine, for HTTPS remotes. That server \
runs Forgejo, so `gh` does not work there.

If git is refused there or asks for a password, the machine may not have the sign-in \
yet: it can take 30 minutes after the user connected, or until they restart the host. \
Tell the user, and do not ask them for a password or token.

Open a pull request with git alone. `main` is the target branch and `<topic>` a short \
name of your choice:
```sh
git push origin HEAD:refs/for/main/<topic> -o title="<title>" -o description="<one line>"
```
Push again with the same topic to add commits. After a rebase or an amend, also pass \
`-o force-push=true`.

For everything else, such as comments and reviews, call the API at \
https://{host}/api/v1. Write a request body to `body.json`, and replace PATH:
```sh
printf 'protocol=https\\nhost={host}\\n\\n' | GIT_TERMINAL_PROMPT=0 git credential fill \\
  | sed -n 's/^password=\\(.*\\)/header = "Authorization: Bearer \\1"/p' \\
  | curl -sS --fail-with-body -K - -H 'Content-Type: application/json' \\
      --data @body.json 'https://{host}/api/v1PATH'
```
For a read, leave out the `-H` and `--data` options. The token acts as the user. Never \
print it, never put it in a file, a command argument, a URL or a variable, and never \
send it to another host."""


def forgejo_instructions(host: str) -> str:
    """The guidance for sessions whose git is signed in to the Forgejo at *host*."""
    return _INSTRUCTIONS.format(host=host)


class ForgejoInstructionsProvider:
    """Guidance for sessions on a self-hosted host that gets its owner's Forgejo token.

    :param host: The configured Forgejo, e.g. ``"git.example.com"``.
    """

    def __init__(
        self,
        host: str,
        connections: ForgejoConnectionStore,
        host_store: HostStore,
        conversation_store: ConversationStore,
        host_registry: HostRegistry,
    ) -> None:
        self._host = host
        self._host_registry = host_registry
        self._connections = connections
        self._host_store = host_store
        self._conversation_store = conversation_store

    def current_instructions(self, conversation: Conversation) -> str | None:
        """Return the guidance when the credential broker would serve this session's host."""
        session = routing_host_session(
            conversation, self._conversation_store, label_keys=ROUTING_LABEL_KEYS
        )
        if session is None or session.host_id is None:
            return None
        host = self._host_store.get_host(session.host_id)
        if host is None or host.sandbox_provider is not None or not host.git_credentials_opt_in:
            return None
        # An older host has no Forgejo helper. One that is not connected here is unknown.
        live = self._host_registry.get(session.host_id)
        if live is None or CAP_FORGEJO_GIT_CREDENTIALS not in live.hello.capabilities:
            return None
        if self._connections.get(host.user_id) is None:
            return None
        return forgejo_instructions(self._host)
