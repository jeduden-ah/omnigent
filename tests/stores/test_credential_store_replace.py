"""``CredentialStore.replace_secret`` writes only over the secret the caller read.

The database decides the race, so this runs on each one the store tests run on.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor

from omnigent.stores.credential_store.sqlalchemy_store import CredentialStore

_USER = "alice@example.com"
_PROVIDER = "forgejo"
_OLD = {"refresh_token": "old"}


class _Cipher:
    """A readable stand-in that holds writers until all of *rivals* have read the row."""

    rivals: threading.Barrier | None = None

    def encrypt(self, plaintext: str, *, context: Mapping[str, str]) -> str:
        if self.rivals is not None:
            self.rivals.wait(timeout=10)
        return json.dumps([dict(context), plaintext])

    def decrypt(self, ciphertext: str, *, context: Mapping[str, str]) -> str | None:
        stored_context, plaintext = json.loads(ciphertext)
        return plaintext if stored_context == dict(context) else None


def _stored(db_uri: str) -> tuple[CredentialStore, _Cipher]:
    cipher = _Cipher()
    store = CredentialStore(db_uri, cipher)
    store.upsert(_USER, _PROVIDER, secret=_OLD, metadata={"by": "sign-in"})
    return store, cipher


def _replace(store: CredentialStore, token: str, expected: dict[str, str] = _OLD) -> bool:
    return store.replace_secret(
        _USER,
        _PROVIDER,
        expected=expected,
        secret={"refresh_token": token},
        metadata={"by": token},
    )


def _current(store: CredentialStore) -> tuple[object, object]:
    row = store.get(_USER, _PROVIDER, with_secret=True)
    assert row is not None
    assert row.secret is not None
    return row.secret["refresh_token"], row.metadata["by"]


def test_replaces_the_expected_secret(db_uri: str) -> None:
    store, _ = _stored(db_uri)
    store.upsert("bob@example.com", _PROVIDER, secret=_OLD, metadata={"by": "sign-in"})
    assert _replace(store, "new")
    assert _current(store) == ("new", "new")
    other = store.get("bob@example.com", _PROVIDER, with_secret=True)
    assert other is not None
    assert (other.secret, other.metadata) == (_OLD, {"by": "sign-in"})


def test_metadata_alone_keeps_the_secret(db_uri: str) -> None:
    store, _ = _stored(db_uri)
    assert store.replace_secret(_USER, _PROVIDER, expected=_OLD, metadata={"by": "mark"})
    assert _current(store) == ("old", "mark")


def test_leaves_another_secret_alone(db_uri: str) -> None:
    store, _ = _stored(db_uri)
    assert not _replace(store, "new", expected={"refresh_token": "older"})
    assert _current(store) == ("old", "sign-in")


def test_does_not_bring_back_a_removed_row(db_uri: str) -> None:
    store, _ = _stored(db_uri)
    store.delete(_USER, _PROVIDER)
    assert not _replace(store, "new")
    assert store.get(_USER, _PROVIDER) is None


def test_one_of_two_concurrent_swaps_wins(db_uri: str) -> None:
    store, cipher = _stored(db_uri)
    cipher.rivals = threading.Barrier(2)
    tokens = ["first", "second"]
    with ThreadPoolExecutor(2) as pool:
        won = list(pool.map(lambda token: _replace(store, token), tokens))
    assert sorted(won) == [False, True]
    winner = tokens[won.index(True)]
    assert _current(store) == (winner, winner)
