"""User CRUD endpoints and membership expansion."""

from typing import Annotated, cast
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, status
from fastapi_pagination import Page, create_page
from fastapi_pagination.ext.sqlalchemy import apaginate
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlmodel import col

from fastapi_template.core.activity_logging import log_activity_decorator
from fastapi_template.core.auth import CurrentUserFromHeaders
from fastapi_template.core.background_tasks import send_welcome_email_task
from fastapi_template.core.pagination import ParamsDep
from fastapi_template.db.session import SessionDep
from fastapi_template.models.activity_log import ActivityAction
from fastapi_template.models.shared import OrganizationInfo
from fastapi_template.models.user import User, UserCreate, UserRead, UserUpdate
from fastapi_template.services.user_service import (
    create_user,
    delete_user,
    get_user,
    list_organizations_for_user,
    list_organizations_for_users,
    update_user,
    visible_users_stmt,
)

router = APIRouter(prefix="/users", tags=["users"])


async def _set_user_reads_repeatable_read(session: SessionDep) -> None:
    await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))


@router.post("", response_model=UserRead, status_code=status.HTTP_201_CREATED)
@log_activity_decorator(ActivityAction.CREATE, "user")
async def create_user_endpoint(
    payload: UserCreate,
    session: SessionDep,
    current_user: CurrentUserFromHeaders,  # noqa: ARG001
    background_tasks: BackgroundTasks,
) -> UserRead:
    """Create a new user and send welcome email asynchronously.

    This endpoint demonstrates the background task pattern:
    1. Create the user and stage activity in the request transaction.
    2. Commit the request transaction in the activity decorator.
    3. Send welcome email after the successful response.

    The API response is returned immediately without waiting for email delivery.
    Email failures are logged but do not affect user creation.

    User creation does not add organization memberships; use POST /memberships.
    """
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
) -> UserRead:
    # Check ownership - users can only modify their own profile
    if current_user.id != user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot modify other users",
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
    await delete_user(session, user)


@router.get("/debug/headers")
async def debug_headers(
    x_user_id: Annotated[str | None, Header()] = None,
    x_email: Annotated[str | None, Header()] = None,
) -> dict[str, str | None]:
    """Debug endpoint to verify Oathkeeper headers."""
    return {
        "x_user_id": x_user_id,
        "x_email": x_email,
    }
