import os
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid4

import pytest
from alembic.operations.ops import MigrationScript
from alembic.runtime.migration import MigrationContext as AlembicMigrationContext
from pytest_alembic.runner import MigrationContext
from sqlalchemy import Engine, Table, delete, func, inspect, select, text, update
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError
from sqlmodel import SQLModel

from fastapi_template.db import base  # noqa: F401

# Constants for migration testing
FIRST_DIRECTIVE_INDEX = 0
BASE_MIGRATION = "base"
DEMO_TABLE_COUNT = 11  # tables in a freshly generated project

# COPIER:PROFILE-INTEGRATION-BEGIN
AUTHENTICATED_TABLE_COUNT = 13
# COPIER:PROFILE-INTEGRATION-END


def test_single_head_creates_every_model_table(alembic_runner: MigrationContext, alembic_engine: Engine) -> None:
    (head,) = alembic_runner.heads
    alembic_runner.migrate_up_to(head)

    # Set only by the template maintainers' workflow: a project adds its own tables.
    if os.getenv("GENERATED_TEMPLATE_EXPECTED") == "1":
        expected_table_count = DEMO_TABLE_COUNT
        # COPIER:PROFILE-INTEGRATION-BEGIN
        expected_table_count = AUTHENTICATED_TABLE_COUNT
        # COPIER:PROFILE-INTEGRATION-END
        assert len(SQLModel.metadata.tables) == expected_table_count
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


# COPIER:PROFILE-INTEGRATION-BEGIN
def _assert_legacy_operator_claim_refusals(
    connection: Connection,
    operators: Table,
    issuer: str,
    direct_subject: str,
    kratos_identity_id: UUID,
) -> None:
    for values in (
        {"issuer": issuer, "subject": direct_subject, "role": "PLATFORM_ADMIN"},
        {"issuer": issuer, "kratos_identity_id": kratos_identity_id, "role": "PLATFORM_ADMIN"},
    ):
        with pytest.raises(IntegrityError) as refused, connection.begin_nested():
            connection.execute(operators.insert().values(**values))
        original = refused.value.orig
        assert getattr(original, "sqlstate", None) == "23505"
        assert getattr(getattr(original, "diag", None), "constraint_name", None) == "uq_external_identity_claim"
        assert getattr(getattr(original, "diag", None), "message_primary", None) == "External identity is unavailable."


def _assert_operator_timestamps(
    engine: Engine,
    operators: Table,
    claims: Table,
    operator_id: UUID,
    original_timestamps: tuple[datetime | None, datetime | None],
) -> None:
    operator_updated_at, claim_updated_at = original_timestamps
    time.sleep(0.01)
    with engine.begin() as connection:
        connection.execute(update(operators).where(operators.c.id == operator_id).values(role="PLATFORM_SUPERADMIN"))
        connection.execute(update(claims).values(subject=f"claim-audit-{uuid4()}"))
        changed_operator_time = connection.scalar(select(operators.c.updated_at).where(operators.c.id == operator_id))
        changed_claim_time = connection.scalar(select(claims.c.updated_at))
    assert operator_updated_at is not None
    assert claim_updated_at is not None
    assert changed_operator_time is not None
    assert changed_operator_time > operator_updated_at
    assert changed_claim_time is not None
    assert changed_claim_time > claim_updated_at


def _assert_customer_data_survived_downgrade(
    engine: Engine,
    users: Table,
    kratos_user_id: UUID,
) -> None:
    with engine.begin() as connection:
        connection.execute(update(users).where(users.c.id == kratos_user_id).values(name="Customer retained"))
        assert connection.scalar(select(users.c.name).where(users.c.id == kratos_user_id)) == "Customer retained"


@dataclass(frozen=True)
class LegacyCustomerRows:
    direct_user_id: UUID
    kratos_user_id: UUID
    direct_identity_id: UUID
    organization_id: UUID
    direct_subject: str
    issuer: str
    kratos_identity_id: UUID


def _seed_legacy_customers(engine: Engine, rows: LegacyCustomerRows) -> None:
    users = SQLModel.metadata.tables["app_user"]
    organizations = SQLModel.metadata.tables["organization"]
    memberships = SQLModel.metadata.tables["membership"]
    provider_identities = SQLModel.metadata.tables["provider_identity"]
    with engine.begin() as connection:
        connection.execute(
            users.insert().values(
                id=rows.direct_user_id,
                email=f"migration-disabled-{rows.direct_user_id}@example.test",
                name="Disabled customer",
                enabled=False,
            )
        )
        connection.execute(
            users.insert().values(
                id=rows.kratos_user_id,
                email=f"migration-kratos-{rows.kratos_user_id}@example.test",
                name="Enabled customer",
                kratos_identity_id=rows.kratos_identity_id,
            )
        )
        connection.execute(
            provider_identities.insert().values(
                id=rows.direct_identity_id,
                issuer=rows.issuer,
                subject=rows.direct_subject,
                user_id=rows.direct_user_id,
            )
        )
        connection.execute(organizations.insert().values(id=rows.organization_id, name="Migration tenant"))
        connection.execute(
            memberships.insert().values(
                user_id=rows.kratos_user_id,
                organization_id=rows.organization_id,
                role="owner",
            )
        )


def _cleanup_operator_migration_rows(engine: Engine, rows: LegacyCustomerRows) -> None:
    users = SQLModel.metadata.tables["app_user"]
    organizations = SQLModel.metadata.tables["organization"]
    memberships = SQLModel.metadata.tables["membership"]
    provider_identities = SQLModel.metadata.tables["provider_identity"]
    operators = SQLModel.metadata.tables["platform_operator"]
    claims = SQLModel.metadata.tables["identity_claim"]
    with engine.begin() as connection:
        connection.execute(delete(claims).where(claims.c.platform_operator_id.is_not(None)))
        connection.execute(delete(operators))
        connection.execute(delete(memberships).where(memberships.c.organization_id == rows.organization_id))
        connection.execute(delete(provider_identities).where(provider_identities.c.id == rows.direct_identity_id))
        connection.execute(delete(users).where(users.c.id.in_([rows.direct_user_id, rows.kratos_user_id])))
        connection.execute(delete(organizations).where(organizations.c.id == rows.organization_id))


def test_operator_migrations_preserve_customers_and_reserve_existing_links(
    alembic_runner: MigrationContext,
    alembic_engine: Engine,
) -> None:
    """Operator storage is additive, rejects legacy links, and fully rolls back."""
    users = SQLModel.metadata.tables["app_user"]
    memberships = SQLModel.metadata.tables["membership"]
    provider_identities = SQLModel.metadata.tables["provider_identity"]
    operators = SQLModel.metadata.tables["platform_operator"]
    claims = SQLModel.metadata.tables["identity_claim"]
    old_head = "232a00000001"
    (head,) = alembic_runner.heads
    rows = LegacyCustomerRows(
        direct_user_id=uuid4(),
        kratos_user_id=uuid4(),
        direct_identity_id=uuid4(),
        organization_id=uuid4(),
        direct_subject=f"migration-subject-{uuid4()}",
        issuer="https://migration.example/",
        kratos_identity_id=uuid4(),
    )

    try:
        alembic_runner.migrate_down_to(old_head)
        _seed_legacy_customers(alembic_engine, rows)

        alembic_runner.migrate_up_to(head)
        with alembic_engine.begin() as connection:
            assert connection.scalar(select(users.c.enabled).where(users.c.id == rows.direct_user_id)) is False
            assert (
                connection.scalar(select(users.c.kratos_identity_id).where(users.c.id == rows.kratos_user_id))
                == rows.kratos_identity_id
            )
            assert connection.scalar(
                select(memberships.c.role).where(memberships.c.user_id == rows.kratos_user_id)
            ) == ("owner")
            assert (
                connection.scalar(
                    select(provider_identities.c.id).where(provider_identities.c.id == rows.direct_identity_id)
                )
                == rows.direct_identity_id
            )
            assert connection.scalar(select(operators.c.id)) is None
            legacy_claims = select(
                claims.c.provider_identity_id, claims.c.app_user_id, claims.c.issuer, claims.c.subject
            ).where(
                (claims.c.provider_identity_id == rows.direct_identity_id)
                | (claims.c.app_user_id == rows.kratos_user_id)
            )
            legacy_claim_rows = connection.execute(legacy_claims).all()
            assert not legacy_claim_rows, (rows, legacy_claim_rows)
            _assert_legacy_operator_claim_refusals(
                connection, operators, rows.issuer, rows.direct_subject, rows.kratos_identity_id
            )

            operator_id = uuid4()
            connection.execute(
                operators.insert().values(
                    id=operator_id,
                    issuer=rows.issuer,
                    subject=f"new-operator-{uuid4()}",
                    role="PLATFORM_ADMIN",
                )
            )
            operator_claims = (
                select(func.count()).select_from(claims).where(claims.c.platform_operator_id == operator_id)
            )
            assert connection.scalar(operator_claims) == 1
            operator_updated_at = connection.scalar(
                select(operators.c.updated_at).where(operators.c.id == operator_id)
            )
            claim_updated_at = connection.scalar(select(claims.c.updated_at))

        _assert_operator_timestamps(
            alembic_engine, operators, claims, operator_id, (operator_updated_at, claim_updated_at)
        )

        alembic_runner.migrate_down_to(old_head)
        names = set(inspect(alembic_engine).get_table_names())
        assert "identity_claim" not in names
        assert "platform_operator" not in names
        with alembic_engine.connect() as connection:
            assert (
                connection.scalar(text("SELECT to_regprocedure('public.maintain_external_identity_claim()')")) is None
            )
            assert (
                connection.scalar(
                    text("SELECT count(*) FROM pg_trigger WHERE tgname = 'provider_identity_claim_guard'")
                )
                == 0
            )
        _assert_customer_data_survived_downgrade(alembic_engine, users, rows.kratos_user_id)

        alembic_runner.migrate_up_to(head)
        assert {"identity_claim", "platform_operator"} <= set(inspect(alembic_engine).get_table_names())
    finally:
        alembic_runner.migrate_up_to(head)
        _cleanup_operator_migration_rows(alembic_engine, rows)


# COPIER:PROFILE-INTEGRATION-END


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
