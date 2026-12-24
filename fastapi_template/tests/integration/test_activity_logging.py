"""Tests for activity logging functionality.

These tests cover:
- Activity logging when enabled/disabled
- Fire-and-forget mode (without session)
- Transactional mode (with session)
- Failure handling (transactional propagation and fire-and-forget suppression)
- Decorator functionality
"""

import logging
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest

# COPIER:PROFILE-INTEGRATION-BEGIN
from httpx import AsyncClient

# COPIER:PROFILE-INTEGRATION-END
from sqlalchemy import (
    # COPIER:PROFILE-INTEGRATION-BEGIN
    Connection,
    event,
    # COPIER:PROFILE-INTEGRATION-END
    select,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

# COPIER:PROFILE-INTEGRATION-BEGIN
from sqlalchemy.orm import Mapper

# COPIER:PROFILE-INTEGRATION-END
from sqlmodel import col

from fastapi_template.core.activity_logging import (
    log_activity,
    log_activity_decorator,
)
from fastapi_template.models.activity_log import ActivityAction, ActivityLog

# COPIER:PROFILE-INTEGRATION-BEGIN
from fastapi_template.models.user import User

# COPIER:PROFILE-INTEGRATION-END


class TestLogActivityDisabled:
    """Test activity logging when disabled."""

    @pytest.mark.asyncio
    async def test_log_activity_disabled_returns_early(
        self,
        session: AsyncSession,
    ) -> None:
        """log_activity returns early when activity_logging_enabled is False."""
        resource_id = uuid4()

        # Count activities before
        result_before = await session.execute(select(ActivityLog))
        count_before = len(list(result_before.scalars().all()))

        # Mock settings to have activity_logging_enabled=False
        mock_settings = MagicMock()
        mock_settings.activity_logging_enabled = False

        with patch("fastapi_template.core.activity_logging.settings", mock_settings):
            # This should return early and not log anything
            await log_activity(
                action=ActivityAction.CREATE,
                resource_type="test_disabled",
                resource_id=resource_id,
                session=session,
            )
        await session.commit()

        # Count activities after - should be the same
        result_after = await session.execute(select(ActivityLog))
        count_after = len(list(result_after.scalars().all()))

        # No new activity should be logged when disabled
        assert count_after == count_before


class TestLogActivityTransactional:
    """Test transactional mode (with session)."""

    @pytest.mark.asyncio
    async def test_log_activity_with_session_adds_to_session(
        self,
        session: AsyncSession,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """log_activity with session adds ActivityLog to caller's session."""
        resource_id = uuid4()
        actor_id = uuid4()
        assert actor_id != resource_id
        expected_context = {
            "request_id": "request-transactional-activity",
            "user_id": str(actor_id),
            "org_id": str(uuid4()),
        }

        with (
            caplog.at_level(logging.INFO, logger="fastapi_template.core.activity_logging"),
            patch(
                "fastapi_template.core.activity_logging.get_logging_context",
                return_value=expected_context,
            ),
        ):
            await log_activity(
                action=ActivityAction.CREATE,
                resource_type="test_transactional",
                resource_id=resource_id,
                session=session,
            )
        await session.commit()

        activity_record = next(record for record in caplog.records if record.message == "activity_logged")
        activity_fields = activity_record.__dict__
        assert activity_fields["request_id"] == expected_context["request_id"]
        assert activity_fields["user_id"] == str(actor_id)
        assert activity_fields["user_id"] != str(resource_id)
        assert activity_fields["org_id"] == expected_context["org_id"]
        assert activity_fields["action"] == ActivityAction.CREATE.value
        assert activity_fields["resource_type"] == "test_transactional"
        assert activity_fields["resource_id"] == str(resource_id)
        assert activity_fields["transaction_mode"] == "transactional"

        # Verify activity was logged
        result = await session.execute(select(ActivityLog).where(col(ActivityLog.resource_id) == resource_id))
        activity = result.scalar_one_or_none()

        assert activity is not None
        assert activity.action == ActivityAction.CREATE
        assert activity.resource_type == "test_transactional"
        assert activity.resource_id == resource_id

    @pytest.mark.asyncio
    async def test_log_activity_with_details(
        self,
        session: AsyncSession,
    ) -> None:
        """log_activity stores additional details as JSON."""
        resource_id = uuid4()
        details = {"key": "value", "count": 42}

        await log_activity(
            action=ActivityAction.UPDATE,
            resource_type="test_details",
            resource_id=resource_id,
            details=details,
            session=session,
        )
        await session.commit()

        result = await session.execute(select(ActivityLog).where(col(ActivityLog.resource_id) == resource_id))
        activity = result.scalar_one_or_none()

        assert activity is not None
        assert activity.details == details

    @pytest.mark.asyncio
    async def test_log_activity_details_round_trip_before_commit_and_rollback(
        self,
        session: AsyncSession,
    ) -> None:
        """Psycopg preserves JSON details inside the caller's transaction."""
        resource_id = uuid4()
        details = {"changes": {"status": {"from": "queued", "to": "active"}}, "count": 2}

        await log_activity(
            action=ActivityAction.UPDATE,
            resource_type="test_transactional_details",
            resource_id=resource_id,
            details=details,
            session=session,
        )
        await session.flush()

        staged_result = await session.execute(
            select(col(ActivityLog.resource_id), col(ActivityLog.details)).where(
                col(ActivityLog.resource_id) == resource_id
            )
        )
        staged_activity = staged_result.one_or_none()
        assert staged_activity is not None
        assert staged_activity[0] == resource_id
        assert staged_activity[1] == details

        await session.rollback()

        rolled_back_result = await session.execute(
            select(col(ActivityLog.resource_id), col(ActivityLog.details)).where(
                col(ActivityLog.resource_id) == resource_id
            )
        )
        assert rolled_back_result.one_or_none() is None


class TestLogActivityFireAndForget:
    """Test fire-and-forget mode (without session)."""

    @pytest.mark.asyncio
    async def test_log_activity_without_session_uses_internal_session(
        self,
    ) -> None:
        """log_activity without session creates and commits its own session.

        This test verifies the fire-and-forget code path is exercised by mocking
        the async_session_maker to confirm it's called when no session is provided.

        Note: We can't easily verify the database write in tests because the
        fire-and-forget mode uses a global session_maker that may point to a
        different database than the test session.
        """
        resource_id = uuid4()

        # Mock the session to verify fire-and-forget path is taken
        mock_session = MagicMock(spec=AsyncSession)
        mock_session_maker = MagicMock()
        mock_session_maker.return_value.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session_maker.return_value.__aexit__ = AsyncMock(return_value=None)

        with patch(
            "fastapi_template.core.activity_logging.async_session_maker",
            mock_session_maker,
        ):
            # Log without passing session - fire-and-forget mode
            await log_activity(
                action=ActivityAction.DELETE,
                resource_type="test_fire_and_forget",
                resource_id=resource_id,
                # No session parameter
            )

        # Verify session was created and committed
        mock_session_maker.assert_called_once()
        mock_session.add.assert_called_once()
        mock_session.commit.assert_awaited_once()
        activity = mock_session.add.call_args.args[0]
        assert isinstance(activity, ActivityLog)
        assert activity.action == ActivityAction.DELETE
        assert activity.resource_type == "test_fire_and_forget"
        assert activity.resource_id == resource_id


class TestLogActivityExceptionHandling:
    """Test transactional propagation and fire-and-forget suppression."""

    @pytest.mark.asyncio
    async def test_log_activity_with_session_propagates_database_errors(
        self,
        session: AsyncSession,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Transactional logging errors are visible and retain nullable context."""
        resource_id = uuid4()
        error_message = "Simulated transactional add error"
        expected_context = {
            "request_id": "request-transactional-error",
            "user_id": None,
            "org_id": None,
        }

        with (
            caplog.at_level(logging.ERROR, logger="fastapi_template.core.activity_logging"),
            patch(
                "fastapi_template.core.activity_logging.get_logging_context",
                return_value=expected_context,
            ),
            patch.object(session, "add", side_effect=RuntimeError(error_message)),
            pytest.raises(RuntimeError, match=error_message),
        ):
            await log_activity(
                action=ActivityAction.CREATE,
                resource_type="test_error",
                resource_id=resource_id,
                session=session,
            )

        failure_record = next(record for record in caplog.records if record.message == "activity_logging_failed")
        failure_fields = failure_record.__dict__
        assert failure_fields["request_id"] == expected_context["request_id"]
        assert failure_fields["user_id"] is None
        assert failure_fields["org_id"] is None
        assert failure_fields["action"] == ActivityAction.CREATE.value
        assert failure_fields["resource_type"] == "test_error"
        assert failure_fields["resource_id"] == str(resource_id)
        assert failure_record.exc_info is not None

    @pytest.mark.asyncio
    async def test_log_activity_fire_and_forget_suppresses_errors(self) -> None:
        """Fire-and-forget mode catches session errors without propagating."""
        resource_id = uuid4()

        # Mock async_session_maker to raise an exception
        mock_session = AsyncMock()
        mock_session.__aenter__.side_effect = Exception("Session creation failed")

        with patch(
            "fastapi_template.core.activity_logging.async_session_maker",
            return_value=mock_session,
        ):
            # This should NOT raise - errors are suppressed
            await log_activity(
                action=ActivityAction.DELETE,
                resource_type="test_ff_error",
                resource_id=resource_id,
                # No session - fire-and-forget mode
            )

        # Test passes if no exception was raised


class TestLogActivityDecorator:
    """Test the log_activity_decorator."""

    @pytest.mark.asyncio
    async def test_decorator_logs_activity_on_success(
        self,
        session: AsyncSession,
        session_maker: async_sessionmaker[AsyncSession],
    ) -> None:
        """Decorator logs activity after successful endpoint execution."""
        resource_id = uuid4()

        @log_activity_decorator(ActivityAction.CREATE, "test_decorated")
        async def mock_endpoint(session: AsyncSession) -> dict[str, UUID]:
            _ = session
            return {"id": resource_id}

        result = await mock_endpoint(session=session)

        assert result["id"] == resource_id

        async with session_maker() as verification_session:
            result_db = await verification_session.execute(
                select(ActivityLog).where(col(ActivityLog.resource_id) == resource_id)
            )
            activity = result_db.scalar_one_or_none()

        assert activity is not None
        assert activity.action == ActivityAction.CREATE
        assert activity.resource_type == "test_decorated"

    @pytest.mark.asyncio
    async def test_decorator_extracts_id_from_dict_result(
        self,
        session: AsyncSession,
        session_maker: async_sessionmaker[AsyncSession],
    ) -> None:
        """Decorator extracts resource_id from dict response with 'id' key."""
        resource_id = uuid4()

        @log_activity_decorator(ActivityAction.READ, "test_dict")
        async def mock_endpoint(session: AsyncSession) -> dict[str, UUID | str]:
            _ = session
            return {"id": resource_id, "name": "test"}

        await mock_endpoint(session=session)

        async with session_maker() as verification_session:
            result = await verification_session.execute(
                select(ActivityLog).where(col(ActivityLog.resource_id) == resource_id)
            )
            activity = result.scalar_one_or_none()

        assert activity is not None
        assert activity.resource_id == resource_id

    @pytest.mark.asyncio
    async def test_decorator_extracts_id_from_path_param(
        self,
        session: AsyncSession,
        session_maker: async_sessionmaker[AsyncSession],
    ) -> None:
        """Decorator extracts resource_id from path parameter for DELETE endpoints."""
        resource_id = uuid4()

        @log_activity_decorator(ActivityAction.DELETE, "test_path_param", resource_id_param_name="item_id")
        async def delete_endpoint(item_id: UUID, session: AsyncSession) -> None:
            # DELETE returns None, no response body with id
            pass

        await delete_endpoint(item_id=resource_id, session=session)

        async with session_maker() as verification_session:
            result = await verification_session.execute(
                select(ActivityLog).where(col(ActivityLog.resource_id) == resource_id)
            )
            activity = result.scalar_one_or_none()

        assert activity is not None
        assert activity.resource_id == resource_id
        assert activity.action == ActivityAction.DELETE

    @pytest.mark.asyncio
    async def test_decorator_without_session_does_not_log(
        self,
        session: AsyncSession,
    ) -> None:
        """Decorator doesn't log if session is not in kwargs."""
        resource_id = uuid4()

        @log_activity_decorator(ActivityAction.CREATE, "test_no_session")
        async def endpoint_without_session() -> dict[str, UUID]:
            return {"id": resource_id}

        await endpoint_without_session()

        # Verify NO activity was logged (session was None in decorator)
        result = await session.execute(select(ActivityLog).where(col(ActivityLog.resource_id) == resource_id))
        activity = result.scalar_one_or_none()

        # No activity logged because session was not passed
        assert activity is None

    # COPIER:PROFILE-INTEGRATION-BEGIN
    @pytest.mark.asyncio
    @pytest.mark.usefixtures("reset_db", "default_auth_user_in_org")
    async def test_create_user_and_activity_roll_back_when_activity_commit_fails(
        self,
        client: AsyncClient,
        session_maker: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A failed activity insert rolls back the user and skips welcome email."""
        email = f"rollback-{uuid4()}@example.com"
        failure_message = "Activity insert failed before transaction commit"
        activity_resource_ids: list[UUID | None] = []

        def fail_after_activity_insert(
            _mapper: Mapper[ActivityLog],
            _connection: Connection,
            target: ActivityLog,
        ) -> None:
            activity_resource_ids.append(target.resource_id)
            raise ValueError(failure_message)

        caplog.set_level(logging.INFO, logger="fastapi_template.core.background_tasks")
        event.listen(ActivityLog, "after_insert", fail_after_activity_insert)
        try:
            response = await client.post(
                "/users",
                json={"name": "Rollback User", "email": email},
            )
        finally:
            event.remove(ActivityLog, "after_insert", fail_after_activity_insert)

        assert len(activity_resource_ids) == 1
        resource_id = activity_resource_ids[0]
        assert resource_id is not None
        assert response.status_code == 400
        assert response.json()["error_code"] == "INVALID_VALUE"
        assert response.json()["message"] == failure_message

        async with session_maker() as verification_session:
            user_result = await verification_session.execute(select(User).where(col(User.email) == email))
            activity_result = await verification_session.execute(
                select(ActivityLog).where(
                    col(ActivityLog.resource_type) == "user",
                    col(ActivityLog.resource_id) == resource_id,
                    col(ActivityLog.action) == ActivityAction.CREATE,
                )
            )

        assert user_result.scalar_one_or_none() is None
        assert activity_result.scalars().all() == []
        assert not any(
            record.name == "fastapi_template.core.background_tasks"
            and record.message == "sending_welcome_email"
            and record.__dict__.get("email") == email
            for record in caplog.records
        )

    @pytest.mark.asyncio
    async def test_duplicate_user_post_keeps_only_original_user_and_activity(
        self,
        client: AsyncClient,
        session_maker: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Handler failures before wrapper logging do not add a second activity."""
        email = f"duplicate-{uuid4()}@example.com"
        caplog.set_level(logging.INFO, logger="fastapi_template.core.background_tasks")

        first_response = await client.post("/users", json={"name": "Original User", "email": email})
        assert first_response.status_code == 201
        user_id = UUID(first_response.json()["id"])

        duplicate_response = await client.post("/users", json={"name": "Duplicate User", "email": email})
        assert duplicate_response.status_code == 409

        async with session_maker() as verification_session:
            users_result = await verification_session.execute(select(User).where(col(User.email) == email))
            activities_result = await verification_session.execute(
                select(ActivityLog).where(
                    col(ActivityLog.resource_type) == "user",
                    col(ActivityLog.resource_id) == user_id,
                    col(ActivityLog.action) == ActivityAction.CREATE,
                )
            )

        assert len(users_result.scalars().all()) == 1
        assert len(activities_result.scalars().all()) == 1
        welcome_events = [
            record
            for record in caplog.records
            if record.name == "fastapi_template.core.background_tasks"
            and record.message == "sending_welcome_email"
            and record.__dict__.get("email") == email
        ]
        assert len(welcome_events) == 1


# COPIER:PROFILE-INTEGRATION-END
