# Forgejo setup (per-user connect)

Once configured, each user can go to **Settings → Sandbox Integrations** and connect
their account on your Forgejo. Git on the hosts they run themselves then signs in there
as them: sessions can clone and push private repositories and open pull requests.
Managed sandboxes do not get a Forgejo login.

## 1. Create the OAuth2 application

In Forgejo, open **Site administration → Integrations → Applications**, or the
**Applications** page in the settings of one user or organization. Create an OAuth2
application:

| Field | Value |
| --- | --- |
| **Redirect URIs** | `https://<your-omnigent-origin>/v1/connections/forgejo/callback` |
| **Confidential client** | Checked |

Copy the client ID and the client secret. Forgejo shows the secret only once.

## 2. Configure the server

Set these in the environment of the Omnigent server and restart it:

```bash
OMNIGENT_FORGEJO_URL=https://git.example.com
OMNIGENT_FORGEJO_CLIENT_ID=<client id>
OMNIGENT_FORGEJO_CLIENT_SECRET=<client secret>

# Only if the server has no OMNIGENT_DOMAIN, from which this is derived:
OMNIGENT_FORGEJO_REDIRECT_URI=https://<your-omnigent-origin>/v1/connections/forgejo/callback
```

The URL must be `https://` and a host, with a port if needed. A path, a user name or
plain `http://` is refused. One Forgejo is supported.

Stored logins are encrypted, so the server also needs an
[encryption key](GITHUB_APP_SETUP.md#encryption-key-for-stored-logins). If something is
missing or invalid, the server log says what, and the connection stays off.

## 3. Turn it on for a host

The user who owns the host signs in with `omnigent login`, sets
`OMNIGENT_HOST_GIT_CREDENTIALS=1` for the host process and restarts the host. This is the
same opt-in that GitHub uses. [Self-hosted hosts](GITHUB_APP_SETUP.md#self-hosted-hosts-opt-in)
describes it, what the server needs for it, and its limits.

The host adds one credential helper for your Forgejo to the global git config. It fetches
the token for each git operation, and neither the token nor the Omnigent login is written
to that file. It answers for exactly the configured host over HTTPS, so remotes must use
`https://`. SSH remotes keep using your own keys.

A running host checks every 30 minutes, so connecting or disconnecting takes effect
within that time, or at once if you restart the host. After you disconnect, your own
credential helpers work again. `omnigent uninstall` removes the helper.

## What sessions can do

`gh` does not work with Forgejo. Sessions on a host that gets the token are told to:

- open a pull request with `git push origin HEAD:refs/for/<branch>/<topic>`
- use the token that `git credential fill` returns for other API requests, such as
  comments and reviews, without printing it

The connection asks for these scopes:

| Scope | Why |
| --- | --- |
| `read:user` | Find out which account was connected. |
| `write:repository` | Clone, push and open pull requests. |
| `write:issue` | Comment on pull requests and issues. |

The token works for every repository the user can access. `write:repository` also covers
repository settings such as webhooks and Actions secrets. The token cannot use the admin
API, add SSH keys or create access tokens.

## Limits

- An agent that runs without a sandbox can read the token and use it as the user.
- An access token lasts one hour by default. Disconnecting does not revoke a token that a
  session already read. To end access at once, revoke the application in the Forgejo user
  settings under **Applications**.
- A user who authorized the same application with fewer scopes before keeps those. They
  revoke it in Forgejo and connect again.
- Connecting the same Forgejo account from a second Omnigent server that uses the same
  OAuth2 application ends the first connection. Create an application for each server.
- A Forgejo account belongs to one Omnigent user at a time. A second user who signs in
  with it is refused, without being told who has it, and the first user stays connected.
- If you change `OMNIGENT_FORGEJO_URL` to another host, every user connects again.
- A sign-in ends when the user revokes the application, or when the token was not used
  for as long as Forgejo's `REFRESH_TOKEN_EXPIRATION_TIME`. The settings page then says
  so and offers the button again.
- Sessions are told about Forgejo only on hosts that run a version with the Forgejo
  helper. Update the hosts as well as the server.
