"""Alembic environment configuration for async migrations."""

from asyncio.runners import run
from collections.abc import Callable
from logging.config import fileConfig

from alembic import context
from alembic_utils.pg_trigger import PGTrigger
from alembic_utils.replaceable_entity import ReplaceableEntity, register_entities, registry
from sqlalchemy import inspect, pool
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.ext.asyncio import async_engine_from_config
from sqlmodel import SQLModel

from fastapi_template.core.config import settings
from fastapi_template.db import base  # noqa: F401

# COPIER:PROFILE-INTEGRATION-BEGIN
from fastapi_template.db.operator_claims import (
    OPERATOR_CLAIM_ENTITIES,
    OPERATOR_CLAIM_ENTITY_TYPES,
)

# COPIER:PROFILE-INTEGRATION-END

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

if config.get_main_option("sqlalchemy.url") in {
    "",
    "driver://user:pass@localhost/dbname",
}:
    config.set_main_option("sqlalchemy.url", settings.database_url)


target_metadata = SQLModel.metadata


def _updated_at_triggers_for_connection(connection: Connection) -> list[PGTrigger]:
    inspector = inspect(connection)
    default_schema = inspector.default_schema_name
    if default_schema is None:
        msg = "Could not determine the default PostgreSQL schema for updated_at triggers"
        raise RuntimeError(msg)

    timestamped_tables = [table for table in target_metadata.sorted_tables if "updated_at" in table.c]
    tables_by_schema: dict[str, set[str]] = {}
    for table in timestamped_tables:
        schema = table.schema or default_schema
        if schema not in tables_by_schema:
            tables_by_schema[schema] = set(inspector.get_table_names(schema=schema))

    triggers: list[PGTrigger] = []
    for table in timestamped_tables:
        schema = table.schema or default_schema
        if table.name not in tables_by_schema[schema]:
            continue
        qualified_table = f"{schema}.{table.name}"
        triggers.append(
            PGTrigger(
                schema=schema,
                signature=f"{table.name}_set_updated_at",
                definition=(f"BEFORE UPDATE ON {qualified_table} FOR EACH ROW EXECUTE FUNCTION set_updated_at()"),
                on_entity=qualified_table,
            )
        )
    return triggers


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    entity_identities: set[str] = set()

    def include_object(
        object_: object,
        _name: str | None,
        _type: str,
        _reflected: bool,
        _compare_to: object | None,
    ) -> bool:
        if isinstance(object_, ReplaceableEntity):
            return object_.identity in entity_identities
        return True

    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        include_object=include_object,
    )

    with context.begin_transaction():
        triggers = _updated_at_triggers_for_connection(connection)
        entities: list[ReplaceableEntity] = list(triggers)
        # COPIER:PROFILE-INTEGRATION-BEGIN
        existing_tables = set(inspect(connection).get_table_names())
        identity_tables = {"app_user", "identity_claim", "platform_operator", "provider_identity"}
        if "platform_operator" in target_metadata.tables and identity_tables <= existing_tables:
            entities.extend(OPERATOR_CLAIM_ENTITIES)
        # COPIER:PROFILE-INTEGRATION-END
        entity_identities.update(entity.identity for entity in entities)
        clear_registry: Callable[[], None] = registry.clear
        clear_registry()
        entity_types: list[type[ReplaceableEntity]] = [PGTrigger]
        # COPIER:PROFILE-INTEGRATION-BEGIN
        entity_types.extend(OPERATOR_CLAIM_ENTITY_TYPES)
        # COPIER:PROFILE-INTEGRATION-END
        register_entities(entities, entity_types=entity_types)
        context.run_migrations()


def run_migrations_online() -> None:
    # Alembic adds attributes at runtime for test-provided connections.
    connection = config.attributes.get("connection")  # type: ignore[attr-defined]
    if connection is not None:
        if isinstance(connection, Engine):
            with connection.connect() as conn:
                do_run_migrations(conn)
        else:
            do_run_migrations(connection)
        return

    # config.get_section() returns dict | None; async_engine_from_config requires a
    # non-Optional dict, so fail loudly if the section is missing rather than passing None.
    section = config.get_section(config.config_ini_section)
    if section is None:
        msg = f"Alembic config section '{config.config_ini_section}' is missing"
        raise RuntimeError(msg)
    connectable = async_engine_from_config(
        section,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    async def run_async_migrations() -> None:
        async with connectable.connect() as connection:
            await connection.run_sync(do_run_migrations)
        await connectable.dispose()

    run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
