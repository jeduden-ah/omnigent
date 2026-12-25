"""Tests for the credential-store cipher keyed by ``OMNIGENT_CREDENTIAL_ENC_KEY``.

Everything goes through ``build_secret_cipher()`` and the ``SecretCipher`` port, or
through the real SQLAlchemy store, so the tests fix the behavior and leave the
algorithm and the ciphertext format open. ``test_vault_cipher.py`` and
``test_secretbox.py`` cover the KMS and Vault backends.
"""

from __future__ import annotations

import base64
import logging
import string
import traceback
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent.connections.github import GithubConnectionStore
from omnigent.db.utils import get_or_create_engine
from omnigent.server.github_app import GitHubTokenSet
from omnigent.stores.credential_store import (
    CredentialStore,
    KmsSecretCipher,
    SecretCipher,
    build_secret_cipher,
)
from omnigent.stores.credential_store.vault_cipher import VaultSecretCipher
from tests._helpers.credential_key import (
    ENC_KEY_ENV_VAR,
    KEY_BYTES,
    OTHER_KEY_BYTES,
    configure_credential_env,
    encode_key,
    key_fragments_in,
)

CONTEXT = {"workspace_id": "0", "user_id": "alice", "provider": "github", "account_id": "org1"}
DEFAULT_ACCOUNT = {**CONTEXT, "account_id": ""}
SECRET = "test-token-value-0123456789"
KMS_SETTINGS = {"OMNIGENT_CREDENTIAL_KMS_KEY_ID": "alias/omnigent-credentials"}
VAULT_SETTINGS = {"OMNIGENT_CREDENTIAL_VAULT_KEY": "omnigent-cred"}
BASE64_ALPHABET = string.ascii_uppercase + string.ascii_lowercase + string.digits + "+/"


def _build(monkeypatch: pytest.MonkeyPatch, key: bytes = KEY_BYTES) -> SecretCipher:
    configure_credential_env(monkeypatch, **{ENC_KEY_ENV_VAR: encode_key(key)})
    cipher = build_secret_cipher()
    assert cipher is not None, f"{ENC_KEY_ENV_VAR} is set but the credential store is off"
    return cipher


@pytest.fixture
def cipher(monkeypatch: pytest.MonkeyPatch) -> SecretCipher:
    return _build(monkeypatch)


# ── encryption ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "plaintext",
    [SECRET, "", "é漢字🔑", "x" * 4096, "x" * 4097, "é" * 20_000],
    ids=["token", "empty", "unicode", "kms-limit", "above-kms-limit", "large-unicode"],
)
def test_roundtrip(cipher: SecretCipher, plaintext: str) -> None:
    ciphertext = cipher.encrypt(plaintext, context=CONTEXT)
    assert cipher.decrypt(ciphertext, context=CONTEXT) == plaintext


def test_encrypting_twice_gives_different_ciphertexts(monkeypatch: pytest.MonkeyPatch) -> None:
    # Two builds stand for a restart: a nonce that restarts with the process repeats here.
    ciphers = [_build(monkeypatch), _build(monkeypatch)]
    ciphertexts = [c.encrypt(SECRET, context=CONTEXT) for c in ciphers for _ in range(20)]
    assert len(set(ciphertexts)) == len(ciphertexts)
    assert {ciphers[0].decrypt(c, context=CONTEXT) for c in ciphertexts} == {SECRET}


def test_ciphertext_does_not_contain_the_plaintext(cipher: SecretCipher) -> None:
    ciphertext = cipher.encrypt(SECRET, context=CONTEXT)
    assert SECRET not in ciphertext
    # Base64 of the plaintext reads differently at each of three byte offsets.
    for offset in range(3):
        encoded = base64.b64encode(b"\0" * offset + SECRET.encode()).decode("ascii")
        assert encoded[4:-4] not in ciphertext


# ── context binding ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("workspace_id", "1"),
        ("user_id", "bob"),
        ("user_id", "Alice"),
        ("user_id", "alice "),
        ("provider", "databricks"),
        ("account_id", "org2"),
        ("account_id", ""),
    ],
)
def test_changing_one_context_field_makes_the_secret_unreadable(
    cipher: SecretCipher, field: str, value: str
) -> None:
    other = {**CONTEXT, field: value}
    ciphertext = cipher.encrypt(SECRET, context=CONTEXT)
    assert cipher.decrypt(ciphertext, context=CONTEXT) == SECRET
    assert cipher.decrypt(ciphertext, context=other) is None
    # And the other way round, which matters for the empty default account.
    assert cipher.decrypt(cipher.encrypt(SECRET, context=other), context=CONTEXT) is None


def _colliding_contexts() -> list[Any]:
    """Pairs of identities that a naive serialization maps to the same bytes."""

    def identity(user: str, provider: str, account: str = "") -> dict[str, str]:
        return {**CONTEXT, "user_id": user, "provider": provider, "account_id": account}

    pairs = {
        "concatenated": (identity("ab", "c"), identity("a", "bc")),
        "swapped": (identity("a", "b"), identity("b", "a")),
        "empty-dropped": (identity("a", "", "b"), identity("a", "b", "")),
        "json-unescaped": (
            identity('a","provider":"b', "c"),
            identity("a", 'b","provider":"c'),
        ),
        "unicode-normalized": (identity("\u00e9", "c"), identity("e\u0301", "c")),
    }
    separators = {
        "colon": ":",
        "slash": "/",
        "pipe": "|",
        "comma": ",",
        "ampersand": "&",
        "newline": "\n",
        "nul": "\0",
        "unit-separator": "\x1f",
    }
    for name, sep in separators.items():
        pairs[f"values-{name}"] = (identity(f"a{sep}b", "c"), identity("a", f"b{sep}c"))
        # k=v pairs in insertion order, then in sorted-key order.
        pairs[f"pairs-{name}"] = (
            identity(f"a{sep}provider=b", "c"),
            identity("a", f"b{sep}provider=c"),
        )
        pairs[f"sorted-pairs-{name}"] = (
            identity("v", f"p{sep}user_id=u"),
            identity(f"u{sep}user_id=v", "p"),
        )
    return [pytest.param(left, right, id=name) for name, (left, right) in pairs.items()]


@pytest.mark.parametrize(("left", "right"), _colliding_contexts())
def test_ambiguous_contexts_do_not_read_each_other(
    cipher: SecretCipher, left: dict[str, str], right: dict[str, str]
) -> None:
    for own, other in ((left, right), (right, left)):
        ciphertext = cipher.encrypt(SECRET, context=own)
        assert cipher.decrypt(ciphertext, context=own) == SECRET
        assert cipher.decrypt(ciphertext, context=other) is None


def test_empty_account_reads_like_an_absent_one(cipher: SecretCipher) -> None:
    # KMS and Vault drop empty values on both sides; a backend swap keeps that rule.
    absent = {name: value for name, value in CONTEXT.items() if name != "account_id"}
    for written, read in ((DEFAULT_ACCOUNT, absent), (absent, DEFAULT_ACCOUNT)):
        assert cipher.decrypt(cipher.encrypt(SECRET, context=written), context=read) == SECRET


def test_context_field_order_does_not_matter(cipher: SecretCipher) -> None:
    ciphertext = cipher.encrypt(SECRET, context=CONTEXT)
    reordered = dict(reversed(CONTEXT.items()))
    assert cipher.decrypt(ciphertext, context=reordered) == SECRET


# ── unreadable ciphertext ──────────────────────────────────────────────────


def test_tampered_ciphertext_reads_as_reconnect(cipher: SecretCipher) -> None:
    ciphertext = cipher.encrypt(SECRET, context=CONTEXT)
    for position, char in enumerate(ciphertext):
        # Flip the top bit of the six a character carries: the low bits of the
        # last one can be padding, which decodes to the same bytes.
        index = BASE64_ALPHABET.find(char)
        changed = BASE64_ALPHABET[index ^ 32] if index >= 0 else "A"
        tampered = ciphertext[:position] + changed + ciphertext[position + 1 :]
        assert cipher.decrypt(tampered, context=CONTEXT) is None, f"position {position}"


def test_truncated_or_extended_ciphertext_reads_as_reconnect(cipher: SecretCipher) -> None:
    ciphertext = cipher.encrypt(SECRET, context=CONTEXT)
    for length in range(len(ciphertext)):
        assert cipher.decrypt(ciphertext[:length], context=CONTEXT) is None, f"length {length}"
    assert cipher.decrypt(ciphertext + "AAAA", context=CONTEXT) is None


@pytest.mark.parametrize(
    "ciphertext",
    ["", " ", "not valid base64!!", "é漢字", "aGVsbG8=", "A" * 200, "osvault:a2V5:vault:v1:YWJj"],
    ids=["empty", "blank", "not-base64", "non-ascii", "short", "foreign", "vault"],
)
def test_foreign_ciphertext_reads_as_reconnect(cipher: SecretCipher, ciphertext: str) -> None:
    assert cipher.decrypt(ciphertext, context=CONTEXT) is None


def test_ciphertext_from_another_key_reads_as_reconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    ciphertext = _build(monkeypatch, OTHER_KEY_BYTES).encrypt(SECRET, context=CONTEXT)
    assert _build(monkeypatch).decrypt(ciphertext, context=CONTEXT) is None


# ── key configuration ──────────────────────────────────────────────────────


@pytest.mark.parametrize("settings", [{}, {ENC_KEY_ENV_VAR: ""}, {ENC_KEY_ENV_VAR: " \t\n"}])
def test_unset_or_blank_key_keeps_the_store_off(
    monkeypatch: pytest.MonkeyPatch, settings: dict[str, str]
) -> None:
    configure_credential_env(monkeypatch, **settings)
    assert build_secret_cipher() is None


def test_surrounding_whitespace_in_the_key_is_ignored(
    monkeypatch: pytest.MonkeyPatch, cipher: SecretCipher
) -> None:
    ciphertext = cipher.encrypt(SECRET, context=CONTEXT)
    monkeypatch.setenv(ENC_KEY_ENV_VAR, f"  {encode_key(KEY_BYTES)}\n")
    padded = build_secret_cipher()
    assert padded is not None
    assert padded.decrypt(ciphertext, context=CONTEXT) == SECRET


@pytest.mark.parametrize(
    "key",
    [
        pytest.param("#q7Zk!w2Xv$9Rt&hL4*m", id="not-base64"),
        pytest.param(encode_key(KEY_BYTES)[:-1] + "é", id="non-ascii"),
        pytest.param(encode_key(KEY_BYTES).rstrip("="), id="padding-missing"),
        pytest.param(encode_key(KEY_BYTES)[:20] + "\n" + encode_key(KEY_BYTES)[20:], id="wrapped"),
        # A lenient decoder skips "-" and "_" and would build a different key.
        pytest.param(base64.urlsafe_b64encode(KEY_BYTES).decode("ascii"), id="urlsafe"),
        # 16 and 24 bytes are valid AES keys, so the library alone accepts them.
        pytest.param(encode_key(KEY_BYTES[:16]), id="16-bytes"),
        pytest.param(encode_key(KEY_BYTES[:24]), id="24-bytes"),
        pytest.param(encode_key(KEY_BYTES[:31]), id="31-bytes"),
        pytest.param(encode_key(KEY_BYTES + b"x"), id="33-bytes"),
        pytest.param(encode_key(KEY_BYTES * 2), id="64-bytes"),
        # ``openssl rand -hex 32`` output is valid base64 for 48 bytes.
        pytest.param(KEY_BYTES.hex(), id="hex"),
    ],
)
def test_invalid_key_raises_without_showing_it(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, key: str
) -> None:
    configure_credential_env(monkeypatch, **{ENC_KEY_ENV_VAR: key})
    with (
        caplog.at_level(logging.DEBUG),
        pytest.raises(ValueError, match=ENC_KEY_ENV_VAR) as raised,
    ):
        build_secret_cipher()
    # The Docker entrypoint logs the whole traceback, chained exceptions included.
    shown = "".join(traceback.format_exception(raised.value)) + repr(raised.value) + caplog.text
    assert key_fragments_in(shown, key) == []


def test_cipher_repr_does_not_show_the_key(cipher: SecretCipher) -> None:
    shown = repr(cipher) + str(cipher)
    assert key_fragments_in(shown, encode_key(KEY_BYTES)) == []
    assert repr(KEY_BYTES) not in shown
    assert KEY_BYTES.hex() not in shown


# ── backend selection ──────────────────────────────────────────────────────


def test_local_selector_uses_the_env_key(
    monkeypatch: pytest.MonkeyPatch, cipher: SecretCipher
) -> None:
    ciphertext = cipher.encrypt(SECRET, context=CONTEXT)
    monkeypatch.setenv("OMNIGENT_CREDENTIAL_CIPHER", "local")
    # The selector settles it even when another backend has a key as well.
    for name, value in KMS_SETTINGS.items():
        monkeypatch.setenv(name, value)
    selected = build_secret_cipher()
    assert selected is not None
    assert selected.decrypt(ciphertext, context=CONTEXT) == SECRET


@pytest.mark.parametrize("settings", [{}, {ENC_KEY_ENV_VAR: "  "}], ids=["unset", "blank"])
def test_local_selector_without_a_key_raises(
    monkeypatch: pytest.MonkeyPatch, settings: dict[str, str]
) -> None:
    configure_credential_env(monkeypatch, OMNIGENT_CREDENTIAL_CIPHER="local", **settings)
    with pytest.raises(ValueError, match="key is unset"):
        build_secret_cipher()


@pytest.mark.parametrize(
    "others",
    [KMS_SETTINGS, VAULT_SETTINGS, {**KMS_SETTINGS, **VAULT_SETTINGS}],
    ids=["kms", "vault", "kms-and-vault"],
)
def test_env_key_with_another_backend_needs_a_selector(
    monkeypatch: pytest.MonkeyPatch, others: dict[str, str]
) -> None:
    configure_credential_env(monkeypatch, **{ENC_KEY_ENV_VAR: encode_key(KEY_BYTES)}, **others)
    with pytest.raises(ValueError, match=r"multiple credential backends.*local"):
        build_secret_cipher()


@pytest.mark.parametrize("env_key", [encode_key(KEY_BYTES), "malformed"], ids=["valid", "bad"])
@pytest.mark.parametrize(
    ("selector", "settings", "expected"),
    [("kms", KMS_SETTINGS, KmsSecretCipher), ("vault", VAULT_SETTINGS, VaultSecretCipher)],
    ids=["kms", "vault"],
)
def test_selecting_kms_or_vault_ignores_the_env_key(
    monkeypatch: pytest.MonkeyPatch,
    selector: str,
    settings: dict[str, str],
    expected: type,
    env_key: str,
) -> None:
    configure_credential_env(
        monkeypatch,
        OMNIGENT_CREDENTIAL_CIPHER=selector,
        **{ENC_KEY_ENV_VAR: env_key},
        **settings,
    )
    assert isinstance(build_secret_cipher(), expected)


# ── the real store ─────────────────────────────────────────────────────────


def _tokens(access_token: str) -> GitHubTokenSet:
    return GitHubTokenSet(
        access_token=access_token,
        refresh_token=f"{access_token}-refresh",
        expires_at=1000,
        refresh_token_expires_at=2000,
        scopes="repo",
    )


def test_github_login_survives_a_restart_and_is_unreadable_at_rest(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    large_token = SECRET + "x" * 5000
    store = GithubConnectionStore(db_uri, _build(monkeypatch))
    store.upsert("alice", github_login="alice", github_user_id=7, tokens=_tokens(SECRET))
    store.update_tokens("alice", _tokens(large_token))

    with get_or_create_engine(db_uri).connect() as connection:
        rows = connection.execute(sa.text("SELECT * FROM connections")).all()
    assert len(rows) == 1
    assert SECRET not in repr(rows)

    # A new process builds its own cipher from the same environment.
    restarted = GithubConnectionStore(db_uri, _build(monkeypatch))
    login = restarted.get("alice", with_tokens=True)
    assert login is not None
    assert (login.access_token, login.refresh_token) == (large_token, f"{large_token}-refresh")


def test_changed_key_asks_for_a_reconnect_which_then_works(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    GithubConnectionStore(db_uri, _build(monkeypatch, OTHER_KEY_BYTES)).upsert(
        "alice", github_login="alice", github_user_id=7, tokens=_tokens("before")
    )
    store = GithubConnectionStore(db_uri, _build(monkeypatch))
    stale = store.get("alice", with_tokens=True)
    assert stale is not None
    assert (stale.github_login, stale.access_token) == ("alice", None)

    store.upsert("alice", github_login="alice", github_user_id=7, tokens=_tokens("after"))
    fresh = store.get("alice", with_tokens=True)
    assert fresh is not None
    assert fresh.access_token == "after"


def test_secret_copied_to_another_row_is_unreadable(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Someone who can write the database must not get Alice's token served as Bob's.
    store = CredentialStore(db_uri, _build(monkeypatch))
    store.upsert("alice", "github", secret={"access_token": SECRET}, metadata={})
    store.upsert("bob", "github", secret={"access_token": "bob-token"}, metadata={})
    with get_or_create_engine(db_uri).begin() as connection:
        stolen = connection.execute(
            sa.text("SELECT secret_enc FROM connections WHERE user_id = 'alice'")
        ).scalar_one()
        connection.execute(
            sa.text("UPDATE connections SET secret_enc = :stolen WHERE user_id = 'bob'"),
            {"stolen": stolen},
        )
    alice = store.get("alice", "github", with_secret=True)
    bob = store.get("bob", "github", with_secret=True)
    assert alice is not None and alice.secret == {"access_token": SECRET}
    assert bob is not None and bob.secret is None
