"""Request-scoped resolution of external identities to application users."""

from typing import Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col
from starlette.requests import Request

from fastapi_template.core.exemptions import disabled_organization_policy
from fastapi_template.models.membership import MembershipRole
from fastapi_template.models.user import ProviderIdentity, User
from fastapi_template.services.membership_service import get_membership_role
from fastapi_template.services.user_service import get_user_by_kratos_identity_id

DisabledOrganizationPolicy = Literal["deny", "owner", "membership"]


class IdentityResolver:
    """Cache scalar identity and membership results for one request or connection."""

    def __init__(
        self,
        *,
        disabled_organization_policy: DisabledOrganizationPolicy = "deny",
        disabled_organization_target_id: UUID | None = None,
    ) -> None:
        self.disabled_organization_policy = disabled_organization_policy
        self.disabled_organization_target_id = disabled_organization_target_id
        self._identity_ids: dict[tuple[str, str | None, str], UUID | None] = {}
        self._membership_roles: dict[tuple[UUID, UUID], MembershipRole | None] = {}

    @classmethod
    def for_request(cls, request: Request) -> IdentityResolver:
        """Apply the disabled-organization policy of the request's route."""
        # A scope without a method or path matches no recovery route, so it is denied.
        policy, target_id = disabled_organization_policy(
            request.scope.get("method", ""), request.url.path if "path" in request.scope else ""
        )
        return cls(disabled_organization_policy=policy, disabled_organization_target_id=target_id)

    async def resolve_kratos(
        self,
        session: AsyncSession,
        subject: str,
        issuer: str | None,
    ) -> UUID | None:
        """Resolve canonical Kratos UUID through the app user's provisioned link."""
        key = ("kratos", issuer, subject)
        if key not in self._identity_ids:
            try:
                identity_id = UUID(subject)
            except ValueError:
                self._identity_ids[key] = None
            else:
                user = await get_user_by_kratos_identity_id(session, identity_id)
                self._identity_ids[key] = user.id if user is not None else None
        return self._identity_ids[key]

    async def resolve_provider(
        self,
        session: AsyncSession,
        issuer: str,
        subject: str,
    ) -> UUID | None:
        """Resolve an exact issuer and subject pair without coercing the subject."""
        key = ("provider", issuer, subject)
        if key not in self._identity_ids:
            result = await session.execute(
                select(col(ProviderIdentity.user_id))
                .join(User, col(User.id) == col(ProviderIdentity.user_id))
                .where(
                    col(ProviderIdentity.issuer) == issuer,
                    col(ProviderIdentity.subject) == subject,
                    col(User.enabled).is_(True),
                )
            )
            self._identity_ids[key] = result.scalar_one_or_none()
        return self._identity_ids[key]

    async def membership_role(
        self,
        session: AsyncSession,
        user_id: UUID,
        organization_id: UUID,
    ) -> MembershipRole | None:
        """Return and cache the scalar role for one application user and organization."""
        key = (user_id, organization_id)
        if key not in self._membership_roles:
            disabled_access_matches = (
                self.disabled_organization_policy == "membership"
                or self.disabled_organization_target_id is None
                or self.disabled_organization_target_id == organization_id
            )
            self._membership_roles[key] = await get_membership_role(
                session,
                user_id,
                organization_id,
                allow_disabled_organization=(self.disabled_organization_policy != "deny" and disabled_access_matches),
                disabled_owner_only=self.disabled_organization_policy == "owner",
            )
        return self._membership_roles[key]
