"""Tests for the host-facing, provider-generic credential endpoint."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from omnigent.connections.github import GithubConnectionStore
from omnigent.db.utils import now_epoch
from omnigent.host.identity import MANAGED_HOST_TOKEN_HEADER
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.device_grant_store import DeviceGrantStore
from omnigent.server.github_app import GitHubTokenSet
from omnigent.server.oidc import OIDCConfig, mint_session_cookie
from omnigent.server.routes.device_auth import (
    LOGIN_GRANT_CLIENT_ID,
    hash_secret,
    mint_delegated_token,
)
from omnigent.server.routes.host_credentials import create_host_credentials_router
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.github_app_fixtures import make_config
from tests.server.test_accounts import _build_accounts_app


class SecretBox:  # test double for the KMS SecretCipher: key- and context-bound
    def __init__(self, key: str) -> None:
        self._key = key

    def encrypt(self, plaintext: str, *, context) -> str:
        import base64
        import json

        return base64.b64encode(
            json.dumps({"k": self._key, "c": dict(context), "p": plaintext}).encode()
        ).decode("ascii")

    def decrypt(self, ciphertext: str, *, context):
        import base64
        import json

        try:
            d = json.loads(base64.b64decode(ciphertext.encode("ascii")))
        except ValueError:
            return None
        return d["p"] if d["k"] == self._key and d["c"] == dict(context) else None


@dataclass
class _Managed:
    user_id: str


class _FakeHostStore:
    """Resolves a single (host_id, token) pair to an owner."""

    def __init__(self, host_id: str, token: str, owner: str) -> None:
        self._host_id, self._token, self._owner = host_id, token, owner

    def resolve_launch_token(self, host_id: str, token: str) -> _Managed | None:
        if host_id == self._host_id and token == self._token:
            return _Managed(self._owner)
        return None


class _BoomStore:
    """A connection store whose reads raise — to prove the route degrades."""

    def get(self, *args, **kwargs):
        raise RuntimeError("db down")


def _app(host_store: _FakeHostStore, *, github_store) -> TestClient:
    app = FastAPI()
    # The generic route reads app.state.<provider>_{store,client}, populated by
    # the connection-provider wiring in create_app.
    app.state.github_store = github_store
    app.state.github_client = None
    app.include_router(create_host_credentials_router(host_store), prefix="/v1")  # type: ignore[arg-type]
    return TestClient(app)


_HDR = {MANAGED_HOST_TOKEN_HEADER: "launch-tok"}


def test_returns_github_credential_for_valid_host_token(db_uri: str) -> None:
    hs = _FakeHostStore("host1", "launch-tok", "alice@example.com")
    store = GithubConnectionStore(db_uri, SecretBox("enc-secret"))
    store.upsert(
        "alice@example.com",
        github_login="octocat",
        github_user_id=42,
        tokens=GitHubTokenSet("ghu_live", "ghr_x", None, None, "repo"),
    )
    tc = _app(hs, github_store=store)
    resp = tc.get("/v1/hosts/host1/credentials/github", headers=_HDR)
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"
    assert resp.json() == {
        "connected": True,
        "owner": "alice@example.com",
        "username": "x-access-token",
        "token": "ghu_live",
        "login": "octocat",
    }


def test_unauthenticated_without_or_with_bad_token(db_uri: str) -> None:
    hs = _FakeHostStore("host1", "launch-tok", "alice@example.com")
    store = GithubConnectionStore(db_uri, SecretBox("enc-secret"))
    tc = _app(hs, github_store=store)
    assert tc.get("/v1/hosts/host1/credentials/github").status_code == 401
    bad = tc.get("/v1/hosts/host1/credentials/github", headers={MANAGED_HOST_TOKEN_HEADER: "nope"})
    assert bad.status_code == 401
    # Right token but wrong host id → also fails closed.
    assert tc.get("/v1/hosts/other/credentials/github", headers=_HDR).status_code == 401


def test_connected_false_when_owner_has_no_github(db_uri: str) -> None:
    hs = _FakeHostStore("host1", "launch-tok", "alice@example.com")
    store = GithubConnectionStore(db_uri, SecretBox("enc-secret"))  # no upsert
    tc = _app(hs, github_store=store)
    resp = tc.get("/v1/hosts/host1/credentials/github", headers=_HDR)
    assert resp.status_code == 200
    assert resp.json() == {"connected": False}


def test_unknown_provider_is_404_but_only_after_auth(db_uri: str) -> None:
    hs = _FakeHostStore("host1", "launch-tok", "alice@example.com")
    store = GithubConnectionStore(db_uri, SecretBox("enc-secret"))
    tc = _app(hs, github_store=store)
    # Authenticated, but no resolver/store registered for 'gitlab'.
    assert tc.get("/v1/hosts/host1/credentials/gitlab", headers=_HDR).status_code == 404
    # Unauthenticated stays 401 even for an unknown provider — auth is checked
    # first, so the endpoint reveals nothing about which providers exist.
    assert tc.get("/v1/hosts/host1/credentials/gitlab").status_code == 401


def test_resolver_fault_degrades_to_connected_false() -> None:
    hs = _FakeHostStore("host1", "launch-tok", "alice@example.com")
    tc = _app(hs, github_store=_BoomStore())
    resp = tc.get("/v1/hosts/host1/credentials/github", headers=_HDR)
    assert resp.status_code == 200
    assert resp.json() == {"connected": False}


_OWNER = "alice@example.com"
_OTHER_USER = "bob@example.com"
_SELF_HOSTED = "11111111111111111111111111111111"
_MANAGED = "22222222222222222222222222222222"
_UNKNOWN = "33333333333333333333333333333333"
_COOKIE_SECRET = b"s" * 32


@dataclass
class _SignedInServer:
    """The real app with sign-in on, one self-hosted and one managed host of _OWNER."""

    client: TestClient
    auth: UnifiedAuthProvider
    hosts: HostStore
    grants: DeviceGrantStore

    def redeem_grant(self, client_id: str) -> str:
        """Exchange a stored grant of _OWNER for an access token, as its client does."""
        refresh_token = f"refresh-{client_id}"
        self.grants.create_redeemed_grant(
            f"grant-{client_id}",
            user_id=_OWNER,
            client_id=client_id,
            refresh_token_hash=hash_secret(refresh_token, _COOKIE_SECRET),
            created_at=now_epoch(),
        )
        response = self.client.post(
            "/oauth/token", data={"grant_type": "refresh_token", "refresh_token": refresh_token}
        )
        assert response.status_code == 200, response.text
        return response.json()["access_token"]

    def login(self, user_id: str) -> str:
        return mint_session_cookie(user_id, _COOKIE_SECRET, 8, "oidc")

    def bearer(self, user_id: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.login(user_id)}"}

    def cookie(self, user_id: str) -> dict[str, str]:
        return {"Cookie": f"{self.auth.session_cookie_name}={self.login(user_id)}"}

    def credential(self, host_id: str, headers: dict[str, str] | None = None) -> httpx.Response:
        return self.client.get(f"/v1/hosts/{host_id}/credentials/github", headers=headers)


@pytest.fixture
def signed_in_server(db_uri: str, tmp_path: Path) -> _SignedInServer:
    auth = UnifiedAuthProvider(
        source="oidc",
        oidc_config=OIDCConfig(
            issuer="https://idp.example.com",
            client_id="cid",
            client_secret="",
            redirect_uri="https://omnigent.example.com/auth/callback",
            cookie_secret=_COOKIE_SECRET,
            scopes="openid email",
            session_ttl_hours=8,
            logout_redirect_uri=None,
            allowed_domains=None,
            provider_type="oidc",
            authorization_endpoint="https://idp.example.com/authorize",
            token_endpoint="https://idp.example.com/token",
            jwks_uri="https://idp.example.com/jwks",
            userinfo_endpoint=None,
            allow_invites=False,
        ),
    )
    hosts = HostStore(db_uri)
    hosts.upsert_on_connect(_SELF_HOSTED, "workstation", _OWNER, git_credentials_opt_in=True)
    hosts.register_managed_host(
        host_id=_MANAGED,
        name="managed-1",
        user_id=_OWNER,
        token="launch-tok",
        provider="modal",
        sandbox_id="sb-1",
        token_expires_at=now_epoch() + 3600,
    )
    connections = GithubConnectionStore(db_uri, SecretBox("enc-secret"))
    for index, (user_id, token) in enumerate(((_OWNER, "ghu_owner"), (_OTHER_USER, "ghu_other"))):
        connections.upsert(
            user_id,
            github_login=user_id.split("@")[0],
            github_user_id=index,
            tokens=GitHubTokenSet(token, "ghr_x", None, None, "repo"),
        )
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        host_store=hosts,
        permission_store=SqlAlchemyPermissionStore(db_uri),
        auth_provider=auth,
        github_config=make_config(),
        github_store=connections,
    )
    return _SignedInServer(TestClient(app), auth, hosts, DeviceGrantStore(db_uri))


def _assert_same_refusal(actual: httpx.Response, expected: httpx.Response) -> None:
    assert actual.status_code >= 400
    assert (actual.status_code, actual.json()) == (expected.status_code, expected.json())


def test_self_hosted_host_owner_login_gets_the_owner_credential(
    signed_in_server: _SignedInServer,
) -> None:
    resp = signed_in_server.credential(_SELF_HOSTED, signed_in_server.bearer(_OWNER))
    assert resp.status_code == 200, resp.text
    assert resp.headers.get("cache-control") == "no-store"
    assert resp.json() == {
        "connected": True,
        "owner": _OWNER,
        "username": "x-access-token",
        "token": "ghu_owner",
        "login": "alice",
    }


def test_self_hosted_host_refuses_another_user_like_an_unknown_host(
    signed_in_server: _SignedInServer,
) -> None:
    # Identical answers, so a signed-in user cannot probe which host ids exist.
    other = signed_in_server.bearer(_OTHER_USER)
    _assert_same_refusal(
        signed_in_server.credential(_SELF_HOSTED, other),
        signed_in_server.credential(_UNKNOWN, other),
    )


def test_self_hosted_host_without_credentials_is_401(signed_in_server: _SignedInServer) -> None:
    assert signed_in_server.credential(_SELF_HOSTED).status_code == 401
    bad = signed_in_server.credential(_SELF_HOSTED, {"Authorization": "Bearer not-a-login"})
    assert bad.status_code == 401


def test_deleted_self_hosted_host_is_refused(signed_in_server: _SignedInServer) -> None:
    signed_in_server.hosts.delete_host(_SELF_HOSTED)
    owner = signed_in_server.bearer(_OWNER)
    _assert_same_refusal(
        signed_in_server.credential(_SELF_HOSTED, owner),
        signed_in_server.credential(_UNKNOWN, owner),
    )


def test_managed_host_needs_its_launch_token_not_the_owner_login(
    signed_in_server: _SignedInServer,
) -> None:
    owner = signed_in_server.bearer(_OWNER)
    assert signed_in_server.credential(_MANAGED, _HDR).json()["token"] == "ghu_owner"
    assert signed_in_server.credential(_MANAGED, owner).status_code >= 400
    # Revoking the launch token must not turn the host into a self-hosted one.
    signed_in_server.hosts.revoke_launch_token(_MANAGED)
    assert signed_in_server.credential(_MANAGED, _HDR).status_code == 401
    assert signed_in_server.credential(_MANAGED, owner).status_code >= 400


def test_browser_session_cookie_does_not_get_a_credential(
    signed_in_server: _SignedInServer,
) -> None:
    cookie = signed_in_server.cookie(_OWNER)
    # The cookie is a valid login elsewhere, and get_user_id prefers it to a bearer.
    assert signed_in_server.client.get("/v1/hosts", headers=cookie).status_code == 200
    assert signed_in_server.credential(_SELF_HOSTED, cookie).status_code == 401
    bad_bearer = {**cookie, "Authorization": "Bearer not-a-login"}
    assert signed_in_server.credential(_SELF_HOSTED, bad_bearer).status_code == 401


def test_renewed_omnigent_login_gets_the_owner_credential(
    signed_in_server: _SignedInServer,
) -> None:
    # An unattended host renews its login from the grant `omnigent login` stored.
    renewed = signed_in_server.redeem_grant(LOGIN_GRANT_CLIENT_ID)
    resp = signed_in_server.credential(_SELF_HOSTED, {"Authorization": f"Bearer {renewed}"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["token"] == "ghu_owner"


@pytest.mark.parametrize("grant", ["device", "client-credentials"])
def test_scoped_token_is_refused_like_an_unknown_host(
    signed_in_server: _SignedInServer, grant: str
) -> None:
    owner = signed_in_server.bearer(_OWNER)
    assert signed_in_server.credential(_SELF_HOSTED, owner).status_code == 200
    if grant == "device":
        token = signed_in_server.redeem_grant("third-party")
    else:
        token = mint_delegated_token(
            _OWNER, _COOKIE_SECRET, 600, "oidc", grant_id=None, client_id="machine", jti="jti-1"
        )
    scoped = {"Authorization": f"Bearer {token}"}
    # The token is good for the other host routes, so only this route's rule refuses it.
    assert signed_in_server.client.get("/v1/hosts", headers=scoped).status_code == 200
    _assert_same_refusal(
        signed_in_server.credential(_SELF_HOSTED, scoped),
        signed_in_server.credential(_UNKNOWN, owner),
    )


@pytest.fixture
def accounts_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """The accounts-mode app, whose middleware resolves the user before any route runs."""
    app = _build_accounts_app(tmp_path, monkeypatch, init_admin_password="admin-pw-12345")
    client = next(app)
    try:
        db_url = f"sqlite:///{tmp_path}/test.db"
        HostStore(db_url).upsert_on_connect(
            _SELF_HOSTED, "workstation", "admin", git_credentials_opt_in=True
        )
        connections = GithubConnectionStore(db_url, SecretBox("enc-secret"))
        connections.upsert(
            "admin",
            github_login="octocat",
            github_user_id=1,
            tokens=GitHubTokenSet("ghu_admin", "ghr_x", None, None, "repo"),
        )
        client.app.state.github_store = connections  # type: ignore[attr-defined]
        yield client
    finally:
        app.close()


def test_accounts_mode_takes_the_bearer_login_and_not_the_cookie(
    accounts_client: TestClient,
) -> None:
    path = f"/v1/hosts/{_SELF_HOSTED}/credentials/github"
    login = accounts_client.post(
        "/auth/login", json={"username": "admin", "password": "admin-pw-12345"}
    )
    cookies = dict(accounts_client.cookies)
    accounts_client.cookies.clear()
    bearer = {"Authorization": f"Bearer {login.json()['token']}"}
    resp = accounts_client.get(path, headers=bearer)
    assert resp.status_code == 200, resp.text
    assert resp.json()["token"] == "ghu_admin"

    accounts_client.cookies.update(cookies)
    assert accounts_client.get("/v1/hosts").status_code == 200
    assert accounts_client.get(path).status_code == 401
    bad_bearer = {"Authorization": "Bearer not-a-login"}
    assert accounts_client.get(path, headers=bad_bearer).status_code == 401


@pytest.mark.parametrize("identity_source", ["proxy-header", "single-user"])
def test_bearer_that_omnigent_never_verified_gets_no_credential(
    db_uri: str, identity_source: str
) -> None:
    """Without sign-in the identity comes from elsewhere, so any bearer would pass."""
    single_user = identity_source == "single-user"
    owner = "local" if single_user else _OWNER
    auth = UnifiedAuthProvider(source="header", local_single_user=single_user)
    hosts = HostStore(db_uri)
    hosts.upsert_on_connect(_SELF_HOSTED, "workstation", owner)
    connections = GithubConnectionStore(db_uri, SecretBox("enc-secret"))
    connections.upsert(
        owner,
        github_login="alice",
        github_user_id=1,
        tokens=GitHubTokenSet("ghu_owner", "ghr_x", None, None, "repo"),
    )
    app = FastAPI()
    app.include_router(create_host_credentials_router(hosts, auth), prefix="/v1")
    app.state.github_store = connections
    headers = {"Authorization": "Bearer made-up"}
    if not single_user:
        headers["X-Forwarded-Email"] = owner
    resp = TestClient(app).get(f"/v1/hosts/{_SELF_HOSTED}/credentials/github", headers=headers)
    assert resp.status_code == 401


@pytest.mark.parametrize("host_id", [_SELF_HOSTED, _MANAGED, "no-such-host"])
def test_refused_login_does_not_look_like_a_disconnected_owner(
    signed_in_server: _SignedInServer, host_id: str
) -> None:
    """A host removes its git helper on "unknown credential provider", so a refusal must differ."""
    resp = signed_in_server.credential(host_id, signed_in_server.bearer(_OTHER_USER))
    assert resp.status_code == 404
    assert "unknown credential provider" not in resp.text, resp.text
