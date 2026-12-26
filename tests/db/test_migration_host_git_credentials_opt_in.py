"""A host registered before the git credential opt-in existed never counts as opted in."""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic import command

from omnigent.db.utils import _build_alembic_config

_BEFORE = "3fd1939f09ed"
_AFTER = "c7e1a94d2b60"


def test_existing_host_is_not_opted_in_and_downgrade_drops_the_column(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'hosts.db'}"
    engine = sa.create_engine(uri)
    with engine.begin() as connection:
        config = _build_alembic_config(uri)
        config.attributes["connection"] = connection
        command.upgrade(config, _BEFORE)
        connection.execute(
            sa.text(
                "INSERT INTO hosts (workspace_id, host_id, user_id, name, status, created_at,"
                " updated_at) VALUES (0, :id, 'alice@example.com', 'laptop', 1, 1, 1)"
            ),
            {"id": b"\x11" * 16},
        )
        command.upgrade(config, _AFTER)
        opted_in = connection.execute(sa.text("SELECT git_credentials_opt_in FROM hosts"))
        assert opted_in.scalars().all() == [0]
        command.downgrade(config, _BEFORE)
        columns = {column["name"] for column in sa.inspect(connection).get_columns("hosts")}
        assert "git_credentials_opt_in" not in columns
        assert connection.execute(sa.text("SELECT count(*) FROM hosts")).scalar() == 1
    engine.dispose()
