"""User data access helpers for services and endpoints.

Metrics Usage Examples:
    This module demonstrates comprehensive Prometheus metrics integration:

    - Counters: users_created_total tracks total user creations
    - Histograms: database_query_duration_seconds tracks query performance
    - Gauges: Could track active_users_count (not implemented here)

    Metrics are recorded AFTER successful operations to ensure accuracy.
    Labels are used consistently (environment from settings.environment).
"""

import time
from uuid import UUID

from sqlalchemy.exc import NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select
from sqlmodel.sql.expression import SelectOfScalar

from fastapi_template.core.config import settings
from fastapi_template.core.metrics import (
    database_query_duration_seconds,
    users_created_total,
)
from fastapi_template.models.membership import Membership
from fastapi_template.models.organization import Organization
from fastapi_template.models.shared import CurrentUser
from fastapi_template.models.user import User, UserCreate, UserUpdate
from fastapi_template.services.membership_service import (
    ensure_owner_remains,
    lock_organization_ids,
    user_org_ids_stmt,
)


def visible_users_stmt(viewer: CurrentUser) -> SelectOfScalar[User]:
    """Build a user query scoped to the caller and selected organization."""
    statement = select(User)
    if viewer.organization_id is None:
        return statement.where(col(User.id) == viewer.id)

    return statement.join(Membership, col(Membership.user_id) == col(User.id)).where(
        col(Membership.organization_id) == viewer.organization_id,
        col(Membership.organization_id).in_(user_org_ids_stmt(viewer.id)),
    )


async def get_user(
    session: AsyncSession,
    user_id: UUID,
    *,
    viewer: CurrentUser | None = None,
) -> User | None:
    """Fetch a single user by ID.

    Demonstrates histogram metric usage for tracking database query duration.
    Uses time.perf_counter() for high-precision timing.

    Example metric output:
        database_query_duration_seconds{query_type="select"} 0.0023
    """
    # Record timing for database query using histogram
    start = time.perf_counter()
    statement = select(User).where(col(User.id) == user_id)
    if viewer is not None:
        statement = visible_users_stmt(viewer).where(col(User.id) == user_id)
    result = await session.execute(statement)
    duration = time.perf_counter() - start

    # Observe duration in histogram with query_type label
    database_query_duration_seconds.labels(query_type="select").observe(duration)

    return result.scalar_one_or_none()


async def get_user_by_kratos_identity_id(session: AsyncSession, identity_id: UUID) -> User | None:
    """Resolve a verified Kratos identity to its application user record."""
    start = time.perf_counter()
    result = await session.execute(
        select(User).where(col(User.kratos_identity_id) == identity_id, col(User.enabled).is_(True))
    )
    duration = time.perf_counter() - start
    database_query_duration_seconds.labels(query_type="select").observe(duration)
    return result.scalar_one_or_none()


async def list_users(session: AsyncSession, offset: int = 0, limit: int = 100) -> list[User]:
    result = await session.execute(select(User).offset(offset).limit(limit))
    return list(result.scalars().all())


async def create_user(session: AsyncSession, payload: UserCreate) -> User:
    """Create a new user.

    Demonstrates counter metric usage for tracking user creation events.
    Counter is incremented AFTER successful commit to ensure accuracy.

    Example metric output:
        users_created_total{environment="production"} 1234
        users_created_total{environment="staging"} 56

    Note:
        Metrics are recorded after successful operations only. If commit fails,
        the counter is not incremented, maintaining accurate totals.
    """
    user = User(**payload.model_dump())
    session.add(user)
    await session.flush()
    await session.refresh(user)

    # Increment counter AFTER successful creation
    # Label with environment to track metrics per deployment environment
    users_created_total.labels(environment=settings.environment).inc()

    return user


async def update_user(session: AsyncSession, user: User, payload: UserUpdate) -> User:
    updates = payload.model_dump(exclude_unset=True)
    for field, value in updates.items():
        setattr(user, field, value)
    session.add(user)
    await session.flush()
    await session.refresh(user)
    return user


async def delete_user(session: AsyncSession, user: User) -> None:
    if user.id is None:
        raise NoResultFound

    persisted_user = await session.scalar(
        select(User).where(col(User.id) == user.id).with_for_update().execution_options(populate_existing=True)
    )
    if persisted_user is None or persisted_user.id is None:
        raise NoResultFound

    organization_ids = await lock_organization_ids(
        session,
        user_org_ids_stmt(persisted_user.id, include_disabled=True),
    )
    await ensure_owner_remains(session, organization_ids, persisted_user.id)
    await session.delete(persisted_user)
    await session.flush()


async def disable_self(session: AsyncSession, user_id: UUID) -> None:
    """Disable an account after serializing its organization ownership checks."""
    persisted_user = await session.scalar(
        select(User)
        .where(col(User.id) == user_id, col(User.enabled).is_(True))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if persisted_user is None or persisted_user.id is None:
        raise NoResultFound

    organization_ids = await lock_organization_ids(
        session,
        user_org_ids_stmt(persisted_user.id, include_disabled=True),
    )
    await ensure_owner_remains(session, organization_ids, persisted_user.id, self_disable=True)
    persisted_user.enabled = False
    session.add(persisted_user)
    await session.flush()


async def list_organizations_for_user(session: AsyncSession, user_id: UUID) -> list[Organization]:
    result = await session.execute(
        select(Organization)
        .join(
            Membership,
            col(Membership.organization_id) == col(Organization.id),
        )
        .where(col(Membership.user_id) == user_id)
        .where(col(Organization.enabled).is_(True))
    )
    return list(result.scalars().all())


async def list_organizations_for_users(
    session: AsyncSession,
    user_ids: list[UUID],
    *,
    organization_id: UUID | None = None,
) -> dict[UUID, list[Organization]]:
    if not user_ids:
        return {}
    statement = (
        select(col(Membership.user_id), Organization)
        .join(
            Membership,
            col(Membership.organization_id) == col(Organization.id),
        )
        .where(col(Membership.user_id).in_(user_ids))
    )
    if organization_id is not None:
        statement = statement.where(col(Membership.organization_id) == organization_id)
    statement = statement.where(col(Organization.enabled).is_(True))
    result = await session.execute(statement)
    mapping: dict[UUID, list[Organization]] = {user_id: [] for user_id in user_ids}
    for user_id, organization in result.all():
        if user_id in mapping:
            mapping[user_id].append(organization)
    return mapping
