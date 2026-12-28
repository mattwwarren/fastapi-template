import os
from collections.abc import Sequence
from uuid import uuid4

from alembic.operations.ops import MigrationScript
from alembic.runtime.migration import MigrationContext as AlembicMigrationContext
from pytest_alembic.runner import MigrationContext
from sqlalchemy import Engine, delete, inspect, select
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


def test_access_flag_migration_defaults_and_round_trip(
    alembic_runner: MigrationContext,
    alembic_engine: Engine,
) -> None:
    """The generated revision defaults retained and new rows to enabled."""
    users = SQLModel.metadata.tables["app_user"]
    organizations = SQLModel.metadata.tables["organization"]
    old_head = "157a00000002"
    (head,) = alembic_runner.heads
    existing_user_id = uuid4()
    existing_org_id = uuid4()
    new_user_id = uuid4()
    new_org_id = uuid4()

    try:
        alembic_runner.migrate_up_to(old_head)
        with alembic_engine.begin() as connection:
            connection.execute(
                users.insert().values(
                    id=existing_user_id,
                    email=f"migration-{existing_user_id}@example.test",
                    name="Existing migration user",
                )
            )
            connection.execute(
                organizations.insert().values(id=existing_org_id, name="Existing migration organization")
            )
        alembic_runner.migrate_up_to(head)
        with alembic_engine.begin() as connection:
            connection.execute(
                users.insert().values(
                    id=new_user_id,
                    email=f"migration-{new_user_id}@example.test",
                    name="New migration user",
                )
            )
            connection.execute(organizations.insert().values(id=new_org_id, name="New migration organization"))
            assert connection.scalar(select(users.c.enabled).where(users.c.id == existing_user_id)) is True
            assert connection.scalar(select(users.c.enabled).where(users.c.id == new_user_id)) is True
            assert (
                connection.scalar(select(organizations.c.enabled).where(organizations.c.id == existing_org_id)) is True
            )
            assert connection.scalar(select(organizations.c.enabled).where(organizations.c.id == new_org_id)) is True
            assert connection.scalar(select(users.c.id).where(users.c.enabled.is_(False))) is None
            assert connection.scalar(select(organizations.c.id).where(organizations.c.enabled.is_(False))) is None

        alembic_runner.migrate_down_to(old_head)
        columns = {
            table: {column["name"] for column in inspect(alembic_engine).get_columns(table)}
            for table in ("app_user", "organization")
        }
        assert "enabled" not in columns["app_user"]
        assert "enabled" not in columns["organization"]

        alembic_runner.migrate_up_to(head)
        with alembic_engine.begin() as connection:
            assert connection.scalar(select(users.c.enabled).where(users.c.id == existing_user_id)) is True
            assert connection.scalar(select(users.c.enabled).where(users.c.id == new_user_id)) is True
            assert (
                connection.scalar(select(organizations.c.enabled).where(organizations.c.id == existing_org_id)) is True
            )
            assert connection.scalar(select(organizations.c.enabled).where(organizations.c.id == new_org_id)) is True
    finally:
        alembic_runner.migrate_up_to(head)
        with alembic_engine.begin() as connection:
            connection.execute(delete(users).where(users.c.id.in_([existing_user_id, new_user_id])))
            connection.execute(delete(organizations).where(organizations.c.id.in_([existing_org_id, new_org_id])))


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
