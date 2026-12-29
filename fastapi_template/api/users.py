"""User CRUD endpoints and membership expansion."""

from typing import Annotated, cast
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from fastapi_pagination import Page, create_page
from fastapi_pagination.ext.sqlalchemy import apaginate
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, NoResultFound
from sqlmodel import col

from fastapi_template.core.activity_logging import log_activity, log_activity_decorator
from fastapi_template.core.auth import (
    CurrentUserFromHeaders,
    get_current_user,
    get_user_from_headers_optional,
)
from fastapi_template.core.background_tasks import send_welcome_email_task
from fastapi_template.core.pagination import ParamsDep
from fastapi_template.db.session import SessionDep
from fastapi_template.models.activity_log import ActivityAction
from fastapi_template.models.shared import CurrentUser, OrganizationInfo
from fastapi_template.models.user import User, UserCreate, UserRead, UserUpdate
from fastapi_template.services.membership_service import (
    LAST_OWNER_DETAIL,
    SELF_DISABLE_OWNER_DETAIL,
    LastOwnerError,
    SelfDisableLastOwnerError,
)
from fastapi_template.services.user_service import (
    create_user,
    delete_user,
    disable_self,
    get_user,
    list_organizations_for_user,
    list_organizations_for_users,
    update_user,
    visible_users_stmt,
)

router = APIRouter(prefix="/users", tags=["users"])


async def _self_disable_principal(
    request: Request,
    header_user: Annotated[CurrentUser | None, Depends(get_user_from_headers_optional)],
) -> CurrentUser:
    """Prefer any supplied trusted identity, then use authenticated middleware state."""
    if header_user is not None:
        return header_user
    return get_current_user(request)


async def _set_user_reads_repeatable_read(session: SessionDep) -> None:
    await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))


@router.post("", response_model=UserRead, status_code=status.HTTP_201_CREATED)
@log_activity_decorator(ActivityAction.CREATE, "user")
async def create_user_endpoint(
    payload: UserCreate,
    session: SessionDep,
    current_user: CurrentUserFromHeaders,  # noqa: ARG001
    background_tasks: BackgroundTasks,
    request: Request,
) -> UserRead:
    """Gateway-authenticated callers cannot create users. A valid gateway request returns HTTP 403, including when \
kratos_identity_id is omitted or null. Supplying a non-null kratos_identity_id returns HTTP 422. On successful \
creation, the user and activity record are committed together, and a welcome email is sent asynchronously after \
the response. Email delivery failures are logged and do not affect creation. User creation adds no organization \
memberships. Use POST /memberships to add them."""
    if request.app.state.settings.trust_gateway_identity_headers:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Gateway-authenticated callers cannot create users",
        )

    try:
        user = await create_user(session, payload)
    except IntegrityError as e:
        error_str = str(e).lower()
        if "uq_app_user_email" in error_str or "app_user_email_key" in error_str or "unique" in error_str:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="User with this email already exists",
            ) from None
        raise

    # Send welcome email in background (non-blocking, fire-and-forget)
    if user.id is None:
        user_id_error_msg = "User ID not assigned after flush"
        raise RuntimeError(user_id_error_msg)
    background_tasks.add_task(send_welcome_email_task, user.id, user.email)

    # Load any organizations already associated with the new user.
    organizations = await list_organizations_for_user(session, user.id)
    response = UserRead.model_validate(user)
    response.organizations = [OrganizationInfo.model_validate(org) for org in organizations]
    return response


@router.get(
    "",
    response_model=Page[UserRead],
    dependencies=[Depends(_set_user_reads_repeatable_read)],
)
async def list_users_endpoint(
    session: SessionDep,
    params: ParamsDep,
    current_user: CurrentUserFromHeaders,
) -> Page[UserRead]:
    page = await apaginate(
        session,
        visible_users_stmt(current_user).order_by(col(User.created_at), col(User.id)),
        params,
    )
    users = page.items
    organizations_by_user = (
        await list_organizations_for_users(
            session,
            [user.id for user in users],
            organization_id=current_user.organization_id,
        )
        if users
        else {}
    )
    responses: list[UserRead] = []
    for user in users:
        response = UserRead.model_validate(user)
        response.organizations = [
            OrganizationInfo.model_validate(org) for org in organizations_by_user.get(user.id, [])
        ]
        responses.append(response)
    return cast(Page[UserRead], create_page(responses, total=page.total, params=params))


@router.get(
    "/{user_id}",
    response_model=UserRead,
    dependencies=[Depends(_set_user_reads_repeatable_read)],
)
@log_activity_decorator(ActivityAction.READ, "user")
async def get_user_endpoint(
    user_id: UUID,
    session: SessionDep,
    current_user: CurrentUserFromHeaders,
) -> UserRead:
    user = await get_user(session, user_id, viewer=current_user)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )
    if user.id is None:
        user_id_error_msg = "Persisted user is missing its application ID"
        raise RuntimeError(user_id_error_msg)
    organizations_by_user = await list_organizations_for_users(
        session,
        [user.id],
        organization_id=current_user.organization_id,
    )
    response = UserRead.model_validate(user)
    response.organizations = [OrganizationInfo.model_validate(org) for org in organizations_by_user.get(user.id, [])]
    return response


@router.patch("/{user_id}", response_model=UserRead)
@log_activity_decorator(ActivityAction.UPDATE, "user")
async def update_user_endpoint(
    user_id: UUID,
    payload: UserUpdate,
    session: SessionDep,
    current_user: CurrentUserFromHeaders,
    request: Request,
) -> UserRead:
    """Update your own profile. Gateway-authenticated callers can update their name by omitting email. Explicitly \
supplying email in an otherwise valid gateway request returns HTTP 403, even when the value is null or unchanged. \
The entire update is rejected, including any name change."""
    # Check ownership - users can only modify their own profile
    if current_user.id != user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot modify other users",
        )

    gateway_email_supplied = "email" in payload.model_dump(exclude_unset=True)
    if request.app.state.settings.trust_gateway_identity_headers and gateway_email_supplied:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Gateway-authenticated callers cannot update email",
        )

    user = await get_user(session, user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )
    updated = await update_user(session, user, payload)
    organizations = await list_organizations_for_user(session, user_id)
    response = UserRead.model_validate(updated)
    response.organizations = [OrganizationInfo.model_validate(org) for org in organizations]
    return response


@router.delete("/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
@log_activity_decorator(ActivityAction.DELETE, "user", resource_id_param_name="user_id")
async def delete_user_endpoint(
    user_id: UUID,
    session: SessionDep,
    current_user: CurrentUserFromHeaders,
) -> None:
    # Check ownership - users can only delete their own profile
    if current_user.id != user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot delete other users",
        )

    user = await get_user(session, user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )
    try:
        await delete_user(session, user)
    except LastOwnerError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=LAST_OWNER_DETAIL,
        ) from None
    except NoResultFound:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        ) from None


@router.post(
    "/me/disable",
    status_code=status.HTTP_204_NO_CONTENT,
    description=(
        "Disable your application account and access through all linked identities. No organization selection is "
        "required. Returns 409 if you are the only enabled owner of any enabled organization. Assign another "
        "enabled owner or disable that organization first."
    ),
)
async def disable_self_endpoint(
    session: SessionDep,
    current_user: Annotated[CurrentUser, Depends(_self_disable_principal)],
) -> None:
    try:
        await disable_self(session, current_user.id)
    except SelfDisableLastOwnerError:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=SELF_DISABLE_OWNER_DETAIL) from None
    except NoResultFound:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required") from None

    await log_activity(
        ActivityAction.UPDATE,
        "user",
        current_user.id,
        {"actor_user_id": str(current_user.id), "enabled": False},
        session=session,
    )
    await session.commit()


@router.get("/debug/headers")
async def debug_headers(
    current_user: CurrentUserFromHeaders,
) -> dict[str, str | None]:
    """Debug endpoint to verify Oathkeeper headers."""
    return {
        "x_user_id": current_user.subject,
        "x_email": current_user.email,
    }
