"""Merge the git credential opt-in and comment level schema branches.

Revision ID: f27c97dcd016
Revises: c7e1a94d2b60, 3fd1939f09ed

Both parent revisions remain unchanged. Upgrade and downgrade only reconcile
Alembic's version rows; the merge itself changes no application schema or data.
"""

from __future__ import annotations

revision: str = "f27c97dcd016"
down_revision: tuple[str, ...] = ("c7e1a94d2b60", "3fd1939f09ed")
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    """Join the independently applied parent revisions."""


def downgrade() -> None:
    """Restore both parent version markers without undoing either schema."""
