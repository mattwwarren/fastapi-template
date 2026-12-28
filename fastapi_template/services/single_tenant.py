"""Provision and verify the generated shared single-tenant identity."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import exists, select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from fastapi_template.models.membership import Membership, MembershipRole
from fastapi_template.models.organization import Organization
from fastapi_template.models.user import ProviderIdentity, User

SHARED_ACTOR_EMAIL = "shared-actor@example.com"
SHARED_ACTOR_NAME = "Shared default actor"
SHARED_ORGANIZATION_NAME = "Standalone workspace"
SHARED_ACTOR_MISSING = "Reserved shared actor is missing"
SHARED_ACTOR_INCOMPATIBLE = "Reserved shared actor records are incompatible"
SHARED_ORGANIZATION_INCOMPATIBLE = "Reserved shared organization membership is incompatible"
SHARED_IDENTITY_CHANGED = "Reserved shared tenant identity changed after startup"
SHARED_ORGANIZATION_ID_MISSING = "Shared organization ID was not generated"


class SingleTenantInvariantError(RuntimeError):
    """Raised when reserved shared-tenant records are absent or incompatible."""


@dataclass(frozen=True)
class SingleTenantIdentity:
    """Stable database identity published after successful provisioning."""

    user_id: UUID
    organization_id: UUID


async def verify_single_tenant_identity(
    session: AsyncSession,
    expected_identity: SingleTenantIdentity | None = None,
) -> SingleTenantIdentity:
    """Read and validate the complete reserved-user membership set."""
    statement = (
        select(
            User,
            Membership,
            Organization,
            exists().where(col(ProviderIdentity.user_id) == col(User.id)).label("has_provider_link"),
        )
        .outerjoin(Membership, col(Membership.user_id) == col(User.id))
        .outerjoin(Organization, col(Organization.id) == col(Membership.organization_id))
        .where(col(User.email) == SHARED_ACTOR_EMAIL)
    )
    rows = (await session.execute(statement)).all()
    if not rows:
        raise SingleTenantInvariantError(SHARED_ACTOR_MISSING)

    user = rows[0][0]
    has_provider_link = rows[0][3]
    memberships = [(membership, organization) for _, membership, organization, _ in rows if membership is not None]
    if (
        user.id is None
        or user.name != SHARED_ACTOR_NAME
        or not user.enabled
        or user.kratos_identity_id is not None
        or has_provider_link
        or len(memberships) != 1
    ):
        raise SingleTenantInvariantError(SHARED_ACTOR_INCOMPATIBLE)

    membership, organization = memberships[0]
    if (
        organization is None
        or organization.id is None
        or organization.name != SHARED_ORGANIZATION_NAME
        or not organization.enabled
        or membership.role != MembershipRole.MEMBER
    ):
        raise SingleTenantInvariantError(SHARED_ORGANIZATION_INCOMPATIBLE)

    identity = SingleTenantIdentity(user_id=user.id, organization_id=organization.id)
    if expected_identity is not None and identity != expected_identity:
        raise SingleTenantInvariantError(SHARED_IDENTITY_CHANGED)
    return identity


async def provision_single_tenant_identity(session: AsyncSession) -> SingleTenantIdentity:
    """Atomically create the shared actor and workspace if the key is absent.

    The caller owns the transaction. PostgreSQL's unique email constraint
    serializes concurrent startup attempts; the subsequent verification query
    observes the committed winner under the normal READ COMMITTED isolation.
    """
    statement = (
        postgresql_insert(User)
        .values(
            email=SHARED_ACTOR_EMAIL,
            name=SHARED_ACTOR_NAME,
            kratos_identity_id=None,
        )
        .on_conflict_do_nothing(constraint="uq_app_user_email")
        .returning(col(User.id))
    )
    inserted_user_id = (await session.execute(statement)).scalar_one_or_none()

    if inserted_user_id is not None:
        organization = Organization(name=SHARED_ORGANIZATION_NAME)
        session.add(organization)
        await session.flush()
        if organization.id is None:
            raise SingleTenantInvariantError(SHARED_ORGANIZATION_ID_MISSING)

        session.add(
            Membership(
                user_id=inserted_user_id,
                organization_id=organization.id,
                role=MembershipRole.MEMBER,
            )
        )
        await session.flush()

    return await verify_single_tenant_identity(session)
