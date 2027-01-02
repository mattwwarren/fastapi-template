"""Transactional privileged audit writes and redacted security events."""

from __future__ import annotations

import logging
from collections.abc import Collection
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import and_, false, text, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.selectable import Select
from sqlmodel import col

from fastapi_template.models.activity_log import ActivityLog, ActivityLogArchive
from fastapi_template.models.privileged_audit import (
    PrivilegedMutation,
    PrivilegedSecurityEvent,
    SecurityEventKind,
)

LOGGER = logging.getLogger(__name__)
PRIVILEGED_RESOURCE_TYPE = "privileged_mutation"
CUSTOMER_RESOURCE_TYPES = ("user", "organization", "membership", "document")


class PrivilegedAuditError(RuntimeError):
    """The database session or principal cannot safely write privileged history."""


_IDENTITY_QUERY = text(
    """
    WITH RECURSIVE identity_roles(role_oid) AS (
        SELECT role.oid
        FROM pg_catalog.pg_roles AS role
        WHERE role.rolname = session_user
        UNION
        SELECT membership.roleid
        FROM pg_catalog.pg_auth_members AS membership
        JOIN identity_roles AS reachable ON reachable.role_oid = membership.member
    )
    SELECT
        session_user::text = current_user::text
        AND system_user = 'scram-sha-256:' || session_user
        AND principal.rolcanlogin
        AND NOT principal.rolsuper
        AND NOT principal.rolcreatedb
        AND NOT principal.rolcreaterole
        AND NOT principal.rolreplication
        AND NOT principal.rolbypassrls
        AND NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_auth_members AS membership
            JOIN identity_roles AS reachable ON reachable.role_oid = membership.member
        )
        AND to_regclass('activity_log') = to_regclass('public.activity_log')
        AND to_regclass('public.activity_log_archive') IS NOT NULL
        AND NOT EXISTS (
            SELECT 1
            FROM pg_catalog.pg_class AS relation
            WHERE relation.oid IN (
                to_regclass('public.activity_log'),
                to_regclass('public.activity_log_archive')
            )
              AND relation.relowner IN (SELECT role_oid FROM identity_roles)
        )
        -- PostgreSQL itself enforces the required INSERT column grants. This
        -- leaves a revoked grant as SQLSTATE 42501 at the actual event insert.
        AND NOT has_table_privilege(session_user, 'public.activity_log', 'INSERT')
        AND NOT EXISTS (
            SELECT 1
            FROM pg_catalog.pg_attribute AS attribute
            WHERE attribute.attrelid = to_regclass('public.activity_log')
              AND attribute.attnum > 0
              AND NOT attribute.attisdropped
              AND attribute.attname NOT IN ('action', 'resource_type', 'resource_id', 'details')
              AND has_column_privilege(session_user, attribute.attrelid, attribute.attname, 'INSERT')
        )
        AND has_column_privilege(session_user, 'public.activity_log', 'id', 'SELECT')
        AND has_column_privilege(session_user, 'public.activity_log', 'created_at', 'SELECT')
        AND has_column_privilege(session_user, 'public.activity_log', 'updated_at', 'SELECT')
        AND NOT has_table_privilege(session_user, 'public.activity_log', 'SELECT')
        AND NOT EXISTS (
            SELECT 1
            FROM pg_catalog.pg_attribute AS attribute
            WHERE attribute.attrelid = to_regclass('public.activity_log')
              AND attribute.attnum > 0
              AND NOT attribute.attisdropped
              AND attribute.attname NOT IN ('id', 'created_at', 'updated_at')
              AND has_column_privilege(session_user, attribute.attrelid, attribute.attname, 'SELECT')
        )
        AND NOT has_table_privilege(session_user, 'public.activity_log', 'UPDATE')
        AND NOT has_any_column_privilege(session_user, 'public.activity_log', 'UPDATE')
        AND NOT has_table_privilege(session_user, 'public.activity_log', 'DELETE')
        AND NOT has_table_privilege(session_user, 'public.activity_log', 'TRUNCATE')
        AND NOT has_table_privilege(session_user, 'public.activity_log', 'TRIGGER')
        AND NOT has_table_privilege(session_user, 'public.activity_log_archive', 'SELECT')
        AND NOT has_table_privilege(session_user, 'public.activity_log_archive', 'INSERT')
        AND NOT has_table_privilege(session_user, 'public.activity_log_archive', 'UPDATE')
        AND NOT has_table_privilege(session_user, 'public.activity_log_archive', 'DELETE')
        AND NOT has_table_privilege(session_user, 'public.activity_log_archive', 'TRUNCATE')
        AND NOT has_table_privilege(session_user, 'public.activity_log_archive', 'TRIGGER')
        AND NOT has_table_privilege(session_user, 'public.activity_log_archive', 'REFERENCES')
        AND NOT has_any_column_privilege(session_user, 'public.activity_log_archive', 'SELECT')
        AND NOT has_any_column_privilege(session_user, 'public.activity_log_archive', 'INSERT')
        AND NOT has_any_column_privilege(session_user, 'public.activity_log_archive', 'UPDATE')
        AND NOT has_any_column_privilege(session_user, 'public.activity_log_archive', 'REFERENCES')
        AND (
            (:actor_kind = 'executor' AND session_user::text = :executor_name
             AND session_user ~ '^audit_cli_[0-9a-f]{32}$')
            OR (:actor_kind = 'operator' AND session_user ~ '^audit_service_[0-9a-f]{32}$')
        ) AS safe_writer
    FROM pg_catalog.pg_roles AS principal
    WHERE principal.rolname = session_user
    """
)


async def record_privileged_mutation(session: AsyncSession, event: PrivilegedMutation) -> None:
    """Stage one validated event in the caller's active transaction and flush it."""
    if not session.in_transaction():
        msg = "privileged mutation audit requires the caller's active transaction"
        raise PrivilegedAuditError(msg)
    if not isinstance(event, PrivilegedMutation):
        msg = "event must be a PrivilegedMutation"
        raise TypeError(msg)
    try:
        # Read raw field values directly. model_dump() can warn with an invalid
        # model_copy value before validation gets a chance to reject it.
        event = PrivilegedMutation.model_validate(event.__dict__)
    except ValidationError:
        msg = "event must be a valid PrivilegedMutation"
        raise PrivilegedAuditError(msg) from None
    details = event.details_projection()
    result = await session.execute(
        _IDENTITY_QUERY,
        {
            "actor_kind": event.actor_kind.value,
            "executor_name": event.executor_name,
        },
    )
    if result.scalar_one_or_none() is not True:
        msg = "database principal does not have the dedicated append-only audit grants"
        raise PrivilegedAuditError(msg)
    session.add(
        ActivityLog(
            action=event.action,
            resource_type=PRIVILEGED_RESOURCE_TYPE,
            resource_id=event.target_id,
            details=details,
        )
    )
    await session.flush()


def privileged_activity_predicate(*, archived: bool = False) -> ColumnElement[bool]:
    """Select only protected events from the live or archived relation."""
    if archived:
        return col(ActivityLogArchive.resource_type) == PRIVILEGED_RESOURCE_TYPE
    return col(ActivityLog.resource_type) == PRIVILEGED_RESOURCE_TYPE


def customer_activity_predicate(
    authorized_resources: Collection[tuple[str, UUID]] | Select[str, UUID | None], *, archived: bool = False
) -> ColumnElement[bool]:
    """Select ordinary customer events for tenant-authorized type and ID pairs.

    Callers pass pairs from a tenant-scoped resource query or that query as a
    SQL select. Keeping type and ID together prevents a matching UUID on another
    resource type from becoming visible. Apply before paging, aggregates, or
    conversion.
    """
    if not isinstance(authorized_resources, Select) and not authorized_resources:
        return false()
    if archived:
        return and_(
            col(ActivityLogArchive.resource_type).in_(CUSTOMER_RESOURCE_TYPES),
            tuple_(
                col(ActivityLogArchive.resource_type),
                col(ActivityLogArchive.resource_id),
            ).in_(authorized_resources),
        )
    return and_(
        col(ActivityLog.resource_type).in_(CUSTOMER_RESOURCE_TYPES),
        tuple_(col(ActivityLog.resource_type), col(ActivityLog.resource_id)).in_(authorized_resources),
    )


def ordinary_activity_maintenance_predicate(*, archived: bool = False) -> ColumnElement[bool]:
    """Keep protected events out of ordinary archival and deletion operations."""
    if archived:
        return col(ActivityLogArchive.resource_type) != PRIVILEGED_RESOURCE_TYPE
    return col(ActivityLog.resource_type) != PRIVILEGED_RESOURCE_TYPE


def _event_message(kind: SecurityEventKind) -> tuple[int, str]:
    """Map each security outcome to its fixed message and severity."""
    if kind == SecurityEventKind.INSPECTED:
        return logging.INFO, "privileged history inspected"
    if kind == SecurityEventKind.SEARCHED:
        return logging.INFO, "privileged history searched"
    if kind == SecurityEventKind.REFUSED:
        return logging.WARNING, "privileged operation refused"
    if kind == SecurityEventKind.AUTHENTICATION_FAILED:
        return logging.WARNING, "privileged authentication failed"
    return logging.WARNING, "privileged emergency action reported"


def log_privileged_security_event(event: PrivilegedSecurityEvent) -> None:
    """Emit a fixed security event without ambient context or raw request data."""
    if not isinstance(event, PrivilegedSecurityEvent):
        msg = "event must be a PrivilegedSecurityEvent"
        raise TypeError(msg)
    try:
        # model_copy() and model_construct() bypass validation. Revalidate the
        # raw fields before reading enums, and replace Pydantic's field-location
        # errors so an untrusted extra key cannot be echoed to the caller.
        event = PrivilegedSecurityEvent.model_validate(event.__dict__)
    except ValidationError:
        msg = "event must be a valid PrivilegedSecurityEvent"
        raise ValueError(msg) from None

    level, message = _event_message(event.kind)
    extra = {
        "security_event_kind": event.kind.value,
        "security_source": event.source.value,
        "outcome": event.outcome.value,
    }
    if event.operation is not None:
        extra["operation"] = event.operation.value
    if event.target_kind is not None:
        extra["target_kind"] = event.target_kind.value
    if event.reason_code is not None:
        extra["reason_code"] = event.reason_code.value
    LOGGER.log(
        level,
        message,
        extra=extra,
    )
