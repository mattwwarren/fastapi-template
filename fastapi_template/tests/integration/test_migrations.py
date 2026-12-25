import os
from collections.abc import Sequence

from alembic.operations.ops import MigrationScript
from alembic.runtime.migration import MigrationContext as AlembicMigrationContext
from pytest_alembic.runner import MigrationContext
from sqlalchemy import Engine, inspect
from sqlmodel import SQLModel

from fastapi_template.db import base  # noqa: F401

# Constants for migration testing
FIRST_DIRECTIVE_INDEX = 0
BASE_MIGRATION = "base"
DEMO_TABLE_COUNT = 11  # tables in a freshly generated project


def test_single_head_creates_every_model_table(alembic_runner: MigrationContext, alembic_engine: Engine) -> None:
    (head,) = alembic_runner.heads
    alembic_runner.migrate_up_to(head)

    # Set only by the template maintainers' workflow: a project adds its own tables.
    if os.getenv("GENERATED_TEMPLATE_EXPECTED") == "1":
        assert len(SQLModel.metadata.tables) == DEMO_TABLE_COUNT
    assert set(inspect(alembic_engine).get_table_names()) - {"alembic_version"} == set(SQLModel.metadata.tables)


def test_upgrade(alembic_runner: MigrationContext) -> None:
    for head in alembic_runner.heads:
        alembic_runner.migrate_up_to(head)


def test_downgrade(alembic_runner: MigrationContext) -> None:
    for head in alembic_runner.heads:
        alembic_runner.migrate_up_to(head)
        alembic_runner.migrate_down_to(BASE_MIGRATION)
        alembic_runner.migrate_up_to(head)


def test_model_definitions_match_ddl(alembic_runner: MigrationContext) -> None:
    for head in alembic_runner.heads:
        alembic_runner.migrate_up_to(head)
    has_changes = False

    def check_revision(
        _context: AlembicMigrationContext,
        _revision: str,
        directives: Sequence[object],
    ) -> None:
        nonlocal has_changes
        script = directives[FIRST_DIRECTIVE_INDEX]
        if not isinstance(script, MigrationScript):
            message = "Alembic autogenerate did not produce a migration script"
            raise TypeError(message)
        upgrade_ops = script.upgrade_ops
        if upgrade_ops is None:
            message = "Alembic autogenerate produced no upgrade operations"
            raise TypeError(message)
        has_changes = not upgrade_ops.is_empty()

    alembic_config = alembic_runner.config.alembic_config
    assert alembic_config is not None
    alembic_config.attributes["process_revision_directives"] = check_revision
    alembic_runner.generate_revision(autogenerate=True)
    assert not has_changes, "Schema drift detected. Generate a new Alembic migration."
