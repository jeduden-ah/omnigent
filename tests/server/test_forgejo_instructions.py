"""A session is told how to open pull requests on Forgejo when its host can sign in there."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from omnigent.entities import Conversation
from omnigent.runner.session_init_protocol import SESSION_INIT_PAYLOAD_KEY
from omnigent.stores.conversation_store import SIDE_CHAT_LABEL_KEY, SIDE_CHAT_SOURCE_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from tests._helpers.credential_key import (
    restore_process_state,  # noqa: F401 — registers the fixture
)
from tests._helpers.deployed_server import OWNER, SELF_HOSTED_ID, DeployedServer, deployed_server
from tests._helpers.forgejo import FakeForgejo, configure_forgejo_env, serve_forgejo
from tests.server.test_factory_instructions import _init_body

pytestmark = pytest.mark.usefixtures("restore_process_state", "runtime_init")

_CONNECT = "/v1/connections/forgejo/connect"


@pytest.fixture
def forgejo(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[FakeForgejo]:
    with serve_forgejo(tmp_path / "ca", monkeypatch) as fake:
        yield fake


@pytest.fixture
def server(
    forgejo: FakeForgejo, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, db_uri: str
) -> Iterator[DeployedServer]:
    configure_forgejo_env(monkeypatch, forgejo.url)
    with deployed_server(monkeypatch, tmp_path / "server", db_uri) as running:
        yield running


def _connect(server: DeployedServer, forgejo: FakeForgejo) -> None:
    start = server.get(_CONNECT)
    assert start.status_code == 302, f"connect answered {start.status_code}"
    done = server.get(forgejo.approve(start.headers["location"]))
    assert done.headers["location"].endswith("forgejo=connected")


def _session(*, host_id: str | None = None, labels: dict[str, str] | None = None) -> Conversation:
    return Conversation(
        id="conv_forge",
        created_at=1,
        updated_at=1,
        root_conversation_id="conv_forge",
        agent_id="agent_forge",
        runner_id="runner_forge",
        host_id=host_id,
        labels=labels or {},
    )


async def _told(
    server: DeployedServer, session: Conversation, monkeypatch: pytest.MonkeyPatch
) -> str:
    """The instructions the server sends the runner when it starts *session*."""
    async with server.app.router.lifespan_context(server.app):
        body = await _init_body(session, monkeypatch)
    return json.loads(body)[SESSION_INIT_PAYLOAD_KEY].get("session_instructions", "")


@pytest.mark.asyncio
@pytest.mark.parametrize("side_chat", [False, True])
async def test_session_on_a_connected_host_learns_both_ways(
    server: DeployedServer,
    forgejo: FakeForgejo,
    monkeypatch: pytest.MonkeyPatch,
    db_uri: str,
    side_chat: bool,
) -> None:
    _connect(server, forgejo)
    session = _session(host_id=SELF_HOSTED_ID)
    if side_chat:  # it has no host of its own and shares its source's runner
        source = SqlAlchemyConversationStore(db_uri).create_conversation(
            host_id=SELF_HOSTED_ID, workspace="/work/repo", runner_id="runner_forge"
        )
        labels = {SIDE_CHAT_LABEL_KEY: "1", SIDE_CHAT_SOURCE_LABEL_KEY: source.id}
        session = _session(labels=labels)
    text = await _told(server, session, monkeypatch)
    assert forgejo.host in text
    assert "git push origin HEAD:refs/for/main/" in text
    assert "git credential fill" in text
    assert "never print" in text.lower()
    assert not [token for token in forgejo.issued if token in text]


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["not-connected", "no-opt-in", "other-owner", "no-host"])
async def test_session_that_gets_no_token_is_told_nothing(
    server: DeployedServer,
    forgejo: FakeForgejo,
    monkeypatch: pytest.MonkeyPatch,
    db_uri: str,
    reason: str,
) -> None:
    hosts = HostStore(db_uri)
    session = _session(host_id=SELF_HOSTED_ID)
    if reason != "not-connected":
        _connect(server, forgejo)
    if reason == "no-opt-in":
        hosts.upsert_on_connect(SELF_HOSTED_ID, "workstation", OWNER)
    elif reason == "other-owner":
        other = "33333333333333333333333333333333"
        hosts.upsert_on_connect(other, "laptop", "bob@example.com", git_credentials_opt_in=True)
        session = _session(host_id=other)
    elif reason == "no-host":
        session = _session()
    assert await _told(server, session, monkeypatch) == ""

    # The same server does tell a session that can sign in.
    hosts.upsert_on_connect(SELF_HOSTED_ID, "workstation", OWNER, git_credentials_opt_in=True)
    if reason == "not-connected":
        _connect(server, forgejo)
    text = await _told(server, _session(host_id=SELF_HOSTED_ID), monkeypatch)
    assert forgejo.host in text
