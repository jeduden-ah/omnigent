"""Per-user Forgejo connection entity.

Plain dataclass returned from
:class:`~omnigent.connections.forgejo.ForgejoConnectionStore`. The token fields hold
*decrypted* values. Only the server's vend path fills them, and they are never
serialized to a client.
"""

from __future__ import annotations

import dataclasses


@dataclasses.dataclass(frozen=True)
class ForgejoConnection:
    """A user's connected Forgejo account.

    :param user_id: The omnigent user id the connection belongs to.
    :param forgejo_host: The Forgejo that issued the tokens, e.g. ``"git.example.com"``.
    :param forgejo_login: The connected login. It can be renamed and later reused.
    :param forgejo_user_id: The numeric user id, which stays with the account.
    :param access_token: Decrypted access token, or ``None`` in a metadata-only view.
    :param refresh_token: Decrypted refresh token, or ``None``.
    :param token_expires_at: Unix epoch seconds the access token expires at, or ``None``.
    :param created_at: Unix epoch seconds the connection was first made.
    :param updated_at: Unix epoch seconds of the last token refresh or reconnect.
    :param needs_sign_in: Whether Forgejo no longer accepts the refresh token.
    """

    user_id: str
    forgejo_host: str
    forgejo_login: str
    forgejo_user_id: int
    access_token: str | None = dataclasses.field(repr=False)
    refresh_token: str | None = dataclasses.field(repr=False)
    token_expires_at: int | None
    created_at: int
    updated_at: int
    needs_sign_in: bool = False
