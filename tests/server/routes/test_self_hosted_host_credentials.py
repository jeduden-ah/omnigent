"""Which self-hosted hosts, logins and providers the credential endpoint serves."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from omnigent.db.utils import now_epoch
from omnigent.host.frames import HostHelloFrame, encode_host_frame
from omnigent.host.identity import MANAGED_HOST_TOKEN_HEADER
from omnigent.server.github_app import GitHubTokenSet
from omnigent.server.oidc import mint_session_cookie
from omnigent.server.routes.device_auth import LOGIN_GRANT_CLIENT_ID, mint_delegated_token
from omnigent.server.routes.host_credentials import create_host_credentials_router
from omnigent.stores.host_store import Host, HostStore
from tests._helpers.polling import poll_until
from tests.server.routes import test_host_credentials as fixtures

signed_in_server = fixtures.signed_in_server

_OWNER = fixtures._OWNER
_SELF_HOSTED = fixtures._SELF_HOSTED
_LAUNCH_TOKEN = {MANAGED_HOST_TOKEN_HEADER: "launch-tok"}


def _login(user_id: str = _OWNER) -> dict[str, str]:
    """The bearer `omnigent login` stores, unlike the one a runner is given."""
    token = mint_session_cookie(user_id, fixtures._COOKIE_SECRET, 8, "oidc")
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def opted_in_server(signed_in_server: fixtures._SignedInServer) -> fixtures._SignedInServer:
    signed_in_server.hosts.upsert_on_connect(
        _SELF_HOSTED, "workstation", _OWNER, git_credentials_opt_in=True
    )
    return signed_in_server


def _assert_refused_like_unknown_host(server: fixtures._SignedInServer, headers: dict) -> None:
    refused = server.credential(_SELF_HOSTED, headers)
    unknown = server.credential(fixtures._UNKNOWN, _login())
    assert (refused.status_code, refused.json()) == (404, unknown.json())
    assert refused.json() == {"detail": "host not found"}


def test_opted_in_host_gets_its_owners_credential(
    opted_in_server: fixtures._SignedInServer,
) -> None:
    renewed = opted_in_server.redeem_grant(LOGIN_GRANT_CLIENT_ID)
    for headers in (_login(), {"Authorization": f"Bearer {renewed}"}):
        resp = opted_in_server.credential(_SELF_HOSTED, headers)
        assert resp.status_code == 200, resp.text
        assert resp.headers["cache-control"] == "no-store"
        assert resp.json()["token"] == "ghu_owner"


def test_host_that_did_not_opt_in_is_refused(signed_in_server: fixtures._SignedInServer) -> None:
    signed_in_server.hosts.delete_host(_SELF_HOSTED)
    signed_in_server.hosts.upsert_on_connect(_SELF_HOSTED, "workstation", _OWNER)
    _assert_refused_like_unknown_host(signed_in_server, _login())


def test_opt_in_ends_when_the_host_reconnects_without_it(
    opted_in_server: fixtures._SignedInServer,
) -> None:
    opted_in_server.hosts.upsert_on_connect(_SELF_HOSTED, "workstation", _OWNER)
    _assert_refused_like_unknown_host(opted_in_server, _login())


@pytest.mark.parametrize("rotated", [False, True])
def test_host_store_keeps_the_opt_in_with_the_host(db_uri: str, rotated: bool) -> None:
    hosts = HostStore(db_uri)
    if rotated:  # the same machine came back with a new host id
        hosts.upsert_on_connect(fixtures._UNKNOWN, "workstation", _OWNER)
    hosts.upsert_on_connect(_SELF_HOSTED, "workstation", _OWNER, git_credentials_opt_in=True)
    host = HostStore(db_uri).get_host(_SELF_HOSTED)
    assert host is not None
    assert host.git_credentials_opt_in is True


def test_reowned_host_carries_its_own_opt_in(db_uri: str) -> None:
    hosts = HostStore(db_uri)
    hosts.upsert_on_connect(_SELF_HOSTED, "workstation", _OWNER, git_credentials_opt_in=True)
    hosts.upsert_on_connect(_SELF_HOSTED, "workstation", "other", allow_host_id_reown=True)
    host = hosts.get_host(_SELF_HOSTED)
    assert host is not None
    assert host.git_credentials_opt_in is False


@pytest.mark.parametrize("opt_in", [True, False])
def test_opt_in_travels_from_the_hello_to_the_endpoint(
    signed_in_server: fixtures._SignedInServer, opt_in: bool
) -> None:
    hello = HostHelloFrame(
        version="test",
        frame_protocol_version=1,
        name="laptop",
        git_credentials_opt_in=opt_in,
    )

    def registered() -> Host | None:
        host = signed_in_server.hosts.get_host(_SELF_HOSTED)
        return host if host is not None and host.name == "laptop" else None

    tunnel = f"/v1/hosts/{_SELF_HOSTED}/tunnel"
    with signed_in_server.client.websocket_connect(tunnel, headers=_login()) as ws:
        ws.send_text(encode_host_frame(hello))
        poll_until(lambda: registered() is not None, timeout_s=15, interval_s=0.05)
    status = signed_in_server.credential(_SELF_HOSTED, _login()).status_code
    assert status == (200 if opt_in else 404)


def test_runner_token_is_refused(opted_in_server: fixtures._SignedInServer) -> None:
    runner = opted_in_server.auth.mint_runner_token(_OWNER, 3600)
    headers = {"Authorization": f"Bearer {runner}"}
    # It is the owner's token everywhere else, so only this route's rule refuses it.
    assert opted_in_server.client.get("/v1/hosts", headers=headers).status_code == 200
    _assert_refused_like_unknown_host(opted_in_server, headers)


@pytest.mark.parametrize("bearer", ["other-user", "device", "client-credentials"])
def test_opted_in_host_still_refuses_other_bearers(
    opted_in_server: fixtures._SignedInServer, bearer: str
) -> None:
    if bearer == "other-user":
        headers = _login(fixtures._OTHER_USER)
    elif bearer == "device":
        token = opted_in_server.redeem_grant("third-party")
        headers = {"Authorization": f"Bearer {token}"}
    else:
        token = mint_delegated_token(
            _OWNER,
            fixtures._COOKIE_SECRET,
            600,
            "oidc",
            grant_id=None,
            client_id="machine",
            jti="jti-1",
        )
        headers = {"Authorization": f"Bearer {token}"}
    _assert_refused_like_unknown_host(opted_in_server, headers)


def test_opted_in_host_still_ignores_a_browser_cookie(
    opted_in_server: fixtures._SignedInServer,
) -> None:
    bearer = _login()["Authorization"].removeprefix("Bearer ")
    cookie = {"Cookie": f"{opted_in_server.auth.session_cookie_name}={bearer}"}
    assert opted_in_server.client.get("/v1/hosts", headers=cookie).status_code == 200
    assert opted_in_server.credential(_SELF_HOSTED, cookie).status_code == 401


def test_login_gets_no_credential_of_a_provider_without_self_hosted_support(
    opted_in_server: fixtures._SignedInServer,
) -> None:
    app = FastAPI()
    router = create_host_credentials_router(opted_in_server.hosts, opted_in_server.auth)
    app.include_router(router, prefix="/v1")
    connection = SimpleNamespace(
        access_token="dapi", workspace_host="h.example.com", token_expires_at=None
    )
    app.state.databricks_store = SimpleNamespace(get=lambda *a, **k: connection)
    client = TestClient(app)
    managed = client.get(
        f"/v1/hosts/{fixtures._MANAGED}/credentials/databricks", headers=_LAUNCH_TOKEN
    )
    assert managed.json()["token"] == "dapi"
    refused = client.get(f"/v1/hosts/{_SELF_HOSTED}/credentials/databricks", headers=_login())
    assert refused.status_code == 404
    assert "dapi" not in refused.text


@pytest.mark.parametrize("fault", ["expired", "store-error"])
def test_linked_owner_without_a_usable_token_is_not_reported_as_disconnected(
    opted_in_server: fixtures._SignedInServer, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    store = opted_in_server.client.app.state.github_store  # type: ignore[attr-defined]
    if fault == "expired":  # and there is no refresh token to renew it with
        expired = GitHubTokenSet("ghu_old", None, now_epoch() - 60, None, "repo")
        store.upsert(_OWNER, github_login="alice", github_user_id=0, tokens=expired)
    else:

        def broken(*args: object, **kwargs: object) -> None:
            raise RuntimeError("database is down")

        monkeypatch.setattr(store, "get", broken)
    assert opted_in_server.credential(_SELF_HOSTED, _login()).status_code == 503
    # A managed sandbox keeps the answer it falls back on today.
    managed = opted_in_server.credential(fixtures._MANAGED, _LAUNCH_TOKEN)
    assert (managed.status_code, managed.json()) == (200, {"connected": False})


def test_owner_who_never_linked_is_reported_as_disconnected(
    opted_in_server: fixtures._SignedInServer,
) -> None:
    store = opted_in_server.client.app.state.github_store  # type: ignore[attr-defined]
    store.delete(_OWNER)
    resp = opted_in_server.credential(_SELF_HOSTED, _login())
    assert (resp.status_code, resp.json()) == (200, {"connected": False})
