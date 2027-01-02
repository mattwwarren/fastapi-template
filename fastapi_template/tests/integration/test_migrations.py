import os
import uuid
from collections.abc import Sequence

# COPIER:PROFILE-INTEGRATION-BEGIN
from dataclasses import dataclass
from datetime import datetime

# COPIER:PROFILE-INTEGRATION-END
# COPIER:PROFILE-INTEGRATION-BEGIN
import pytest

# COPIER:PROFILE-INTEGRATION-END
import sqlalchemy as sa
from alembic.operations.ops import MigrationScript
from alembic.runtime.migration import MigrationContext as AlembicMigrationContext
from pytest_alembic.runner import MigrationContext

# COPIER:PROFILE-INTEGRATION-BEGIN
from sqlalchemy.exc import IntegrityError

# COPIER:PROFILE-INTEGRATION-END
from sqlmodel import SQLModel

from fastapi_template.db import base  # noqa: F401

# Constants for migration testing
FIRST_DIRECTIVE_INDEX = 0
BASE_MIGRATION = "base"
DEMO_TABLE_COUNT = 11  # tables in a freshly generated project

# COPIER:PROFILE-INTEGRATION-BEGIN
AUTHENTICATED_TABLE_COUNT = 13
# COPIER:PROFILE-INTEGRATION-END


def test_single_head_creates_every_model_table(
    alembic_runner: MigrationContext,
    alembic_engine: sa.engine.Engine,
) -> None:
    (head,) = alembic_runner.heads
    alembic_runner.migrate_up_to(head)

    # Set only by the template maintainers' workflow: a project adds its own tables.
    if os.getenv("GENERATED_TEMPLATE_EXPECTED") == "1":
        expected_table_count = DEMO_TABLE_COUNT
        # COPIER:PROFILE-INTEGRATION-BEGIN
        expected_table_count = AUTHENTICATED_TABLE_COUNT
        # COPIER:PROFILE-INTEGRATION-END
        assert len(SQLModel.metadata.tables) == expected_table_count
    assert set(sa.inspect(alembic_engine).get_table_names()) - {"alembic_version"} == set(SQLModel.metadata.tables)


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
    alembic_engine: sa.engine.Engine,
) -> None:
    """The generated revision defaults retained and new rows to enabled."""
    users = SQLModel.metadata.tables["app_user"]
    organizations = SQLModel.metadata.tables["organization"]
    old_head = "157a00000002"
    (head,) = alembic_runner.heads
    existing_user_id = uuid.uuid4()
    existing_org_id = uuid.uuid4()
    new_user_id = uuid.uuid4()
    new_org_id = uuid.uuid4()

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
            assert connection.scalar(sa.select(users.c.enabled).where(users.c.id == existing_user_id)) is True
            assert connection.scalar(sa.select(users.c.enabled).where(users.c.id == new_user_id)) is True
            assert (
                connection.scalar(sa.select(organizations.c.enabled).where(organizations.c.id == existing_org_id))
                is True
            )
            assert (
                connection.scalar(sa.select(organizations.c.enabled).where(organizations.c.id == new_org_id)) is True
            )
            assert connection.scalar(sa.select(users.c.id).where(users.c.enabled.is_(False))) is None
            assert connection.scalar(sa.select(organizations.c.id).where(organizations.c.enabled.is_(False))) is None

        alembic_runner.migrate_down_to(old_head)
        columns = {
            table: {column["name"] for column in sa.inspect(alembic_engine).get_columns(table)}
            for table in ("app_user", "organization")
        }
        assert "enabled" not in columns["app_user"]
        assert "enabled" not in columns["organization"]

        alembic_runner.migrate_up_to(head)
        with alembic_engine.begin() as connection:
            assert connection.scalar(sa.select(users.c.enabled).where(users.c.id == existing_user_id)) is True
            assert connection.scalar(sa.select(users.c.enabled).where(users.c.id == new_user_id)) is True
            assert (
                connection.scalar(sa.select(organizations.c.enabled).where(organizations.c.id == existing_org_id))
                is True
            )
            assert (
                connection.scalar(sa.select(organizations.c.enabled).where(organizations.c.id == new_org_id)) is True
            )
    finally:
        alembic_runner.migrate_up_to(head)
        with alembic_engine.begin() as connection:
            connection.execute(sa.delete(users).where(users.c.id.in_([existing_user_id, new_user_id])))
            connection.execute(sa.delete(organizations).where(organizations.c.id.in_([existing_org_id, new_org_id])))


# COPIER:PROFILE-INTEGRATION-BEGIN
def _assert_legacy_operator_claim_refusals(
    connection: sa.engine.Connection,
    operators: sa.Table,
    issuer: str,
    direct_subject: str,
    kratos_identity_id: uuid.UUID,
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
    engine: sa.engine.Engine,
    operators: sa.Table,
    claims: sa.Table,
    operator_id: uuid.UUID,
    original_timestamps: tuple[datetime | None, datetime | None],
) -> None:
    operator_updated_at, claim_updated_at = original_timestamps
    with engine.begin() as connection:
        connection.execute(sa.text("SELECT pg_sleep(0.01)"))
        connection.execute(
            sa.update(operators).where(operators.c.id == operator_id).values(role="PLATFORM_SUPERADMIN")
        )
        connection.execute(sa.update(claims).values(subject=f"claim-audit-{uuid.uuid4()}"))
        changed_operator_time = connection.scalar(
            sa.select(operators.c.updated_at).where(operators.c.id == operator_id)
        )
        changed_claim_time = connection.scalar(sa.select(claims.c.updated_at))
    assert operator_updated_at is not None
    assert claim_updated_at is not None
    assert changed_operator_time is not None
    assert changed_operator_time > operator_updated_at
    assert changed_claim_time is not None
    assert changed_claim_time > claim_updated_at


def _assert_customer_data_survived_downgrade(
    engine: sa.engine.Engine,
    users: sa.Table,
    kratos_user_id: uuid.UUID,
) -> None:
    with engine.begin() as connection:
        connection.execute(sa.update(users).where(users.c.id == kratos_user_id).values(name="Customer retained"))
        assert connection.scalar(sa.select(users.c.name).where(users.c.id == kratos_user_id)) == "Customer retained"


@dataclass(frozen=True)
class LegacyCustomerRows:
    direct_user_id: uuid.UUID
    kratos_user_id: uuid.UUID
    direct_identity_id: uuid.UUID
    organization_id: uuid.UUID
    membership_id: uuid.UUID
    direct_subject: str
    issuer: str
    kratos_identity_id: uuid.UUID


def _seed_legacy_customers(engine: sa.engine.Engine, rows: LegacyCustomerRows) -> None:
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
        connection.execute(
            organizations.insert().values(id=rows.organization_id, name="Migration tenant", enabled=True)
        )
        connection.execute(
            memberships.insert().values(
                id=rows.membership_id,
                user_id=rows.kratos_user_id,
                organization_id=rows.organization_id,
                role="owner",
            )
        )


def _assert_legacy_customer_state(engine: sa.engine.Engine, rows: LegacyCustomerRows) -> None:
    """Check each seeded customer key and access flag independently."""
    users = SQLModel.metadata.tables["app_user"]
    organizations = SQLModel.metadata.tables["organization"]
    memberships = SQLModel.metadata.tables["membership"]
    provider_identities = SQLModel.metadata.tables["provider_identity"]
    direct_email = f"migration-disabled-{rows.direct_user_id}@example.test"
    kratos_email = f"migration-kratos-{rows.kratos_user_id}@example.test"
    with engine.connect() as connection:
        assert tuple(
            connection.execute(
                sa.select(users.c.id, users.c.email, users.c.enabled, users.c.kratos_identity_id).where(
                    users.c.id == rows.direct_user_id
                )
            ).one()
        ) == (rows.direct_user_id, direct_email, False, None)
        assert tuple(
            connection.execute(
                sa.select(users.c.id, users.c.email, users.c.enabled, users.c.kratos_identity_id).where(
                    users.c.id == rows.kratos_user_id
                )
            ).one()
        ) == (rows.kratos_user_id, kratos_email, True, rows.kratos_identity_id)
        assert tuple(
            connection.execute(
                sa.select(organizations.c.id, organizations.c.name, organizations.c.enabled).where(
                    organizations.c.id == rows.organization_id
                )
            ).one()
        ) == (rows.organization_id, "Migration tenant", True)
        assert tuple(
            connection.execute(
                sa.select(
                    provider_identities.c.id,
                    provider_identities.c.issuer,
                    provider_identities.c.subject,
                    provider_identities.c.user_id,
                ).where(provider_identities.c.id == rows.direct_identity_id)
            ).one()
        ) == (rows.direct_identity_id, rows.issuer, rows.direct_subject, rows.direct_user_id)
        assert tuple(
            connection.execute(
                sa.select(
                    memberships.c.id,
                    memberships.c.user_id,
                    memberships.c.organization_id,
                    memberships.c.role,
                ).where(memberships.c.id == rows.membership_id)
            ).one()
        ) == (rows.membership_id, rows.kratos_user_id, rows.organization_id, "owner")


def _cleanup_operator_migration_rows(engine: sa.engine.Engine, rows: LegacyCustomerRows) -> None:
    users = SQLModel.metadata.tables["app_user"]
    organizations = SQLModel.metadata.tables["organization"]
    memberships = SQLModel.metadata.tables["membership"]
    provider_identities = SQLModel.metadata.tables["provider_identity"]
    operators = SQLModel.metadata.tables["platform_operator"]
    claims = SQLModel.metadata.tables["identity_claim"]
    with engine.begin() as connection:
        connection.execute(sa.delete(claims).where(claims.c.platform_operator_id.is_not(None)))
        connection.execute(sa.delete(operators))
        connection.execute(sa.delete(memberships).where(memberships.c.organization_id == rows.organization_id))
        connection.execute(sa.delete(provider_identities).where(provider_identities.c.id == rows.direct_identity_id))
        connection.execute(sa.delete(users).where(users.c.id.in_([rows.direct_user_id, rows.kratos_user_id])))
        connection.execute(sa.delete(organizations).where(organizations.c.id == rows.organization_id))


def test_operator_migrations_preserve_customers_and_reserve_existing_links(
    alembic_runner: MigrationContext,
    alembic_engine: sa.engine.Engine,
) -> None:
    """Operator storage is additive, rejects legacy links, and fully rolls back."""
    users = SQLModel.metadata.tables["app_user"]
    operators = SQLModel.metadata.tables["platform_operator"]
    claims = SQLModel.metadata.tables["identity_claim"]
    old_head = "232a00000001"
    (head,) = alembic_runner.heads
    rows = LegacyCustomerRows(
        direct_user_id=uuid.uuid4(),
        kratos_user_id=uuid.uuid4(),
        direct_identity_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        membership_id=uuid.uuid4(),
        direct_subject=f"migration-subject-{uuid.uuid4()}",
        issuer="https://migration.example/",
        kratos_identity_id=uuid.uuid4(),
    )

    try:
        alembic_runner.migrate_down_to(old_head)
        _seed_legacy_customers(alembic_engine, rows)
        _assert_legacy_customer_state(alembic_engine, rows)

        alembic_runner.migrate_up_to(head)
        _assert_legacy_customer_state(alembic_engine, rows)
        with alembic_engine.begin() as connection:
            assert connection.scalar(sa.select(operators.c.id)) is None
            legacy_claims = sa.select(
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

            operator_id = uuid.uuid4()
            connection.execute(
                operators.insert().values(
                    id=operator_id,
                    issuer=rows.issuer,
                    subject=f"new-operator-{uuid.uuid4()}",
                    role="PLATFORM_ADMIN",
                )
            )
            operator_claims = (
                sa.select(sa.func.count()).select_from(claims).where(claims.c.platform_operator_id == operator_id)
            )
            assert connection.scalar(operator_claims) == 1
            operator_updated_at = connection.scalar(
                sa.select(operators.c.updated_at).where(operators.c.id == operator_id)
            )
            claim_updated_at = connection.scalar(sa.select(claims.c.updated_at))

        _assert_operator_timestamps(
            alembic_engine, operators, claims, operator_id, (operator_updated_at, claim_updated_at)
        )

        alembic_runner.migrate_down_to(old_head)
        names = set(sa.inspect(alembic_engine).get_table_names())
        assert "identity_claim" not in names
        assert "platform_operator" not in names
        with alembic_engine.connect() as connection:
            for function_signature in (
                "public.maintain_external_identity_claim()",
                "public.guard_platform_operator_identity()",
            ):
                assert (
                    connection.scalar(
                        sa.text("SELECT to_regprocedure(:function_signature)"),
                        {"function_signature": function_signature},
                    )
                    is None
                ), function_signature

            remaining_triggers = connection.execute(
                sa.text(
                    """
                    SELECT namespace.nspname, relation.relname, trigger_row.tgname
                    FROM pg_trigger AS trigger_row
                    JOIN pg_class AS relation ON relation.oid = trigger_row.tgrelid
                    JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace
                    WHERE NOT trigger_row.tgisinternal
                      AND (namespace.nspname, relation.relname, trigger_row.tgname) IN (
                        ('public', 'identity_claim', 'identity_claim_set_updated_at'),
                        ('public', 'platform_operator', 'platform_operator_set_updated_at'),
                        ('public', 'provider_identity', 'provider_identity_claim_guard'),
                        ('public', 'app_user', 'app_user_identity_claim_guard'),
                        ('public', 'platform_operator', 'platform_operator_identity_claim_guard'),
                        ('public', 'platform_operator', 'platform_operator_identity_immutable')
                      )
                    """
                )
            ).all()
            assert not remaining_triggers, remaining_triggers
        _assert_customer_data_survived_downgrade(alembic_engine, users, rows.kratos_user_id)

        alembic_runner.migrate_up_to(head)
        assert {"identity_claim", "platform_operator"} <= set(sa.inspect(alembic_engine).get_table_names())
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
