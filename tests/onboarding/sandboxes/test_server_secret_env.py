"""No sandbox launcher may copy the server's own secrets into a sandbox.

An operator lists server environment variables to inject, in ``sandbox.<provider>.env``
or ``OMNIGENT_<PROVIDER>_SANDBOX_ENV``. The tests cover every registered provider, so a
new launcher that does not filter those names fails here.
"""

from __future__ import annotations

import importlib.util
import inspect
import json
import logging
import sys
from collections.abc import Callable
from types import ModuleType
from typing import Any

import click
import httpx
import pytest

from omnigent.onboarding.sandboxes.base import without_server_secrets
from omnigent.onboarding.sandboxes.registry import _builtin_contribution, _load_object
from omnigent.runner.identity import SERVER_SECRET_ENV_VARS, server_secrets_withheld
from tests._helpers.credential_key import KEY_BYTES, encode_key

KEY = encode_key(KEY_BYTES)
SAFE = "MY_PLAIN_SETTING"

# These two refuse every name that looks like a credential, which stops the launch.
REFUSING = {"kubernetes", "agent_sandbox"}


def _launcher_classes() -> dict[str, type[Any]]:
    """Every built-in launcher whose module ships in this repository."""
    return {
        name: _load_object(provider.launcher_class)
        for name, provider in _builtin_contribution().providers.items()
        if importlib.util.find_spec(provider.launcher_class.split(":")[0]) is not None
    }


LAUNCHERS = _launcher_classes()


def _takes_env(launcher: type[Any]) -> bool:
    return any(
        "env" in inspect.signature(base.__init__).parameters
        for base in launcher.__mro__
        if "__init__" in vars(base) and base is not object
    )


def _passthrough_variable(launcher: type[Any]) -> str | None:
    """Return the ``OMNIGENT_<PROVIDER>_SANDBOX_ENV`` name, if the provider has one."""
    for base in launcher.__mro__:
        name = getattr(sys.modules[base.__module__], "SANDBOX_ENV_PASSTHROUGH_ENV_VAR", None)
        if name is not None:
            return name
    return None


WITH_ENV = sorted(name for name, launcher in LAUNCHERS.items() if _takes_env(launcher))
CASES = [(name, "config") for name in WITH_ENV] + [
    (name, "variable") for name in WITH_ENV if _passthrough_variable(LAUNCHERS[name])
]


def _gensee_environment(names: list[str]) -> dict[str, str]:
    """Return the environment Gensee sends to its controller, its only way in."""
    sent: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("sandbox-secrets:put"):
            sent.append(json.loads(json.loads(request.content)["token"])["environment"])
        return httpx.Response(500, json={"error": {"message": "stop here"}})

    launcher = LAUNCHERS["gensee"](
        env=names,
        endpoint="https://sandbox.example.com/control",
        retry_timeout_s=0,
        _transport=httpx.MockTransport(handler),
    )
    with pytest.raises(click.ClickException):
        launcher.start_host(
            _load_object("omnigent.onboarding.sandboxes.gensee:_sandbox_id")("allocation-1"),
            token="synthetic-host-token",
            host_id="host",
            host_name="name",
            server_url="https://example.com",
        )
    (environment,) = sent
    return environment


def _injected(provider: str, source: str, names: list[str], patch: pytest.MonkeyPatch) -> Any:
    """Return what *provider* would inject when *names* are configured through *source*."""
    launcher = LAUNCHERS[provider]
    if provider == "gensee":
        return _gensee_environment(names)
    if source == "config":
        resolved = launcher(env=names)._resolve_sandbox_env()
    else:
        variable = _passthrough_variable(launcher)
        assert variable is not None
        patch.setenv(variable, ",".join(names))
        resolved = launcher()._resolve_sandbox_env()
    if isinstance(resolved, dict):
        return resolved
    return dict(
        (item["name"], item["value"]) if isinstance(item, dict) else item for item in resolved
    )


def test_every_launcher_that_injects_env_is_covered() -> None:
    """Guard: the cases above are not empty, and nobody injects env without ``env=``."""
    assert len(WITH_ENV) >= 12
    for name in LAUNCHERS.keys() - set(WITH_ENV):
        assert _passthrough_variable(LAUNCHERS[name]) is None
        assert not hasattr(LAUNCHERS[name], "_resolve_sandbox_env")


@pytest.mark.parametrize("secret", sorted(SERVER_SECRET_ENV_VARS))
@pytest.mark.parametrize(("provider", "source"), CASES)
def test_launcher_does_not_inject_the_servers_key(
    provider: str,
    source: str,
    secret: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("GENSEE_CONTROLLER_API_TOKEN", "synthetic")
    # This launcher imports its optional SDK when it is constructed.
    monkeypatch.setitem(sys.modules, "cwsandbox", ModuleType("cwsandbox"))
    monkeypatch.setenv(SAFE, "plain")
    monkeypatch.setenv(secret, KEY)

    if provider in REFUSING:
        with pytest.raises(click.ClickException, match=secret) as refused:
            _injected(provider, source, [SAFE, secret], monkeypatch)
        assert KEY not in str(refused.value)
        assert _injected(provider, source, [SAFE], monkeypatch) == {SAFE: "plain"}
        return

    with caplog.at_level(logging.WARNING):
        assert _injected(provider, source, [SAFE, secret], monkeypatch) == {SAFE: "plain"}
    warnings = [r.getMessage() for r in caplog.records if secret in r.getMessage()]
    assert warnings, "the operator is not told that the name was ignored"
    assert KEY not in caplog.text


@pytest.mark.parametrize("spelling", [str.upper, str.lower, str.title])
@pytest.mark.parametrize("secret", sorted(SERVER_SECRET_ENV_VARS))
@pytest.mark.parametrize("provider", sorted(REFUSING))
def test_refusal_does_not_suggest_a_secret_that_every_sandbox_receives(
    provider: str,
    secret: str,
    spelling: Callable[[str], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    name = spelling(secret)
    with pytest.raises(click.ClickException) as refused:
        _injected(provider, "config", [name], monkeypatch)
    message = str(refused.value)
    assert name in message
    assert "only the server may have it" in message
    assert "secret_name" not in message
    assert "envFrom" not in message

    # Guard: other credentials still get that advice.
    with pytest.raises(click.ClickException, match="secret_name"):
        _injected(provider, "config", ["SOME_API_KEY"], monkeypatch)


@pytest.mark.parametrize("spelling", [str.upper, str.lower, str.title])
@pytest.mark.parametrize("secret", sorted(SERVER_SECRET_ENV_VARS))
def test_names_are_compared_without_case(secret: str, spelling: Callable[[str], str]) -> None:
    """Windows finds a variable under any spelling of its name."""
    names = [SAFE, spelling(secret), SAFE.lower()]
    assert without_server_secrets(names) == [SAFE, SAFE.lower()]


@pytest.mark.parametrize("name", sorted(SERVER_SECRET_ENV_VARS))
def test_the_servers_own_logins_can_reuse_a_client_secret_but_not_the_key(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The operator names a variable for these, and no sandbox receives its value."""
    monkeypatch.setenv(name, KEY)
    readers = (
        LAUNCHERS["gensee"](api_token_env=name)._api_token,
        lambda: LAUNCHERS["boxlite"]()._resolve_env_name(name),
    )
    with server_secrets_withheld():
        for read in readers:
            if not name.endswith("_ENC_KEY"):
                assert read() == KEY
                continue
            with pytest.raises(click.ClickException, match=name) as refused:
                read()
            assert KEY not in str(refused.value)
