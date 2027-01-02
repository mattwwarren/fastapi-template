"""PostgreSQL transaction, grant, visibility, and retention checks for audit history."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi.encoders import jsonable_encoder
from fastapi_pagination import Page, Params
from psycopg import sql
from sqlalchemy import String, Uuid, column, delete, func, insert, literal, select, text, tuple_, union_all, values
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql.selectable import Select
from sqlmodel import col

from fastapi_template.core.config import settings as app_settings
from fastapi_template.models.activity_log import ActivityAction, ActivityLog, ActivityLogArchive, ActivityLogRead
from fastapi_template.models.document import Document
from fastapi_template.models.membership import Membership
from fastapi_template.models.organization import Organization
from fastapi_template.models.privileged_audit import (
    PrivilegedActorKind,
    PrivilegedMutation,
    PrivilegedOperation,
    PrivilegedReasonCode,
    PrivilegedRole,
    PrivilegedTargetKind,
)
from fastapi_template.models.user import User
from fastapi_template.services.privileged_audit import (
    PrivilegedAuditError,
    customer_activity_predicate,
    ordinary_activity_maintenance_predicate,
    privileged_activity_predicate,
    record_privileged_mutation,
)
from fastapi_template.tests.conftest import PrivilegedAuditSessions, _admin_connection, _login


def _organization_event(login: str, organization_id: UUID) -> PrivilegedMutation:
    """Build a fixed suspension event for the runtime principal under test."""
    shared: dict[str, object] = {
        "operation": PrivilegedOperation.ORGANIZATION_SUSPENSION,
        "target_kind": PrivilegedTargetKind.ORGANIZATION,
        "target_id": organization_id,
        "organization_id": organization_id,
        "request_id": uuid4(),
        "reason_code": PrivilegedReasonCode.ORGANIZATION_SUSPENSION,
        "enabled_before": True,
        "enabled_after": False,
    }
    if login.startswith("audit_cli_"):
        shared.update(actor_kind=PrivilegedActorKind.EXECUTOR, executor_name=login)
    else:
        shared.update(actor_kind=PrivilegedActorKind.OPERATOR, operator_id=uuid4())
    return PrivilegedMutation.model_validate(shared)


def _operator_recovery_event(login: str, operator_id: UUID) -> PrivilegedMutation:
    """Build a CLI recovery event for the named executor and target operator."""
    return PrivilegedMutation.model_validate(
        {
            "actor_kind": PrivilegedActorKind.EXECUTOR,
            "executor_name": login,
            "operation": PrivilegedOperation.OPERATOR_RECOVERY,
            "target_kind": PrivilegedTargetKind.OPERATOR,
            "target_id": operator_id,
            "request_id": uuid4(),
            "reason_code": PrivilegedReasonCode.OPERATOR_RECOVERY,
            "role_before": PrivilegedRole.PLATFORM_ADMIN,
            "role_after": PrivilegedRole.PLATFORM_SUPERADMIN,
        }
    )


async def _seed_organization(session_maker: async_sessionmaker[AsyncSession]) -> UUID:
    async with session_maker() as session, session.begin():
        organization = Organization(name=f"audit-{uuid4().hex}", enabled=True)
        session.add(organization)
        await session.flush()
        assert organization.id is not None
        return organization.id


async def _read_enabled(session_maker: async_sessionmaker[AsyncSession], organization_id: UUID) -> bool | None:
    async with session_maker() as session:
        return await session.scalar(select(col(Organization.enabled)).where(col(Organization.id) == organization_id))


async def _rows_for_target(session_maker: async_sessionmaker[AsyncSession], target_id: UUID) -> list[ActivityLog]:
    async with session_maker() as session:
        return list(
            await session.scalars(
                select(ActivityLog).where(
                    col(ActivityLog.resource_type) == "privileged_mutation",
                    col(ActivityLog.resource_id) == target_id,
                )
            )
        )


def _tenant_authorized_activity_resources(org_id: UUID) -> Select[str, UUID | None]:
    """Keep customer-readable resource IDs paired with their resource types."""
    resource_pairs = union_all(
        select(literal("document").label("resource_type"), col(Document.id).label("resource_id")).where(
            col(Document.organization_id) == org_id
        ),
        select(literal("user").label("resource_type"), col(Membership.user_id).label("resource_id")).where(
            col(Membership.organization_id) == org_id
        ),
        select(literal("membership").label("resource_type"), col(Membership.id).label("resource_id")).where(
            col(Membership.organization_id) == org_id
        ),
        select(literal("organization").label("resource_type"), col(Organization.id).label("resource_id")).where(
            col(Organization.id) == org_id
        ),
    ).subquery()
    return select(resource_pairs.c.resource_type, resource_pairs.c.resource_id)


def _tenant_maintainable_activity_resources(org_id: UUID) -> Select[str, UUID | None]:
    """Select organization-owned resource pairs and leave global user rows out."""
    resource_pairs = union_all(
        select(literal("document").label("resource_type"), col(Document.id).label("resource_id")).where(
            col(Document.organization_id) == org_id
        ),
        select(literal("membership").label("resource_type"), col(Membership.id).label("resource_id")).where(
            col(Membership.organization_id) == org_id
        ),
        select(literal("organization").label("resource_type"), col(Organization.id).label("resource_id")).where(
            col(Organization.id) == org_id
        ),
    ).subquery()
    return select(resource_pairs.c.resource_type, resource_pairs.c.resource_id)


async def _archive_exact_tenant_batch(
    session: AsyncSession,
    maintainable_resources: Select[str, UUID | None],
    row_ids: set[UUID],
    cutoff: datetime,
) -> None:
    """Copy, verify, then remove only one tenant-owned row-ID set."""
    await session.execute(
        insert(ActivityLogArchive).from_select(
            ["id", "action", "resource_type", "resource_id", "details", "created_at", "updated_at"],
            select(
                col(ActivityLog.id),
                col(ActivityLog.action),
                col(ActivityLog.resource_type),
                col(ActivityLog.resource_id),
                col(ActivityLog.details),
                col(ActivityLog.created_at),
                col(ActivityLog.updated_at),
            ).where(
                col(ActivityLog.id).in_(row_ids),
                customer_activity_predicate(maintainable_resources),
                ordinary_activity_maintenance_predicate(),
                col(ActivityLog.created_at) < cutoff,
            ),
        )
    )
    copied_ids = set(
        await session.scalars(select(col(ActivityLogArchive.id)).where(col(ActivityLogArchive.id).in_(row_ids)))
    )
    assert copied_ids == row_ids
    deleted_ids = set(
        await session.scalars(
            delete(ActivityLog)
            .where(
                col(ActivityLog.id).in_(row_ids),
                customer_activity_predicate(maintainable_resources),
                ordinary_activity_maintenance_predicate(),
                col(ActivityLog.created_at) < cutoff,
            )
            .returning(col(ActivityLog.id))
        )
    )
    assert deleted_ids == row_ids


async def _filter_s3_records_for_tenant(
    session_maker: async_sessionmaker[AsyncSession], org_id: UUID, records: list[dict[str, object]]
) -> list[dict[str, object]]:
    """Recheck decoded object rows against current exact-pair authorization."""
    customer_types = {"user", "organization", "membership", "document"}
    record_pairs: list[tuple[str, UUID]] = []
    for record in records:
        resource_type = record.get("resource_type")
        resource_id = record.get("resource_id")
        if resource_type in customer_types and resource_id is not None:
            record_pairs.append((str(resource_type), UUID(str(resource_id))))
    if not record_pairs:
        return []
    downloaded_pairs = values(
        column("resource_type", String), column("resource_id", Uuid), name="downloaded_resource_pairs"
    ).data(record_pairs)
    statement = select(downloaded_pairs.c.resource_type, downloaded_pairs.c.resource_id).where(
        tuple_(downloaded_pairs.c.resource_type, downloaded_pairs.c.resource_id).in_(
            _tenant_authorized_activity_resources(org_id)
        )
    )
    async with session_maker() as session:
        allowed_pairs = set((str(row[0]), row[1]) for row in (await session.execute(statement)).all())
    return [
        record
        for record in records
        if record.get("resource_type") in customer_types
        and record.get("resource_id") is not None
        and (str(record["resource_type"]), UUID(str(record["resource_id"]))) in allowed_pairs
    ]


async def _assert_tenant_maintenance_snapshots(
    session_maker: async_sessionmaker[AsyncSession],
    shared_user_id: UUID,
    owned_document_id: UUID,
    recent_owned_document_id: UUID,
    other_document_id: UUID,
) -> None:
    """Check both relations retain rows outside the requesting tenant's ownership."""
    async with session_maker() as session:
        remaining_live = {
            (row[0], row[1])
            for row in (
                await session.execute(select(col(ActivityLog.resource_type), col(ActivityLog.resource_id)))
            ).all()
        }
        remaining_archive = {
            (row[0], row[1])
            for row in (
                await session.execute(
                    select(col(ActivityLogArchive.resource_type), col(ActivityLogArchive.resource_id))
                )
            ).all()
        }
    assert ("user", shared_user_id) in remaining_live
    assert ("document", other_document_id) in remaining_live
    assert ("gateway_subject", owned_document_id) in remaining_live
    assert ("privileged_mutation", owned_document_id) in remaining_live
    assert ("document", recent_owned_document_id) not in remaining_live
    assert ("user", shared_user_id) in remaining_archive
    assert ("document", other_document_id) in remaining_archive
    assert ("gateway_subject", owned_document_id) in remaining_archive
    assert ("privileged_mutation", owned_document_id) in remaining_archive


@dataclass(frozen=True)
class _TenantMaintenanceResources:
    """Database identifiers used by the per-tenant maintenance proof."""

    org_a_id: UUID
    org_b_id: UUID
    shared_user_id: UUID
    owned_document_id: UUID
    recent_owned_document_id: UUID
    other_document_id: UUID
    membership_a_id: UUID


@dataclass(frozen=True)
class _TenantMaintenanceRowIds:
    """Exact live rows selected for copy and retention checks."""

    expected_archived_ids: set[UUID]
    recent_owned_row_id: UUID
    old_owned_archive_id: UUID


async def _seed_tenant_maintenance_resources(session: AsyncSession) -> _TenantMaintenanceResources:
    """Create two tenants, a shared user, and resources owned by each tenant."""
    org_a = Organization(name=f"maintenance-a-{uuid4().hex}", enabled=True)
    org_b = Organization(name=f"maintenance-b-{uuid4().hex}", enabled=True)
    shared_user = User(name="Shared maintenance user", email=f"shared-{uuid4().hex}@example.invalid")
    session.add_all([org_a, org_b, shared_user])
    await session.flush()
    assert org_a.id is not None
    assert org_b.id is not None
    assert shared_user.id is not None

    owned_document = Document(
        filename="owned.pdf",
        content_type="application/pdf",
        file_size=1,
        organization_id=org_a.id,
        storage_path=f"{org_a.id}/{uuid4().hex}",
        storage_url="https://storage.invalid/owned",
    )
    recent_owned_document = Document(
        filename="recent-owned.pdf",
        content_type="application/pdf",
        file_size=1,
        organization_id=org_a.id,
        storage_path=f"{org_a.id}/{uuid4().hex}",
        storage_url="https://storage.invalid/recent-owned",
    )
    other_document = Document(
        filename="other.pdf",
        content_type="application/pdf",
        file_size=1,
        organization_id=org_b.id,
        storage_path=f"{org_b.id}/{uuid4().hex}",
        storage_url="https://storage.invalid/other",
    )
    membership_a = Membership(user_id=shared_user.id, organization_id=org_a.id)
    membership_b = Membership(user_id=shared_user.id, organization_id=org_b.id)
    session.add_all([owned_document, recent_owned_document, other_document, membership_a, membership_b])
    await session.flush()
    assert owned_document.id is not None
    assert recent_owned_document.id is not None
    assert other_document.id is not None
    assert membership_a.id is not None

    return _TenantMaintenanceResources(
        org_a_id=org_a.id,
        org_b_id=org_b.id,
        shared_user_id=shared_user.id,
        owned_document_id=owned_document.id,
        recent_owned_document_id=recent_owned_document.id,
        other_document_id=other_document.id,
        membership_a_id=membership_a.id,
    )


async def _seed_tenant_maintenance_rows(
    session: AsyncSession,
    resources: _TenantMaintenanceResources,
    archive_cutoff: datetime,
    delete_cutoff: datetime,
) -> _TenantMaintenanceRowIds:
    """Add tenant, shared-user, gateway, and privileged rows at both ages."""
    older = archive_cutoff - timedelta(days=1)
    recent = delete_cutoff - timedelta(days=1)
    live_rows = [
        ActivityLog(
            action=ActivityAction.READ,
            resource_type="document",
            resource_id=resources.owned_document_id,
            details={"owner": "organization-a"},
            created_at=older,
            updated_at=older,
        ),
        ActivityLog(
            action=ActivityAction.READ,
            resource_type="membership",
            resource_id=resources.membership_a_id,
            details={"owner": "organization-a"},
            created_at=older,
            updated_at=older,
        ),
        ActivityLog(
            action=ActivityAction.UPDATE,
            resource_type="organization",
            resource_id=resources.org_a_id,
            details={"owner": "organization-a"},
            created_at=older,
            updated_at=older,
        ),
        ActivityLog(
            action=ActivityAction.READ,
            resource_type="document",
            resource_id=resources.recent_owned_document_id,
            details={"owner": "organization-a"},
            created_at=recent,
            updated_at=recent,
        ),
        ActivityLog(
            action=ActivityAction.UPDATE,
            resource_type="user",
            resource_id=resources.shared_user_id,
            details={"actor_user_id": str(resources.shared_user_id)},
            created_at=older,
            updated_at=older,
        ),
        ActivityLog(
            action=ActivityAction.READ,
            resource_type="document",
            resource_id=resources.other_document_id,
            details={"owner": "organization-b"},
            created_at=older,
            updated_at=older,
        ),
        ActivityLog(
            action=ActivityAction.READ,
            resource_type="gateway_subject",
            resource_id=resources.owned_document_id,
            details={"gateway": True},
            created_at=older,
            updated_at=older,
        ),
        ActivityLog(
            action=ActivityAction.UPDATE,
            resource_type="privileged_mutation",
            resource_id=resources.owned_document_id,
            details={"protected": True},
            created_at=older,
            updated_at=older,
        ),
    ]
    archived_rows = [
        ActivityLogArchive(
            action=ActivityAction.READ,
            resource_type="document",
            resource_id=resources.owned_document_id,
            details={"owner": "organization-a"},
            created_at=older,
            updated_at=older,
            archived_at=older,
        ),
        ActivityLogArchive(
            action=ActivityAction.UPDATE,
            resource_type="user",
            resource_id=resources.shared_user_id,
            details={"actor_user_id": str(resources.shared_user_id)},
            created_at=older,
            updated_at=older,
            archived_at=older,
        ),
        ActivityLogArchive(
            action=ActivityAction.READ,
            resource_type="document",
            resource_id=resources.other_document_id,
            details={"owner": "organization-b"},
            created_at=older,
            updated_at=older,
            archived_at=older,
        ),
        ActivityLogArchive(
            action=ActivityAction.READ,
            resource_type="gateway_subject",
            resource_id=resources.owned_document_id,
            details={"gateway": True},
            created_at=older,
            updated_at=older,
            archived_at=older,
        ),
        ActivityLogArchive(
            action=ActivityAction.UPDATE,
            resource_type="privileged_mutation",
            resource_id=resources.owned_document_id,
            details={"protected": True},
            created_at=older,
            updated_at=older,
            archived_at=older,
        ),
    ]
    session.add_all([*live_rows, *archived_rows])
    await session.flush()
    expected_archived_ids = {row.id for row in live_rows[:3] if row.id is not None}
    recent_owned_row_id = live_rows[3].id
    old_owned_archive_id = archived_rows[0].id
    assert len(expected_archived_ids) == 3
    assert recent_owned_row_id is not None
    assert old_owned_archive_id is not None
    return _TenantMaintenanceRowIds(expected_archived_ids, recent_owned_row_id, old_owned_archive_id)


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("login_kind", ["service", "cli"])
@pytest.mark.parametrize("activity_logging_enabled", [False, True])
async def test_privileged_mutation_commits_with_business_change(
    session_maker: async_sessionmaker[AsyncSession],
    privileged_audit_sessions: PrivilegedAuditSessions,
    login_kind: str,
    activity_logging_enabled: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both principals flush one exact row in the same transaction in either setting."""
    monkeypatch.setattr(app_settings, "activity_logging_enabled", activity_logging_enabled)
    login = privileged_audit_sessions.service_login if login_kind == "service" else privileged_audit_sessions.cli_login
    runtime = privileged_audit_sessions.service if login_kind == "service" else privileged_audit_sessions.cli
    organization_id = await _seed_organization(session_maker)
    audit_target_id = organization_id if login_kind == "service" else uuid4()
    event = (
        _organization_event(login, organization_id)
        if login_kind == "service"
        else _operator_recovery_event(login, audit_target_id)
    )

    async with runtime() as session, session.begin():
        await session.execute(
            text("UPDATE organization SET enabled = false WHERE id = :organization_id"),
            {"organization_id": organization_id},
        )
        assert (
            await session.scalar(select(col(Organization.enabled)).where(col(Organization.id) == organization_id))
            is False
        )
        await record_privileged_mutation(session, event)

        assert await _read_enabled(session_maker, organization_id) is True
        assert await _rows_for_target(session_maker, audit_target_id) == []

    assert await _read_enabled(session_maker, organization_id) is False
    rows = await _rows_for_target(session_maker, audit_target_id)
    assert len(rows) == 1
    row = rows[0]
    assert row.id is not None
    assert row.created_at is not None
    assert row.action == ActivityAction.UPDATE
    assert row.resource_type == "privileged_mutation"
    assert row.resource_id == audit_target_id
    if login_kind == "service":
        assert event.operator_id is not None
        expected_details = {
            "actor_kind": "operator",
            "operator_id": str(event.operator_id),
            "operation": "organization_suspension",
            "target_kind": "organization",
            "organization_id": str(organization_id),
            "request_id": str(event.request_id),
            "reason_code": "organization_suspension",
            "enabled_before": True,
            "enabled_after": False,
        }
        assert "executor_name" not in row.details
    else:
        expected_details = {
            "actor_kind": "executor",
            "executor_name": login,
            "operation": "operator_recovery",
            "target_kind": "operator",
            "request_id": str(event.request_id),
            "reason_code": "operator_recovery",
            "role_before": "platform_admin",
            "role_after": "platform_superadmin",
        }
        assert "operator_id" not in row.details
    assert row.details == expected_details


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("login_kind", ["service", "cli"])
async def test_failure_after_audit_flush_rolls_back_both_writes(
    session_maker: async_sessionmaker[AsyncSession],
    privileged_audit_sessions: PrivilegedAuditSessions,
    login_kind: str,
) -> None:
    """A post-flush caller failure removes the business write and its audit row."""
    login = privileged_audit_sessions.service_login if login_kind == "service" else privileged_audit_sessions.cli_login
    runtime = privileged_audit_sessions.service if login_kind == "service" else privileged_audit_sessions.cli
    organization_id = await _seed_organization(session_maker)
    audit_target_id = organization_id if login_kind == "service" else uuid4()
    event = (
        _organization_event(login, organization_id)
        if login_kind == "service"
        else _operator_recovery_event(login, audit_target_id)
    )

    async def fail_after_flush() -> None:
        async with runtime() as session, session.begin():
            await session.execute(
                text("UPDATE organization SET enabled = false WHERE id = :organization_id"),
                {"organization_id": organization_id},
            )
            executed_audit_inserts: list[str] = []
            connection = await session.connection()

            def capture_audit_insert(
                _connection: object,
                _cursor: object,
                statement: str,
                _parameters: object,
                _context: object,
                _executemany: bool,
            ) -> None:
                if "insert into activity_log" in statement.lower():
                    executed_audit_inserts.append(statement)

            sqlalchemy_event.listen(connection.sync_connection, "after_cursor_execute", capture_audit_insert)
            try:
                await record_privileged_mutation(session, event)
            finally:
                sqlalchemy_event.remove(connection.sync_connection, "after_cursor_execute", capture_audit_insert)
            assert len(executed_audit_inserts) == 1
            message = "caller failed after flush"
            raise RuntimeError(message)

    with pytest.raises(RuntimeError, match="caller failed after flush"):
        await fail_after_flush()

    assert await _read_enabled(session_maker, organization_id) is True
    assert await _rows_for_target(session_maker, audit_target_id) == []


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("login_kind", ["service", "cli"])
async def test_missing_insert_grant_fails_at_postgres_insert_and_rolls_back(
    database_url: str,
    session_maker: async_sessionmaker[AsyncSession],
    privileged_audit_sessions: PrivilegedAuditSessions,
    login_kind: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A revoked column grant reaches the INSERT and raises PostgreSQL 42501."""
    monkeypatch.setattr(app_settings, "activity_logging_enabled", False)
    login = privileged_audit_sessions.service_login if login_kind == "service" else privileged_audit_sessions.cli_login
    runtime = privileged_audit_sessions.service if login_kind == "service" else privileged_audit_sessions.cli
    organization_id = await _seed_organization(session_maker)
    event = _organization_event(login, organization_id)
    with _admin_connection(database_url) as admin:
        admin.execute(
            sql.SQL(
                "REVOKE INSERT (action, resource_type, resource_id, details) ON TABLE public.activity_log FROM {}"
            ).format(sql.Identifier(login))
        )

    async def update_and_record() -> None:
        async with runtime() as session, session.begin():
            await session.execute(
                text("UPDATE organization SET enabled = false WHERE id = :organization_id"),
                {"organization_id": organization_id},
            )
            assert (
                await session.scalar(select(col(Organization.enabled)).where(col(Organization.id) == organization_id))
                is False
            )
            await record_privileged_mutation(session, event)

    with pytest.raises(DBAPIError) as insert_error:
        await update_and_record()
    assert getattr(insert_error.value.orig, "sqlstate", None) == "42501"
    statement = insert_error.value.statement
    assert statement is not None
    assert "insert into activity_log" in statement.lower()
    assert await _read_enabled(session_maker, organization_id) is True
    assert await _rows_for_target(session_maker, organization_id) == []


@pytest.mark.integration
@pytest.mark.asyncio
async def test_writer_rejects_owner_and_effective_single_column_update(
    database_url: str,
    session_maker: async_sessionmaker[AsyncSession],
    privileged_audit_sessions: PrivilegedAuditSessions,
) -> None:
    """Owner and a direct column UPDATE grant fail the writer's catalog proof."""
    organization_id = await _seed_organization(session_maker)
    event = _organization_event(privileged_audit_sessions.service_login, organization_id)
    async with session_maker() as owner_session, owner_session.begin():
        with pytest.raises(PrivilegedAuditError):
            await record_privileged_mutation(owner_session, event)

    login = privileged_audit_sessions.service_login
    with _admin_connection(database_url) as admin:
        admin.execute(
            sql.SQL("GRANT UPDATE (details) ON TABLE public.activity_log TO {}").format(sql.Identifier(login))
        )
    try:
        async with privileged_audit_sessions.service() as session, session.begin():
            with pytest.raises(PrivilegedAuditError):
                await record_privileged_mutation(session, event)
    finally:
        with _admin_connection(database_url) as admin:
            admin.execute(
                sql.SQL("REVOKE UPDATE (details) ON TABLE public.activity_log FROM {}").format(sql.Identifier(login))
            )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_writer_rejects_switched_and_inherited_role_access(
    database_url: str,
    session_maker: async_sessionmaker[AsyncSession],
    privileged_audit_sessions: PrivilegedAuditSessions,
) -> None:
    """A switchable role membership is rejected even when it can reach audit rights."""
    service_login = privileged_audit_sessions.service_login
    cli_login = privileged_audit_sessions.cli_login
    organization_id = await _seed_organization(session_maker)
    event = _organization_event(cli_login, organization_id)
    with _admin_connection(database_url) as admin:
        admin.execute(sql.SQL("GRANT {} TO {}").format(sql.Identifier(service_login), sql.Identifier(cli_login)))
    try:

        async def switch_and_write() -> None:
            async with privileged_audit_sessions.cli() as session, session.begin():
                await session.execute(text(f'SET LOCAL ROLE "{service_login}"'))
                await record_privileged_mutation(session, event)

        with pytest.raises(PrivilegedAuditError):
            await switch_and_write()
    finally:
        with _admin_connection(database_url) as admin:
            admin.execute(
                sql.SQL("REVOKE {} FROM {}").format(sql.Identifier(service_login), sql.Identifier(cli_login))
            )

    inherited_role = f"audit_inherited_{uuid4().hex}"
    service_event = _organization_event(service_login, organization_id)
    with _admin_connection(database_url) as admin:
        admin.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(inherited_role)))
    try:
        with _admin_connection(database_url) as admin:
            admin.execute(
                sql.SQL("GRANT UPDATE (details) ON TABLE public.activity_log TO {}").format(
                    sql.Identifier(inherited_role)
                )
            )
            admin.execute(
                sql.SQL("GRANT {} TO {}").format(sql.Identifier(inherited_role), sql.Identifier(service_login))
            )
        async with privileged_audit_sessions.service() as session, session.begin():
            with pytest.raises(PrivilegedAuditError):
                await record_privileged_mutation(session, service_event)
    finally:
        with _admin_connection(database_url) as admin:
            admin.execute(
                sql.SQL("REVOKE {} FROM {}").format(sql.Identifier(inherited_role), sql.Identifier(service_login))
            )
            admin.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(inherited_role)))
            admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(inherited_role)))


@pytest.mark.integration
@pytest.mark.asyncio
async def test_writer_rejects_membership_that_reaches_activity_owner(
    database_url: str,
    session_maker: async_sessionmaker[AsyncSession],
    privileged_audit_sessions: PrivilegedAuditSessions,
) -> None:
    """A runtime principal cannot inherit the live history table's owner role."""
    service_login = privileged_audit_sessions.service_login
    organization_id = await _seed_organization(session_maker)
    event = _organization_event(service_login, organization_id)
    with _admin_connection(database_url) as admin:
        row = admin.execute(
            "SELECT pg_catalog.pg_get_userbyid(relowner) "
            "FROM pg_catalog.pg_class WHERE oid = 'public.activity_log'::regclass"
        ).fetchone()
        assert row is not None
        owner_role = str(row[0])
        assert owner_role != service_login
        admin.execute(sql.SQL("GRANT {} TO {}").format(sql.Identifier(owner_role), sql.Identifier(service_login)))
    try:
        async with privileged_audit_sessions.service() as session, session.begin():
            with pytest.raises(PrivilegedAuditError):
                await record_privileged_mutation(session, event)
    finally:
        with _admin_connection(database_url) as admin:
            admin.execute(
                sql.SQL("REVOKE {} FROM {}").format(sql.Identifier(owner_role), sql.Identifier(service_login))
            )


@pytest.mark.integration
def test_login_helper_cleans_role_after_fixture_setup_failure(database_url: str) -> None:
    """A setup failure after CREATE ROLE does not leak its unique login."""
    login = f"audit_cli_{uuid4().hex}"

    def fail_after_login_creation() -> None:
        with _login(database_url, login):
            message = "fixture failed after login creation"
            raise RuntimeError(message)

    with pytest.raises(RuntimeError, match="fixture failed after login creation"):
        fail_after_login_creation()
    with _admin_connection(database_url) as admin:
        row = admin.execute("SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = %s", (login,)).fetchone()
    assert row is None


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("login_kind", ["service", "cli"])
async def test_direct_mutations_are_denied_and_prior_rows_survive(
    session_maker: async_sessionmaker[AsyncSession],
    privileged_audit_sessions: PrivilegedAuditSessions,
    login_kind: str,
) -> None:
    """Both runtime logins cannot update, delete, or truncate either audit relation."""
    runtime = privileged_audit_sessions.service if login_kind == "service" else privileged_audit_sessions.cli
    target_id = uuid4()
    now = datetime.now(UTC)
    async with session_maker() as session, session.begin():
        session.add_all(
            [
                ActivityLog(
                    action=ActivityAction.UPDATE,
                    resource_type="privileged_mutation",
                    resource_id=target_id,
                    details={"reason_code": "operator_recovery"},
                    created_at=now,
                    updated_at=now,
                ),
                ActivityLog(
                    action=ActivityAction.CREATE,
                    resource_type="user",
                    resource_id=target_id,
                    details={"ordinary": True},
                    created_at=now,
                    updated_at=now,
                ),
                ActivityLog(
                    action=ActivityAction.CREATE,
                    resource_type="gateway_subject",
                    resource_id=target_id,
                    details={"operator_id": "opaque"},
                    created_at=now,
                    updated_at=now,
                ),
                ActivityLogArchive(
                    action=ActivityAction.UPDATE,
                    resource_type="privileged_mutation",
                    resource_id=target_id,
                    details={"reason_code": "operator_recovery"},
                    archived_at=now,
                    created_at=now,
                    updated_at=now,
                ),
            ]
        )

    before_live = await _live_snapshot(session_maker, target_id)
    before_archive = await _archive_snapshot(session_maker, target_id)
    statements = (
        "UPDATE activity_log SET details = '{}'::jsonb",
        "DELETE FROM activity_log",
        "TRUNCATE activity_log",
        "UPDATE activity_log_archive SET details = '{}'::jsonb",
        "DELETE FROM activity_log_archive",
        "TRUNCATE activity_log_archive",
    )
    for statement in statements:
        with pytest.raises(DBAPIError) as error:
            async with runtime() as session, session.begin():
                await session.execute(text(statement))
        assert getattr(error.value.orig, "sqlstate", None) == "42501"

    assert await _live_snapshot(session_maker, target_id) == before_live
    assert await _archive_snapshot(session_maker, target_id) == before_archive
    assert before_live
    assert before_archive


@pytest.mark.integration
@pytest.mark.asyncio
async def test_committed_event_survives_later_failed_operation(
    session_maker: async_sessionmaker[AsyncSession],
    privileged_audit_sessions: PrivilegedAuditSessions,
) -> None:
    """A later denied write cannot roll back an already committed audit event."""
    organization_id = await _seed_organization(session_maker)
    event = _organization_event(privileged_audit_sessions.service_login, organization_id)
    async with privileged_audit_sessions.service() as session, session.begin():
        await session.execute(
            text("UPDATE organization SET enabled = false WHERE id = :organization_id"),
            {"organization_id": organization_id},
        )
        await record_privileged_mutation(session, event)

    committed_rows = await _rows_for_target(session_maker, organization_id)
    assert len(committed_rows) == 1
    with pytest.raises(DBAPIError):
        async with privileged_audit_sessions.service() as session, session.begin():
            await session.execute(text("DELETE FROM activity_log"))
    assert await _rows_for_target(session_maker, organization_id) == committed_rows


async def _live_snapshot(session_maker: async_sessionmaker[AsyncSession], target_id: UUID) -> list[tuple[object, ...]]:
    async with session_maker() as session:
        rows = await session.execute(
            select(
                col(ActivityLog.id),
                col(ActivityLog.action),
                col(ActivityLog.resource_type),
                col(ActivityLog.resource_id),
                col(ActivityLog.details),
                col(ActivityLog.created_at),
                col(ActivityLog.updated_at),
            ).where(col(ActivityLog.resource_id) == target_id)
        )
        return [tuple(row) for row in rows.all()]


async def _archive_snapshot(
    session_maker: async_sessionmaker[AsyncSession], target_id: UUID
) -> list[tuple[object, ...]]:
    async with session_maker() as session:
        rows = await session.execute(
            select(
                col(ActivityLogArchive.id),
                col(ActivityLogArchive.action),
                col(ActivityLogArchive.resource_type),
                col(ActivityLogArchive.resource_id),
                col(ActivityLogArchive.details),
                col(ActivityLogArchive.created_at),
                col(ActivityLogArchive.updated_at),
                col(ActivityLogArchive.archived_at),
            ).where(col(ActivityLogArchive.resource_id) == target_id)
        )
        return [tuple(row) for row in rows.all()]


async def _seed_activity_visibility(
    session_maker: async_sessionmaker[AsyncSession],
) -> tuple[UUID, UUID, UUID, datetime]:
    """Seed authorized, unauthorized, gateway, protected, and archived rows."""
    now = datetime.now(UTC)
    cutoff = now - timedelta(days=30)
    async with session_maker() as session, session.begin():
        authorized_org = Organization(name=f"authorized-{uuid4().hex}", enabled=True)
        other_org = Organization(name=f"other-{uuid4().hex}", enabled=True)
        session.add_all([authorized_org, other_org])
        await session.flush()
        assert authorized_org.id is not None
        assert other_org.id is not None
        authorized_org_id = authorized_org.id
        other_org_id = other_org.id
        authorized_doc = Document(
            filename="authorized.pdf",
            content_type="application/pdf",
            file_size=1,
            organization_id=authorized_org_id,
            storage_path=f"{authorized_org_id}/{uuid4().hex}",
            storage_url="https://storage.invalid/authorized",
        )
        unauthorized_doc = Document(
            filename="unauthorized.pdf",
            content_type="application/pdf",
            file_size=1,
            organization_id=other_org_id,
            storage_path=f"{other_org_id}/{uuid4().hex}",
            storage_url="https://storage.invalid/unauthorized",
        )
        session.add_all([authorized_doc, unauthorized_doc])
        await session.flush()
        assert authorized_doc.id is not None
        assert unauthorized_doc.id is not None
        authorized_id = authorized_doc.id
        unauthorized_id = unauthorized_doc.id
        session.add_all(
            [
                ActivityLog(
                    action=ActivityAction.READ,
                    resource_type="document",
                    resource_id=authorized_id,
                    details={"ordinary": True},
                    created_at=cutoff - timedelta(days=1),
                    updated_at=cutoff - timedelta(days=1),
                ),
                ActivityLog(
                    action=ActivityAction.READ,
                    resource_type="privileged_mutation",
                    resource_id=authorized_id,
                    details={"malformed_privileged_payload": {"raw": "must not serialize"}},
                    created_at=cutoff - timedelta(days=1),
                    updated_at=cutoff - timedelta(days=1),
                ),
                ActivityLog(
                    action=ActivityAction.UPDATE,
                    resource_type="document",
                    resource_id=authorized_id,
                    details={"ordinary": "second"},
                    created_at=now,
                    updated_at=now,
                ),
                ActivityLog(
                    action=ActivityAction.CREATE,
                    resource_type="document",
                    resource_id=unauthorized_id,
                    details={"ordinary": True},
                    created_at=now,
                    updated_at=now,
                ),
                ActivityLog(
                    action=ActivityAction.CREATE,
                    resource_type="gateway_subject",
                    resource_id=authorized_id,
                    details={"gateway": True},
                    created_at=now,
                    updated_at=now,
                ),
                ActivityLog(
                    action=ActivityAction.UPDATE,
                    resource_type="user",
                    resource_id=authorized_id,
                    details={"ordinary": "same UUID, different resource type"},
                    created_at=now,
                    updated_at=now,
                ),
                ActivityLogArchive(
                    action=ActivityAction.READ,
                    resource_type="document",
                    resource_id=authorized_id,
                    details={"ordinary": True},
                    archived_at=cutoff - timedelta(days=1),
                    created_at=cutoff - timedelta(days=1),
                    updated_at=cutoff - timedelta(days=1),
                ),
                ActivityLogArchive(
                    action=ActivityAction.READ,
                    resource_type="privileged_mutation",
                    resource_id=authorized_id,
                    details={"malformed_privileged_payload": ["hidden"]},
                    archived_at=cutoff - timedelta(days=1),
                    created_at=cutoff - timedelta(days=1),
                    updated_at=cutoff - timedelta(days=1),
                ),
                ActivityLogArchive(
                    action=ActivityAction.UPDATE,
                    resource_type="user",
                    resource_id=authorized_id,
                    details={"ordinary": "same UUID, different resource type"},
                    archived_at=cutoff - timedelta(days=1),
                    created_at=cutoff - timedelta(days=1),
                    updated_at=cutoff - timedelta(days=1),
                ),
                ActivityLogArchive(
                    action=ActivityAction.CREATE,
                    resource_type="gateway_subject",
                    resource_id=authorized_id,
                    details={"gateway": True},
                    archived_at=cutoff - timedelta(days=1),
                    created_at=cutoff - timedelta(days=1),
                    updated_at=cutoff - timedelta(days=1),
                ),
                ActivityLogArchive(
                    action=ActivityAction.CREATE,
                    resource_type="document",
                    resource_id=unauthorized_id,
                    details={"ordinary": "different tenant"},
                    archived_at=cutoff - timedelta(days=1),
                    created_at=cutoff - timedelta(days=1),
                    updated_at=cutoff - timedelta(days=1),
                ),
            ]
        )
    return authorized_org_id, other_org_id, authorized_id, cutoff


@pytest.mark.integration
@pytest.mark.asyncio
async def test_activity_predicates_hide_privileged_and_unauthorized_rows_and_preserve_retention(
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    """Tenant-authorized ordinary reads and retention omit reserved history."""
    authorized_org_id, other_org_id, authorized_id, cutoff = await _seed_activity_visibility(session_maker)

    authorized_resources = [
        ("document", authorized_id),
        # Deliberately over-broaden this input to prove the predicate's positive
        # allowlist still rejects protected and gateway records sharing the ID.
        ("privileged_mutation", authorized_id),
        ("gateway_subject", authorized_id),
    ]
    customer_predicate = customer_activity_predicate(authorized_resources)
    archived_customer_predicate = customer_activity_predicate(authorized_resources, archived=True)
    async with session_maker() as session:
        customer_rows = list(await session.scalars(select(ActivityLog).where(customer_predicate)))
        archived_customer_rows = list(
            await session.scalars(select(ActivityLogArchive).where(archived_customer_predicate))
        )
        customer_count = await session.scalar(select(func.count()).select_from(ActivityLog).where(customer_predicate))
        customer_page = list(
            await session.scalars(
                select(ActivityLog)
                .where(customer_predicate)
                .order_by(col(ActivityLog.created_at), col(ActivityLog.id))
                .limit(1)
            )
        )
        assert customer_count is not None
        page = Page[ActivityLogRead].create(
            items=[ActivityLogRead.model_validate(row) for row in customer_page],
            total=customer_count,
            params=Params(page=1, size=1),
        )
        serialized_page = json.dumps(jsonable_encoder(page), sort_keys=True)
        archived_customer_count = await session.scalar(
            select(func.count()).select_from(ActivityLogArchive).where(archived_customer_predicate)
        )
        private_rows = list(await session.scalars(select(ActivityLog).where(privileged_activity_predicate())))
        archived_private_rows = list(
            await session.scalars(select(ActivityLogArchive).where(privileged_activity_predicate(archived=True)))
        )

    async with session_maker() as session, session.begin():
        document = await session.get(Document, authorized_id)
        assert document is not None
        document.organization_id = other_org_id

    current_authorized_resources = select(literal("document"), col(Document.id)).where(
        col(Document.organization_id) == authorized_org_id
    )
    async with session_maker() as session:
        after_resource_revocation = list(
            await session.scalars(
                select(ActivityLogArchive).where(
                    customer_activity_predicate(current_authorized_resources, archived=True)
                )
            )
        )
    async with session_maker() as session, session.begin():
        document = await session.get(Document, authorized_id)
        assert document is not None
        document.organization_id = authorized_org_id

    async with session_maker() as session, session.begin():
        await session.execute(
            delete(ActivityLog).where(
                col(ActivityLog.created_at) < cutoff,
                ordinary_activity_maintenance_predicate(),
            )
        )
        await session.execute(
            delete(ActivityLogArchive).where(
                col(ActivityLogArchive.archived_at) < cutoff,
                ordinary_activity_maintenance_predicate(archived=True),
            )
        )

    async with session_maker() as session:
        old_live_after_retention = list(
            await session.scalars(
                select(ActivityLog).where(
                    col(ActivityLog.resource_id) == authorized_id,
                    col(ActivityLog.created_at) < cutoff,
                )
            )
        )
        old_archive_after_retention = list(
            await session.scalars(
                select(ActivityLogArchive).where(
                    col(ActivityLogArchive.resource_id) == authorized_id,
                    col(ActivityLogArchive.archived_at) < cutoff,
                )
            )
        )

    assert len(customer_rows) == 2
    assert {row.resource_id for row in customer_rows} == {authorized_id}
    assert all(row.resource_type == "document" for row in customer_rows)
    assert [row.resource_type for row in archived_customer_rows] == ["document"]
    assert customer_count == 2
    assert '"total": 2' in serialized_page
    assert serialized_page.count('"resource_type": "document"') == 1
    assert f'"resource_id": "{authorized_id}"' in serialized_page
    assert "malformed_privileged_payload" not in serialized_page
    assert "must not serialize" not in serialized_page
    assert archived_customer_count == 1
    assert not any(row.resource_id == authorized_id for row in after_resource_revocation)
    assert [row.resource_type for row in private_rows] == ["privileged_mutation"]
    assert [row.resource_type for row in archived_private_rows] == ["privileged_mutation"]
    assert [row.resource_type for row in old_live_after_retention] == ["privileged_mutation"]
    assert [row.resource_type for row in old_archive_after_retention] == ["privileged_mutation"]
    assert any(row.resource_id == authorized_id and row.resource_type == "privileged_mutation" for row in private_rows)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_s3_archive_object_rows_recheck_current_exact_pair_authorization(
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    """Downloaded rows lose visibility after tenant access to their resource is revoked."""
    authorized_org_id, other_org_id, authorized_id, _ = await _seed_activity_visibility(session_maker)
    object_records: list[dict[str, object]] = [
        {"resource_type": "document", "resource_id": str(authorized_id), "details": {"ordinary": True}},
        {"resource_type": "document", "resource_id": str(uuid4()), "details": {"other tenant": True}},
        {"resource_type": "user", "resource_id": str(authorized_id), "details": {"same UUID": True}},
        {"resource_type": "gateway_subject", "resource_id": str(authorized_id), "details": {"gateway": True}},
        {"resource_type": "privileged_mutation", "resource_id": str(authorized_id), "details": {"private": True}},
    ]

    visible_records = await _filter_s3_records_for_tenant(session_maker, authorized_org_id, object_records)
    assert visible_records == [object_records[0]]

    async with session_maker() as session, session.begin():
        document = await session.get(Document, authorized_id)
        assert document is not None
        document.organization_id = other_org_id

    revoked_records = await _filter_s3_records_for_tenant(session_maker, authorized_org_id, object_records)
    assert revoked_records == []


@pytest.mark.integration
@pytest.mark.asyncio
async def test_tenant_maintenance_excludes_shared_user_and_other_tenant_rows(
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    """Per-tenant copy and deletion retain global, second-tenant, and gateway history."""
    now = datetime.now(UTC)
    archive_cutoff = now - timedelta(days=30)
    delete_cutoff = now - timedelta(days=10)
    async with session_maker() as session, session.begin():
        resources = await _seed_tenant_maintenance_resources(session)
        row_ids = await _seed_tenant_maintenance_rows(session, resources, archive_cutoff, delete_cutoff)
        maintainable_resources = _tenant_maintainable_activity_resources(resources.org_a_id)
        eligible_rows = list(
            await session.scalars(
                select(col(ActivityLog.id)).where(
                    customer_activity_predicate(maintainable_resources),
                    ordinary_activity_maintenance_predicate(),
                    col(ActivityLog.created_at) < archive_cutoff,
                )
            )
        )
        assert set(eligible_rows) == row_ids.expected_archived_ids

        await _archive_exact_tenant_batch(
            session, maintainable_resources, row_ids.expected_archived_ids, archive_cutoff
        )

        tenant_deleted_ids = set(
            await session.scalars(
                delete(ActivityLog)
                .where(
                    customer_activity_predicate(maintainable_resources),
                    ordinary_activity_maintenance_predicate(),
                    col(ActivityLog.created_at) < delete_cutoff,
                )
                .returning(col(ActivityLog.id))
            )
        )
        assert tenant_deleted_ids == {row_ids.recent_owned_row_id}
        archived_deleted_ids = set(
            await session.scalars(
                delete(ActivityLogArchive)
                .where(
                    customer_activity_predicate(maintainable_resources, archived=True),
                    ordinary_activity_maintenance_predicate(archived=True),
                    col(ActivityLogArchive.archived_at) < delete_cutoff,
                )
                .returning(col(ActivityLogArchive.id))
            )
        )
        assert archived_deleted_ids == {row_ids.old_owned_archive_id}
        remaining_copied_ids = set(
            await session.scalars(
                select(col(ActivityLogArchive.id)).where(col(ActivityLogArchive.id).in_(row_ids.expected_archived_ids))
            )
        )
        assert remaining_copied_ids == row_ids.expected_archived_ids

    await _assert_tenant_maintenance_snapshots(
        session_maker,
        resources.shared_user_id,
        resources.owned_document_id,
        resources.recent_owned_document_id,
        resources.other_document_id,
    )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_writer_requires_an_active_caller_transaction(
    privileged_audit_sessions: PrivilegedAuditSessions,
) -> None:
    """No independent transaction is opened for an out-of-transaction call."""
    organization_id = uuid4()
    event = _organization_event(privileged_audit_sessions.service_login, organization_id)
    async with privileged_audit_sessions.service() as session:
        assert not session.in_transaction()
        with pytest.raises(PrivilegedAuditError, match="active transaction"):
            await record_privileged_mutation(session, event)
