# GitHub App setup (per-user GitHub connect)

How to register and wire the **GitHub App** that powers Omnigent's per-user
GitHub connect. Once configured, a signed-in user can **Settings → Sandbox
Integrations → Connect GitHub**, and their managed sandboxes then authenticate
`git` / `gh` as them (clone private repos, push branches, open PRs) using a
short-lived token minted from that user's authorization — never a shared PAT.

> **Screenshots** are from GitHub's **Settings → Developer settings → GitHub
> Apps** flow, walked with the example values below. The App ID / Client ID
> shown are non-secret identifiers from a throwaway example app; the client
> secret and private key are never captured.

---

## How it works (why a GitHub App at all)

- **Connect (user OAuth).** `GET /v1/connections/github/connect` signs a
  short-lived, user-bound `state` (JWT) and redirects the user to GitHub's
  authorize screen. GitHub redirects back to
  `…/v1/connections/github/callback`, which exchanges the `code` for a
  **user-to-server** access token (+ refresh token) and stores it encrypted
  in the credential store. The `state` is signed with a subkey derived
  from the App's client secret, and the callback rebinds `state.sub` to the
  authenticated caller so it can't be replayed or cross-bound.
- **Use (in the sandbox).** On sandbox launch the server vends that user's
  fresh token to the runner, which materializes git/gh credentials. A refresh
  token keeps long sessions authenticated.
- **App, not OAuth App or PAT.** A GitHub App is an org-ownable, least-privilege
  identity whose **per-repo content access requires the App to be installed** on
  the account/org that owns the repo — so access is auditable and revocable per
  install, and there is no long-lived personal secret to leak.

> **The one gotcha:** user OAuth alone lets Omnigent *list* the repos a user can
> see, but **reading a private repo's contents/branches requires the App to be
> installed on that repo's owner** (see [Step 7](#step-7--install-the-app)). A
> connected-but-not-installed App returns `404` on private repo content.

---

## Prerequisites

- Admin on the GitHub account or org that will **own** the App (personal
  account is fine for a dev instance; use the org for a shared deploy).
- Your Omnigent server's public origin, e.g.
  `https://omnigent.example.com`. The OAuth callback must be
  reachable from a browser at `…/v1/connections/github/callback`.
- An encryption backend for the credential store: AWS KMS, HashiCorp Vault or a
  local key. See [Encryption key for stored logins](#encryption-key-for-stored-logins).

---

## Encryption key for stored logins

Omnigent stores users' GitHub logins encrypted, and **Connect GitHub** stays off
until an encryption backend is configured. If you run AWS KMS or HashiCorp Vault,
use that (see [`designs/CREDENTIAL_STORE.md`](../designs/CREDENTIAL_STORE.md)).
Otherwise, give the server its own key.

1. Generate a key of 32 random bytes in standard base64:

   ```bash
   openssl rand -base64 32
   ```

2. Set the output as `OMNIGENT_CREDENTIAL_ENC_KEY` in the server's environment
   (not on hosts or runners), from your secret manager, and restart the server. URL-safe base64, hex and
   other lengths are refused: with the GitHub App configured, the server then
   stops at startup.
3. Back up the key, apart from the database and its backups. Someone who has both
   can read every stored login. Without the key, no stored login can be recovered.

If you also configure KMS or Vault, set `OMNIGENT_CREDENTIAL_CIPHER` to `local`,
`kms` or `vault` to choose one. Otherwise the server refuses to start. A backend
cannot read what another one wrote, so after a switch every user has to reconnect.

**When you upgrade**, check whether `OMNIGENT_CREDENTIAL_ENC_KEY` is already set in
the server's environment. Earlier versions ignored it. Now, if the GitHub App or
another feature that stores logins is configured, a leftover value next to KMS or
Vault stops the server at startup until you remove it or set
`OMNIGENT_CREDENTIAL_CIPHER`. A value in the wrong format stops it too.

**What the key protects.** A stolen database or database backup does not reveal the
logins. Someone who controls the server can read the key and decrypt them. Omnigent
does not put the key in the environment of runners, agents or their tools, and it
ignores or refuses the key when a sandbox's `env` setting names it.

An agent without a sandbox can still find it. It runs as the same user as Omnigent, and
the operating system shows that user the environment each process was started with (on
Linux, in `/proc/<pid>/environ`). This applies to every Omnigent process that was
started with the key: the server, and also a host or an `omnigent` command started from
a shell that exports it, on any machine. So give the key only to the server process, do
not export it in a shell profile or on host machines, and run the server on a separate
machine if you do not trust the agents.

`omnigent host enable` without a remote server also runs the server, so it saves the
key in plain text in the service file: `~/.config/systemd/user/omnigent-host.service`
on Linux, `~/Library/LaunchAgents/ai.omnigent.host.plist` on macOS. Only your user can
read the file, but keep it out of backups that also hold the database.

**After you change the key**, stop the local server before you start it again. Otherwise
a server that is already running stays in use, with the old key. From a shell that has
the new key, run `omnigent server stop`, then your start command. If you used
`omnigent host enable`, run `omnigent host disable`, `omnigent server stop` and
`omnigent host enable`, in that order. `omnigent host enable` writes the service file
anew from the current shell, so set every variable the service needs, also
`OMNIGENT_HOST_GIT_CREDENTIALS=1` if you use the
[self-hosted opt-in](#self-hosted-hosts-opt-in).

**If the key is wrong or changed**, GitHub access stops working for every user at
once, as if they had all disconnected, and the server log shows
`local cipher: could not decrypt`. Restore the old key before anyone reconnects: a
reconnect overwrites that user's old login. The server accepts one key at a time, so
you cannot rotate it gradually. After a deliberate change, every user has to
reconnect.

A [self-hosted host](#self-hosted-hosts-opt-in) does not treat this as a disconnect. It
leaves its git and gh setup as it is, so git gets no GitHub login, also not from your own
credential helpers, and gh in sessions keeps the last token until it expires. Once the
key is restored or the owner reconnects, git works again at once and gh within 30 minutes.

---

## Step 1 — Register the App

Go to **Settings → Developer settings → GitHub Apps → New GitHub App**
(`https://github.com/settings/apps/new`; for an org use
`https://github.com/organizations/<org>/settings/apps/new`).

Fill in:

| Field | Value |
| --- | --- |
| **GitHub App name** | Anything unique, e.g. `omnigent-connect` (the resolved slug becomes the install URL). |
| **Homepage URL** | Your Omnigent origin, e.g. `https://omnigent.example.com`. |
| **Description** | Optional — shown on the authorize screen. |

![Register the GitHub App: name, description, homepage](images/github-app/01-register.png)

## Step 2 — Identifying and authorizing users (OAuth)

This is the part Omnigent's connect flow depends on.

- **Callback URL / Redirect URI**: `https://<your-omnigent-origin>/v1/connections/github/callback`
  (for example: `https://omnigent.example.com/v1/connections/github/callback`).
  This **must** equal `OMNIGENT_GITHUB_APP_REDIRECT_URI` (or the value Omnigent
  derives from `OMNIGENT_DOMAIN`, which is exactly this shape).
- **Expire user authorization tokens**: **checked** — Omnigent uses the
  `refresh_token` to keep long sessions alive.
- **Request user authorization (OAuth) during installation**: leave **unchecked** —
  Omnigent runs connect as a separate, explicit step.
- **Enable Device Flow**: leave **unchecked**.

![Identifying and authorizing users: callback URL + expire tokens](images/github-app/02-oauth.png)

## Step 3 — Webhook

Omnigent's connect flow does **not** consume webhooks. **Uncheck "Active"** under
Webhook (leaving the URL blank). This avoids GitHub retrying deliveries to a
non-existent endpoint.

![Webhook: Active unchecked](images/github-app/03-webhook.png)

## Step 4 — Permissions

Under **Repository permissions**, set only what sandboxes need:

| Permission | Access | Why |
| --- | --- | --- |
| **Contents** | **Read and write** | Clone repos, and push branches for PRs. Use **Read-only** if sandboxes should only clone. |
| **Metadata** | **Read-only** (mandatory) | Auto-selected; required by GitHub. |
| **Pull requests** | **Read and write** | Open PRs from the sandbox and surface "PRs opened this session". **Read-only** if you never create PRs. |

Leave everything else **No access**. No **Account** or **Organization**
permissions are needed. The user-to-server token inherits exactly these scopes,
so this list is the ceiling on what a connected sandbox can do as the user.

![Repository permissions: Contents, Metadata, Pull requests](images/github-app/04-permissions.png)

## Step 5 — Where can this App be installed, then Create

- **Where can this GitHub App be installed?** Pick **Only on this account** for a
  single-account/dev instance, or **Any account** if other orgs will install it.
- Click **Create GitHub App**.

You land on the new App's **General** settings page.

![Created App: General settings with App ID and Client ID](images/github-app/05-created.png)

## Step 6 — Collect credentials

On the App's **General** page:

- **App ID** — the numeric id near the top (maps to `OMNIGENT_GITHUB_APP_ID`,
  optional; only needed for app-level JWT calls, not for the user connect flow).
- **Client ID** — under *"Client secrets"* (non-secret; maps to
  `OMNIGENT_GITHUB_APP_CLIENT_ID`).
- **Client secret** — click **Generate a new client secret**, copy it **once**
  (GitHub only shows it once), store it in your secret manager. Maps to
  `OMNIGENT_GITHUB_APP_CLIENT_SECRET`.
- **Private key** *(optional)* — under *"Private keys" → Generate a private key*
  downloads a `.pem`. Only needed for app-level (installation-token) calls; the
  per-user connect flow does not require it. Maps to
  `OMNIGENT_GITHUB_APP_PRIVATE_KEY` (PEM contents) or
  `OMNIGENT_GITHUB_APP_PRIVATE_KEY_PATH` (a file path).

> Treat the client secret and private key like passwords — never commit them.
> Put them in the same secret store Omnigent already reads (e.g. the
> `omnigent-github-app` ExternalSecret on the Kubernetes deploys).

![Generate client secret and private key](images/github-app/06-secrets.png)

## Step 7 — Install the App

Open the **Install App** tab (or `https://github.com/apps/<slug>/installations/new`)
and install it on the account/org whose repositories users will access. Choose
**All repositories** or a selected set.

**This step is required for private-repo content**: without an installation on
the repo's owner, cloning or listing branches of a private repo returns `404`
even for a correctly *connected* user.

Set `OMNIGENT_GITHUB_APP_SLUG` to the App's slug (from its URL,
`github.com/apps/<slug>`) so Omnigent can render the in-product "Install" link
(`https://github.com/apps/<slug>/installations/new`).

![Install the App on an org, all repositories](images/github-app/07-install.png)

---

## Wire it into Omnigent

Set these on the **server** (the feature enables itself once client id + secret +
a resolvable redirect URI are present):

```bash
# Required — from Steps 2 and 6.
OMNIGENT_GITHUB_APP_CLIENT_ID=Iv23li...           # App "Client ID"
OMNIGENT_GITHUB_APP_CLIENT_SECRET=<generated>     # from "Generate a new client secret"

# Redirect URI — set explicitly, OR let Omnigent derive it from OMNIGENT_DOMAIN
# as https://$OMNIGENT_DOMAIN/v1/connections/github/callback (same shape).
OMNIGENT_GITHUB_APP_REDIRECT_URI=https://<your-origin>/v1/connections/github/callback

# Optional.
OMNIGENT_GITHUB_APP_SLUG=omnigent-connect          # for the in-product Install link
OMNIGENT_GITHUB_APP_ID=1234567                      # only for app-level JWT calls
OMNIGENT_GITHUB_APP_PRIVATE_KEY_PATH=/etc/omnigent/github-app.pem   # or _PRIVATE_KEY=<PEM>
```

Restart the server. If `OMNIGENT_GITHUB_APP_CLIENT_ID`/`_CLIENT_SECRET` are set
but no redirect URI can be resolved (neither `OMNIGENT_GITHUB_APP_REDIRECT_URI`
nor `OMNIGENT_DOMAIN`), the feature logs a warning and **stays disabled**.

> The at-rest encryption of stored tokens is the credential store's concern
> (`OMNIGENT_CREDENTIAL_*`), not GitHub's — see
> [Encryption key for stored logins](#encryption-key-for-stored-logins) and
> [`designs/CREDENTIAL_STORE.md`](../designs/CREDENTIAL_STORE.md).

---

## Self-hosted hosts (opt-in)

A host you run yourself with `omnigent host` can use the same connection. It is
off by default, because it changes the real `git` and `gh` configuration of the
account the host runs as. The same opt-in covers a [Forgejo connection](FORGEJO_SETUP.md).
To turn it on:

1. Sign in on that machine with `omnigent login` as the user who owns the host,
   and connect GitHub in the web UI as that same user.
2. Set `OMNIGENT_HOST_GIT_CREDENTIALS=1` in the environment of the host process.
   Only the exact value `1` counts.
3. Restart the host. An installed service (`omnigent host enable`) keeps the
   environment it was enabled with, so run `omnigent host enable` again with the
   variable set. This writes the service file anew from the current shell. If the
   service also runs the server, set the server's variables too, such as
   `OMNIGENT_CREDENTIAL_ENC_KEY`, or they are lost.

The host tells the server about the opt-in each time it connects, and the server
gives credentials only to hosts that did. Both need a version that supports this;
with an older host or server the feature stays off.

The server must sign users in itself, with `OMNIGENT_AUTH_PROVIDER` set to `oidc`
or `accounts`. With proxy header sign-in the server cannot verify the login the
host sends, so it refuses the request. It also refuses the tokens it gives to
runners, and a runner cannot use its token to get a login: magic links, invites,
password changes and device approvals all need a user who signed in.

### What it writes on the host

| Where | What |
| --- | --- |
| Global git config | One credential helper for `https://github.com`, placed after your own helpers and used instead of them while it is there. It fetches the token from the server for each git operation. Neither the GitHub token nor your Omnigent login is written to this file. |
| Global git config | `user.name` and `user.email`, each only if you have not set it. Neither is written if your config uses `includeIf` or sets `user.useConfigOnly`. |
| `run/gh/` in the data directory (`~/.omnigent` by default) | A gh config for the sessions of this host, with the GitHub token and login for `github.com`. It is rewritten every 30 minutes. Your own gh files are only read. |
| Install ledger | Where your git config is, so that `omnigent uninstall` can remove the helper. |

The host changes the credentials only after the server confirms that GitHub is
connected or not connected. If the server cannot be reached, or your GitHub
access cannot be renewed at the moment, everything stays as it is. A running host
checks again every 30 minutes, so connecting or disconnecting GitHub takes effect
within that time, or at once if you restart the host. After you disconnect, your
own git credential helpers work again.

If the host gets a new host id or connects to another server, the git entry and
the gh login of the earlier one are removed, unless a host of the same data
directory is still running with them.

`omnigent uninstall` removes the helpers and the gh logins in the data directory.
`omnigent uninstall state --purge` removes only the helpers that belong to the data
directory it deletes.

### gh in sessions

The host sets `GH_CONFIG_DIR` for its sessions, so gh acts as the owner there and
as you everywhere else, for example in your own terminal. In a session:

- gh uses your own settings and aliases. A change made with `gh config set` or
  `gh alias set` changes your own `config.yml`.
- Your logins for other hosts, such as GitHub Enterprise, work too. They are copied
  from your `hosts.yml` every 30 minutes, so a new login shows up in sessions only at
  the next copy. A `gh auth login` for another host inside a session lasts only until
  then, so do it in your own terminal.
- Your own accounts on `github.com` are not available while the owner is connected.
  If the owner is not connected, gh uses your own logins.
- `GH_CONFIG_DIR`, `GH_TOKEN` or `GITHUB_TOKEN` still win if you set them inside the
  session or forward them with `OMNIGENT_SESSION_ENV_PASSTHROUGH`.

Do not run `gh auth logout`, `gh auth login` or `gh auth refresh` in a session. The
system keyring is shared, and so are the copied logins. A logout in a session removes
your own keyring login for the same account and host, and revokes its token on GitHub
if gh created it. The other two replace your own login.

If your gh config directory does not exist yet, the host creates it, empty, so that gh
can save settings there. It changes nothing else in it.

If gh keeps its config somewhere else, set `GH_CONFIG_DIR` for the host process. The
host then reads your settings and logins from there.

Sessions that were already open when you turned this on, or when you updated
Omnigent to a version with this feature, keep their old environment. Restart them.

### Limits

- If your `hosts.yml` exists but cannot be read or parsed, sessions get the owner's
  login without your logins for other hosts. The host logs a warning.
- A login for another host that gh renews by itself (`refreshable_oauth_token` in
  `hosts.yml`) is not available in sessions while the owner is connected. Its refresh
  token works only once, so two copies would break each other. The host logs a warning.
  Other accounts on that host stay available unless this one is the active account.
- The pull request panel does not recognise a GitHub Enterprise host whose login was
  left out for that reason, unless `GH_HOST` or a configured instance names it.
- If the host cannot create the directory or its symbolic links, for example on Windows
  without the right to create links, sessions use your own gh login. The host logs a
  warning.
- `gh auth token --user <login>` and `gh auth token --secure-storage` look in your
  system keyring first, so in a session they can print your own token. Other gh
  commands use the owner's token.
- If you chose another `github.com` account for a repository in the pull request panel
  and its login is not in the system keyring, the panel uses the owner's account
  without saying so.
- An MCP server that runs as a command and has no `env` in its configuration does not
  get `GH_CONFIG_DIR`. If it runs gh, gh uses your own login. To change that, add an
  `env` entry to the server; it then gets the whole environment of the session.
- Agents in an active sandbox get neither `GH_CONFIG_DIR` nor access to the
  directory, so gh is not signed in there. A `credential_proxy` command such as
  `gh auth token` runs outside the sandbox and gets the owner's token.
- Such a command runs once, so the sandboxed agent loses access to GitHub when the token
  expires, after at most 8 hours, and needs a restart.
- While GitHub is connected, such a command can fail if it names one of your own accounts
  or needs a login that gh renews by itself.
- The Copilot harness falls back to the `gh` login when no Copilot token is
  configured, and then gets the token of your GitHub App. The permissions in
  [Step 4](#step-4--permissions) do not include Copilot. Store your own token with `omnigent setup`, or set
  `COPILOT_GITHUB_TOKEN`.
- Disconnecting does not revoke a token that a session already read. It can work for
  up to 8 hours. The token of a stopped host stays in the data directory until
  another host of that directory starts, with or without the variable, or you
  uninstall.
- The uninstaller finds other data directories through the credential helpers in your
  git config. If a data directory has no helper there, delete its `run/gh` by hand.
- The uninstaller does not stop every running host, and a host that keeps running
  writes the GitHub token back. Stop your hosts first with `omnigent host stop`, and
  a host service with `omnigent host disable`. The uninstaller warns if a process
  may be a host that still runs. In that case stop it, run the uninstall again and
  delete the `run/gh` directory that the warning names.
  It also names a host service that is still installed, with the command that
  removes it.
- If you unset the variable and restart the host, the server stops giving it
  credentials, but the helper stays in your git config and keeps your own helpers
  from being used. To remove it, disconnect GitHub first and wait until the helper
  is gone, or delete the `credential` section that mentions
  `omnigent.git_credential_github` from your git config.
- A name or email that Omnigent filled in stays after you disconnect.
- Two hosts under the same account each keep their own helper, but git uses the
  one that was added last for both.
- The helper is not installed, and an earlier one is removed, when
  `OMNIGENT_WRAPPER_COMMAND` is set, or when the host's Python cannot load
  Omnigent in isolated mode, for example after `pip install --user`. The host logs
  a warning, and gh in sessions is still signed in.
- Agents that run in the bubblewrap sandbox have no access to your Omnigent
  login, so the credential helper gives them nothing. Agents that run without the
  sandbox can use the token as you, with everything the App is allowed to do.
- If another program holds the lock on your git config, or the file cannot be
  written, the host logs a warning and leaves it unchanged until the next check.

---

## Verify

1. Sign in to Omnigent as a real user, open **Settings → Sandbox Integrations**.
   The **Connect GitHub** control appears (the nav link only shows when the App
   is configured — driven by `github_app_enabled` in `/v1/info`).
2. Click **Connect GitHub** → GitHub's authorize screen → back to Omnigent with
   `?github=connected`. The panel now shows **Connected as `<login>`**.
3. Start a sandbox session on a **private** repo owned by an account where the
   App is **installed**; confirm the sandbox can `git clone`, push a branch, and
   (if enabled) open a PR.

If Step 3 returns `404` on a private repo while Steps 1–2 succeeded, the App is
connected but **not installed** on that repo's owner — revisit [Step 7](#step-7--install-the-app).
