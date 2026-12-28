# Per-user integration credential store

## Motivation

The GitHub App integration needs to persist a per-user OAuth token set and vend
it to managed sandboxes on demand (see the credential broker below). That secret
material must be encrypted at rest, per user, and where the deployment has a key
service, with the master key never sitting in the app process.

Two forces shape the design:

1. **More providers.** Connecting MCP integrations (Datadog, Slack, a hosted
   GitHub MCP, …) needs the same shape: a per-user secret + some non-secret
   metadata, connected once and re-vended to sandboxes. We do not want one
   bespoke table per provider.
2. **Managed key material.** On AWS the master key lives in **AWS KMS**. The server
   uses IAM permissions, and each ciphertext is bound to its row's identity
   through the KMS *encryption context*. Deployments without KMS or Vault can supply
   a [local key](#local-key-backend) instead; the app process then holds the raw key.

Getting the schema generic now is cheap; reshaping a provider-specific table
after users have connected means migrating encrypted rows. Hence this store
lands at the base of the integration stack, with GitHub as its first (and,
today, only) provider.

## Two independent axes

The design deliberately separates two concerns that are easy to conflate:

| Axis | What varies | This design |
| --- | --- | --- |
| **Data model** | "a credential for *any* provider, per user" | one generic table + typed façades per provider |
| **Secret backend** | *where* the key lives and *who* encrypts | a `SecretCipher` port; AWS KMS, Vault Transit and a local key implement it |

Keeping them orthogonal means a new provider is a façade (no schema change) and
a different key backend (GCP/Azure KMS, Vault Transit) is a cipher adapter (no
schema change).

## Data model

One table, `connections`:

| column | type | notes |
| --- | --- | --- |
| `workspace_id` | bigint | tenant partition, part of PK (`0` = default) |
| `user_id` | str(128) | omnigent user, part of PK |
| `provider` | str(64) | e.g. `"github"`, part of PK |
| `account_id` | str(128) | provider account discriminator, part of PK; `""` = the user's single account for that provider |
| `secret_enc` | text | ciphertext, in the backend's own text format, of a JSON blob holding *all* secret material (access token, refresh token, …) |
| `metadata_json` | text | non-secret provider metadata (login, ids, scopes, expiries, …) as JSON |
| `created_at` / `updated_at` | integer | unix epoch seconds (repo convention; `workspace_id` is the lone `bigint`) |

Primary key: `(workspace_id, user_id, provider, account_id)`.

Why a JSON secret blob rather than typed token columns: any provider's secret
shape (single API key, OAuth access+refresh, client-cert, …) fits one encrypted
column, and the ciphertext is opaque to SQL. Non-secret fields that a provider
needs at refresh time (token expiries, granted scopes, the connected login/id)
live in `metadata_json` — queryable enough for our access patterns (we always
load the whole connection) without widening the schema per provider.

The `account_id` column is `""` today (one account per provider per user) but is
in the PK so a future "connect two GitHub orgs" needs no migration.

## `SecretCipher` port

```python
class SecretCipher(Protocol):
    def encrypt(self, plaintext: str, *, context: Mapping[str, str]) -> str: ...
    def decrypt(self, ciphertext: str, *, context: Mapping[str, str]) -> str | None: ...  # None on mismatch
```

`context` is the row's identity (`workspace`/`user`/`provider`/`account`) and is
**required** — every secret is bound to a user; there is no unbound/global-key
path. The store depends on this port, not on a concrete backend, so backends can
be swapped, or GCP/Azure KMS added, without a schema change.

`KmsSecretCipher` is the AWS implementation. A secret up to 4096 serialized bytes
is one `kms:Encrypt` call under the configured key with `context` as the KMS
encryption context, and the returned ciphertext blob is stored base64. A larger
secret, such as an OAuth access and refresh token pair from some providers,
exceeds the `Encrypt` limit and is envelope-encrypted instead:
`kms:GenerateDataKey` (AES-256) under the same master key returns a fresh data
key, the secret is sealed locally with AES-256-GCM using the canonical context
as associated data, and the row stores
`kms-envelope-v1:<b64 encrypted data key>:<b64 nonce>:<b64 ciphertext>`.
`decrypt` recognises the prefix: envelopes are opened with `kms:Decrypt` of the
data key under the same context, and anything else is a direct blob decrypted
as before, so rows written before envelopes existed keep working. The data
key's KMS encryption context carries one extra reserved entry,
`omnigent_kms_purpose=envelope-data-key-v1`, that direct secrets never carry,
so KMS refuses to release a directly encrypted secret of the same row as a data
key and a known stored credential cannot be used to forge an envelope.

Envelope writes are behind the `kms_envelope_writes` feature, off by default.
While it is off a large secret is rejected before any KMS request, exactly as
before envelopes existed. While it is on, each oversized write makes one
`kms:GenerateDataKey` request in place of the `kms:Encrypt` request a small
secret makes, so only deployments that turn it on need that extra permission.
The cipher checks the serving flag on every oversized write. Reads are never
gated. Follow the [reader-first rollout](FEATURE_FLAGS.md#kms-envelope-writes)
before enabling writes, including for OAuth refreshes.

`build_secret_cipher()` is the single seam where a deployment selects the
backend; it reads the **store-level** key (`OMNIGENT_CREDENTIAL_KMS_KEY_ID`: id,
ARN, or `alias/…`; `OMNIGENT_CREDENTIAL_VAULT_KEY`; or `OMNIGENT_CREDENTIAL_ENC_KEY`)
and returns the cipher, or `None` when none is set — the store, and every
integration on it, is then disabled. **There is no silent fallback:** no key
configured means the feature is off, not that the server generates a key of its
own. The local key is used only when the operator sets it.

The key belongs to the **credential store**, not to any one provider: every
provider façade shares the one cipher, so connecting an MCP server or Datadog
account needs no provider-specific key and does not depend on GitHub being
configured. Provider config gates that provider's routes, not the store's
ability to encrypt.

### What the encryption context buys (and what it doesn't)

The *tenancy boundary* is the primary key and the `workspace_id`-scoped queries
— that is what stops user A reading user B's row, and it holds regardless of the
cipher. The KMS encryption context is not an access-control boundary; it is
cryptographic binding. What it buys:

- **The master key never enters the process.** For envelopes, the server holds
  the plaintext data key in memory for one operation. It never caches or stores
  that key in plaintext. Each read requires `kms:Decrypt`.
- **Per-row binding.** A ciphertext can only be decrypted by presenting the same
  `{workspace, user, provider, account}` context, so a blob can't be replayed
  under a different identity, and a leak is scoped to one row.
- **Rotation / revocation / audit** are KMS key-policy operations, not app
  changes: rotate the key (versions, no re-encrypt), disable it to stop all
  decrypts, read every call in CloudTrail. An encryption-context *condition* in
  the key policy can further constrain what the server may decrypt.

Empty-valued context fields (`account_id=""`, the default single account) are
dropped before the KMS call — KMS rejects empty encryption-context values — done
consistently on encrypt and decrypt, so the binding is unchanged and a named
account still yields a distinct context.

`decrypt` returning `None` (not raising) on a ciphertext/context mismatch
(`InvalidCiphertextException` / `IncorrectKeyException`) is load-bearing: a
rotated-away key degrades to "reconnect this integration," never a 500 on the
vend path. Operational failures — access denied, disabled key, throttling —
propagate instead, since telling the user to reconnect wouldn't help and would
hide a misconfiguration.

### Local-key backend

`LocalSecretCipher` is for deployments that run neither KMS nor Vault. The operator
sets `OMNIGENT_CREDENTIAL_ENC_KEY` to 32 random bytes in standard base64 (the output
of `openssl rand -base64 32`), and the server encrypts with AES-256-GCM: a random
96-bit nonce per encryption, and the row identity as associated data. The stored
value is `oslocal:v1:<base64(nonce + ciphertext + tag)>`. Without KMS's 4 KB limit,
only the column size limits a secret.

**A compromised server yields the key.** It sits in the process environment, so
whoever controls the server can copy it and decrypt every stored secret, also later
and elsewhere, from any copy of the database. There is no log of decrypts and no way
to revoke the key short of changing it. With KMS or Vault, such an attacker can only
call `Decrypt` while the server's access lasts.

**Only the server needs it.** `SERVER_SECRET_ENV_VARS` in `omnigent/runner/identity.py`
names the variable, and beside it the client secrets of the GitHub and Forgejo
connections, which are handled the same way. Whoever starts a runner removes it, a host removes it from its own
environment once the local server is running, sandbox launchers do not inject it, and no
passthrough setting can admit it to an agent. These steps clean the environment that
children inherit. They do not hide the key from an unsandboxed agent that runs as the
same user: `/proc/<pid>/environ` on Linux keeps showing the environment a process was
started with, also after the process removed the variable. That applies to the server,
and to any host or CLI process started with the key, including a host on a separate
machine. For a local host installed as a service, the key is also in the service file.

What it still protects against:

- **A stolen database or backup.** It reveals no secret without the key. This holds
  only if the key is stored apart from the database and its backups.
- **Moving a ciphertext between rows.** Someone who can write to the database but
  does not have the key cannot have Alice's token served as Bob's. As with KMS,
  empty values (`account_id=""`) are dropped on both sides, and the identity is
  serialized as sorted-key JSON, so two identities cannot collide.
- **Tampering.** A changed ciphertext does not decrypt.

A malformed key raises when the cipher is built, so the server stops at startup
instead of running with a key nobody intended. The error never contains any part of
the value.

There is one key and **no rotation**. After a key change every stored secret reads as
`None`, so all users look disconnected at once, and each reconnect overwrites a
secret the old key could still read. We accept this so that the backend follows the
port's "unreadable means reconnect" rule. The logged warning names the variable to
check. Restoring the old key recovers every row that has not been overwritten.
Rotation would need a second, decrypt-only key; the `v1` marker leaves room for that.

**Known limitation: a wrong key cannot be told from a damaged row.** The stored value
does not say which key wrote it, so a server started with the wrong key runs, and shows
every user as disconnected instead of refusing to start. A later format could store a
short fingerprint of the key beside the ciphertext. A mismatch would then name the
cause, and the server could stop users from overwriting logins that are still good.

### Pod → KMS auth (IRSA)

On the demo/prod EKS cluster the server runs as the `omnigent-server`
ServiceAccount, annotated with an IAM role (`eks.amazonaws.com/role-arn`) whose
policy allows `kms:Encrypt`/`kms:Decrypt`/`kms:DescribeKey` on the one
credential key. No AWS credentials sit in the pod; the KMS key ARN is passed as
plain config (`OMNIGENT_CREDENTIAL_KMS_KEY_ID`), not a secret. The key + role +
policy are provisioned in the infra repo (Pulumi, `cloud-infra/core`).

## Layers

The stack has four layers, each with one job:

```
route layer            provider-specific writes, uniform credential reads
   │
   ▼
ConnectionStore(ABC)   per-provider façade: maps the provider surface ⇄ a row
   │                   (GithubConnectionStore, DatabricksConnectionStore, …)
   ▼
CredentialStore        the one concrete DB backend (SQLAlchemy) — uniform writes
   │
   ▼
SecretCipher(Protocol) encrypt/decrypt the secret blob (KMS, Vault or local key)
```

- **`CredentialStore`** is the generic, provider-agnostic persistence: rows keyed
  by `(workspace_id, user_id, provider, account_id)`, secret blob + metadata,
  returning plain `ProviderConnection` entities.
- **`ConnectionStore(ABC)`** is the per-provider façade base. It owns a
  `CredentialStore`, carries the provider key (`_PROVIDER`), and factors the
  uniform reads (`get`, `delete`, `list_all`) so a concrete façade only sets
  `_PROVIDER`, implements `_to_entity`, and adds its provider-specific writes.
  Callers (routes, broker, launch path) talk to the façade, never the generic
  store, so nothing changes when a second provider is added.

**This base PR ships `CredentialStore` + `ConnectionStore` + `SecretCipher`; the
first concrete façade lands in the connect PR (#4235):**

- `GithubConnectionStore(ConnectionStore[GithubConnection])` — `provider="github"`;
  secret = `{access_token, refresh_token}`; metadata = `{github_login,
  github_user_id, token_expires_at, refresh_token_expires_at, scopes}`; adds
  `upsert` / `update_tokens` and implements `_to_entity`.

A future MCP-credential façade is the same pattern with `provider="mcp:<name>"`.

## Migration

This PR adds a single new migration (`add_connections`) that
`CREATE`s `connections` with the generic schema. There is no
provider-specific table in the tree to reshape — the generic store lands at the
base of the stack, before any such table existed, which is the whole point of
sequencing it first. The migration chains off the current `upstream/main` head
(the branch is kept rebased on main) so the branch and the PR merge both resolve
to a single Alembic head; a test guards that
(`tests/db/test_migration_connections.py`).

## Broker endpoint (provider-generic)

The credential broker is generic over providers:
`GET /v1/hosts/{host_id}/credentials/{provider}` resolves the launch token to
the session owner and returns that provider's secret + attribution metadata
(the git credential helper and the GitHub MCP proxy pass `provider=github`).
One route (`routes/host_credentials.py`) serves every provider that registers a
`credential_resolver` on the `ConnectionProvider` registry; a provider with no
resolver — connect-only, or on-demand delivery not built yet — returns `404`. A
new provider is one registry entry, not another hand-copied route + client. The
resolver is best-effort: a fault degrades to `{"connected": false}` rather than
a 500, and the token is never persisted in the sandbox.

## Revocation & audit note

A vended GitHub token's blast radius is bounded by the launch token: the broker
resolves `(host_id, launch_token)` server-side and stops vending the moment the
launch token expires or the host row is deleted, and the raw token never touches
sandbox disk. KMS adds its own layer — CloudTrail logs every `Decrypt`, and
disabling the key stops all decrypts globally — but KMS does not know about
launch tokens. So "stops vending when the session ends" must remain a
server-side check on the broker path, independent of KMS; KMS is defence in
depth on the storage, not the session boundary.

## Dependencies

The credential store is backend-agnostic. The two `SecretCipher` backends that need
an SDK each declare their own extra and import it lazily:

- **AWS KMS** (`KmsSecretCipher`) needs boto3 — `omnigent[kms]`.
- **HashiCorp Vault** (`VaultSecretCipher`, Transit) needs hvac — `omnigent[vault]`.
- **Local key** (`LocalSecretCipher`) needs no extra: it uses `cryptography`, which
  the core install already brings in through `PyJWT[crypto]`.

boto3 / hvac load only when the matching backend is selected
(`OMNIGENT_CREDENTIAL_KMS_KEY_ID` / `OMNIGENT_CREDENTIAL_VAULT_KEY`), so a deployment
that doesn't enable the credential store — or uses another backend — needs neither.

`OMNIGENT_CREDENTIAL_CIPHER` (`kms` | `vault` | `local`) selects the backend explicitly per
server; the chosen backend's key env var is then required. Leave it unset to
auto-detect the single configured backend — configuring more than one without the
selector is an error (no silent precedence), and configuring none disables the store.

## MCP auth & roadmap

The store is the base for two credential needs; the encryption above is shared,
the delivery differs.

**MCP auth → Databricks Unity Gateway (AIGW), primary.** Routing MCP through AIGW
makes per-MCP OAuth *Databricks's* problem, not Omnigent's. The store then holds
only a small `provider="databricks"` exchange grant (per-user, KMS-encrypted);
the server performs the omni→databricks token exchange + refresh, and the
sandbox's MCP proxy fetches a short-lived AIGW token from the broker per
connection, never persisted. Leave an "MCP connection backend" seam (mirroring
the `SecretCipher` port) so a self-hosted OSS layer (e.g. Nango) can slot in
later.

**GitHub clone stays on the broker.** MCP can't `git clone`, so the GitHub App
token remains in the store and the broker vends it into the sandbox for git
(the credential-helper path); a wrapper `gh` CLI can do the Open-in-Omnigent PR
stamp instead of the MCP proxy.

### Phased plan

1. Generic per-user store + KMS cipher behind `SecretCipher`. *(this PR)*
2. KMS key + IRSA role provisioned in infra (Pulumi); wired into the demo
   deployment. *(connect PR / infra)*
3. AIGW MCP track: `provider="databricks"` + omni→databricks exchange/refresh +
   AIGW MCP proxy + the sandbox Databricks plugin behind the connection seam.

### Open questions

- **Encryption-context IAM condition:** whether to constrain the server's key
  policy with a `kms:EncryptionContext:*` condition (tighter, but couples the
  policy to the identity shape) or keep it key-scoped (simpler).
- **Databricks token exchange:** what the server exchanges the omni identity for
  (AIGW OAuth token / RFC 8693 token exchange / Databricks U2M/M2M grant) —
  drives the `provider=databricks` row shape and refresh cadence.
