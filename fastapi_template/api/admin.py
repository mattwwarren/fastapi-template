"""Admin and internal API endpoints.

SECURITY WARNING: All endpoints in this module are internal-only and MUST be
blocked from external access via Traefik or Ory Oathkeeper rules.

These endpoints are called by internal services (Ory Oathkeeper, Kratos) and should
never be accessible from the public internet.
"""

import hmac
import json
import re
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, EmailStr, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from fastapi_template.core.config import settings
from fastapi_template.db.session import get_session
from fastapi_template.models.membership import Membership, MembershipRole
from fastapi_template.models.organization import Organization
from fastapi_template.models.user import User

# COPIER:PROFILE-ORY-BEGIN
from fastapi_template.services.gateway_policy import check_service_access
from fastapi_template.services.identity_service import IdentityResolver

# COPIER:PROFILE-ORY-END

# Internal endpoints (called by Ory Oathkeeper authorizer)
router = APIRouter(prefix="/_admin/internal", tags=["admin-internal"])

# Webhook endpoints (called by Ory Kratos)
webhooks_router = APIRouter(prefix="/_admin/webhooks/kratos", tags=["admin-webhooks"])


# COPIER:PROFILE-ORY-BEGIN
SERVICE_ID_PATTERN = re.compile(r"^[a-z][a-z0-9-]{0,62}$")


class GatewayServiceCheck(BaseModel):
    """Strict internal Oathkeeper request shape."""

    model_config = ConfigDict(extra="forbid", strict=True)

    subject: str
    service_id: str

    @field_validator("subject")
    @classmethod
    def canonical_subject(cls, value: str) -> str:
        try:
            canonical = str(UUID(value))
        except ValueError as error:
            msg = "subject must be a canonical UUID"
            raise ValueError(msg) from error
        if value != canonical:
            msg = "subject must be a canonical UUID"
            raise ValueError(msg)
        return value

    @field_validator("service_id")
    @classmethod
    def valid_service_id(cls, value: str) -> str:
        if not SERVICE_ID_PATTERN.fullmatch(value):
            msg = "service_id must be a literal service slug"
            raise ValueError(msg)
        return value


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            msg = "duplicate JSON key"
            raise ValueError(msg)
        result[key] = value
    return result


@router.post("/check-service", include_in_schema=False)
async def check_service(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, bool]:
    """Evaluate live service policy for Oathkeeper's verified identity payload."""
    configuration = request.app.state.settings
    if not configuration.kratos_admin_url or not configuration.gateway_policy_token:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Policy authority unavailable")
    values = request.headers.getlist("x-gateway-policy")
    if len(values) != 1 or not hmac.compare_digest(values[0], configuration.gateway_policy_token):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Policy caller rejected")

    try:
        payload = json.loads(await request.body(), object_pairs_hook=_unique_json_object)
        checked = GatewayServiceCheck.model_validate(payload)
    except json.JSONDecodeError, UnicodeDecodeError, ValueError, TypeError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Invalid policy request",
        ) from None

    try:
        decision = await check_service_access(session, configuration, UUID(checked.subject), checked.service_id)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Policy authority unavailable",
        ) from None
    if not decision.allowed:
        if decision.reason == "authority_unavailable":
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Policy authority unavailable",
            )
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Service access denied")
    return {"allowed": True}


# COPIER:PROFILE-ORY-END


@router.get("/check-org-membership")
async def check_org_membership(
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

    resolver = IdentityResolver()
    application_user_id = await resolver.resolve_kratos(session, str(user_id), settings.oathkeeper_issuer)
    if application_user_id is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unknown user identity")

    role = await resolver.membership_role(session, application_user_id, org_id)
    if role is None:
        error_msg = f"User {application_user_id} is not a member of organization {org_id}"
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=error_msg,
        )

    return {"allowed": True}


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
