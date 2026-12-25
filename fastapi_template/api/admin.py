"""Admin and internal API endpoints.

SECURITY WARNING: All endpoints in this module are internal-only and MUST be
blocked from external access via Traefik or Ory Oathkeeper rules.

These endpoints are called by internal services (Ory Oathkeeper, Kratos) and should
never be accessible from the public internet.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, status
from pydantic import BaseModel, ConfigDict, EmailStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from fastapi_template.core.auth import require_gateway_identity_headers
from fastapi_template.core.config import Settings
from fastapi_template.db.session import get_session
from fastapi_template.models.membership import Membership, MembershipRole
from fastapi_template.models.organization import Organization
from fastapi_template.models.user import User
from fastapi_template.services.identity_service import IdentityResolver

# Internal endpoints (called by Ory Oathkeeper authorizer)
router = APIRouter(prefix="/_admin/internal", tags=["admin-internal"])

# Webhook endpoints (called by Ory Kratos)
webhooks_router = APIRouter(prefix="/_admin/webhooks/kratos", tags=["admin-webhooks"])


@router.get("/check-org-membership")
async def check_org_membership(
    gateway_settings: Annotated[Settings, Depends(require_gateway_identity_headers)],
    x_user_id: Annotated[str, Header()],
    x_selected_org: Annotated[str, Header()],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, bool]:
    """Validate organization membership for Ory Oathkeeper authorizer.

    SECURITY: This endpoint MUST be blocked from external access via Traefik.
    Only Ory Oathkeeper (internal cluster traffic) should reach this.

    Ory Oathkeeper calls this endpoint to validate org membership before issuing JWT.
    If this returns 403, Ory Oathkeeper will not generate a JWT and the request fails.

    Args:
        x_user_id: User UUID from X-User-ID header (Kratos identity ID)
        x_selected_org: Organization UUID from X-Selected-Org header
        session: Database session

    Returns:
        {"allowed": True} if user is a member of the organization

    Raises:
        HTTPException: 400 if UUIDs are invalid format
        HTTPException: 401 if the Kratos identity is unmapped; 403 if user is not a member
    """
    try:
        user_id = UUID(x_user_id)
        org_id = UUID(x_selected_org)
    except ValueError as err:
        error_msg = "Invalid UUID format in headers"
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=error_msg,
        ) from err

    return await _check_gateway_membership(session, user_id, org_id, gateway_settings.oathkeeper_issuer)


class GatewayMembershipCheck(BaseModel):
    """Session identity and optional organization selection from remote_json."""

    model_config = ConfigDict(extra="forbid")

    subject: UUID
    # Caller-chosen text: parsed in the route, because a 422 here surfaces as a gateway 500.
    org_id: str | None = None


async def _check_gateway_membership(
    session: AsyncSession,
    subject_id: UUID,
    organization_id: UUID | None,
    issuer: str | None,
) -> dict[str, bool]:
    """Resolve a Kratos subject and optionally require selected-org membership."""
    resolver = IdentityResolver()
    application_user_id = await resolver.resolve_kratos(session, str(subject_id), issuer)
    if application_user_id is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unknown user identity")

    if organization_id is not None:
        role = await resolver.membership_role(session, application_user_id, organization_id)
        if role is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="User is not a member of the selected organization",
            )

    return {"allowed": True}


@router.post("/check-org-membership")
async def authorize_gateway_request(
    payload: GatewayMembershipCheck,
    gateway_settings: Annotated[Settings, Depends(require_gateway_identity_headers)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, bool]:
    """Authorize a session-derived Oathkeeper subject without logging an audit event.

    Oathkeeper's remote_json authorizer understands only 200 and 403 and turns any
    other status into a 500, so every refusal of the caller is a 403. An absent or
    empty selector selects no organization.
    """
    try:
        organization_id = UUID(payload.org_id) if payload.org_id else None
    except ValueError as err:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid organization selection") from err

    try:
        return await _check_gateway_membership(
            session,
            payload.subject,
            organization_id,
            gateway_settings.oathkeeper_issuer,
        )
    except HTTPException as err:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=err.detail) from err


class KratosIdentityTraits(BaseModel):
    """Kratos identity traits schema."""

    email: EmailStr
    name: dict[str, str] | None = None


class KratosIdentity(BaseModel):
    """Kratos identity payload."""

    id: str  # UUID as string from Kratos
    traits: KratosIdentityTraits


class KratosRegistrationPayload(BaseModel):
    """Kratos registration webhook payload."""

    identity: KratosIdentity


@webhooks_router.post("/registration")
async def handle_registration(
    payload: KratosRegistrationPayload,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, str]:
    """Handle Kratos registration webhook.

    SECURITY: This endpoint MUST be blocked from external access via Traefik.
    Only Ory Kratos (internal cluster traffic) should reach this.

    Called by Kratos after successful registration to create:
    1. app_user record with kratos_identity_id
    2. Default organization for new user
    3. Membership with OWNER role

    This endpoint is idempotent - duplicate calls will return existing user.

    Args:
        payload: Kratos registration payload with identity details
        session: Database session

    Returns:
        {"status": "created" or "already_exists", "user_id": UUID, "organization_id": UUID}

    Example payload from Kratos:
        {
          "identity": {
            "id": "550e8400-e29b-41d4-a716-446655440000",
            "traits": {
              "email": "user@example.com",
              "name": {"first": "John", "last": "Doe"}
            }
          }
        }
    """
    identity_id = UUID(payload.identity.id)
    email = payload.identity.traits.email

    # Extract name from traits (optional)
    name_parts = payload.identity.traits.name or {}
    first_name = name_parts.get("first", "")
    last_name = name_parts.get("last", "")
    full_name = f"{first_name} {last_name}".strip() or email.split("@")[0]

    # Check if user already exists (idempotency)
    result = await session.execute(select(User).where(col(User.kratos_identity_id) == identity_id))
    existing_user = result.scalar_one_or_none()

    if existing_user:
        # Get user's default organization
        membership_result = await session.execute(
            select(Membership)
            .where(col(Membership.user_id) == existing_user.id)
            .where(col(Membership.role) == MembershipRole.OWNER)
            .limit(1)
        )
        membership = membership_result.scalar_one_or_none()
        org_id = str(membership.organization_id) if membership else None

        return {
            "status": "already_exists",
            "user_id": str(existing_user.id),
            "organization_id": org_id or "",
        }

    # Create user
    user = User(
        email=email,
        name=full_name,
        kratos_identity_id=identity_id,
    )
    session.add(user)
    await session.flush()  # Get user.id

    # Create default organization
    org = Organization(name=f"{full_name}'s Organization")
    session.add(org)
    await session.flush()  # Get org.id

    if user.id is None or org.id is None:
        id_error_msg = "User/organization ID not assigned after flush"
        raise RuntimeError(id_error_msg)

    # Create OWNER membership
    membership = Membership(
        user_id=user.id,
        organization_id=org.id,
        role=MembershipRole.OWNER,
    )
    session.add(membership)

    await session.commit()

    return {
        "status": "created",
        "user_id": str(user.id),
        "organization_id": str(org.id),
    }
