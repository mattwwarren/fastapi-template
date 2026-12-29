"""Comprehensive user endpoint tests.

Tests cover CRUD operations, validation, relationships, and error handling.
"""

import asyncio
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import col

from fastapi_template.api import organizations as organizations_api
from fastapi_template.api.organizations import router as organizations_router
from fastapi_template.api.users import router as users_router
from fastapi_template.core.config import settings
from fastapi_template.db.session import get_session
from fastapi_template.models.activity_log import ActivityAction, ActivityLog
from fastapi_template.models.membership import Membership, MembershipRole
from fastapi_template.models.organization import Organization, OrganizationCreate
from fastapi_template.models.user import User, UserCreate, UserRead
from fastapi_template.services.membership_service import SELF_DISABLE_OWNER_DETAIL
from fastapi_template.services.organization_service import create_organization
from fastapi_template.services.user_service import list_organizations_for_users
from fastapi_template.tests.conftest import created_org_headers, wait_for_session_blocker

# Test constants
NONEXISTENT_UUID = "ffffffff-ffff-ffff-ffff-ffffffffffff"
LAST_OWNER_DETAIL = "Cannot remove the last owner of an organization. Assign another owner first."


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


async def _seed_last_owner_case(
    session_maker: async_sessionmaker[AsyncSession],
    tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
) -> tuple[Organization, Organization, User, User]:
    """Create one sole-owned organization and one organization with two owners."""
    sole_org, user = await tenant_factory(
        "Sole Owner Organization",
        "Mapped Last Owner",
        f"last-owner-{uuid4()}@example.com",
        kratos_identity_id=uuid4(),
    )
    shared_org, co_owner = await tenant_factory(
        "Shared Owner Organization",
        "Mapped Co-owner",
        f"co-owner-{uuid4()}@example.com",
        kratos_identity_id=uuid4(),
    )
    assert sole_org.id is not None
    assert shared_org.id is not None
    assert user.id is not None
    assert co_owner.id is not None
    async with session_maker.begin() as seed_session:
        sole_membership = await seed_session.scalar(
            select(Membership).where(
                col(Membership.user_id) == user.id,
                col(Membership.organization_id) == sole_org.id,
            )
        )
        shared_co_owner = await seed_session.scalar(
            select(Membership).where(
                col(Membership.user_id) == co_owner.id,
                col(Membership.organization_id) == shared_org.id,
            )
        )
        assert sole_membership is not None
        assert shared_co_owner is not None
        sole_membership.role = MembershipRole.OWNER
        shared_co_owner.role = MembershipRole.OWNER
        seed_session.add(
            Membership(
                user_id=user.id,
                organization_id=shared_org.id,
                role=MembershipRole.OWNER,
            )
        )
    return sole_org, shared_org, user, co_owner


async def _seed_user_read_scope(
    session_maker: async_sessionmaker[AsyncSession],
    tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
) -> tuple[Organization, Organization, Organization, User, User, User, User]:
    org_b, b_only_user = await tenant_factory(
        "User List Organization B",
        "B Only User",
        "b-only@example.com",
        kratos_identity_id=uuid4(),
    )
    assert org_b.id is not None
    org_a, caller = await tenant_factory(
        "User List Organization A",
        "Mapped Caller",
        "mapped-caller@example.com",
        kratos_identity_id=uuid4(),
        additional_organization_ids=[org_b.id],
    )
    assert org_a.id is not None
    org_c, peer = await tenant_factory(
        "User List Private Organization C",
        "A Peer With Private C",
        "a-peer@example.com",
        kratos_identity_id=uuid4(),
        additional_organization_ids=[org_a.id],
    )
    _org_d, outsider = await tenant_factory(
        "User List Outsider Organization",
        "Outsider",
        "outsider@example.com",
        kratos_identity_id=uuid4(),
    )
    assert org_b.id is not None
    assert org_c.id is not None
    assert caller.id is not None
    assert caller.kratos_identity_id is not None
    assert b_only_user.id is not None
    assert peer.id is not None
    assert outsider.id is not None

    async with session_maker() as seed_session:
        base_created_at = datetime(2020, 1, 1, tzinfo=UTC)
        for offset, user in enumerate((b_only_user, caller, peer, outsider)):
            await seed_session.execute(
                update(User)
                .where(col(User.id) == user.id)
                .values(created_at=base_created_at + timedelta(seconds=offset))
            )
        await seed_session.commit()
    return org_a, org_b, org_c, caller, b_only_user, peer, outsider


class TestUserCRUD:
    """Test basic user CRUD operations."""

    @pytest.mark.asyncio
    async def test_create_user_success(self, client: AsyncClient, caplog: pytest.LogCaptureFixture) -> None:
        """Create a user with valid data.

        User creation does not create an organization membership.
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
        assert user["organizations"] == []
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
    async def test_read_user(
        self,
        session_maker: async_sessionmaker[AsyncSession],
        tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
    ) -> None:
        """Read mapped caller by application ID, with separate identity header."""
        organization, user = await tenant_factory(
            "User Read Organization",
            "John Smith",
            "john@example.com",
            kratos_identity_id=uuid4(),
        )
        assert organization.id is not None
        assert user.id is not None
        assert user.kratos_identity_id is not None
        assert user.id != user.kratos_identity_id
        user_id = user.id
        identity_id = user.kratos_identity_id
        organization_id = organization.id

        app = _real_identity_app(session_maker)
        headers = {
            "X-User-ID": str(identity_id),
            "X-Email": str(user.email),
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            get_response = await http.get(f"/users/{user_id}", headers=headers)
        assert get_response.status_code == HTTPStatus.OK
        response_user = get_response.json()
        assert response_user["id"] == str(user_id)
        assert response_user["name"] == "John Smith"
        assert response_user["email"] == "john@example.com"
        assert [item["id"] for item in response_user["organizations"]] == [str(organization_id)]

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
    async def test_self_delete_maps_disappeared_user_to_404(
        self,
        monkeypatch: pytest.MonkeyPatch,
        session_maker: async_sessionmaker[AsyncSession],
        tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
    ) -> None:
        _organization, user = await tenant_factory(
            "Disappeared Delete Organization",
            "Disappeared Delete User",
            f"disappeared-delete-{uuid4()}@example.com",
            kratos_identity_id=uuid4(),
        )
        assert user.id is not None
        assert user.kratos_identity_id is not None

        async def missing_user(_session: AsyncSession, _user: User) -> None:
            raise NoResultFound

        monkeypatch.setattr("fastapi_template.api.users.delete_user", missing_user)
        app = _real_identity_app(session_maker)
        headers = {"X-User-ID": str(user.kratos_identity_id), "X-Email": user.email}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            response = await http.delete(f"/users/{user.id}", headers=headers)

        assert response.status_code == HTTPStatus.NOT_FOUND

    @pytest.mark.parametrize("provider", ["ory", "auth0", "keycloak", "cognito"])
    @pytest.mark.parametrize("selected", [False, True], ids=["without-org", "safe-org-selected"])
    @pytest.mark.asyncio
    async def test_self_delete_refuses_last_owner_in_any_organization(
        self,
        provider: str,
        selected: bool,
        session_maker: async_sessionmaker[AsyncSession],
        tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
    ) -> None:
        sole_org, shared_org, user, _co_owner = await _seed_last_owner_case(session_maker, tenant_factory)
        assert sole_org.id is not None
        assert shared_org.id is not None
        assert user.id is not None
        assert user.kratos_identity_id is not None
        app = _real_identity_app(session_maker)
        app.state.settings = settings.model_copy(
            update={"trust_gateway_identity_headers": True, "auth_provider_type": provider}
        )
        headers = {"X-User-ID": str(user.kratos_identity_id), "X-Email": user.email}
        if selected:
            headers["X-Selected-Org"] = str(shared_org.id)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            response = await http.delete(f"/users/{user.id}", headers=headers)

        assert response.status_code == HTTPStatus.CONFLICT
        assert response.json() == {"detail": LAST_OWNER_DETAIL}
        async with session_maker() as verification_session:
            stored_user = await verification_session.get(User, user.id)
            memberships = list(
                (
                    await verification_session.scalars(select(Membership).where(col(Membership.user_id) == user.id))
                ).all()
            )
            delete_activities = list(
                (
                    await verification_session.scalars(
                        select(ActivityLog).where(
                            col(ActivityLog.resource_type) == "user",
                            col(ActivityLog.resource_id) == user.id,
                            col(ActivityLog.action) == ActivityAction.DELETE,
                        )
                    )
                ).all()
            )
        assert stored_user is not None
        assert {(membership.organization_id, membership.role) for membership in memberships} == {
            (sole_org.id, MembershipRole.OWNER),
            (shared_org.id, MembershipRole.OWNER),
        }
        assert delete_activities == []

    @pytest.mark.asyncio
    async def test_self_delete_succeeds_after_all_organizations_have_another_owner(
        self,
        session_maker: async_sessionmaker[AsyncSession],
        tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
    ) -> None:
        sole_org, shared_org, user, co_owner = await _seed_last_owner_case(session_maker, tenant_factory)
        assert sole_org.id is not None
        assert shared_org.id is not None
        assert user.id is not None
        assert user.kratos_identity_id is not None
        assert co_owner.id is not None
        async with session_maker.begin() as seed_session:
            seed_session.add(
                Membership(
                    user_id=co_owner.id,
                    organization_id=sole_org.id,
                    role=MembershipRole.OWNER,
                )
            )

        app = _real_identity_app(session_maker)
        headers = {"X-User-ID": str(user.kratos_identity_id), "X-Email": user.email}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            response = await http.delete(f"/users/{user.id}", headers=headers)

        assert response.status_code == HTTPStatus.NO_CONTENT
        async with session_maker() as verification_session:
            assert await verification_session.get(User, user.id) is None
            remaining = list(
                (
                    await verification_session.scalars(
                        select(Membership).where(col(Membership.organization_id).in_([sole_org.id, shared_org.id]))
                    )
                ).all()
            )
            delete_activities = list(
                (
                    await verification_session.scalars(
                        select(ActivityLog).where(
                            col(ActivityLog.resource_type) == "user",
                            col(ActivityLog.resource_id) == user.id,
                            col(ActivityLog.action) == ActivityAction.DELETE,
                        )
                    )
                ).all()
            )
        assert {(membership.organization_id, membership.user_id, membership.role) for membership in remaining} == {
            (sole_org.id, co_owner.id, MembershipRole.OWNER),
            (shared_org.id, co_owner.id, MembershipRole.OWNER),
        }
        assert len(delete_activities) == 1

    @pytest.mark.parametrize("provider", ["ory", "auth0", "keycloak", "cognito"])
    @pytest.mark.asyncio
    async def test_self_disable_refuses_enabled_sole_ownership_without_changing_state(
        self,
        provider: str,
        session_maker: async_sessionmaker[AsyncSession],
        tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
    ) -> None:
        sole_org, shared_org, user, _co_owner = await _seed_last_owner_case(session_maker, tenant_factory)
        assert sole_org.id is not None
        assert shared_org.id is not None
        assert user.id is not None
        assert user.kratos_identity_id is not None
        app = _real_identity_app(session_maker)
        app.state.settings = settings.model_copy(
            update={"trust_gateway_identity_headers": True, "auth_provider_type": provider}
        )
        headers = {"X-User-ID": str(user.kratos_identity_id), "X-Email": user.email}

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            response = await http.post("/users/me/disable", headers=headers)

        assert response.status_code == HTTPStatus.CONFLICT
        assert response.json() == {"detail": SELF_DISABLE_OWNER_DETAIL}
        async with session_maker() as verification_session:
            stored_user = await verification_session.get(User, user.id)
            update_activities = list(
                (
                    await verification_session.scalars(
                        select(ActivityLog).where(
                            col(ActivityLog.resource_type) == "user",
                            col(ActivityLog.resource_id) == user.id,
                            col(ActivityLog.action) == ActivityAction.UPDATE,
                        )
                    )
                ).all()
            )
            owner_rows = list(
                (
                    await verification_session.scalars(
                        select(Membership).where(
                            col(Membership.user_id) == user.id,
                            col(Membership.role) == MembershipRole.OWNER,
                        )
                    )
                ).all()
            )
        assert stored_user is not None
        assert stored_user.enabled is True
        assert {(membership.organization_id, membership.role) for membership in owner_rows} == {
            (sole_org.id, MembershipRole.OWNER),
            (shared_org.id, MembershipRole.OWNER),
        }
        assert update_activities == []

    @pytest.mark.asyncio
    async def test_self_disable_succeeds_after_disabling_last_owned_organization(
        self,
        session_maker: async_sessionmaker[AsyncSession],
        tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
    ) -> None:
        sole_org, shared_org, user, _co_owner = await _seed_last_owner_case(session_maker, tenant_factory)
        assert sole_org.id is not None
        assert shared_org.id is not None
        assert user.id is not None
        assert user.kratos_identity_id is not None
        app = _real_identity_app(session_maker)
        app.include_router(organizations_router)
        headers = {"X-User-ID": str(user.kratos_identity_id), "X-Email": user.email}

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            disabled_org = await http.post(
                f"/organizations/{sole_org.id}/disable",
                headers={**headers, "X-Selected-Org": str(sole_org.id)},
            )
            disabled_self = await http.post("/users/me/disable", headers=headers)

        assert disabled_org.status_code == HTTPStatus.NO_CONTENT, disabled_org.text
        assert disabled_self.status_code == HTTPStatus.NO_CONTENT, disabled_self.text
        async with session_maker() as verification_session:
            stored_user = await verification_session.get(User, user.id)
            stored_org = await verification_session.get(Organization, sole_org.id)
            memberships = list(
                (
                    await verification_session.scalars(select(Membership).where(col(Membership.user_id) == user.id))
                ).all()
            )
            updates = list(
                (
                    await verification_session.scalars(
                        select(ActivityLog).where(
                            col(ActivityLog.action) == ActivityAction.UPDATE,
                            col(ActivityLog.resource_id).in_([user.id, sole_org.id]),
                        )
                    )
                ).all()
            )
        assert stored_user is not None
        assert stored_user.enabled is False
        assert stored_org is not None
        assert stored_org.enabled is False
        assert {(membership.organization_id, membership.role) for membership in memberships} == {
            (sole_org.id, MembershipRole.OWNER),
            (shared_org.id, MembershipRole.OWNER),
        }
        assert len(updates) == 2

    @pytest.mark.asyncio
    async def test_self_disable_refuses_when_co_owner_is_disabled(
        self,
        session_maker: async_sessionmaker[AsyncSession],
        tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
    ) -> None:
        sole_org, shared_org, user, co_owner = await _seed_last_owner_case(session_maker, tenant_factory)
        assert user.id is not None
        assert user.kratos_identity_id is not None
        assert co_owner.id is not None
        async with session_maker.begin() as seed_session:
            sole_membership = await seed_session.scalar(
                select(Membership).where(
                    col(Membership.organization_id) == sole_org.id,
                    col(Membership.user_id) == user.id,
                )
            )
            assert sole_membership is not None
            seed_session.add(
                Membership(
                    user_id=co_owner.id,
                    organization_id=sole_membership.organization_id,
                    role=MembershipRole.OWNER,
                )
            )
            stored_co_owner = await seed_session.get(User, co_owner.id)
            assert stored_co_owner is not None
            stored_co_owner.enabled = False

        app = _real_identity_app(session_maker)
        headers = {"X-User-ID": str(user.kratos_identity_id), "X-Email": user.email}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            response = await http.post("/users/me/disable", headers=headers)

        assert response.status_code == HTTPStatus.CONFLICT
        async with session_maker() as verification_session:
            stored_user = await verification_session.get(User, user.id)
            assert stored_user is not None
            assert stored_user.enabled is True
            assert await verification_session.get(Organization, shared_org.id) is not None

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
    async def test_delete_user(self, client: AsyncClient, session_maker: async_sessionmaker[AsyncSession]) -> None:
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

        async with session_maker() as verification_session:
            deleted_user = await verification_session.get(User, UUID(user_id))
        assert deleted_user is None

    @pytest.mark.asyncio
    async def test_list_users(
        self,
        session_maker: async_sessionmaker[AsyncSession],
        tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
    ) -> None:
        """Scope list totals, page boundaries, and selected organization expansion."""
        org_a, org_b, _org_c, caller, b_only_user, peer, _outsider = await _seed_user_read_scope(
            session_maker,
            tenant_factory,
        )

        app = _real_identity_app(session_maker)
        headers = {
            "X-User-ID": str(caller.kratos_identity_id),
            "X-Email": str(caller.email),
        }
        headers_a = {**headers, "X-Selected-Org": str(org_a.id)}
        headers_b = {**headers, "X-Selected-Org": str(org_b.id)}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            unselected_list = await http.get("/users", headers=headers)
            unselected_self = await http.get(f"/users/{caller.id}", headers=headers)
            selected_a_list = await http.get("/users", headers=headers_a)
            selected_a_self = await http.get(f"/users/{caller.id}", headers=headers_a)
            selected_a_peer = await http.get(f"/users/{peer.id}", headers=headers_a)
            selected_a_page_1 = await http.get("/users?page=1&size=1", headers=headers_a)
            selected_a_page_2 = await http.get("/users?page=2&size=1", headers=headers_a)
            selected_a_page_3 = await http.get("/users?page=3&size=1", headers=headers_a)
            selected_b_list = await http.get("/users", headers=headers_b)
            selected_b_peer = await http.get(f"/users/{b_only_user.id}", headers=headers_b)

        assert unselected_list.status_code == HTTPStatus.OK
        unselected_data = unselected_list.json()
        assert unselected_data["total"] == 1
        assert [item["id"] for item in unselected_data["items"]] == [str(caller.id)]
        assert {item["id"] for item in unselected_data["items"][0]["organizations"]} == {
            str(org_a.id),
            str(org_b.id),
        }
        assert unselected_self.status_code == HTTPStatus.OK
        assert unselected_self.json()["id"] == str(caller.id)
        assert {item["id"] for item in unselected_self.json()["organizations"]} == {
            str(org_a.id),
            str(org_b.id),
        }

        assert selected_a_list.status_code == HTTPStatus.OK
        selected_a_data = selected_a_list.json()
        assert selected_a_data["total"] == 2
        assert {item["id"] for item in selected_a_data["items"]} == {str(caller.id), str(peer.id)}
        assert all(
            [organization["id"] for organization in item["organizations"]] == [str(org_a.id)]
            for item in selected_a_data["items"]
        )
        assert selected_a_self.status_code == HTTPStatus.OK
        assert [item["id"] for item in selected_a_self.json()["organizations"]] == [str(org_a.id)]
        assert selected_a_peer.status_code == HTTPStatus.OK
        assert [item["id"] for item in selected_a_peer.json()["organizations"]] == [str(org_a.id)]
        assert selected_a_page_1.json()["total"] == 2
        assert [item["id"] for item in selected_a_page_1.json()["items"]] == [str(caller.id)]
        assert selected_a_page_2.json()["total"] == 2
        assert [item["id"] for item in selected_a_page_2.json()["items"]] == [str(peer.id)]
        assert selected_a_page_3.json()["total"] == 2
        assert selected_a_page_3.json()["items"] == []

        assert selected_b_list.status_code == HTTPStatus.OK
        selected_b_data = selected_b_list.json()
        assert selected_b_data["total"] == 2
        assert {item["id"] for item in selected_b_data["items"]} == {str(caller.id), str(b_only_user.id)}
        assert all(
            [organization["id"] for organization in item["organizations"]] == [str(org_b.id)]
            for item in selected_b_data["items"]
        )
        assert selected_b_peer.status_code == HTTPStatus.OK
        assert [item["id"] for item in selected_b_peer.json()["organizations"]] == [str(org_b.id)]

    @pytest.mark.asyncio
    async def test_user_read_scope_errors(
        self,
        session_maker: async_sessionmaker[AsyncSession],
        tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
    ) -> None:
        """Hide unauthorized, outside-org, absent, and unmapped user reads consistently."""
        org_a, _org_b, org_c, caller, b_only_user, peer, outsider = await _seed_user_read_scope(
            session_maker,
            tenant_factory,
        )
        assert caller.id is not None
        assert caller.kratos_identity_id is not None
        assert b_only_user.id is not None
        assert peer.id is not None
        assert outsider.id is not None
        assert org_a.id is not None
        assert org_c.id is not None
        headers = {
            "X-User-ID": str(caller.kratos_identity_id),
            "X-Email": str(caller.email),
        }
        headers_a = {**headers, "X-Selected-Org": str(org_a.id)}
        headers_c = {**headers, "X-Selected-Org": str(org_c.id)}
        unknown_user_id = uuid4()
        unmapped_headers = {"X-User-ID": str(uuid4()), "X-Email": "unmapped@example.com"}

        app = _real_identity_app(session_maker)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            unselected_peer = await http.get(f"/users/{peer.id}", headers=headers)
            hidden_responses = [
                await http.get(f"/users/{b_only_user.id}", headers=headers_a),
                await http.get(f"/users/{outsider.id}", headers=headers_a),
                await http.get(f"/users/{unknown_user_id}", headers=headers_a),
            ]
            selected_c_list = await http.get("/users", headers=headers_c)
            selected_c_detail = await http.get(f"/users/{caller.id}", headers=headers_c)
            unmapped_list = await http.get("/users", headers=unmapped_headers)
            unmapped_detail = await http.get(f"/users/{caller.id}", headers=unmapped_headers)

        assert unselected_peer.status_code == HTTPStatus.NOT_FOUND
        assert [response.status_code for response in hidden_responses] == [HTTPStatus.NOT_FOUND] * 3
        assert [response.json() for response in hidden_responses] == [hidden_responses[0].json()] * 3
        assert selected_c_list.status_code == HTTPStatus.FORBIDDEN
        assert selected_c_detail.status_code == HTTPStatus.FORBIDDEN
        assert unmapped_list.status_code == HTTPStatus.UNAUTHORIZED
        assert unmapped_detail.status_code == HTTPStatus.UNAUTHORIZED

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

    @pytest.mark.parametrize(
        "scenario",
        [
            (False, False, False),
            (False, False, True),
            (False, True, False),
            (False, True, True),
            (True, False, False),
            (True, False, True),
            (True, True, False),
            (True, True, True),
        ],
        ids=[
            "without-org-omitted-link-free-address",
            "without-org-omitted-link-existing-address",
            "without-org-null-link-free-address",
            "without-org-null-link-existing-address",
            "with-org-omitted-link-free-address",
            "with-org-omitted-link-existing-address",
            "with-org-null-link-free-address",
            "with-org-null-link-existing-address",
        ],
    )
    @pytest.mark.asyncio
    async def test_gateway_cannot_create_user_with_omitted_or_null_kratos_link(
        self,
        app: FastAPI,
        tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
        session_maker: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
        scenario: tuple[bool, bool, bool],
    ) -> None:
        """Deny valid gateway creation before insert, activity logging, or welcome mail."""
        selected_org, include_null, address_exists = scenario
        caller_identity_id = uuid4()
        organization, member = await tenant_factory(
            "Kratos Null Organization",
            "Kratos Null Member",
            "kratos-null-member@example.com",
            kratos_identity_id=caller_identity_id,
        )
        assert organization.id is not None
        assert member.id is not None
        app.state.settings = app.state.settings.model_copy(update={"trust_gateway_identity_headers": True})
        create_email = f"kratos-null-created-{selected_org}-{include_null}-{address_exists}@example.com"
        if address_exists:
            async with session_maker() as seed_session:
                seed_session.add(User(name="Existing Address Owner", email=create_email))
                await seed_session.commit()

        headers = {"X-User-ID": str(caller_identity_id), "X-Email": str(member.email)}
        if selected_org:
            headers["X-Selected-Org"] = str(organization.id)
        payload: dict[str, str | None] = {"name": "Kratos Null Request", "email": create_email}
        if include_null:
            payload["kratos_identity_id"] = None
        caplog.set_level(logging.INFO, logger="fastapi_template.core.background_tasks")

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            response = await http.post("/users", json=payload, headers=headers)

        async with session_maker() as verification_session:
            users_with_address = list(
                (await verification_session.scalars(select(User).where(col(User.email) == create_email))).all()
            )
            stored_member = await verification_session.get(User, member.id)
            user_write_activity = await verification_session.scalar(
                select(col(ActivityLog.id)).where(
                    col(ActivityLog.resource_type) == "user",
                    col(ActivityLog.action).in_((ActivityAction.CREATE, ActivityAction.UPDATE)),
                )
            )

        assert response.status_code == HTTPStatus.FORBIDDEN
        assert create_email not in response.text
        assert bool(users_with_address) == address_exists
        if address_exists:
            assert users_with_address[0].name == "Existing Address Owner"
        assert stored_member is not None
        assert (stored_member.email, stored_member.name, stored_member.kratos_identity_id) == (
            member.email,
            member.name,
            caller_identity_id,
        )
        assert user_write_activity is None
        assert not any(record.message == "sending_welcome_email" for record in caplog.records)
        assert "kratos_identity_id" not in UserCreate.model_fields
        assert "kratos_identity_id" in UserRead.model_fields

    @pytest.mark.parametrize("selected_org", [False, True], ids=["without-org", "with-org"])
    @pytest.mark.parametrize("email_case", ["different", "mixed", "null", "same"])
    @pytest.mark.asyncio
    async def test_gateway_cannot_write_email_on_own_profile(
        self,
        session_maker: async_sessionmaker[AsyncSession],
        tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
        selected_org: bool,
        email_case: str,
    ) -> None:
        """Reject every supplied gateway email before profile changes or activity logging."""
        selected_organization, caller = await tenant_factory(
            "Gateway Email Caller Organization",
            "Gateway Email Caller",
            "gateway-email-caller@example.com",
            kratos_identity_id=uuid4(),
        )
        assert caller.id is not None
        assert caller.kratos_identity_id is not None
        assert selected_organization.id is not None
        other_email = "gateway-email-owner@example.com"
        headers = {"X-User-ID": str(caller.kratos_identity_id), "X-Email": str(caller.email)}
        if selected_org:
            headers["X-Selected-Org"] = str(selected_organization.id)
        if email_case == "null":
            supplied_email: str | None = None
        elif email_case == "same":
            supplied_email = str(caller.email)
        else:
            supplied_email = other_email
        payload: dict[str, str | None] = {"email": supplied_email}
        if email_case == "mixed":
            payload["name"] = "Rejected Name Change"

        app = _real_identity_app(session_maker)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            response = await http.patch(f"/users/{caller.id}", json=payload, headers=headers)

        async with session_maker() as verification_session:
            stored_caller = await verification_session.get(User, caller.id)
            user_write_activity = await verification_session.scalar(
                select(col(ActivityLog.id)).where(
                    col(ActivityLog.resource_type) == "user",
                    col(ActivityLog.action).in_((ActivityAction.CREATE, ActivityAction.UPDATE)),
                )
            )

        assert response.status_code == HTTPStatus.FORBIDDEN
        assert str(caller.email) not in response.text
        assert other_email not in response.text
        assert stored_caller is not None
        assert stored_caller.email == caller.email
        assert stored_caller.name == caller.name
        assert stored_caller.kratos_identity_id == caller.kratos_identity_id
        assert user_write_activity is None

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
    async def test_user_shows_organizations(
        self,
        session_maker: async_sessionmaker[AsyncSession],
        tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
    ) -> None:
        """Show all own organizations without selection and only selected one with it."""
        org_a, user = await tenant_factory(
            "Expansion Organization A",
            "Expansion Caller",
            "expansion-caller@example.com",
            kratos_identity_id=uuid4(),
        )
        org_b, _other_user = await tenant_factory(
            "Expansion Organization B",
            "Expansion Org B Member",
            "expansion-b-member@example.com",
        )
        assert org_a.id is not None
        assert org_b.id is not None
        assert user.id is not None
        assert user.kratos_identity_id is not None

        async with session_maker() as seed_session:
            seed_session.add(Membership(user_id=user.id, organization_id=org_b.id))
            await seed_session.commit()

        app = _real_identity_app(session_maker)
        headers = {"X-User-ID": str(user.kratos_identity_id), "X-Email": str(user.email)}
        selected_headers = {**headers, "X-Selected-Org": str(org_a.id)}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            unselected_response = await http.get(f"/users/{user.id}", headers=headers)
            selected_response = await http.get(f"/users/{user.id}", headers=selected_headers)

        assert unselected_response.status_code == HTTPStatus.OK
        assert {item["id"] for item in unselected_response.json()["organizations"]} == {
            str(org_a.id),
            str(org_b.id),
        }
        assert selected_response.status_code == HTTPStatus.OK
        assert [item["id"] for item in selected_response.json()["organizations"]] == [str(org_a.id)]

    @pytest.mark.asyncio
    async def test_user_has_no_organizations(
        self,
        session: AsyncSession,
        session_maker: async_sessionmaker[AsyncSession],
    ) -> None:
        """Mapped user without memberships remains visible to self with empty orgs."""
        identity_id = uuid4()
        user = User(name="Lonely User", email="lonely@example.com", kratos_identity_id=identity_id)
        session.add(user)
        await session.flush()
        assert user.id is not None
        user_id = user.id
        await session.commit()

        app = _real_identity_app(session_maker)
        headers = {"X-User-ID": str(identity_id), "X-Email": "lonely@example.com"}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            list_response = await http.get("/users", headers=headers)
            detail_response = await http.get(f"/users/{user_id}", headers=headers)

        assert list_response.status_code == HTTPStatus.OK
        assert list_response.json()["total"] == 1
        assert [item["id"] for item in list_response.json()["items"]] == [str(user_id)]
        assert list_response.json()["items"][0]["organizations"] == []
        assert detail_response.status_code == HTTPStatus.OK
        assert detail_response.json()["id"] == str(user_id)
        assert detail_response.json()["organizations"] == []

    @pytest.mark.asyncio
    async def test_user_expansion_uses_same_snapshot_as_page(
        self,
        session_maker: async_sessionmaker[AsyncSession],
        tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        org_a, caller = await tenant_factory(
            "User Snapshot Organization A",
            "Snapshot Caller",
            "snapshot-caller@example.com",
            kratos_identity_id=uuid4(),
        )
        assert org_a.id is not None
        _org_b, peer = await tenant_factory(
            "User Snapshot Organization B",
            "Snapshot Peer",
            "snapshot-peer@example.com",
            kratos_identity_id=uuid4(),
            additional_organization_ids=[org_a.id],
        )
        assert caller.id is not None
        assert caller.kratos_identity_id is not None
        assert peer.id is not None
        headers = {
            "X-User-ID": str(caller.kratos_identity_id),
            "X-Email": str(caller.email),
            "X-Selected-Org": str(org_a.id),
        }
        real_list_organizations = list_organizations_for_users
        expansion_reached = False

        async def revoke_then_expand(
            request_session: AsyncSession,
            user_ids: list[UUID],
            *,
            organization_id: UUID | None = None,
        ) -> dict[UUID, list[Organization]]:
            nonlocal expansion_reached
            expansion_reached = True
            assert peer.id in user_ids
            async with session_maker() as writer:
                await writer.execute(
                    delete(Membership).where(
                        col(Membership.user_id) == peer.id,
                        col(Membership.organization_id) == org_a.id,
                    )
                )
                await writer.commit()
            return await real_list_organizations(
                request_session,
                user_ids,
                organization_id=organization_id,
            )

        app = _real_identity_app(session_maker)
        with monkeypatch.context() as patch:
            patch.setattr("fastapi_template.api.users.list_organizations_for_users", revoke_then_expand)
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
                in_flight_response = await http.get("/users", headers=headers)

        assert expansion_reached
        assert in_flight_response.status_code == HTTPStatus.OK
        in_flight = in_flight_response.json()
        assert in_flight["total"] == 2
        in_flight_by_id = {item["id"]: item for item in in_flight["items"]}
        assert set(in_flight_by_id) == {str(caller.id), str(peer.id)}
        assert [item["id"] for item in in_flight_by_id[str(peer.id)]["organizations"]] == [str(org_a.id)]

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            next_list_response = await http.get("/users", headers=headers)
            revoked_detail_response = await http.get(f"/users/{peer.id}", headers=headers)
        assert next_list_response.status_code == HTTPStatus.OK
        assert next_list_response.json()["total"] == 1
        assert {item["id"] for item in next_list_response.json()["items"]} == {str(caller.id)}
        assert revoked_detail_response.status_code == HTTPStatus.NOT_FOUND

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
        assert org_response.status_code == HTTPStatus.CREATED
        org_id = org_response.json()["id"]
        headers = created_org_headers(org_id)

        # Create membership
        membership_response = await client.post(
            "/memberships",
            json={
                "user_id": user_id,
                "organization_id": org_id,
            },
            headers=headers,
        )
        assert membership_response.status_code == HTTPStatus.CREATED
        membership_id = membership_response.json()["id"]

        # Delete user (pass X-User-ID header matching the user being deleted)
        delete_response = await client.delete(
            f"/users/{user_id}",
            headers={
                **headers,
                "X-User-ID": str(user_id),
                "X-Email": "cascade@example.com",
            },
        )
        assert delete_response.status_code == HTTPStatus.NO_CONTENT

        # Verify membership is deleted (cascade)
        membership_get = await client.delete(f"/memberships/{membership_id}", headers=headers)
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


@pytest.mark.asyncio
async def test_organization_creation_serializes_with_self_disable(
    session_maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Initial OWNER creation either commits before disable or sees a disabled user."""
    identity_id = uuid4()
    user = User(name="Creator Race User", email=f"creator-race-{uuid4()}@example.com", kratos_identity_id=identity_id)
    organization = Organization(name=f"Creator Race Existing Org {uuid4()}")
    async with session_maker.begin() as seed_session:
        seed_session.add_all([user, organization])
        await seed_session.flush()
        assert user.id is not None
        assert organization.id is not None
        seed_session.add(Membership(user_id=user.id, organization_id=organization.id, role=MembershipRole.OWNER))

    app = FastAPI()
    app.state.async_session_maker = session_maker
    app.state.settings = settings.model_copy(update={"trust_gateway_identity_headers": True})
    app.include_router(organizations_router)
    app.include_router(users_router)
    create_entered = asyncio.Event()
    release_create = asyncio.Event()
    disable_session_ready = asyncio.Event()
    backend_pids: dict[str, int] = {}

    async def hold_owner_creation(session: AsyncSession, payload: OrganizationCreate) -> Organization:
        create_entered.set()
        await release_create.wait()
        return await create_organization(session, payload)

    async def get_test_session(request: Request) -> AsyncGenerator[AsyncSession]:
        async with session_maker() as session:
            backend_pid = await session.scalar(text("SELECT pg_backend_pid()"))
            assert isinstance(backend_pid, int)
            backend_pids[request.url.path] = backend_pid
            if request.url.path == "/users/me/disable":
                disable_session_ready.set()
            yield session

    app.dependency_overrides[get_session] = get_test_session
    monkeypatch.setattr(organizations_api, "create_organization", hold_owner_creation)
    headers = {
        "X-User-ID": str(identity_id),
        "X-Email": user.email,
        "X-Selected-Org": str(organization.id),
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        create_task = asyncio.create_task(
            http.post("/organizations", headers=headers, json={"name": "Created in race"})
        )
        await create_entered.wait()
        disable_task = asyncio.create_task(
            http.post("/users/me/disable", headers={"X-User-ID": str(identity_id), "X-Email": user.email})
        )
        try:
            await disable_session_ready.wait()
            await wait_for_session_blocker(
                session_maker,
                backend_pids["/users/me/disable"],
                backend_pids["/organizations"],
            )
        finally:
            release_create.set()
            await asyncio.wait_for(asyncio.gather(create_task, disable_task, return_exceptions=True), timeout=10)

    await _assert_organization_creation_race_results(session_maker, user.id, create_task, disable_task)


async def _assert_organization_creation_race_results(
    session_maker: async_sessionmaker[AsyncSession],
    user_id: UUID,
    create_task: asyncio.Task[Response],
    disable_task: asyncio.Task[Response],
) -> None:
    created = create_task.result()
    disabled = disable_task.result()
    assert created.status_code == 201, created.text
    assert disabled.status_code == 409, disabled.text
    async with session_maker() as verification_session:
        stored_user = await verification_session.get(User, user_id)
        owned_organizations = list(
            (
                await verification_session.scalars(
                    select(col(Membership.organization_id)).where(
                        col(Membership.user_id) == user_id,
                        col(Membership.role) == MembershipRole.OWNER,
                    )
                )
            ).all()
        )
    assert stored_user is not None
    assert stored_user.enabled is True
    assert len(owned_organizations) == 2
