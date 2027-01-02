"""Admin and internal API endpoints.

SECURITY WARNING: All endpoints in this module are internal-only and MUST be
blocked from external access via Traefik or Ory Oathkeeper rules.

These endpoints are called by internal services (Ory Oathkeeper, Kratos) and should
never be accessible from the public internet.
"""

import hmac
import json
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, EmailStr, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from fastapi_template.db.session import get_session

# COPIER:PROFILE-ORY-BEGIN
from fastapi_template.models.gateway_policy import SERVICE_SLUG_PATTERN
from fastapi_template.models.membership import Membership, MembershipRole
from fastapi_template.models.organization import Organization
from fastapi_template.models.user import User
from fastapi_template.services.gateway_policy import GatewayDecisionReason, check_service_access

# COPIER:PROFILE-INTEGRATION-BEGIN
from fastapi_template.services.platform_operator import (
    IDENTITY_UNAVAILABLE_MESSAGE,
    is_external_identity_claim_conflict,
)

# COPIER:PROFILE-INTEGRATION-END
# COPIER:PROFILE-ORY-END

# COPIER:PROFILE-ORY-BEGIN
POLICY_UNAVAILABLE_DETAIL = "Policy authority unavailable"
REGISTRATION_UNAVAILABLE_DETAIL = "Registration authority unavailable"
SUBJECT_FORMAT_MESSAGE = "subject must be a canonical UUID"
# COPIER:PROFILE-ORY-END

# Internal endpoints (called by Ory Oathkeeper authorizer)
router = APIRouter(prefix="/_admin/internal", tags=["admin-internal"])

# Webhook endpoints (called by Ory Kratos)
webhooks_router = APIRouter(prefix="/_admin/webhooks/kratos", tags=["admin-webhooks"])


# COPIER:PROFILE-ORY-BEGIN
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
            msg = SUBJECT_FORMAT_MESSAGE
            raise ValueError(msg) from error
        if value != canonical:
            msg = SUBJECT_FORMAT_MESSAGE
            raise ValueError(msg)
        return value

    @field_validator("service_id")
    @classmethod
    def valid_service_id(cls, value: str) -> str:
        if not SERVICE_SLUG_PATTERN.fullmatch(value):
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
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=POLICY_UNAVAILABLE_DETAIL)
    values = request.headers.getlist("x-gateway-policy")
    # Compared as bytes: compare_digest raises on non-ASCII text, which a header can carry.
    if len(values) != 1 or not hmac.compare_digest(values[0].encode(), configuration.gateway_policy_token.encode()):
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
            detail=POLICY_UNAVAILABLE_DETAIL,
        ) from None
    if not decision.allowed:
        if decision.reason == GatewayDecisionReason.AUTHORITY_UNAVAILABLE:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=POLICY_UNAVAILABLE_DETAIL,
            )
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Service access denied")
    return {"allowed": True}


# COPIER:PROFILE-ORY-END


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


async def _authenticate_kratos_registration(request: Request) -> None:
    """Require the private credential assigned to the Kratos registration hook."""
    configuration = request.app.state.settings
    token = configuration.kratos_registration_token
    if token is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=REGISTRATION_UNAVAILABLE_DETAIL,
        )

    values = request.headers.getlist("x-kratos-registration")
    expected = token.get_secret_value().encode()
    if len(values) != 1 or not hmac.compare_digest(values[0].encode(), expected):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Registration caller rejected")


@webhooks_router.post("/registration", dependencies=[Depends(_authenticate_kratos_registration)])
async def handle_registration(
    payload: KratosRegistrationPayload,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, str]:
    """Handle Kratos registration webhook.

    SECURITY: Require the dedicated callback secret and restrict private network
    access to the serving Kratos workload. Public ingress must block this path.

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
    try:
        await session.flush()  # Get user.id
    except IntegrityError as error:
        if is_external_identity_claim_conflict(error):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=IDENTITY_UNAVAILABLE_MESSAGE,
            ) from None
        raise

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
