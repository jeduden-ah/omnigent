"""The Forgejo connection of a deployed server, against a stand-in Forgejo over HTTPS."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest

from tests._helpers.credential_key import (
    configure_github_app_env,
    restore_process_state,  # noqa: F401 — registers the fixture
)
from tests._helpers.deployed_server import OTHER_USER, OWNER, DeployedServer, deployed_server
from tests._helpers.forgejo import (
    APPLICATION,
    CLIENT_PASS,
    REDIRECT_URI,
    FakeForgejo,
    configure_forgejo_env,
    serve_forgejo,
)
from tests._helpers.polling import poll_until

pytestmark = pytest.mark.usefixtures("restore_process_state")

_CONNECT = "/v1/connections/forgejo/connect?return_to=/settings/integrations"
_STATUS = "/v1/connections/forgejo/status"
_TOKEN = "/login/oauth/access_token"
_CONNECTED = "/settings/integrations?forgejo=connected"
_FAILED = "/settings/integrations?forgejo=error"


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


def _authorize_url(server: DeployedServer, user_id: str = OWNER) -> str:
    response = server.get(_CONNECT, user_id)
    assert response.status_code == 302, f"connect answered {response.status_code}"
    return response.headers["location"]


def _callback(server: DeployedServer, path: str, user_id: str = OWNER) -> str:
    response = server.get(path, user_id)
    assert response.status_code == 302, response.text
    return response.headers["location"]


def _connect(server: DeployedServer, forgejo: FakeForgejo, user_id: str = OWNER) -> None:
    approved = forgejo.approve(_authorize_url(server, user_id))
    assert _callback(server, approved, user_id) == _CONNECTED


def _vended(response: httpx.Response) -> str:
    assert response.status_code == 200, response.text
    return response.json()["token"]


def _state_claims(state: str) -> str:
    payload = state.split(".")[1]
    return base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)).decode()


def test_connect_asks_forgejo_for_a_code_with_pkce_and_limited_scopes(
    server: DeployedServer, forgejo: FakeForgejo
) -> None:
    url = urlsplit(_authorize_url(server))
    query = dict(parse_qsl(url.query))
    assert f"{url.scheme}://{url.netloc}{url.path}" == f"{forgejo.url}/login/oauth/authorize"
    assert query["client_id"] == APPLICATION["client_id"]
    assert query["redirect_uri"] == REDIRECT_URI
    assert query["code_challenge_method"] == "S256"
    # Without a scope that Forgejo knows, the token could do everything the user can.
    assert query["scope"] == "read:user write:repository write:issue"


def test_connecting_reports_the_account_and_disconnecting_forgets_it(
    server: DeployedServer, forgejo: FakeForgejo
) -> None:
    before = server.get(_STATUS)
    assert before.status_code == 200, before.text
    assert {"enabled": True, "connected": False, "host": forgejo.host, "login": None}.items() <= (
        before.json().items()
    )

    _connect(server, forgejo)

    after = server.get(_STATUS)
    assert after.json()["connected"] is True
    assert (after.json()["host"], after.json()["login"]) == (forgejo.host, forgejo.login)
    assert forgejo.issued
    assert not [token for token in forgejo.issued if token in after.text]
    assert server.get(_STATUS, OTHER_USER).json()["connected"] is False
    # Logins can be renamed and reused, so later features must compare the number.
    assert server.app.state.forgejo_store.get(OWNER).forgejo_user_id == forgejo.user_id

    disconnected = server.request("POST", "/v1/connections/forgejo/disconnect")
    assert disconnected.json() == {"disconnected": True}
    assert server.get(_STATUS).json()["connected"] is False
    assert server.credential("forgejo").json() == {"connected": False}


def test_pkce_verifier_reaches_only_the_token_endpoint(
    server: DeployedServer, forgejo: FakeForgejo
) -> None:
    authorize_url = _authorize_url(server)
    query = dict(parse_qsl(urlsplit(authorize_url).query))
    assert _callback(server, forgejo.approve(authorize_url)) == _CONNECTED

    (exchange,) = forgejo.sent_to(_TOKEN)
    verifier = exchange.form["code_verifier"]
    digest = hashlib.sha256(verifier.encode()).digest()
    assert query["code_challenge"] == base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    assert verifier not in authorize_url
    assert verifier not in _state_claims(query["state"])


def test_code_from_another_sign_in_is_refused(
    server: DeployedServer, forgejo: FakeForgejo
) -> None:
    first, second = (forgejo.approve(_authorize_url(server)) for _ in range(2))
    code_of = [dict(parse_qsl(urlsplit(path).query))["code"] for path in (first, second)]
    assert _callback(server, first.replace(code_of[0], code_of[1])) == _FAILED
    assert server.get(_STATUS).json()["connected"] is False
    _connect(server, forgejo)


@pytest.mark.parametrize("attack", ["other-user", "tampered-state", "no-state"])
def test_callback_needs_the_state_signed_for_this_user(
    server: DeployedServer, forgejo: FakeForgejo, attack: str
) -> None:
    approved = forgejo.approve(_authorize_url(server))
    user_id, path = OWNER, approved
    if attack == "other-user":
        user_id = OTHER_USER
    elif attack == "tampered-state":
        head, state = approved.split("&state=")
        header, _, signature = state.split(".")
        claims = json.loads(_state_claims(state)) | {"sub": OTHER_USER}
        forged = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
        user_id, path = OTHER_USER, f"{head}&state={header}.{forged}.{signature}"
    else:
        path = approved.split("&state=")[0]

    assert _callback(server, path, user_id).endswith("?forgejo=error")
    assert forgejo.sent_to(_TOKEN) == []
    assert server.get(_STATUS, user_id).json()["connected"] is False
    # The untouched callback still works, so only the attack was refused.
    assert _callback(server, approved) == _CONNECTED


@pytest.mark.parametrize("path", [_TOKEN, "/api/v1/user"])
def test_redirect_to_another_host_gets_no_credentials(
    server: DeployedServer,
    forgejo: FakeForgejo,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    path: str,
) -> None:
    _connect(server, forgejo)
    server.request("POST", "/v1/connections/forgejo/disconnect")
    with serve_forgejo(tmp_path / "ca", monkeypatch) as other:
        forgejo.redirects[path] = other.url
        assert _callback(server, forgejo.approve(_authorize_url(server))) == _FAILED
        assert other.received == []
    assert server.get(_STATUS).json()["connected"] is False


def test_sign_in_and_refresh_log_no_credentials(
    server: DeployedServer, forgejo: FakeForgejo, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    forgejo.expires_in = 60
    _connect(server, forgejo)
    _vended(server.credential("forgejo"))
    refused = forgejo.approve(_authorize_url(server)).replace("code=", "code=x")
    assert _callback(server, refused) == _FAILED
    secrets = [*forgejo.issued, CLIENT_PASS]
    secrets += [request.form["code_verifier"] for request in forgejo.sent_to(_TOKEN)[:1]]
    assert len(secrets) == 6
    assert "forgejo" in caplog.text
    assert not [secret for secret in secrets if secret in caplog.text]


def test_broker_gives_the_owner_the_token_and_names_its_host(
    server: DeployedServer, forgejo: FakeForgejo
) -> None:
    assert server.credential("forgejo").json() == {"connected": False}
    _connect(server, forgejo)
    response = server.credential("forgejo")
    assert response.headers["cache-control"] == "no-store"
    answer = response.json()
    assert forgejo.accepts(answer.pop("token"))
    assert answer.pop("username")
    assert answer == {
        "connected": True,
        "owner": OWNER,
        "login": forgejo.login,
        "host": forgejo.host,
    }
    assert server.credential("forgejo", OTHER_USER).status_code == 404


def test_expired_token_is_refreshed_once_and_stored(
    server: DeployedServer, forgejo: FakeForgejo
) -> None:
    forgejo.expires_in = 60
    _connect(server, forgejo)
    first = forgejo.issued[0]
    forgejo.expires_in = 3600
    renewed = _vended(server.credential("forgejo"))
    assert renewed != first
    assert forgejo.accepts(renewed)
    assert _vended(server.credential("forgejo")) == renewed
    grants = [request.form["grant_type"] for request in forgejo.sent_to(_TOKEN)]
    assert grants == ["authorization_code", "refresh_token"]


def test_two_refreshes_at_once_keep_the_connection(
    server: DeployedServer, forgejo: FakeForgejo
) -> None:
    forgejo.expires_in = -60
    _connect(server, forgejo)
    forgejo.expires_in = 60  # usable, and refreshed again by the next request
    forgejo.refresh_rivals = threading.Barrier(2)
    with ThreadPoolExecutor(2) as pool:
        answers = list(pool.map(lambda _: server.credential("forgejo"), range(2)))
    assert all(forgejo.accepts(_vended(answer)) for answer in answers)

    # The stored refresh token must be the newest one, or this and all later ones fail.
    forgejo.refresh_rivals = None
    known = set(forgejo.issued)
    assert _vended(server.credential("forgejo")) not in known


def test_connecting_again_during_a_refresh_keeps_the_new_sign_in(
    server: DeployedServer, forgejo: FakeForgejo
) -> None:
    forgejo.expires_in = 60
    _connect(server, forgejo)
    forgejo.release_refresh_reply = threading.Event()
    with ThreadPoolExecutor(1) as pool:
        refreshing = pool.submit(server.credential, "forgejo")
        poll_until(lambda: len(forgejo.issued) == 4, timeout_s=10, interval_s=0.02)
        _connect(server, forgejo)  # ends the refresh token whose reply is still under way
        forgejo.release_refresh_reply.set()
        _vended(refreshing.result())
    known = set(forgejo.issued)
    assert _vended(server.credential("forgejo")) not in known


@pytest.mark.parametrize("github", [False, True])
def test_forgejo_is_offered_only_when_it_is_configured(
    forgejo: FakeForgejo,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    db_uri: str,
    github: bool,
) -> None:
    others = ["github"] if github else []
    if github:
        configure_github_app_env(monkeypatch)
    with deployed_server(monkeypatch, tmp_path / "without", db_uri) as without:
        assert without.enabled_connections() == others
        assert without.get(_STATUS).status_code == 404
    configure_forgejo_env(monkeypatch, forgejo.url)
    with deployed_server(monkeypatch, tmp_path / "with", db_uri) as configured:
        assert sorted(configured.enabled_connections()) == ["forgejo", *others]


@pytest.mark.parametrize(
    "url",
    [
        "http://git.example.com",
        "https://user:hunter2@git.example.com",
        "https://git.example.com/forgejo",
        "https://git.example.com?x=1",
        "https://git.example.com#x",
        "git.example.com",
    ],
)
def test_url_that_is_not_an_https_origin_disables_forgejo(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    db_uri: str,
    caplog: pytest.LogCaptureFixture,
    url: str,
) -> None:
    configure_forgejo_env(monkeypatch, url)
    with deployed_server(monkeypatch, tmp_path / "server", db_uri) as server:
        assert server.enabled_connections() == []
    assert "OMNIGENT_FORGEJO_URL" in caplog.text
    assert "hunter2" not in caplog.text
