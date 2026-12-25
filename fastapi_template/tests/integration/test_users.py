"""Comprehensive user endpoint tests.

Tests cover CRUD operations, validation, relationships, and error handling.
"""

import logging
from collections.abc import AsyncGenerator, Awaitable, Callable
from http import HTTPStatus
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import col

from fastapi_template.api.users import router as users_router
from fastapi_template.core.config import settings
from fastapi_template.db.session import get_session
from fastapi_template.models.activity_log import ActivityAction, ActivityLog
from fastapi_template.models.organization import Organization
from fastapi_template.models.user import User, UserCreate, UserRead

# Test constants
NUM_TEST_USERS = 3
NONEXISTENT_UUID = "ffffffff-ffff-ffff-ffff-ffffffffffff"


def _real_identity_app(session_maker: async_sessionmaker[AsyncSession]) -> FastAPI:
    application = FastAPI()
    application.state.async_session_maker = session_maker
    application.state.settings = settings.model_copy(update={"trust_gateway_identity_headers": True})
    application.include_router(users_router)

    async def get_test_session() -> AsyncGenerator[AsyncSession]:
        async with session_maker() as session:
            yield session

    application.dependency_overrides[get_session] = get_test_session
    return application


class TestUserCRUD:
    """Test basic user CRUD operations."""

    @pytest.mark.asyncio
    async def test_create_user_success(self, client: AsyncClient, caplog: pytest.LogCaptureFixture) -> None:
        """Create a user with valid data.

        Note: POST /users auto-creates a membership to the current tenant's
        organization (the default test org). This is expected behavior for
        the API - users are automatically added to the org they're created in.
        """
        caplog.set_level(logging.INFO, logger="fastapi_template.core.background_tasks")
        response = await client.post(
            "/users",
            json={
                "name": "Jane Doe",
                "email": "jane@example.com",
            },
        )
        assert response.status_code == HTTPStatus.CREATED
        user = response.json()
        assert user["name"] == "Jane Doe"
        assert user["email"] == "jane@example.com"
        # User is auto-added to the current tenant's org (default test org)
        # so they will have at least 1 organization membership
        assert isinstance(user["organizations"], list)
        assert "id" in user
        assert "created_at" in user
        assert "updated_at" in user
        assert any(
            record.name == "fastapi_template.core.background_tasks"
            and record.message == "sending_welcome_email"
            and record.__dict__.get("user_id") == user["id"]
            for record in caplog.records
        )

    @pytest.mark.asyncio
    async def test_create_user_with_duplicate_email(self, client: AsyncClient) -> None:
        """Creating user with duplicate email should fail gracefully."""
        payload = {
            "name": "Jane Doe",
            "email": "duplicate@example.com",
        }
        # Create first user
        response1 = await client.post("/users", json=payload)
        assert response1.status_code == HTTPStatus.CREATED

        # Try to create duplicate
        response2 = await client.post("/users", json=payload)
        # Should fail with 400 or 409 (database constraint violation)
        assert response2.status_code in (HTTPStatus.BAD_REQUEST, HTTPStatus.CONFLICT)

    @pytest.mark.asyncio
    async def test_read_user(self, client: AsyncClient) -> None:
        """Get a single user by ID."""
        # Create user
        create_response = await client.post(
            "/users",
            json={
                "name": "John Smith",
                "email": "john@example.com",
            },
        )
        user_id = create_response.json()["id"]

        # Read user
        get_response = await client.get(f"/users/{user_id}")
        assert get_response.status_code == HTTPStatus.OK
        user = get_response.json()
        assert user["id"] == user_id
        assert user["name"] == "John Smith"
        assert user["email"] == "john@example.com"

    @pytest.mark.asyncio
    async def test_self_ownership_uses_mapped_application_id_with_and_without_selection(
        self,
        session_maker: async_sessionmaker[AsyncSession],
        tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
    ) -> None:
        selected_org, current_user = await tenant_factory(
            "Mapped Ownership Organization",
            "Mapped Ownership User",
            "mapped-owner@example.com",
            kratos_identity_id=uuid4(),
        )
        assert selected_org.id is not None
        _other_org, other_user = await tenant_factory(
            "Other Ownership Organization",
            "Other Ownership User",
            "other-owner@example.com",
            kratos_identity_id=uuid4(),
            additional_organization_ids=[selected_org.id],
        )
        assert current_user.id is not None
        assert current_user.kratos_identity_id is not None
        assert other_user.id is not None
        assert other_user.kratos_identity_id is not None
        assert current_user.id != current_user.kratos_identity_id

        app = _real_identity_app(session_maker)
        headers = {
            "X-User-ID": str(current_user.kratos_identity_id),
            "X-Email": current_user.email,
        }
        selected_headers = {**headers, "X-Selected-Org": str(selected_org.id)}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            own_unselected = await http.patch(
                f"/users/{current_user.id}", json={"name": "Updated without org"}, headers=headers
            )
            own_selected = await http.patch(
                f"/users/{current_user.id}", json={"name": "Updated with org"}, headers=selected_headers
            )
            other_unselected = await http.patch(
                f"/users/{other_user.id}", json={"name": "Must not change"}, headers=headers
            )
            other_selected = await http.patch(
                f"/users/{other_user.id}", json={"name": "Must not change"}, headers=selected_headers
            )
            other_delete_unselected = await http.delete(f"/users/{other_user.id}", headers=headers)
            other_delete_selected = await http.delete(f"/users/{other_user.id}", headers=selected_headers)

        assert own_unselected.status_code == HTTPStatus.OK
        assert own_selected.status_code == HTTPStatus.OK
        assert other_unselected.status_code == HTTPStatus.FORBIDDEN
        assert other_selected.status_code == HTTPStatus.FORBIDDEN
        assert other_delete_unselected.status_code == HTTPStatus.FORBIDDEN
        assert other_delete_selected.status_code == HTTPStatus.FORBIDDEN
        async with session_maker() as verification_session:
            stored_current = await verification_session.get(User, current_user.id)
            stored_other = await verification_session.get(User, other_user.id)
        assert stored_current is not None
        assert stored_current.name == "Updated with org"
        assert stored_other is not None
        assert stored_other.name == other_user.name

    @pytest.mark.parametrize("selected", [False, True], ids=["without-org", "with-org"])
    @pytest.mark.asyncio
    async def test_self_delete_uses_application_id(
        self,
        selected: bool,
        session_maker: async_sessionmaker[AsyncSession],
        tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
    ) -> None:
        organization, user = await tenant_factory(
            "Mapped Delete Organization",
            "Mapped Delete User",
            "mapped-delete@example.com",
            kratos_identity_id=uuid4(),
        )
        assert organization.id is not None
        assert user.id is not None
        assert user.kratos_identity_id is not None
        headers = {"X-User-ID": str(user.kratos_identity_id), "X-Email": user.email}
        if selected:
            headers["X-Selected-Org"] = str(organization.id)
        app = _real_identity_app(session_maker)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            response = await http.delete(f"/users/{user.id}", headers=headers)
        assert response.status_code == HTTPStatus.NO_CONTENT
        async with session_maker() as verification_session:
            assert await verification_session.get(User, user.id) is None

    @pytest.mark.asyncio
    async def test_update_user(
        self,
        client: AsyncClient,
        session_maker: async_sessionmaker[AsyncSession],
    ) -> None:
        """Update user fields."""
        # Create user
        create_response = await client.post(
            "/users",
            json={
                "name": "Original Name",
                "email": "original@example.com",
            },
        )
        user_id = create_response.json()["id"]

        # Update user (pass X-User-ID header matching the user being updated)
        update_response = await client.patch(
            f"/users/{user_id}",
            json={"name": "Updated Name"},
            headers={"X-User-ID": str(user_id), "X-Email": "original@example.com"},
        )
        assert update_response.status_code == HTTPStatus.OK
        updated_user = update_response.json()
        assert updated_user["name"] == "Updated Name"
        assert updated_user["email"] == "original@example.com"

        user_uuid = UUID(user_id)
        async with session_maker() as verification_session:
            stored_user = (
                await verification_session.execute(select(User).where(col(User.id) == user_uuid))
            ).scalar_one()
            create_activities = (
                (
                    await verification_session.execute(
                        select(ActivityLog).where(
                            col(ActivityLog.resource_type) == "user",
                            col(ActivityLog.resource_id) == user_uuid,
                            col(ActivityLog.action) == ActivityAction.CREATE,
                        )
                    )
                )
                .scalars()
                .all()
            )
            update_activities = (
                (
                    await verification_session.execute(
                        select(ActivityLog).where(
                            col(ActivityLog.resource_type) == "user",
                            col(ActivityLog.resource_id) == user_uuid,
                            col(ActivityLog.action) == ActivityAction.UPDATE,
                        )
                    )
                )
                .scalars()
                .all()
            )

        assert stored_user.name == "Updated Name"
        assert len(create_activities) == 1
        assert len(update_activities) == 1

        disabled_settings = MagicMock()
        disabled_settings.activity_logging_enabled = False
        with patch("fastapi_template.core.activity_logging.settings", disabled_settings):
            disabled_update_response = await client.patch(
                f"/users/{user_id}",
                json={"name": "Updated Without Activity"},
                headers={"X-User-ID": str(user_id), "X-Email": "original@example.com"},
            )

        assert disabled_update_response.status_code == HTTPStatus.OK
        async with session_maker() as verification_session:
            stored_user = (
                await verification_session.execute(select(User).where(col(User.id) == user_uuid))
            ).scalar_one()
            update_activities = (
                (
                    await verification_session.execute(
                        select(ActivityLog).where(
                            col(ActivityLog.resource_type) == "user",
                            col(ActivityLog.resource_id) == user_uuid,
                            col(ActivityLog.action) == ActivityAction.UPDATE,
                        )
                    )
                )
                .scalars()
                .all()
            )

        assert stored_user.name == "Updated Without Activity"
        assert len(update_activities) == 1

    @pytest.mark.asyncio
    async def test_delete_user(self, client: AsyncClient) -> None:
        """Delete a user."""
        # Create user
        create_response = await client.post(
            "/users",
            json={
                "name": "To Delete",
                "email": "delete@example.com",
            },
        )
        user_id = create_response.json()["id"]

        # Delete user (pass X-User-ID header matching the user being deleted)
        delete_response = await client.delete(
            f"/users/{user_id}",
            headers={"X-User-ID": str(user_id), "X-Email": "delete@example.com"},
        )
        assert delete_response.status_code == HTTPStatus.NO_CONTENT

        # Verify deleted
        get_response = await client.get(f"/users/{user_id}")
        assert get_response.status_code == HTTPStatus.NOT_FOUND

    @pytest.mark.asyncio
    async def test_list_users(self, client: AsyncClient) -> None:
        """List users with pagination."""
        # Create multiple users
        for i in range(NUM_TEST_USERS):
            await client.post(
                "/users",
                json={
                    "name": f"User {i}",
                    "email": f"user{i}@example.com",
                },
            )

        # List users
        # Note: Total will include the default fixture user plus test users
        list_response = await client.get("/users")
        assert list_response.status_code == HTTPStatus.OK
        data = list_response.json()
        # Should see at least NUM_TEST_USERS (plus fixture user)
        assert data["total"] >= NUM_TEST_USERS
        assert len(data["items"]) >= NUM_TEST_USERS
        assert data["page"] == 1
        # Verify test users are in the response
        test_user_names = {f"User {i}" for i in range(NUM_TEST_USERS)}
        response_names = {item["name"] for item in data["items"]}
        assert test_user_names.issubset(response_names)

    @pytest.mark.asyncio
    async def test_debug_headers_requires_app_local_trust_and_returns_resolved_identity(
        self,
        session_maker: async_sessionmaker[AsyncSession],
        tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
    ) -> None:
        """The debug endpoint never reflects caller values before app-local trust."""
        _organization, user = await tenant_factory(
            "Debug Header Organization",
            "Debug Header User",
            "debug-header@example.com",
            kratos_identity_id=uuid4(),
        )
        assert user.kratos_identity_id is not None
        app = _real_identity_app(session_maker)
        headers = {"X-User-ID": str(user.kratos_identity_id), "X-Email": user.email}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            app.state.settings = settings.model_copy(update={"trust_gateway_identity_headers": False})
            untrusted = await http.get("/users/debug/headers", headers=headers)
            app.state.settings = settings.model_copy(update={"trust_gateway_identity_headers": True})
            trusted = await http.get("/users/debug/headers", headers=headers)

        assert untrusted.status_code == HTTPStatus.UNAUTHORIZED
        assert untrusted.json() == {"detail": "Identity headers are not trusted"}
        assert str(user.kratos_identity_id) not in untrusted.text
        assert trusted.status_code == HTTPStatus.OK
        assert trusted.json() == {"x_user_id": str(user.kratos_identity_id), "x_email": user.email}

    @pytest.mark.asyncio
    async def test_user_routes_refuse_untrusted_headers_without_reflection_or_mutation(
        self,
        session_maker: async_sessionmaker[AsyncSession],
        tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
    ) -> None:
        """All user routes reject supplied identity headers before reading or changing records."""
        _organization, user = await tenant_factory(
            "Untrusted User Organization",
            "Untrusted User",
            "untrusted-user@example.com",
            kratos_identity_id=uuid4(),
        )
        assert user.id is not None
        assert user.kratos_identity_id is not None
        app = _real_identity_app(session_maker)
        app.state.settings = settings.model_copy(update={"trust_gateway_identity_headers": False})
        headers = {"X-User-ID": str(user.kratos_identity_id), "X-Email": user.email}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            responses = [
                await http.get("/users", headers=headers),
                await http.get(f"/users/{user.id}", headers=headers),
                await http.get("/users/debug/headers", headers=headers),
                await http.post(
                    "/users",
                    json={"name": "Untrusted Create", "email": "untrusted-create@example.com"},
                    headers=headers,
                ),
                await http.patch(f"/users/{user.id}", json={"name": "Changed"}, headers=headers),
                await http.delete(f"/users/{user.id}", headers=headers),
            ]

        for response in responses:
            assert response.status_code == HTTPStatus.UNAUTHORIZED
            assert response.json() == {"detail": "Identity headers are not trusted"}
            assert str(user.kratos_identity_id) not in response.text
            assert user.email not in response.text
        async with session_maker() as verification_session:
            stored_user = await verification_session.get(User, user.id)
            untrusted_create = (
                await verification_session.execute(
                    select(User).where(col(User.email) == "untrusted-create@example.com")
                )
            ).scalar_one_or_none()
        assert stored_user is not None
        assert stored_user.name == "Untrusted User"
        assert untrusted_create is None


class TestUserValidation:
    """Test user input validation."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("selected_org", "matching_identity"),
        [(False, False), (True, False), (True, True)],
        ids=["without-selected-org", "foreign-with-selected-org", "matching-caller"],
    )
    async def test_create_user_kratos_identity_link_rejected(
        self,
        app: FastAPI,
        tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
        session_maker: async_sessionmaker[AsyncSession],
        selected_org: bool,
        matching_identity: bool,
    ) -> None:
        """Reject public identity links for foreign and matching caller identities."""
        caller_identity_id = uuid4()
        organization, member = await tenant_factory(
            "Kratos Test Organization",
            "Kratos Test Member",
            "kratos-test-member@example.com",
            kratos_identity_id=caller_identity_id,
        )
        assert member.id is not None
        assert member.id != caller_identity_id
        assert organization.id is not None
        app.state.settings = app.state.settings.model_copy(update={"trust_gateway_identity_headers": True})
        target_identity_id = caller_identity_id if matching_identity else uuid4()
        create_email = f"kratos-rejected-{selected_org}-{matching_identity}@example.com"
        headers = {"X-User-ID": str(caller_identity_id), "X-Email": str(member.email)}
        if selected_org:
            headers["X-Selected-Org"] = str(organization.id)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            response = await http.post(
                "/users",
                json={
                    "name": "Kratos Test Request",
                    "email": create_email,
                    "kratos_identity_id": str(target_identity_id),
                },
                headers=headers,
            )

        async with session_maker() as verification_session:
            created_by_email = (
                await verification_session.execute(select(User).where(col(User.email) == create_email))
            ).scalar_one_or_none()
            target_user = (
                await verification_session.execute(
                    select(User).where(col(User.kratos_identity_id) == target_identity_id)
                )
            ).scalar_one_or_none()
            stored_member = (
                await verification_session.execute(select(User).where(col(User.id) == member.id))
            ).scalar_one()

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        body = response.json()
        assert body["error_code"] == "VALIDATION_ERROR"
        assert body["message"] == "Request validation failed"
        assert body["details"][0]["loc"] == ["body"]
        assert body["details"][0]["type"] == "value_error"
        assert "kratos_identity_id" in body["details"][0]["msg"]
        assert str(target_identity_id) not in response.text
        assert created_by_email is None
        if matching_identity:
            assert target_user is not None
            assert target_user.id == stored_member.id
        else:
            assert target_user is None
        assert stored_member.kratos_identity_id == caller_identity_id

    @pytest.mark.asyncio
    @pytest.mark.parametrize("include_null", [False, True], ids=["omitted", "explicit-null"])
    async def test_create_user_kratos_identity_omitted_or_null(
        self,
        app: FastAPI,
        tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
        session_maker: async_sessionmaker[AsyncSession],
        include_null: bool,
    ) -> None:
        """Allow public creation when the reserved link is omitted or null."""
        caller_identity_id = uuid4()
        organization, member = await tenant_factory(
            "Kratos Null Organization",
            "Kratos Null Member",
            "kratos-null-member@example.com",
            kratos_identity_id=caller_identity_id,
        )
        assert organization.id is not None
        app.state.settings = app.state.settings.model_copy(update={"trust_gateway_identity_headers": True})
        headers = {
            "X-User-ID": str(caller_identity_id),
            "X-Email": str(member.email),
            "X-Selected-Org": str(organization.id),
        }
        create_email = f"kratos-null-created-{include_null}@example.com"
        payload: dict[str, str | None] = {
            "name": "Kratos Null Request",
            "email": create_email,
        }
        if include_null:
            payload["kratos_identity_id"] = None

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            response = await http.post("/users", json=payload, headers=headers)

        async with session_maker() as verification_session:
            stored_user = (
                await verification_session.execute(select(User).where(col(User.email) == create_email))
            ).scalar_one()

        assert response.status_code == HTTPStatus.CREATED
        assert response.json()["kratos_identity_id"] is None
        assert stored_user.kratos_identity_id is None
        assert "kratos_identity_id" not in UserCreate.model_fields
        assert "kratos_identity_id" in UserRead.model_fields

    @pytest.mark.asyncio
    async def test_create_user_invalid_email(self, client: AsyncClient) -> None:
        """Creating user with malformed email should fail."""
        response = await client.post(
            "/users",
            json={
                "name": "Test User",
                "email": "not-an-email",
            },
        )
        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    @pytest.mark.asyncio
    async def test_create_user_empty_name(self, client: AsyncClient) -> None:
        """Creating user with empty name should fail."""
        response = await client.post(
            "/users",
            json={
                "name": "",
                "email": "test@example.com",
            },
        )
        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    @pytest.mark.asyncio
    async def test_create_user_whitespace_only_name(self, client: AsyncClient) -> None:
        """Creating user with whitespace-only name should fail."""
        response = await client.post(
            "/users",
            json={
                "name": "   ",
                "email": "test@example.com",
            },
        )
        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        body = response.json()
        assert body["status_code"] == HTTPStatus.UNPROCESSABLE_ENTITY
        assert body["error_code"] == "VALIDATION_ERROR"
        assert body["message"] == "Request validation failed"
        detail = body["details"][0]
        assert detail["loc"] == ["body", "name"]
        assert detail["type"] == "value_error"
        assert "Name cannot be empty or whitespace" in detail["msg"]

    @pytest.mark.asyncio
    async def test_create_user_missing_email(self, client: AsyncClient) -> None:
        """Creating user without email should fail."""
        response = await client.post(
            "/users",
            json={
                "name": "Test User",
            },
        )
        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    @pytest.mark.asyncio
    async def test_create_user_missing_name(self, client: AsyncClient) -> None:
        """Creating user without name should fail."""
        response = await client.post(
            "/users",
            json={
                "email": "test@example.com",
            },
        )
        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        assert "test@example.com" not in response.text

    @pytest.mark.asyncio
    async def test_update_user_invalid_email(self, client: AsyncClient) -> None:
        """Updating user with invalid email should fail."""
        # Create user
        create_response = await client.post(
            "/users",
            json={
                "name": "Test User",
                "email": "valid@example.com",
            },
        )
        user_id = create_response.json()["id"]

        # Try to update with invalid email
        update_response = await client.patch(
            f"/users/{user_id}",
            json={"email": "invalid-email"},
        )
        assert update_response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


class TestUserOrganizationRelationship:
    """Test user-organization relationship expansion."""

    @pytest.mark.asyncio
    async def test_user_shows_organizations(self, client: AsyncClient) -> None:
        """User should show organizations after membership is created.

        Note: POST /users auto-creates a membership to the default test org,
        and POST /organizations auto-creates OWNER membership for the current
        user. So the user will have at least 2 orgs after these operations.
        """
        # Create user (auto-creates membership to default test org)
        user_response = await client.post(
            "/users",
            json={
                "name": "Test User",
                "email": "user@example.com",
            },
        )
        user_id = user_response.json()["id"]
        initial_org_count = len(user_response.json()["organizations"])

        # Create organization
        org_response = await client.post(
            "/organizations",
            json={"name": "Test Org"},
        )
        org_id = org_response.json()["id"]

        # Create membership
        await client.post(
            "/memberships",
            json={
                "user_id": user_id,
                "organization_id": org_id,
            },
        )

        # Get user and verify organizations
        get_response = await client.get(f"/users/{user_id}")
        assert get_response.status_code == HTTPStatus.OK
        user = get_response.json()
        assert "organizations" in user
        assert isinstance(user["organizations"], list)
        # User now has one more org than before (the new "Test Org")
        assert len(user["organizations"]) == initial_org_count + 1
        # Verify the new org is in the list
        org_ids = [org["id"] for org in user["organizations"]]
        assert org_id in org_ids
        # Verify we can find the specific org with correct name
        test_org = next(org for org in user["organizations"] if org["id"] == org_id)
        assert test_org["name"] == "Test Org"

    @pytest.mark.asyncio
    async def test_user_has_no_organizations(self, client: AsyncClient) -> None:
        """User created via API is auto-added to current tenant's org.

        Note: POST /users auto-creates a membership to the current tenant's
        organization (the default test org). This is expected behavior.
        To test a user with no organizations, you would create directly in DB.
        """
        response = await client.post(
            "/users",
            json={
                "name": "Lonely User",
                "email": "lonely@example.com",
            },
        )
        assert response.status_code == HTTPStatus.CREATED
        user = response.json()
        # User is auto-added to current tenant's org via API
        # so they have at least 1 organization membership
        assert isinstance(user["organizations"], list)

    @pytest.mark.asyncio
    async def test_delete_user_cascades_memberships(self, client: AsyncClient) -> None:
        """Deleting a user should cascade delete their memberships."""
        # Create user
        user_response = await client.post(
            "/users",
            json={
                "name": "Test User",
                "email": "cascade@example.com",
            },
        )
        user_id = user_response.json()["id"]

        # Create organization
        org_response = await client.post(
            "/organizations",
            json={"name": "Test Org"},
        )
        org_id = org_response.json()["id"]

        # Create membership
        membership_response = await client.post(
            "/memberships",
            json={
                "user_id": user_id,
                "organization_id": org_id,
            },
        )
        membership_id = membership_response.json()["id"]

        # Delete user (pass X-User-ID header matching the user being deleted)
        delete_response = await client.delete(
            f"/users/{user_id}",
            headers={"X-User-ID": str(user_id), "X-Email": "cascade@example.com"},
        )
        assert delete_response.status_code == HTTPStatus.NO_CONTENT

        # Verify membership is deleted (cascade)
        membership_get = await client.delete(f"/memberships/{membership_id}")
        # Should get 404 since cascade delete already removed it
        assert membership_get.status_code == HTTPStatus.NOT_FOUND


class TestUserErrorHandling:
    """Test user error scenarios."""

    @pytest.mark.asyncio
    async def test_get_nonexistent_user(self, client: AsyncClient) -> None:
        """Getting nonexistent user should return 404."""
        response = await client.get(f"/users/{NONEXISTENT_UUID}")
        assert response.status_code == HTTPStatus.NOT_FOUND

    @pytest.mark.asyncio
    async def test_update_nonexistent_user(self, client: AsyncClient) -> None:
        """Updating nonexistent user should return 404."""
        response = await client.patch(
            f"/users/{NONEXISTENT_UUID}",
            json={"name": "Updated"},
            headers={"X-User-ID": str(NONEXISTENT_UUID), "X-Email": "nonexistent@example.com"},
        )
        assert response.status_code == HTTPStatus.NOT_FOUND

    @pytest.mark.asyncio
    async def test_delete_nonexistent_user(self, client: AsyncClient) -> None:
        """Deleting nonexistent user should return 404."""
        response = await client.delete(
            f"/users/{NONEXISTENT_UUID}",
            headers={"X-User-ID": str(NONEXISTENT_UUID), "X-Email": "nonexistent@example.com"},
        )
        assert response.status_code == HTTPStatus.NOT_FOUND

    @pytest.mark.asyncio
    async def test_get_user_invalid_uuid(self, client: AsyncClient) -> None:
        """Getting user with invalid UUID should return 422."""
        response = await client.get("/users/not-a-uuid")
        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
