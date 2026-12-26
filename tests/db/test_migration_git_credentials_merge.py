"""The merge of the git credential opt-in (c7e1a94d2b60) with the later schema (3fd1939f09ed).

Both branches start from bf30d7cbda61, so a database may have applied either one or
neither. Every one of them must end with the whole schema under one version row.
"""

from __future__ import annotations

import importlib
import os
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.engine import Engine

from omnigent.db.utils import (
    _build_alembic_config,
    _get_head_db_revision,
    _initialize_or_verify_schema,
)
from tests._helpers.migrations import migration_connection, scratch_migration_engine

_COMMON = "bf30d7cbda61"
_OPT_IN = "c7e1a94d2b60"
_COMMENT_LEVEL = "3fd1939f09ed"
_OPT_IN_MIGRATION = (
    "omnigent.db.migrations.versions.c7e1a94d2b60_add_git_credentials_opt_in_to_hosts"
)
_CONFIGURED_URI = os.environ.get("OMNIGENT_TEST_DB_URI")
_DATABASES = [
    "sqlite",
    pytest.param(
        "configured",
        marks=[
            pytest.mark.skipif(not _CONFIGURED_URI, reason="needs a configured database"),
            pytest.mark.skipif(
                sa.engine.make_url(_CONFIGURED_URI or "sqlite://").get_backend_name()
                == "cockroachdb",
                reason="CockroachDB builds new databases from metadata, not this migration chain",
            ),
        ],
    ),
]


def _uri(engine: Engine) -> str:
    return engine.url.render_as_string(hide_password=False)


def _versions(engine: Engine) -> set[str]:
    with engine.connect() as connection:
        rows = connection.execute(sa.text("SELECT version_num FROM alembic_version"))
        return set(rows.scalars())


def _migrate(engine: Engine, step: str, revision: str) -> None:
    config = _build_alembic_config(_uri(engine))
    with migration_connection(engine) as connection:
        config.attributes["connection"] = connection
        getattr(command, step)(config, revision)


def _apply_only_the_opt_in(engine: Engine) -> None:
    """Leave a database as a build that knew the opt-in but not the later schema did."""
    with engine.begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            importlib.import_module(_OPT_IN_MIGRATION).upgrade()
        connection.execute(sa.text(f"UPDATE alembic_version SET version_num = '{_OPT_IN}'"))


def _schema(engine: Engine) -> dict[str, dict[str, object]]:
    """Every table's columns, keys, indexes and constraints, without their order."""
    inspector = sa.inspect(engine)
    return {
        table: {
            "columns": sorted(
                (column["name"], str(column["type"]), column["nullable"], str(column["default"]))
                for column in inspector.get_columns(table)
            ),
            "primary key": inspector.get_pk_constraint(table)["constrained_columns"],
            "indexes": sorted(map(repr, inspector.get_indexes(table))),
            "unique": sorted(map(repr, inspector.get_unique_constraints(table))),
            "checks": sorted(map(repr, inspector.get_check_constraints(table))),
            "foreign keys": sorted(map(repr, inspector.get_foreign_keys(table))),
        }
        for table in inspector.get_table_names()
    }


@pytest.fixture
def root_uri(request: pytest.FixtureRequest) -> str | None:
    return _CONFIGURED_URI if request.param == "configured" else None


@pytest.fixture
def common_engine(tmp_path: Path, root_uri: str | None) -> Iterator[Engine]:
    """A database at the revision both branches start from."""
    with scratch_migration_engine(tmp_path / "start.db", _COMMON, root_uri=root_uri) as engine:
        yield engine


@pytest.mark.parametrize("root_uri", _DATABASES, indirect=True)
@pytest.mark.parametrize("start", [_COMMON, _OPT_IN, _COMMENT_LEVEL])
def test_each_deployed_database_gets_the_schema_of_a_new_one(
    tmp_path: Path, root_uri: str | None, common_engine: Engine, start: str
) -> None:
    if start == _OPT_IN:
        _apply_only_the_opt_in(common_engine)
    elif start == _COMMENT_LEVEL:
        _migrate(common_engine, "upgrade", _COMMENT_LEVEL)
    assert _versions(common_engine) == {start}

    _migrate(common_engine, "upgrade", "head")

    assert _versions(common_engine) == {_get_head_db_revision(_uri(common_engine))}
    with scratch_migration_engine(tmp_path / "new.db", "head", root_uri=root_uri) as new:
        assert _versions(new) == _versions(common_engine)
        assert _schema(common_engine) == _schema(new)


@pytest.mark.parametrize("root_uri", _DATABASES, indirect=True)
def test_leaving_the_merge_keeps_both_schemas_and_startup_joins_them_again(
    common_engine: Engine,
) -> None:
    _migrate(common_engine, "upgrade", "head")
    merged = _schema(common_engine)

    _migrate(common_engine, "downgrade", _COMMENT_LEVEL)
    assert _versions(common_engine) == {_OPT_IN, _COMMENT_LEVEL}
    assert _schema(common_engine) == merged

    _initialize_or_verify_schema(common_engine, _uri(common_engine))
    assert _versions(common_engine) == {_get_head_db_revision(_uri(common_engine))}
    assert _schema(common_engine) == merged


@pytest.mark.parametrize("root_uri", _DATABASES, indirect=True)
def test_both_branches_downgrade_to_their_common_parent(common_engine: Engine) -> None:
    hosts = _schema(common_engine)["hosts"]
    _migrate(common_engine, "upgrade", "head")
    assert _schema(common_engine)["hosts"] != hosts

    _migrate(common_engine, "downgrade", _COMMON)
    assert _versions(common_engine) == {_COMMON}
    assert _schema(common_engine)["hosts"] == hosts
