"""A runner's token acts for its owner but must not turn into the owner's own login."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from omnigent.db.account_authority import account_authority_scope
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.oidc import mint_session_token
from tests.server import test_device_auth, test_oidc_invites

oidc_invite_client = test_oidc_invites.oidc_invite_client

_PASSWORD = "admin-pw-12345"
_ORIGIN = {"Origin": "http://localhost:8000"}


class _Accounts:
    def __init__(self, client: TestClient, db_url: str) -> None:
        self.client = client
        self.store = SqlAlchemyAccountStore(db_url)

    def token(self, *, runner: bool) -> str:
        """The admin's own login, or the token a runner of theirs is given."""
        if not runner:
            login = {"username": "admin", "password": _PASSWORD}
            token = self.client.post("/auth/login", json=login).json()["token"]
            self.client.cookies.clear()
            return token
        auth = self.client.app.state.mcp_registry_auth  # type: ignore[attr-defined]
        assert isinstance(auth, UnifiedAuthProvider)
        account = self.store.get_user("admin")
        assert account is not None
        with account_authority_scope("admin", account.account_generation):
            token = auth.mint_runner_token("admin", 600)
        assert token is not None
        return token

    def send(self, method: str, path: str, token: str, carrier: str, **kwargs) -> httpx.Response:
        headers = dict(kwargs.pop("headers", {}))
        if carrier == "bearer":
            headers["Authorization"] = f"Bearer {token}"
        else:
            headers["Cookie"] = f"ap_session={token}"
        return self.client.request(method, path, headers=headers, follow_redirects=False, **kwargs)


@pytest.fixture
def accounts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Accounts]:
    app = test_device_auth._build_accounts_app(tmp_path, monkeypatch)
    try:
        yield _Accounts(next(app), f"sqlite:///{tmp_path}/test.db")
    finally:
        app.close()


_LOGIN_ROUTES = [
    ("/auth/magic", None),
    ("/auth/invite", {"is_admin": True}),
    ("/auth/users/admin/reset", None),
    ("/auth/users/me/password", {"old_password": _PASSWORD, "new_password": "other-pw-12345"}),
]


@pytest.mark.parametrize("carrier", ["bearer", "cookie"])
@pytest.mark.parametrize(("path", "body"), _LOGIN_ROUTES)
def test_accounts_route_that_issues_a_login_refuses_a_runner_token(
    accounts: _Accounts, path: str, body: dict | None, carrier: str
) -> None:
    runner = accounts.token(runner=True)
    # The token is otherwise good for everything its owner may do.
    assert accounts.send("GET", "/v1/hosts", runner, carrier).status_code == 200
    before = accounts.store.get_password_hash("admin")
    refused = accounts.send("POST", path, runner, carrier, json=body)
    assert refused.status_code == 403, refused.text
    assert "set-cookie" not in refused.headers
    assert set(refused.json()) == {"detail"}
    assert accounts.store.get_password_hash("admin") == before

    own = accounts.send("POST", path, accounts.token(runner=False), carrier, json=body)
    assert own.status_code in (200, 204), own.text


def test_runner_token_cannot_approve_a_device_login(accounts: _Accounts) -> None:
    def approve_with_runner_token() -> tuple[str, httpx.Response]:
        # Minted after the flow started, as the approval requires of a login.
        started = accounts.client.post("/oauth/device/authorize", json={"client_id": "x"}).json()
        token = accounts.token(runner=True)
        accounts.send(
            "POST",
            "/oauth/device/approve",
            token,
            "cookie",
            data={"user_code": started["user_code"]},
            headers=_ORIGIN,
        )
        grant = "urn:ietf:params:oauth:grant-type:device_code"
        form = {"grant_type": grant, "device_code": started["device_code"]}
        return started["user_code"], accounts.client.post("/oauth/token", data=form)

    code, polled = approve_with_runner_token()
    assert polled.json()["error"] == "authorization_pending"
    page = accounts.send(
        "GET", f"/oauth/device?user_code={code}", accounts.token(runner=True), "cookie"
    )
    assert page.status_code == 302  # to the login page

    # A login from before the flow started is refused too, so start this one first.
    started = accounts.client.post("/oauth/device/authorize", json={"client_id": "x"}).json()
    own = accounts.token(runner=False)
    approved = accounts.send(
        "POST",
        "/oauth/device/approve",
        own,
        "cookie",
        data={"user_code": started["user_code"]},
        headers=_ORIGIN,
    )
    assert "Connected" in approved.text


def test_oidc_invite_refuses_a_runner_token(oidc_invite_client) -> None:
    client, admin_jwt, _ = oidc_invite_client
    config = test_oidc_invites._oidc_config(allow_invites=True, allowed_domains=frozenset())
    secret = config.cookie_secret
    runner = mint_session_token("admin@example.com", secret, 600, "oidc", for_runner=True)
    headers = {"Authorization": f"Bearer {runner}"}
    assert client.get("/auth/users", headers=headers).status_code == 200
    assert client.post("/auth/invite", headers=headers).status_code == 403
    own = {"Authorization": f"Bearer {admin_jwt}"}
    assert client.post("/auth/invite", headers=own).status_code == 200
