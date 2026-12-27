"""Organization CRUD endpoints and membership expansion."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi_pagination import Page, create_page
from fastapi_pagination.ext.sqlalchemy import apaginate
from sqlalchemy import select, text
from sqlmodel import col

from fastapi_template.core import tenants as tenant_core
from fastapi_template.core.activity_logging import log_activity_decorator
from fastapi_template.core.pagination import ParamsDep
from fastapi_template.core.permissions import RequireAdmin, RequireOwner
from fastapi_template.db.session import SessionDep
from fastapi_template.models.activity_log import ActivityAction
from fastapi_template.models.membership import Membership, MembershipRole
from fastapi_template.models.organization import (
    Organization,
    OrganizationCreate,
    OrganizationRead,
    OrganizationUpdate,
)
from fastapi_template.models.shared import UserInfo
from fastapi_template.services.membership_service import user_org_ids_stmt
from fastapi_template.services.organization_service import (
    create_organization,
    delete_organization,
    get_organization,
    list_users_for_organization,
    list_users_for_organizations,
    update_organization,
)

router = APIRouter(prefix="/organizations", tags=["organizations"])


@router.post("", response_model=OrganizationRead, status_code=status.HTTP_201_CREATED)
@log_activity_decorator(ActivityAction.CREATE, "organization")
async def create_org(
    payload: OrganizationCreate,
    session: SessionDep,
    tenant: tenant_core.TenantDep,
) -> OrganizationRead:
    organization = await create_organization(session, payload)
    if organization.id is None:
        organization_id_error_msg = "Organization ID not assigned after flush"
        raise RuntimeError(organization_id_error_msg)

    # Create OWNER membership for the creating user
    membership = Membership(
        user_id=tenant.user_id,
        organization_id=organization.id,
        role=MembershipRole.OWNER,
    )
    session.add(membership)
    await session.flush()

    response = OrganizationRead.model_validate(organization)
    if not tenant.gateway_mode:
        # Keep existing non-gateway response behavior. Gateway creation returns
        # only metadata until the caller explicitly selects the new organization.
        users = await list_users_for_organization(session, organization.id)
        response.users = [UserInfo.model_validate(user) for user in users]
    return response


@router.get(
    "",
    response_model=Page[OrganizationRead],
    dependencies=[Depends(tenant_core.set_repeatable_read)],
)
async def list_orgs(
    session: SessionDep,
    params: ParamsDep,
    viewer: tenant_core.DiscoveryDep,
) -> Page[OrganizationRead]:
    """List the caller's organizations.

    A gateway response names members only for the validated selected
    organization, so discovery before selection discloses no other person.
    """
    # COPIER:PUBLIC-BEGIN
    shared_tenant = viewer.tenant if isinstance(viewer.tenant, tenant_core.SharedTenantContext) else None
    if shared_tenant is not None:
        await tenant_core.revalidate_shared_tenant(session, shared_tenant)
    # COPIER:PUBLIC-END
    statement = (
        select(Organization)
        .where(col(Organization.id).in_(user_org_ids_stmt(viewer.user_id)))
        .order_by(col(Organization.created_at))
    )
    # COPIER:PUBLIC-BEGIN
    if shared_tenant is not None:
        statement = statement.where(col(Organization.id) == shared_tenant.organization_id)
    # COPIER:PUBLIC-END
    page = await apaginate(session, statement, params)
    organizations = page.items
    expanded_ids = [org.id for org in organizations]
    if viewer.gateway_mode:
        expanded_ids = [org_id for org_id in expanded_ids if org_id == viewer.organization_id]
    users_by_org = await list_users_for_organizations(session, expanded_ids) if expanded_ids else {}
    items: list[OrganizationRead] = []
    for organization in organizations:
        response = OrganizationRead.model_validate(organization)
        response.users = [UserInfo.model_validate(user) for user in users_by_org.get(organization.id, [])]
        items.append(response)
    return create_page(items, total=page.total, params=params)  # type: ignore[return-value]


@router.get("/{organization_id}", response_model=OrganizationRead)
@log_activity_decorator(ActivityAction.READ, "organization")
async def get_org(
    organization_id: UUID,
    session: SessionDep,
    tenant: tenant_core.TenantDep,
) -> OrganizationRead:
    tenant_core.require_tenant_target(tenant, organization_id)
    # COPIER:PUBLIC-BEGIN
    is_shared_tenant = isinstance(tenant, tenant_core.SharedTenantContext)
    if is_shared_tenant:
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        await tenant_core.revalidate_shared_tenant(session, tenant)
        if organization_id != tenant.organization_id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Organization not found",
            )
    # COPIER:PUBLIC-END
    organization = await get_organization(session, organization_id, user_id=tenant.user_id)
    if not organization:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Organization not found",
        )
    users = await list_users_for_organization(session, organization_id)
    response = OrganizationRead.model_validate(organization)
    response.users = [UserInfo.model_validate(user) for user in users]
    return response


@router.patch("/{organization_id}", response_model=OrganizationRead)
@log_activity_decorator(ActivityAction.UPDATE, "organization")
async def update_org(
    organization_id: UUID,
    payload: OrganizationUpdate,
    session: SessionDep,
    tenant: tenant_core.TenantDep,
    role_check: RequireAdmin,  # noqa: ARG001
) -> OrganizationRead:
    """Update organization settings.

    Requires ADMIN role or higher (OWNER).
    """
    tenant_core.require_tenant_target(tenant, organization_id)
    organization = await get_organization(session, organization_id, user_id=tenant.user_id)
    if not organization:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Organization not found",
        )
    updated = await update_organization(session, organization, payload)
    users = await list_users_for_organization(session, organization_id)
    response = OrganizationRead.model_validate(updated)
    response.users = [UserInfo.model_validate(user) for user in users]
    return response


@router.delete("/{organization_id}", status_code=status.HTTP_204_NO_CONTENT)
@log_activity_decorator(ActivityAction.DELETE, "organization", resource_id_param_name="organization_id")
async def delete_org(
    organization_id: UUID,
    session: SessionDep,
    tenant: tenant_core.TenantDep,
    role_check: RequireOwner,  # noqa: ARG001
) -> None:
    """Delete organization and all associated data.

    Requires OWNER role. This is a destructive operation that cascades to:
    - All memberships (users lose access)
    - All documents and resources
    - Cannot be undone
    """
    tenant_core.require_tenant_target(tenant, organization_id)
    organization = await get_organization(session, organization_id, user_id=tenant.user_id)
    if not organization:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Organization not found",
        )
    await delete_organization(session, organization)
