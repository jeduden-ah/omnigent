"""add git_credentials_opt_in to hosts

Revision ID: c7e1a94d2b60
Revises: bf30d7cbda61
Create Date: 2026-12-25 12:00:00.000000

Adds ``hosts.git_credentials_opt_in``: whether a self-hosted host declared, when
it last connected, that it may fetch its owner's git credentials. Existing rows
are backfilled to not opted in.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c7e1a94d2b60"
down_revision: str | None = "bf30d7cbda61"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _has_column() -> bool:
    columns = sa.inspect(op.get_bind()).get_columns("hosts")
    return any(column["name"] == "git_credentials_opt_in" for column in columns)


def upgrade() -> None:
    """Add the NOT NULL column, false for every existing host."""
    if _has_column():
        return  # added by an earlier attempt that stopped before its revision was stored
    with op.batch_alter_table("hosts") as batch_op:
        batch_op.add_column(
            sa.Column(
                "git_credentials_opt_in",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )


def downgrade() -> None:
    """Drop the column."""
    with op.batch_alter_table("hosts") as batch_op:
        batch_op.drop_column("git_credentials_opt_in")
