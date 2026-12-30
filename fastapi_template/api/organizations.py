"""Organization CRUD endpoints and membership expansion."""

from datetime import datetime
from typing import NoReturn, cast
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi_pagination import Page, create_page
from fastapi_pagination.ext.sqlalchemy import apaginate
from sqlalchemy import select
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import col

from fastapi_template.core import tenants as tenant_core
from fastapi_template.core.activity_logging import log_activity, log_activity_decorator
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
from fastapi_template.models.user import User
from fastapi_template.services.organization_service import (
    OrganizationActionDeniedError,
    create_organization,
    delete_organization,
    discoverable_organization_condition,
    get_discoverable_organization,
    get_organization,
    list_users_for_organization,
    list_users_for_organizations,
    set_organization_enabled,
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
    creator = await session.scalar(
        select(User)
        .where(col(User.id) == tenant.user_id, col(User.enabled).is_(True))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if creator is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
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
    response.caller_role = _caller_role_for_write(tenant, MembershipRole.OWNER)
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
        select(
            cast(ColumnElement[UUID | None], col(Organization.id)),
            cast(ColumnElement[str], col(Organization.name)),
            cast(ColumnElement[datetime | None], col(Organization.created_at)),
            cast(ColumnElement[datetime | None], col(Organization.updated_at)),
            cast(ColumnElement[bool], col(Organization.enabled)),
            cast(ColumnElement[MembershipRole], col(Membership.role)).label("caller_role"),
        )
        .join(Membership, col(Membership.organization_id) == col(Organization.id))
        .join(User, col(User.id) == col(Membership.user_id))
        .where(discoverable_organization_condition(viewer.user_id))
        .order_by(col(Organization.created_at))
    )
    # COPIER:PUBLIC-BEGIN
    if shared_tenant is not None:
        statement = statement.where(col(Organization.id) == shared_tenant.organization_id)
    # COPIER:PUBLIC-END
    page = await apaginate(session, statement, params)
    organizations = [OrganizationRead.model_validate(organization) for organization in page.items]
    selected_organization_enabled = False
    if viewer.organization_id is not None:
        selected_organization_enabled = (
            await session.scalar(
                select(col(Organization.enabled)).where(col(Organization.id) == viewer.organization_id)
            )
            is True
        )
    expanded_ids = (
        [org.id for org in organizations if org.enabled]
        if viewer.organization_id is not None and selected_organization_enabled
        else []
    )
    if viewer.gateway_mode:
        expanded_ids = [org_id for org_id in expanded_ids if org_id == viewer.organization_id]
    users_by_org = await list_users_for_organizations(session, expanded_ids) if expanded_ids else {}
    items: list[OrganizationRead] = []
    for response in organizations:
        # COPIER:PUBLIC-BEGIN
        if shared_tenant is not None:
            response.caller_role = None
        # COPIER:PUBLIC-END
        response.users = [UserInfo.model_validate(user) for user in users_by_org.get(response.id, [])]
        items.append(response)
    return cast(Page[OrganizationRead], create_page(items, total=page.total, params=params))


@router.get("/{organization_id}", response_model=OrganizationRead)
@log_activity_decorator(ActivityAction.READ, "organization")
async def get_org(
    organization_id: UUID,
    session: SessionDep,
    tenant: tenant_core.TenantDep,
) -> OrganizationRead:
    if tenant.gateway_mode:
        tenant_core.require_tenant_target(tenant, organization_id)
    # COPIER:PUBLIC-BEGIN
    is_shared_tenant = isinstance(tenant, tenant_core.SharedTenantContext)
    if is_shared_tenant:
        await tenant_core.set_repeatable_read(session)
        await tenant_core.revalidate_shared_tenant(session, tenant)
        if organization_id != tenant.organization_id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Organization not found",
            )
    # COPIER:PUBLIC-END
    organization = await get_discoverable_organization(session, organization_id, tenant.user_id)
    if organization is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Organization not found",
        )
    response = organization
    # COPIER:PUBLIC-BEGIN
    if is_shared_tenant:
        response.caller_role = None
    # COPIER:PUBLIC-END
    if response.enabled:
        users = await list_users_for_organization(session, response.id)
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
    response.caller_role = _caller_role_for_write(tenant, tenant.role)
    response.users = [UserInfo.model_validate(user) for user in users]
    return response


def _caller_role_for_write(tenant: tenant_core.TenantContext, role: MembershipRole) -> MembershipRole | None:
    """Include a write response role only for a context with caller identity."""
    # SharedTenantContext is the only TenantContext subclass and has no caller identity.
    return role if type(tenant) is tenant_core.TenantContext else None


@router.delete("/{organization_id}", status_code=status.HTTP_204_NO_CONTENT)
@log_activity_decorator(ActivityAction.DELETE, "organization", resource_id_param_name="organization_id")
async def delete_org(
    organization_id: UUID,
    session: SessionDep,
    tenant: tenant_core.TenantDep,
    _role_check: RequireOwner,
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


def _raise_organization_action_error(error: OrganizationActionDeniedError) -> NoReturn:
    status_code = {
        OrganizationActionDeniedError.USER_DISABLED: status.HTTP_401_UNAUTHORIZED,
        OrganizationActionDeniedError.ORGANIZATION_NOT_FOUND: status.HTTP_404_NOT_FOUND,
    }.get(str(error), status.HTTP_403_FORBIDDEN)
    raise HTTPException(status_code=status_code, detail=str(error)) from None


@router.post(
    "/{organization_id}/disable",
    status_code=status.HTTP_204_NO_CONTENT,
    description=(
        "Disable the selected organization. Only an enabled owner can disable it. Members lose access to its "
        "resources, while enabled owners can still find the organization and re-enable it. Data and memberships "
        "are retained."
    ),
)
async def disable_organization_endpoint(
    organization_id: UUID,
    session: SessionDep,
    tenant: tenant_core.TenantDep,
    _role_check: RequireOwner,
) -> None:
    if tenant.organization_id != organization_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Resource not found")
    try:
        changed = await set_organization_enabled(session, organization_id, tenant.user_id, enabled=False)
    except OrganizationActionDeniedError as error:
        _raise_organization_action_error(error)
    if changed:
        await log_activity(
            ActivityAction.UPDATE,
            "organization",
            organization_id,
            {"actor_user_id": str(tenant.user_id), "enabled": False},
            session=session,
        )
        await session.commit()


@router.post(
    "/{organization_id}/enable",
    status_code=status.HTTP_204_NO_CONTENT,
    description=(
        "Re-enable the selected organization using the ID returned by organization discovery. "
        "Only an enabled owner can restore access. Existing memberships and roles are preserved."
    ),
)
async def enable_organization_endpoint(
    organization_id: UUID,
    session: SessionDep,
    tenant: tenant_core.TenantDep,
    _role_check: RequireOwner,
) -> None:
    if tenant.organization_id != organization_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Resource not found")
    try:
        changed = await set_organization_enabled(session, organization_id, tenant.user_id, enabled=True)
    except OrganizationActionDeniedError as error:
        _raise_organization_action_error(error)
    if changed:
        await log_activity(
            ActivityAction.UPDATE,
            "organization",
            organization_id,
            {"actor_user_id": str(tenant.user_id), "enabled": True},
            session=session,
        )
        await session.commit()
