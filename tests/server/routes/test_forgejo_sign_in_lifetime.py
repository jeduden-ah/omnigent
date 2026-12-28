"""When a Forgejo sign-in ends, and who may hold one, as status and credential broker see it."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from omnigent.db.utils import now_epoch
from omnigent.host.identity import MANAGED_HOST_TOKEN_HEADER
from omnigent.server.forgejo_app import ForgejoTokenSet
from omnigent.stores.credential_store.sqlalchemy_store import CredentialStore
from omnigent.stores.host_store import HostStore
from tests._helpers.credential_key import (
    restore_process_state,  # noqa: F401 — registers the fixture
)
from tests._helpers.deployed_server import OTHER_USER, OWNER, DeployedServer, deployed_server
from tests._helpers.forgejo import FakeForgejo, configure_forgejo_env, serve_forgejo
from tests._helpers.polling import poll_until
from tests.server.routes import test_connections_forgejo as fixtures

pytestmark = pytest.mark.usefixtures("restore_process_state")

forgejo = fixtures.forgejo
server = fixtures.server

_USER_API = "/api/v1/user"
_ENDED = {"error": "unauthorized_client", "error_description": "token was already used"}


@pytest.fixture
def replica(
    server: DeployedServer, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, db_uri: str
) -> Iterator[DeployedServer]:
    """A second server process on the same database, as far as locks are concerned."""
    with deployed_server(monkeypatch, tmp_path / "replica", db_uri) as running:
        yield running


def _status(server: DeployedServer, user_id: str = OWNER) -> tuple[bool, bool]:
    """Whether the user is connected, and whether their sign-in has ended."""
    answer = server.get(fixtures._STATUS, user_id).json()
    return answer["connected"], answer["needs_sign_in"]


def _try_to_connect(server: DeployedServer, forgejo: FakeForgejo, user_id: str = OWNER) -> str:
    approved = forgejo.approve(fixtures._authorize_url(server, user_id))
    return fixtures._callback(server, approved, user_id)


def _assert_still_refreshes(server: DeployedServer, forgejo: FakeForgejo) -> None:
    """The stored refresh token is the newest one. Needs an ``expires_in`` below 300."""
    known = set(forgejo.issued)
    token = fixtures._vended(server.credential("forgejo"))
    assert token not in known
    assert forgejo.accepts(token)


def test_managed_sandbox_gets_no_forgejo_token(
    server: DeployedServer, forgejo: FakeForgejo, db_uri: str
) -> None:
    fixtures._connect(server, forgejo)
    sandbox = "22222222222222222222222222222222"
    HostStore(db_uri).register_managed_host(
        host_id=sandbox,
        name="managed-1",
        user_id=OWNER,
        token="launch-tok",
        provider="modal",
        sandbox_id="sb-1",
        token_expires_at=now_epoch() + 3600,
    )
    answer = httpx.get(
        f"{server.url}/v1/hosts/{sandbox}/credentials/forgejo",
        headers={MANAGED_HOST_TOKEN_HEADER: "launch-tok"},
    )
    assert (answer.status_code, answer.json()) == (404, {"detail": "unknown credential provider"})
    fixtures._vended(server.credential("forgejo"))  # the owner's own host still gets it


def test_connection_to_an_earlier_forgejo_does_not_count(
    server: DeployedServer,
    forgejo: FakeForgejo,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    db_uri: str,
) -> None:
    fixtures._connect(server, forgejo)
    with serve_forgejo(tmp_path / "ca", monkeypatch) as moved:
        configure_forgejo_env(monkeypatch, moved.url)
        with deployed_server(monkeypatch, tmp_path / "moved", db_uri) as after:
            status = after.get(fixtures._STATUS).json()
            assert (status["connected"], status["login"]) == (False, None)
            assert status["host"] == moved.host
            # Not 503, or the host would keep its helper for the old address.
            answer = after.credential("forgejo")
            assert (answer.status_code, answer.json()) == (200, {"connected": False})
            assert moved.received == []
            fixtures._connect(after, moved)
            assert moved.accepts(fixtures._vended(after.credential("forgejo")))


@pytest.mark.parametrize(
    "refusal",
    [
        _ENDED,
        {"error": "unauthorized_client", "error_description": "unable to parse refresh token"},
        {"error": "invalid_grant", "error_description": "grant does not exist"},
    ],
    ids=["used", "expired", "revoked"],
)
def test_refused_refresh_token_asks_for_a_new_sign_in(
    server: DeployedServer, forgejo: FakeForgejo, refusal: dict[str, str]
) -> None:
    forgejo.expires_in = -60
    fixtures._connect(server, forgejo)
    assert _status(server) == (True, False)
    forgejo.refresh_refusal = refusal
    answers = [server.credential("forgejo") for _ in range(2)]
    assert [(a.status_code, a.json()) for a in answers] == [(200, {"connected": False})] * 2
    # The sign-in, a refusal and its confirmation. The second answer needed no request.
    assert len(forgejo.sent_to(fixtures._TOKEN)) == 3
    assert _status(server) == (False, True)

    forgejo.refresh_refusal = None
    forgejo.expires_in = 3600
    fixtures._connect(server, forgejo)
    assert _status(server) == (True, False)
    fixtures._vended(server.credential("forgejo"))


@pytest.mark.parametrize("fault", ["server-error", "client-refused", "no-answer"])
def test_other_refresh_failures_keep_the_connection(
    server: DeployedServer, forgejo: FakeForgejo, fault: str
) -> None:
    forgejo.expires_in = -60
    fixtures._connect(server, forgejo)
    if fault == "server-error":
        forgejo.outages[fixtures._TOKEN] = (502, 1)
    elif fault == "client-refused":  # the operator's client secret is wrong
        forgejo.refresh_refusal = {"error": "invalid_client", "error_description": "bad secret"}
    else:
        forgejo.redirects[fixtures._TOKEN] = "https://localhost:1"
    assert server.credential("forgejo").status_code == 503
    assert _status(server) == (True, False)
    forgejo.refresh_refusal = None
    forgejo.redirects.clear()
    forgejo.expires_in = 60
    _assert_still_refreshes(server, forgejo)


def test_two_servers_refreshing_at_once_keep_the_connection(
    server: DeployedServer, replica: DeployedServer, forgejo: FakeForgejo
) -> None:
    forgejo.expires_in = -60
    fixtures._connect(server, forgejo)
    forgejo.expires_in = 60
    forgejo.refresh_rivals = threading.Barrier(2)
    with ThreadPoolExecutor(2) as pool:
        answers = list(pool.map(lambda each: each.credential("forgejo"), (server, replica)))
    assert all(forgejo.accepts(fixtures._vended(answer)) for answer in answers)
    assert _status(server) == (True, False)
    forgejo.refresh_rivals = None
    _assert_still_refreshes(server, forgejo)


def test_late_refresh_of_one_server_keeps_a_new_sign_in_on_another(
    server: DeployedServer, replica: DeployedServer, forgejo: FakeForgejo
) -> None:
    forgejo.expires_in = 60
    fixtures._connect(server, forgejo)
    forgejo.release_refresh_reply = threading.Event()
    with ThreadPoolExecutor(1) as pool:
        refreshing = pool.submit(server.credential, "forgejo")
        poll_until(lambda: len(forgejo.issued) == 4, timeout_s=10, interval_s=0.02)
        fixtures._connect(replica, forgejo)
        forgejo.release_refresh_reply.set()
        fixtures._vended(refreshing.result())
    _assert_still_refreshes(server, forgejo)


def test_newest_sign_in_to_an_account_wins_without_touching_another_user(
    server: DeployedServer, forgejo: FakeForgejo
) -> None:
    store = server.app.state.forgejo_store
    forgejo.expires_in = -60
    fixtures._connect(server, forgejo)
    before = store.get(OWNER, with_tokens=True)
    forgejo.expires_in = 60
    fixtures._connect(server, forgejo, OTHER_USER)
    assert store.get(OWNER, with_tokens=True) == before
    newest = store.get(OTHER_USER, with_tokens=True)
    assert [newest.access_token, newest.refresh_token] == forgejo.issued[-2:]

    # That sign-in used up the owner's refresh token, which only the owner notices.
    assert server.credential("forgejo").json() == {"connected": False}
    assert _status(server) == (False, True)
    assert _status(server, OTHER_USER) == (True, False)
    assert store.get(OTHER_USER, with_tokens=True) == newest


@pytest.mark.parametrize("second", ["works", "fails"])
def test_refusal_that_is_not_confirmed_keeps_the_connection(
    server: DeployedServer, forgejo: FakeForgejo, second: str
) -> None:
    """Forgejo also says ``invalid_grant`` when its database fails."""
    forgejo.expires_in = -60
    fixtures._connect(server, forgejo)
    forgejo.expires_in = 60
    forgejo.refresh_faults = [(400, {"error": "invalid_grant"})]
    if second == "fails":
        forgejo.refresh_faults.append((502, {}))
        assert server.credential("forgejo").status_code == 503
    _assert_still_refreshes(server, forgejo)
    assert _status(server) == (True, False)


@pytest.mark.parametrize("reason", ["ended", "earlier-forgejo"])
def test_login_that_no_longer_works_can_be_removed(
    server: DeployedServer,
    forgejo: FakeForgejo,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    db_uri: str,
    reason: str,
) -> None:
    fixtures._connect(server, forgejo)
    if reason == "ended":
        store = server.app.state.forgejo_store
        store.end_sign_in(store.get(OWNER, with_tokens=True))
    else:
        configure_forgejo_env(monkeypatch, "https://git.example.com")
    with deployed_server(monkeypatch, tmp_path / "later", db_uri) as later:
        assert _status(later) == (False, True)
        assert _status(later, OTHER_USER) == (False, False)
        removed = later.request("POST", "/v1/connections/forgejo/disconnect")
        assert removed.json() == {"disconnected": True}
        assert _status(later) == (False, False)
    rows = CredentialStore(db_uri, Mock()).list_all(provider="forgejo")
    assert rows == []


@pytest.mark.parametrize("step", ["user-api", "store"])
def test_reconnect_survives_a_short_fault_after_the_code_is_spent(
    server: DeployedServer, forgejo: FakeForgejo, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    forgejo.expires_in = 60
    fixtures._connect(server, forgejo)
    if step == "user-api":
        forgejo.outages[_USER_API] = (502, 1)
    else:
        store = server.app.state.forgejo_store
        upsert, failures = store.upsert, [RuntimeError("database is away")]

        def flaky(*args: object, **kwargs: object) -> object:
            if failures:
                raise failures.pop()
            return upsert(*args, **kwargs)

        monkeypatch.setattr(store, "upsert", flaky)
    assert _try_to_connect(server, forgejo) == fixtures._CONNECTED
    _assert_still_refreshes(server, forgejo)


@pytest.mark.parametrize("step", ["user-api", "store"])
def test_reconnect_that_fails_for_good_says_so(
    server: DeployedServer, forgejo: FakeForgejo, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    forgejo.expires_in = -60
    fixtures._connect(server, forgejo)
    with monkeypatch.context() as broken:
        if step == "user-api":
            forgejo.outages[_USER_API] = (502, 100)
        else:

            def fail(*_args: object, **_kwargs: object) -> None:
                raise RuntimeError("database is away")

            broken.setattr(server.app.state.forgejo_store, "upsert", fail)
        assert _try_to_connect(server, forgejo) == fixtures._FAILED
    # The new sign-in ended the old one, so the next use offers the button again.
    assert server.credential("forgejo").json() == {"connected": False}
    assert _status(server) == (False, True)


def test_tokens_stored_late_undo_a_mark_but_never_replace_newer_ones(
    server: DeployedServer, forgejo: FakeForgejo
) -> None:
    """The server that did renew the tokens can be slower than one that was refused."""
    fixtures._connect(server, forgejo)
    store = server.app.state.forgejo_store
    seen = store.get(OWNER, with_tokens=True)
    assert store.end_sign_in(seen)
    assert _status(server) == (False, True)
    assert store.replace_tokens(seen, ForgejoTokenSet("fj-new", "fj-new-refresh", None))
    assert _status(server) == (True, False)

    assert not store.end_sign_in(seen)
    assert not store.replace_tokens(seen, ForgejoTokenSet("fj-old", "fj-old-refresh", None))
    assert store.get(OWNER, with_tokens=True).access_token == "fj-new"
    store.delete(OWNER)
    assert not store.replace_tokens(seen, ForgejoTokenSet("fj-old", "fj-old-refresh", None))
    assert _status(server) == (False, False)
