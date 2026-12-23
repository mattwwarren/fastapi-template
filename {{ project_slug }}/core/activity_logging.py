"""Activity logging decorator for centralizing audit trail recording.

Transaction Model
-----------------
Activity logging supports two transaction patterns:

1. **Transactional (with session)**: Activity log is added to the caller's
   session. Decorated endpoints commit after the handler returns; direct helper
   callers commit after logging.

2. **Fire-and-forget (without session)**: Activity log is committed immediately
   in its own transaction, independent of caller's transaction.

Transactional logging failures propagate so the primary operation can roll back.
Fire-and-forget logging remains best-effort.

Security Notes
--------------
- Never log passwords, tokens, API keys, or other secrets in details field
- Sanitize user input before logging
- Activity logs should only contain non-sensitive metadata
"""

import logging
from collections.abc import Callable
from functools import wraps
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from {{ project_slug }}.core.config import settings
from {{ project_slug }}.core.logging import get_logging_context
from {{ project_slug }}.db.session import async_session_maker
from {{ project_slug }}.models.activity_log import ActivityAction, ActivityLog

LOGGER = logging.getLogger(__name__)


async def log_activity(
    action: ActivityAction,
    resource_type: str,
    resource_id: UUID | None = None,
    details: dict[str, Any] | None = None,
    *,
    session: AsyncSession | None = None,
) -> None:
    """Log an activity to the audit trail.

    With a caller session, the activity is staged in that transaction. Staging
    failures are logged and re-raised so the primary operation can roll back.
    Without a caller session, logging is best-effort and commits in its own
    transaction.

    Transaction Patterns:
        - **With session**: Activity log is added to the provided session. A
          direct caller must commit the transaction; the activity decorator
          commits decorated endpoint changes and activity together.

        - **Without session**: Activity log is committed immediately in its own
          transaction (fire-and-forget). Use this pattern for background tasks
          or when transactional consistency with the primary operation is not
          required.

    Args:
        action: ActivityAction enum for the audit log
        resource_type: String identifier for resource type (e.g., "user",
            "organization")
        resource_id: UUID of the resource being acted upon (optional)
        details: Additional context to store as JSON (optional)
        session: AsyncSession for database operations (optional). If None,
            creates and commits in a new session immediately.

    Examples:
        Transactional pattern (API endpoint):
            >>> async def create_user(
            ...     session: AsyncSession, payload: UserCreate
            ... ) -> User:
            ...     user = User(**payload.model_dump())
            ...     session.add(user)
            ...     await session.flush()
            ...     await log_activity(
            ...         action=ActivityAction.CREATE,
            ...         resource_type="user",
            ...         resource_id=user.id,
            ...         session=session,
            ...     )
            ...     await session.commit()
            ...     return user

        Fire-and-forget pattern (background task):
            >>> async def cleanup_old_records() -> None:
            ...     # Clean up records...
            ...     await log_activity(
            ...         action=ActivityAction.DELETE,
            ...         resource_type="record",
            ...         details={"count": records_deleted},
            ...     )

    Security Notes:
        - Never log passwords, tokens, API keys, or other secrets in details
        - Sanitize user input before including in details
        - Activity logs should only contain non-sensitive metadata

    Testing Notes:
        Tests should verify:
        - Activity is logged on success (check database)
        - Activity NOT logged when settings.activity_logging_enabled is False
        - Transactional staging failures propagate and roll back with the
          primary operation
        - Direct transactional callers commit the activity with their operation
        - Fire-and-forget failures are logged and suppressed
    """
    if not settings.activity_logging_enabled:
        return

    try:
        activity = ActivityLog(
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            details=details or {},
        )

        if session is not None:
            # Transactional: add to caller's session; its owner commits.
            session.add(activity)
            context = get_logging_context()
            LOGGER.info(
                "activity_logged",
                extra={
                    **context,
                    "action": action.value,
                    "resource_type": resource_type,
                    "resource_id": str(resource_id) if resource_id else None,
                    "transaction_mode": "transactional",
                },
            )
        else:
            # Fire-and-forget: commit immediately in own transaction
            async with async_session_maker() as temp_session:
                temp_session.add(activity)
                await temp_session.commit()
                context = get_logging_context()
                LOGGER.info(
                    "activity_logged",
                    extra={
                        **context,
                        "action": action.value,
                        "resource_type": resource_type,
                        "resource_id": str(resource_id) if resource_id else None,
                        "transaction_mode": "fire_and_forget",
                    },
                )
    except Exception:
        context = get_logging_context()
        LOGGER.exception(
            "activity_logging_failed",
            extra={
                **context,
                "action": action.value,
                "resource_type": resource_type,
                "resource_id": str(resource_id) if resource_id else None,
            },
        )
        if session is not None:
            raise


def log_activity_decorator(
    action: ActivityAction,
    resource_type: str,
    resource_id_param_name: str | None = None,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Decorator to automatically log API endpoint activity.

    Wraps an endpoint to record activity after successful execution.
    Handles response model inspection to extract resource IDs automatically,
    with fallback to path parameters for endpoints that return no response body.

    Transaction Model:
        The decorator extracts the session from endpoint kwargs and passes it to
        log_activity(). After the handler returns, the decorator commits the
        primary operation and activity log atomically.

        If the endpoint raises, the decorator skips activity logging and commit.
        If staging or commit fails, the error propagates and the session
        dependency rolls back the request transaction.

    Args:
        action: ActivityAction enum for the audit log
        resource_type: String identifier for resource type (e.g., "user",
            "organization")
        resource_id_param_name: Optional name of the path parameter containing
            the resource ID (e.g., "user_id", "organization_id"). Used when
            response body doesn't contain an ID field (e.g., DELETE endpoints
            returning 204 No Content). If provided, decorator will extract the
            resource ID from kwargs using this parameter name as a fallback.

    Returns:
        Decorator function for API endpoints

    Examples:
        CREATE action with automatic ID extraction from response:
            >>> @router.post("", response_model=UserRead, status_code=201)
            ... @log_activity_decorator(ActivityAction.CREATE, "user")
            ... async def create_user_endpoint(
            ...     payload: UserCreate,
            ...     session: SessionDep,
            ... ) -> User:
            ...     user = User(**payload.model_dump())
            ...     session.add(user)
            ...     await session.flush()
            ...     # Decorator commits user and activity after this returns.
            ...     # resource_id extracted from response.id
            ...     return user

        DELETE action with resource_id from path parameter:
            >>> @router.delete("/{user_id}", status_code=204)
            ... @log_activity_decorator(
            ...     ActivityAction.DELETE, "user",
            ...     resource_id_param_name="user_id"
            ... )
            ... async def delete_user_endpoint(
            ...     user_id: UUID,
            ...     session: SessionDep,
            ... ) -> None:
            ...     user = await get_user(session, user_id)
            ...     await delete_user(session, user)
            ...     # Decorator commits deletion and activity after this returns.
            ...     # resource_id extracted from path parameter user_id

        UPDATE action (automatic extraction from response):
            >>> @router.patch("/{user_id}", response_model=UserRead)
            ... @log_activity_decorator(ActivityAction.UPDATE, "user")
            ... async def update_user_endpoint(
            ...     user_id: UUID,
            ...     payload: UserUpdate,
            ...     session: SessionDep,
            ... ) -> User:
            ...     user = await get_user(session, user_id)
            ...     user.update(**payload.model_dump(exclude_unset=True))
            ...     await session.flush()
            ...     # Decorator commits update and activity after this returns.
            ...     return user

    Security Notes:
        - Never log passwords, tokens, API keys, or other secrets
        - The decorator extracts only the 'id' field from response objects
        - Only path parameter IDs are extracted (not user input from body/query)
        - Additional details should be logged explicitly via log_activity() if needed
        - Sanitize user input before including in activity log details

    Error Handling:
        - If the endpoint raises, the wrapper does not stage activity or commit
        - If activity staging or the wrapper commit fails, the error propagates
          and the session dependency rolls back the request transaction
        - Without a session keyword, the wrapper passes through without logging
    """

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        """Inner decorator that wraps the endpoint function.

        Args:
            func: The endpoint function to wrap

        Returns:
            Wrapped function with activity logging
        """

        @wraps(func)
        async def wrapper(*args: object, **kwargs: object) -> Any:  # noqa: ANN401
            """Execute endpoint and log activity on success.

            Args:
                *args: Positional arguments passed to endpoint
                **kwargs: Keyword arguments passed to endpoint

            Returns:
                Result from wrapped endpoint function
            """
            # Extract session dependency from kwargs
            session: AsyncSession | None = kwargs.get("session")  # type: ignore[assignment]

            # Execute endpoint function
            result = await func(*args, **kwargs)

            # Extract resource_id from response or path parameter
            resource_id: UUID | None = None

            # First, try to extract from response body (for CREATE/READ/UPDATE)
            if result is not None:
                if hasattr(result, "id"):
                    resource_id = getattr(result, "id", None)
                elif isinstance(result, dict) and "id" in result:
                    resource_id = result["id"]

            # Fallback: extract from path parameter if response didn't have ID
            # (for DELETE endpoints returning 204 No Content)
            if resource_id is None and resource_id_param_name is not None:
                resource_id = kwargs.get(resource_id_param_name)  # type: ignore[assignment]

            # Stage activity and commit the request transaction after success.
            if session is not None:
                await log_activity(
                    action=action,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    session=session,
                )
                await session.commit()

            return result

        return wrapper

    return decorator
