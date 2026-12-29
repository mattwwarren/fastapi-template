"""Membership CRUD endpoints for user-organization relationships."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi_pagination import Page
from fastapi_pagination.ext.sqlalchemy import apaginate
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, NoResultFound
from sqlmodel import col

from fastapi_template.core import tenants as tenant_core
from fastapi_template.core.activity_logging import log_activity_decorator
from fastapi_template.core.pagination import ParamsDep
from fastapi_template.core.permissions import RequireAdmin, RequireOwner
from fastapi_template.db.session import SessionDep
from fastapi_template.models.activity_log import ActivityAction
from fastapi_template.models.membership import (
    Membership,
    MembershipCreate,
    MembershipRead,
    MembershipRole,
    MembershipUpdate,
)
from fastapi_template.services.membership_service import (
    LAST_OWNER_DETAIL,
    LastOwnerError,
    create_membership,
    delete_membership,
    get_membership,
    update_membership,
    user_org_ids_stmt,
)
from fastapi_template.services.organization_service import get_organization
from fastapi_template.services.user_service import get_user

router = APIRouter(prefix="/memberships", tags=["memberships"])


@router.post("", response_model=MembershipRead, status_code=status.HTTP_201_CREATED)
@log_activity_decorator(ActivityAction.CREATE, "membership")
async def create_membership_endpoint(
    payload: MembershipCreate,
    session: SessionDep,
    tenant: tenant_core.TenantDep,
    role_check: RequireAdmin,  # noqa: ARG001
) -> MembershipRead:
    """Add a member to the organization.

    Requires ADMIN role or higher (OWNER).
    """
    if tenant.gateway_mode:
        tenant_core.require_tenant_target(tenant, payload.organization_id)
    # Ownership is granted only from inside the organization being changed.
    if payload.role == MembershipRole.OWNER and (
        tenant.role != MembershipRole.OWNER or payload.organization_id != tenant.organization_id
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only an owner can grant the owner role",
        )
    if not tenant.gateway_mode:
        await tenant_core.validate_tenant_ownership(session, tenant, payload.organization_id)
    user = await get_user(session, payload.user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="User does not exist",
        )
    organization = await get_organization(session, payload.organization_id)
    if not organization:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Organization does not exist",
        )
    try:
        membership = await create_membership(session, payload)
    except IntegrityError as e:
        if "uq_membership_user_org" in str(e):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="User is already a member of this organization",
            ) from None
        raise
    return MembershipRead.model_validate(membership)


@router.get(
    "",
    response_model=Page[MembershipRead],
    dependencies=[Depends(tenant_core.set_repeatable_read)],
)
async def list_memberships_endpoint(
    session: SessionDep,
    params: ParamsDep,
    tenant: tenant_core.TenantDep,
) -> Page[MembershipRead]:
    # COPIER:PUBLIC-BEGIN
    is_shared_tenant = isinstance(tenant, tenant_core.SharedTenantContext)
    if is_shared_tenant:
        await tenant_core.revalidate_shared_tenant(session, tenant)
    # COPIER:PUBLIC-END
    statement = (
        select(Membership)
        .where(col(Membership.organization_id).in_(user_org_ids_stmt(tenant.user_id)))
        .order_by(col(Membership.created_at))
    )
    # COPIER:PUBLIC-BEGIN
    if is_shared_tenant:
        statement = statement.where(col(Membership.organization_id) == tenant.organization_id)
    # COPIER:PUBLIC-END
    if tenant.gateway_mode:
        statement = statement.where(col(Membership.organization_id) == tenant.organization_id)
    page: Page[MembershipRead] = await apaginate(session, statement, params)
    return page


@router.patch("/{membership_id}", response_model=MembershipRead)
@log_activity_decorator(ActivityAction.UPDATE, "membership")
async def update_membership_endpoint(
    membership_id: UUID,
    payload: MembershipUpdate,
    session: SessionDep,
    tenant: tenant_core.TenantDep,
    role_check: RequireOwner,  # noqa: ARG001
) -> MembershipRead:
    """Update membership role.

    Requires OWNER role. Only role changes are supported.
    Users cannot escalate their own role.
    """
    membership = await get_membership(session, membership_id)
    if not membership:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Membership not found",
        )
    tenant_core.require_tenant_target(tenant, membership.organization_id)

    # Prevent self-role changes
    if membership.user_id == tenant.user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot change your own role",
        )

    try:
        updated = await update_membership(session, membership, payload)
    except LastOwnerError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=LAST_OWNER_DETAIL,
        ) from None
    except NoResultFound:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Membership not found",
        ) from None
    return MembershipRead.model_validate(updated)


@router.delete("/{membership_id}", status_code=status.HTTP_204_NO_CONTENT)
@log_activity_decorator(ActivityAction.DELETE, "membership", resource_id_param_name="membership_id")
async def delete_membership_endpoint(
    membership_id: UUID,
    session: SessionDep,
    tenant: tenant_core.TenantDep,
    role_check: RequireAdmin,  # noqa: ARG001
) -> None:
    """Remove a member from the organization.

    Requires ADMIN role or higher (OWNER).
    """
    membership = await get_membership(session, membership_id)
    if not membership:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Membership not found",
        )
    tenant_core.require_tenant_target(tenant, membership.organization_id)
    try:
        rows_deleted = await delete_membership(session, membership)
    except LastOwnerError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=LAST_OWNER_DETAIL,
        ) from None

    # Handle race condition: if another request deleted the membership first
    if rows_deleted == 0:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Membership not found",
        )
