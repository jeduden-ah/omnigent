"""Connect a real Forgejo, then clone, push and open pull requests from a self-hosted host.

Needs Docker. Forgejo, the Omnigent server and git all run on this machine, and the
only Forgejo account is one the test creates.
"""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from tests import test_git_credential_github as github_fixtures
from tests import test_self_hosted_git_credentials as self_hosted_fixtures
from tests._helpers.credential_key import (
    restore_process_state,  # noqa: F401 — registers the fixture
)
from tests._helpers.deployed_server import (
    OTHER_USER,
    OWNER,
    SELF_HOSTED_ID,
    DeployedServer,
    deployed_server,
)
from tests._helpers.forgejo import REDIRECT_URI, configure_forgejo_env
from tests.e2e._real_forgejo import USER, RealForgejo, docker_works, run_forgejo

pytestmark = [
    pytest.mark.skipif(not docker_works(), reason="needs a running Docker daemon"),
    pytest.mark.usefixtures("restore_process_state"),
]

self_hosted_host = github_fixtures.self_hosted_host
opted_in_host = self_hosted_fixtures.opted_in_host

_REPO = f"/repos/{USER}/private"


@dataclass
class _Stack:
    forgejo: RealForgejo
    server: DeployedServer
    host: github_fixtures._SelfHostedHost

    def connect(self, user_id: str = OWNER) -> None:
        """Click Connect, approve in Forgejo, and return through the callback."""
        start = self.server.get("/v1/connections/forgejo/connect", user_id)
        assert start.status_code == 302, f"connect answered {start.status_code}"
        done = self.server.get(self.forgejo.approve(start.headers["location"]), user_id)
        assert done.headers["location"].endswith("?forgejo=connected")

    def git(self, *args: str, cwd: Path | None = None) -> str:
        done = self.host.git(*args, cwd=cwd)
        assert done.returncode == 0, done.stderr
        return done.stdout + done.stderr

    def session_token(self) -> str:
        """The token a session gets by asking git, as it would for an API call."""
        request = f"protocol=https\nhost={self.forgejo.host}\n\n"
        filled = self.host.git("credential", "fill", stdin=request).stdout.splitlines()
        return dict(line.split("=", 1) for line in filled)["password"]


@pytest.fixture
def start_stack(
    opted_in_host: github_fixtures._SelfHostedHost,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    db_uri: str,
) -> Iterator[Callable[[int], _Stack]]:
    """Start everything, for a given lifetime of Forgejo's access tokens."""
    with ExitStack() as running:

        def start(token_lifetime_s: int) -> _Stack:
            directory = tmp_path / "forgejo"
            forgejo = running.enter_context(
                run_forgejo(directory, token_lifetime_s=token_lifetime_s)
            )
            for name in ("SSL_CERT_FILE", "GIT_SSL_CAINFO"):
                monkeypatch.setenv(name, str(forgejo.ca))
            monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
            application = {
                "name": "Omnigent",
                "redirect_uris": [REDIRECT_URI],
                "confidential_client": True,
            }
            created = forgejo.api("POST", "/user/applications/oauth2", json=application)
            configure_forgejo_env(monkeypatch, forgejo.url, created.json())
            repository = {"name": "private", "private": True, "auto_init": True}
            repository["default_branch"] = "main"
            assert forgejo.api("POST", "/user/repos", json=repository).status_code == 201
            server = running.enter_context(
                deployed_server(monkeypatch, tmp_path / "server", db_uri)
            )
            assert github_fixtures._SELF_HOSTED_ID == SELF_HOSTED_ID
            opted_in_host.url = server.url
            opted_in_host.sign_in(server.login())
            return _Stack(forgejo, server, opted_in_host)

        yield start


def _documented_api_command(forgejo_host: str) -> str:
    """The shell command the session instructions give for an API request."""
    from omnigent.server.forgejo_instructions import forgejo_instructions

    commands = re.findall(r"```sh\n(.*?)```", forgejo_instructions(forgejo_host), re.DOTALL)
    (command,) = [command for command in commands if "credential fill" in command]
    return command


@pytest.mark.timeout(300)
def test_session_clones_pushes_and_opens_pull_requests(
    start_stack: Callable[[int], _Stack], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stack = start_stack(3600)
    remote = f"{stack.forgejo.url}/{USER}/private.git"
    assert stack.host.git("ls-remote", remote).returncode != 0  # the repository is private
    stack.connect()
    stack.host.start()

    clone = tmp_path / "clone"
    stack.git("clone", remote, str(clone))
    stack.git("commit", "--allow-empty", "-m", "From a session", cwd=clone)
    stack.git("push", "origin", "HEAD:refs/heads/topic", cwd=clone)
    assert stack.forgejo.api("GET", f"{_REPO}/branches/topic").status_code == 200

    # git alone opens a pull request on Forgejo, so no session needs to see the token.
    stack.git("push", "origin", "HEAD:refs/for/main/agit", "-o", "title=By git", cwd=clone)
    # A rewritten commit goes to the same pull request, as the instructions say.
    stack.git("commit", "--amend", "--allow-empty", "-m", "Rewritten", cwd=clone)
    rewritten = stack.git("rev-parse", "HEAD", cwd=clone).strip()
    options = ("-o", "title=By git", "-o", "force-push=true")
    stack.git("push", "origin", "HEAD:refs/for/main/agit", *options, cwd=clone)
    (by_git,) = stack.forgejo.api("GET", f"{_REPO}/pulls").json()
    assert by_git["head"]["sha"] == rewritten
    # The API needs it, and git's own credential command hands it out.
    token = stack.session_token()
    by_api = {"head": "topic", "base": "main", "title": "By API"}
    created = stack.forgejo.api("POST", f"{_REPO}/pulls", token, json=by_api)
    assert created.status_code == 201, created.text
    pulls = stack.forgejo.api("GET", f"{_REPO}/pulls").json()
    assert {(pull["title"], pull["user"]["login"]) for pull in pulls} == {
        ("By git", USER),
        ("By API", USER),
    }

    # A session runs the documented command as it stands, with the token out of sight.
    command = _documented_api_command(stack.forgejo.host)
    comment = command.replace("PATH", f"{_REPO}/issues/{created.json()['number']}/comments")
    (clone / "body.json").write_text('{"body": "From a session"}')
    monkeypatch.setenv("CURL_CA_BUNDLE", str(stack.forgejo.ca))
    ran = subprocess.run(
        ["sh", "-c", comment], cwd=clone, capture_output=True, text=True, timeout=60
    )
    assert ran.returncode == 0, ran.stderr
    assert json.loads(ran.stdout)["body"] == "From a session"
    assert token not in ran.stdout + ran.stderr
    assert "$(" not in command  # a substitution would put the token in argv

    # The user is an administrator. What the token was not asked for stays closed.
    assert stack.forgejo.api("GET", "/admin/users").status_code == 200
    assert stack.forgejo.api("GET", "/admin/users", token).status_code == 403
    key = {"title": "x", "key": "x"}
    assert stack.forgejo.api("POST", "/user/keys", token, json=key).status_code == 403


@pytest.mark.timeout(300)
def test_refreshes_at_once_and_a_new_sign_in_keep_the_connection(
    start_stack: Callable[[int], _Stack],
) -> None:
    stack = start_stack(60)  # short enough that every request refreshes the token
    stack.connect()
    with ThreadPoolExecutor(4) as pool:
        answers = list(pool.map(lambda _: stack.server.credential("forgejo"), range(4)))
    stack.connect()  # ends all earlier refresh tokens
    answers += [stack.server.credential("forgejo") for _ in range(2)]
    assert [answer.status_code for answer in answers] == [200] * 6
    for answer in answers:
        assert stack.forgejo.api("GET", _REPO, answer.json()["token"]).status_code == 200


@pytest.mark.timeout(300)
def test_real_refusals_end_the_sign_in_only_when_it_is_over(
    start_stack: Callable[[int], _Stack], monkeypatch: pytest.MonkeyPatch
) -> None:
    stack = start_stack(60)
    stack.connect()

    def status(user_id: str = OWNER) -> tuple[bool, bool]:
        answer = stack.server.get("/v1/connections/forgejo/status", user_id).json()
        return answer["connected"], answer["needs_sign_in"]

    # The same account for a second user, which ends the owner's refresh token in Forgejo.
    stack.connect(OTHER_USER)
    stack.server.credential("forgejo")
    assert (status(), status(OTHER_USER)) == ((False, True), (True, False))
    stack.connect()

    config = stack.server.app.state.forgejo_config
    client = stack.server.app.state.forgejo_client
    with monkeypatch.context() as wrong:
        wrong.setattr(client, "_config", replace(config, client_secret="wrong"))
        stack.server.credential("forgejo")
    assert status() == (True, False)

    # Someone else uses up the refresh token.
    store = stack.server.app.state.forgejo_store
    spent = store.get(OWNER, with_tokens=True).refresh_token
    newer = asyncio.run(client.refresh_token(spent)).refresh_token
    stack.server.credential("forgejo")
    assert status() == (False, True)
    # Trying the used token again did not end the grant for whoever has the newer one.
    assert asyncio.run(client.refresh_token(newer)).access_token
    stack.connect()
    assert status() == (True, False)
