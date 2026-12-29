"""Membership data access helpers for services and endpoints."""

from collections.abc import Sequence
from typing import cast
from uuid import UUID

from sqlalchemy import ColumnElement, CursorResult, ScalarSelect, and_, delete, func, or_, select
from sqlalchemy.exc import NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from fastapi_template.core.config import settings
from fastapi_template.core.metrics import (
    active_memberships_gauge,
    memberships_created_total,
)
from fastapi_template.models.membership import (
    Membership,
    MembershipCreate,
    MembershipRole,
    MembershipUpdate,
)
from fastapi_template.models.organization import Organization
from fastapi_template.models.user import User

LAST_OWNER_DETAIL = "Cannot remove the last owner of an organization. Assign another owner first."


class LastOwnerError(RuntimeError):
    """Raised when a membership mutation would remove an organization's last owner."""

    def __init__(self) -> None:
        super().__init__(LAST_OWNER_DETAIL)


SELF_DISABLE_OWNER_DETAIL = (
    "Cannot disable account while you are the only enabled owner of an enabled organization. "
    "Assign another enabled owner or disable that organization first."
)


class SelfDisableLastOwnerError(RuntimeError):
    """Raised when account disablement would strand an enabled organization."""

    def __init__(self) -> None:
        super().__init__(SELF_DISABLE_OWNER_DETAIL)


def user_org_ids_stmt(user_id: UUID, *, include_disabled: bool = False) -> ScalarSelect[UUID]:
    """Build organization IDs visible through enabled memberships by default."""
    statement = select(col(Membership.organization_id)).where(col(Membership.user_id) == user_id)
    if not include_disabled:
        statement = statement.join(Organization, col(Organization.id) == col(Membership.organization_id)).where(
            col(Organization.enabled).is_(True)
        )
    return statement.scalar_subquery()


async def lock_organization_ids(
    session: AsyncSession,
    organization_ids: Sequence[UUID] | ScalarSelect[UUID],
) -> list[UUID]:
    """Lock existing organization rows in UUID order and return their IDs."""
    result = await session.execute(
        select(col(Organization.id))
        .where(col(Organization.id).in_(organization_ids))
        .order_by(col(Organization.id))
        # Why: FOR NO KEY UPDATE, so foreign-key inserts (e.g. a document held open
        # during its storage upload) neither block this lock nor wait behind it.
        .with_for_update(key_share=True)
    )
    locked_ids: list[UUID] = []
    for organization_id in result.scalars().all():
        if organization_id is None:
            error_msg = "Persisted organization is missing its application ID"
            raise RuntimeError(error_msg)
        locked_ids.append(organization_id)
    return locked_ids


async def ensure_owner_remains(
    session: AsyncSession,
    organization_ids: Sequence[UUID],
    user_id: UUID,
    *,
    self_disable: bool = False,
) -> None:
    """Protect enabled owners and, for destructive changes, retained owner rows."""
    if not organization_ids:
        return

    owner_count = func.count(col(Membership.id))
    enabled_owner_count = func.count(col(Membership.id)).filter(col(User.enabled).is_(True))
    affected_owner_count = func.count(col(Membership.id)).filter(col(Membership.user_id) == user_id)
    affected_enabled_owner_count = func.count(col(Membership.id)).filter(
        and_(col(Membership.user_id) == user_id, col(User.enabled).is_(True))
    )
    strands_enabled_organization = and_(
        col(Organization.enabled).is_(True),
        enabled_owner_count == 1,
        affected_enabled_owner_count == 1,
    )
    removes_last_owner_row = and_(owner_count == 1, affected_owner_count == 1)
    # Self-disable keeps the OWNER row, so only destructive changes guard it.
    blocked = (
        strands_enabled_organization if self_disable else or_(removes_last_owner_row, strands_enabled_organization)
    )
    blocked_organization_id = await session.scalar(
        select(col(Membership.organization_id))
        .join(User, col(User.id) == col(Membership.user_id))
        .join(Organization, col(Organization.id) == col(Membership.organization_id))
        .where(
            col(Membership.organization_id).in_(organization_ids),
            col(Membership.role) == MembershipRole.OWNER,
        )
        .group_by(col(Membership.organization_id), col(Organization.enabled))
        .having(blocked)
        .limit(1)
    )
    if blocked_organization_id is None:
        return
    if self_disable:
        raise SelfDisableLastOwnerError
    raise LastOwnerError


async def get_membership(session: AsyncSession, membership_id: UUID) -> Membership | None:
    result = await session.execute(
        select(Membership)
        .join(Organization, col(Organization.id) == col(Membership.organization_id))
        .where(col(Membership.id) == membership_id, col(Organization.enabled).is_(True))
    )
    return result.scalar_one_or_none()


async def list_memberships(session: AsyncSession, offset: int = 0, limit: int = 100) -> list[Membership]:
    result = await session.execute(
        select(Membership)
        .join(Organization, col(Organization.id) == col(Membership.organization_id))
        .where(col(Organization.enabled).is_(True))
        .offset(offset)
        .limit(limit)
    )
    return list(result.scalars().all())


async def create_membership(session: AsyncSession, payload: MembershipCreate) -> Membership:
    """Create a new membership.

    Increments memberships_created_total counter and updates active_memberships_gauge
    after successful creation.
    """
    membership = Membership(**payload.model_dump())
    session.add(membership)
    await session.flush()
    await session.refresh(membership)

    # Record metrics after successful creation
    memberships_created_total.labels(environment=settings.environment).inc()
    active_memberships_gauge.labels(environment=settings.environment).inc()

    return membership


async def update_membership(session: AsyncSession, membership: Membership, payload: MembershipUpdate) -> Membership:
    """Update membership (primarily for role changes).

    Security Note:
        Caller MUST verify user has permission to update this membership.
        Typically this means:
        - User has OWNER role in the organization
        - User cannot escalate their own role (should be enforced at endpoint)
    """
    if membership.id is None:
        raise NoResultFound

    locked_organization_ids = await lock_organization_ids(session, [membership.organization_id])
    result = await session.execute(
        select(Membership)
        .where(
            col(Membership.id) == membership.id,
            col(Membership.organization_id) == membership.organization_id,
        )
        .execution_options(populate_existing=True)
    )
    current_membership = result.scalar_one()
    updates = payload.model_dump(exclude_unset=True)
    if "role" in updates and updates["role"] != MembershipRole.OWNER:
        await ensure_owner_remains(session, locked_organization_ids, current_membership.user_id)

    for field, value in updates.items():
        setattr(current_membership, field, value)
    session.add(current_membership)
    await session.flush()
    await session.refresh(current_membership)
    return current_membership


async def get_membership_role(
    session: AsyncSession,
    user_id: UUID,
    organization_id: UUID,
    *,
    allow_disabled_organization: bool = False,
    disabled_owner_only: bool = True,
) -> MembershipRole | None:
    """Return a user's role in an organization, or None when they are not a member.

    Args:
        session: Database session
        user_id: User UUID to check
        organization_id: Organization UUID to check

    Returns:
        The membership role, or None when no membership exists
    """
    organization_access: ColumnElement[bool] = col(Organization.enabled).is_(True)
    if allow_disabled_organization:
        disabled_access: ColumnElement[bool] = col(Organization.enabled).is_(False)
        if disabled_owner_only:
            disabled_access = and_(disabled_access, col(Membership.role) == MembershipRole.OWNER)
        organization_access = or_(organization_access, disabled_access)
    result = await session.execute(
        select(col(Membership.role))
        .join(User, col(User.id) == col(Membership.user_id))
        .join(Organization, col(Organization.id) == col(Membership.organization_id))
        .where(
            col(Membership.user_id) == user_id,
            col(Membership.organization_id) == organization_id,
            col(User.enabled).is_(True),
            organization_access,
        )
    )
    return result.scalar_one_or_none()


async def delete_membership(session: AsyncSession, membership: Membership) -> int:
    """Delete a membership.

    Decrements active_memberships_gauge after successful deletion.

    Returns the number of rows deleted (0 if already deleted by concurrent request, 1 if deleted).

    Security Note:
        Caller MUST verify user has permission to delete this membership.
        Typically this means:
        - User has ADMIN or OWNER role in the organization
    """
    if membership.id is None:
        return 0

    locked_organization_ids = await lock_organization_ids(session, [membership.organization_id])
    current_membership = await session.scalar(
        select(Membership)
        .where(
            col(Membership.id) == membership.id,
            col(Membership.organization_id) == membership.organization_id,
        )
        .execution_options(populate_existing=True)
    )
    if current_membership is None:
        return 0
    await ensure_owner_remains(session, locked_organization_ids, current_membership.user_id)

    # Use explicit DELETE statement to get rowcount for race condition handling.
    # AsyncSession.execute() is typed as returning Result, but a DML statement yields a
    # CursorResult at runtime — cast to read .rowcount without an attr-defined ignore.
    result = cast(
        CursorResult[tuple[object, ...]],
        await session.execute(
            delete(Membership).where(
                col(Membership.id) == current_membership.id,
                col(Membership.organization_id) == current_membership.organization_id,
            )
        ),
    )
    await session.flush()

    # Only decrement gauge if we actually deleted a row
    if result.rowcount and result.rowcount > 0:
        active_memberships_gauge.labels(environment=settings.environment).dec()

    return result.rowcount or 0
