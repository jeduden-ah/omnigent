"""A throwaway Forgejo container and the browser of one of its users."""

from __future__ import annotations

import contextlib
import re
import subprocess
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from omnigent.inner.egress.ca import ensure_ca
from omnigent.inner.egress.certs import HostCertCache
from tests._helpers.polling import poll_until

# The release that runs in production, whose token rules the connection relies on.
IMAGE = (
    "codeberg.org/forgejo/forgejo:16.0.3"
    "@sha256:7c4e1db440be7b2ca685b49d0d7864cdd78e92431f531bf7893659def8200fc5"
)
USER = "alice"
_PASSWORD = "throwaway-pass-1"


def _docker(*args: str) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def docker_works() -> bool:
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        return subprocess.run(["docker", "info"], capture_output=True, timeout=30).returncode == 0
    return False


@dataclass
class RealForgejo:
    """A running Forgejo with one user, :data:`USER`."""

    host: str
    ca: Path

    @property
    def url(self) -> str:
        return f"https://{self.host}"

    def api(self, method: str, path: str, token: str | None = None, **kwargs: Any) -> Any:
        """Call the API as the user, with their password unless *token* is given."""
        auth = None if token else (USER, _PASSWORD)
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        url = f"{self.url}/api/v1{path}"
        with httpx.Client(verify=str(self.ca), timeout=30) as client:
            return client.request(method, url, auth=auth, headers=headers, **kwargs)

    def approve(self, authorize_url: str) -> str:
        """Sign in and consent in a browser; return where Forgejo sends it afterwards."""
        with httpx.Client(base_url=self.url, verify=str(self.ca), timeout=30) as browser:
            login = {"user_name": USER, "password": _PASSWORD}
            assert browser.post("/user/login", data=login).status_code == 303
            page = browser.get(authorize_url)
            if page.status_code == 200:  # asked only the first time
                hidden = re.findall(
                    r'<input type="hidden" name="([^"]+)" value="([^"]*)"', page.text
                )
                consent = {**dict(hidden), "granted": "true"}
                page = browser.post("/login/oauth/grant", data=consent)
            assert page.status_code == 303, page.text[:500]
            back = urlsplit(page.headers["location"])
        return f"{back.path}?{back.query}"


@contextlib.contextmanager
def run_forgejo(directory: Path, *, token_lifetime_s: int = 3600) -> Iterator[RealForgejo]:
    """Run :data:`IMAGE` on a free loopback port, and remove it with its data afterwards."""
    ca, ca_key = ensure_ca(cache_dir=directory)
    cert, key = HostCertCache(ca, ca_key)._get_or_create("localhost")
    settings = {
        "server__PROTOCOL": "https",
        "server__CERT_FILE": "/tls/cert.pem",
        "server__KEY_FILE": "/tls/key.pem",
        "server__OFFLINE_MODE": "true",
        "security__INSTALL_LOCK": "true",
        "database__DB_TYPE": "sqlite3",
        "service__DISABLE_REGISTRATION": "true",
        "oauth2__ACCESS_TOKEN_EXPIRATION_TIME": str(token_lifetime_s),
    }
    name = f"omnigent-test-forgejo-{uuid.uuid4().hex[:12]}"
    environment = [f"--env=FORGEJO__{key}={value}" for key, value in settings.items()]
    tls = directory / "tls"
    tls.mkdir()
    (tls / "cert.pem").write_bytes(cert)
    (tls / "key.pem").write_bytes(key)
    (tls / "key.pem").chmod(0o644)  # read by the container's own user
    try:
        _docker(
            *("run", "--detach", "--name", name, "--publish", "127.0.0.1::3000"),
            *("--volume", f"{tls}:/tls:ro", *environment, IMAGE),
        )
        port = _docker("port", name, "3000").rsplit(":", 1)[1]
        forgejo = RealForgejo(f"localhost:{port}", ca)

        def healthy() -> bool:
            with contextlib.suppress(httpx.HTTPError):
                with httpx.Client(verify=str(ca), timeout=5) as client:
                    return client.get(f"{forgejo.url}/api/healthz").status_code == 200
            return False

        poll_until(healthy, timeout_s=60, interval_s=0.25)
        _docker(
            *("exec", "--user", "git", name, "forgejo", "admin", "user", "create", "--admin"),
            *("--username", USER, "--password", _PASSWORD, "--email", "alice@example.com"),
            "--must-change-password=false",
        )
        yield forgejo
    finally:
        subprocess.run(["docker", "rm", "--force", "--volumes", name], capture_output=True)
