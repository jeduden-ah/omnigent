"""``server_secrets_withheld`` when several blocks are open at once, also across threads."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Iterator
from contextlib import nullcontext

import pytest

from omnigent.runner import identity
from omnigent.runner.identity import (
    SERVER_SECRET_ENV_VARS,
    drop_server_secrets,
    server_environment,
    server_secrets_withheld,
    withhold_server_secrets,
)
from tests._helpers.credential_key import ENC_KEY_ENV_VAR, KEY_BYTES, configure_credential_env
from tests._helpers.credential_key import encode_key as _encode_key

KEY = _encode_key(KEY_BYTES)
TIMEOUT_S = 20


@pytest.fixture(autouse=True)
def _key_in_environment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    configure_credential_env(monkeypatch, **{ENC_KEY_ENV_VAR: KEY})
    yield
    drop_server_secrets()


def _in_environ() -> bool:
    return ENC_KEY_ENV_VAR in os.environ


def _usable() -> bool:
    return server_environment().get(ENC_KEY_ENV_VAR) == KEY


class _Block:
    """A block in its own thread, which stays open until :meth:`close`."""

    def __init__(self) -> None:
        self._opened = threading.Event()
        self._release = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        assert self._opened.wait(TIMEOUT_S)

    def _run(self) -> None:
        with server_secrets_withheld():
            self._opened.set()
            self._release.wait(TIMEOUT_S)

    def close(self) -> None:
        self._release.set()
        self._thread.join(TIMEOUT_S)
        assert not self._thread.is_alive()


@pytest.mark.parametrize("closes_first", ["older", "newer"])
def test_the_key_returns_only_when_the_last_overlapping_block_closes(closes_first: str) -> None:
    older, newer = _Block(), _Block()
    first, last = (older, newer) if closes_first == "older" else (newer, older)

    first.close()
    assert not _in_environ(), "the key came back while another block was open"
    assert _usable()

    last.close()
    assert os.environ.get(ENC_KEY_ENV_VAR) == KEY


def test_nested_blocks() -> None:
    with server_secrets_withheld():
        with server_secrets_withheld():
            assert not _in_environ()
        assert not _in_environ()
        assert _usable()
    assert os.environ.get(ENC_KEY_ENV_VAR) == KEY


def test_dropping_is_final_inside_overlapping_blocks() -> None:
    older, newer = _Block(), _Block()
    drop_server_secrets()
    assert not _usable()
    older.close()
    newer.close()
    assert not _in_environ()
    assert not _usable()


@pytest.mark.parametrize("when", ["before", "inside"])
def test_withholding_for_the_process_outlasts_every_block(when: str) -> None:
    if when == "before":
        withhold_server_secrets()
    block = _Block()
    if when == "inside":
        withhold_server_secrets()
    block.close()
    assert not _in_environ()
    assert _usable()


def test_a_block_can_be_opened_again() -> None:
    for _ in range(2):
        with server_secrets_withheld():
            assert not _in_environ()
        assert os.environ.get(ENC_KEY_ENV_VAR) == KEY


def test_other_threads_are_not_blocked_while_a_block_is_open() -> None:
    seen: list[bool] = []

    def other() -> None:
        with server_secrets_withheld():
            seen.append(_usable())

    with server_secrets_withheld():
        thread = threading.Thread(target=other, daemon=True)
        thread.start()
        thread.join(TIMEOUT_S)
        assert seen == [True], "a lock is held while the block runs"


class _HookedEnviron(dict[str, str]):
    """An environment that runs a hook at one point of removing the key."""

    before_removal: Callable[[], None] | None = None
    after_removal: Callable[[], None] | None = None

    def __contains__(self, name: object) -> bool:
        found = super().__contains__(name)
        if name == ENC_KEY_ENV_VAR and found and self.before_removal is not None:
            self.before_removal()
        return found

    def pop(self, name: str, *default: str | None) -> str | None:  # type: ignore[override]
        value = super().pop(name, *default)
        if name == ENC_KEY_ENV_VAR and self.after_removal is not None:
            self.after_removal()
        return value


def test_a_name_that_disappears_between_check_and_removal(monkeypatch: pytest.MonkeyPatch) -> None:
    environ = _HookedEnviron(os.environ)
    environ.before_removal = lambda: environ.__delitem__(ENC_KEY_ENV_VAR)
    monkeypatch.setattr(os, "environ", environ)
    with server_secrets_withheld():
        pass


def test_a_reader_never_misses_the_key_while_it_is_being_moved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    environ = _HookedEnviron(os.environ)
    monkeypatch.setattr(os, "environ", environ)
    seen: list[bool] = []
    readers: list[threading.Thread] = []

    def read_in_another_thread() -> None:
        reader = threading.Thread(target=lambda: seen.append(_usable()), daemon=True)
        readers.append(reader)
        reader.start()
        # It either answers now or has to wait until the key has been moved.
        reader.join(0.5)

    environ.after_removal = read_in_another_thread
    with server_secrets_withheld():
        environ.after_removal = None
        for reader in readers:
            reader.join(TIMEOUT_S)
    assert seen == [True]


# ── variables the operator names for the server's own use ────────────────

_KEY_NAMES = sorted(name for name in SERVER_SECRET_ENV_VARS if name.endswith("_ENC_KEY"))
_REUSABLE = sorted(SERVER_SECRET_ENV_VARS - set(_KEY_NAMES))


class _CaseInsensitive(dict[str, str]):
    """``os.environ`` as Windows has it: names are stored in capitals and found in any case."""

    def get(self, name: str, default: str | None = None) -> str | None:
        return super().get(name.upper(), default)


@pytest.mark.parametrize("spelling", [str.upper, str.lower])
@pytest.mark.parametrize("name", _REUSABLE)
def test_a_withheld_client_secret_can_be_named_for_reuse(
    name: str, spelling: Callable[[str], str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(name, "shared-value")
    with server_secrets_withheld():
        assert identity.operator_named_value(spelling(name)) == "shared-value"
    assert identity.operator_named_value(name) == "shared-value"


def test_other_variables_are_looked_up_as_the_platform_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(identity.os, "environ", _CaseInsensitive(SOME_TOKEN="value"))
    assert identity.operator_named_value("some_token") == "value"
    assert identity.operator_named_value("MISSING_TOKEN") is None


@pytest.mark.parametrize("withheld", [False, True])
@pytest.mark.parametrize("spelling", [str.upper, str.lower])
@pytest.mark.parametrize("name", _KEY_NAMES)
def test_the_encryption_key_cannot_be_named_for_reuse(
    name: str, spelling: Callable[[str], str], withheld: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(name, KEY)
    with (
        server_secrets_withheld() if withheld else nullcontext(),
        pytest.raises(ValueError, match=spelling(name)) as refused,
    ):
        identity.operator_named_value(spelling(name))
    assert KEY not in str(refused.value)
