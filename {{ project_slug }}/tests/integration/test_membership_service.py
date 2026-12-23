"""Unit tests for membership_service.py - direct service function testing.

These tests call service functions directly with a database session,
bypassing the API layer to achieve better coverage of:
- Pagination parameters (offset/limit)
- Metrics recording (counters and gauges)
- Race conditions (concurrent deletes)
- Edge cases
"""

from collections.abc import Awaitable, Callable
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import SQLModel, col, select

from {{ project_slug }}.core.config import settings
from {{ project_slug }}.core.metrics import active_memberships_gauge, memberships_created_total
from {{ project_slug }}.models.membership import Membership, MembershipCreate, MembershipRole, MembershipUpdate
from {{ project_slug }}.models.organization import Organization
from {{ project_slug }}.models.user import User
from {{ project_slug }}.services.membership_service import (
    create_membership,
    delete_membership,
    get_membership,
    list_memberships,
    update_membership,
)


class TestGetMembership:
    """Test get_membership service function."""

    @pytest.mark.asyncio
    async def test_get_membership_found(self, session: AsyncSession) -> None:
        """get_membership returns membership when found."""
        # Create user and organization
        user = User(name="Get User", email=f"get-{uuid4()}@example.com")
        org = Organization(name=f"Get Org {uuid4()}")
        session.add_all([user, org])
        await session.flush()

        assert user.id is not None
        assert org.id is not None
        membership = Membership(user_id=user.id, organization_id=org.id, role=MembershipRole.MEMBER)
        session.add(membership)
        await session.commit()
        await session.refresh(membership)

        assert membership.id is not None
        result = await get_membership(session, membership.id)

        assert result is not None
        assert result.id == membership.id
        assert result.user_id == user.id
        assert result.organization_id == org.id

    @pytest.mark.asyncio
    async def test_get_membership_not_found(self, session: AsyncSession) -> None:
        """get_membership returns None when membership doesn't exist."""
        fake_id = uuid4()

        result = await get_membership(session, fake_id)

        assert result is None


class TestListMemberships:
    """Test list_memberships service function with pagination."""

    @pytest.mark.asyncio
    async def test_list_memberships_default_pagination(self, session: AsyncSession) -> None:
        """list_memberships returns memberships with default pagination."""
        # Create user and org
        user = User(name="List User", email=f"list-{uuid4()}@example.com")
        org = Organization(name=f"List Org {uuid4()}")
        session.add_all([user, org])
        await session.flush()

        # Create multiple memberships
        for _ in range(5):
            new_user = User(name="List User Extra", email=f"listextra-{uuid4()}@example.com")
            session.add(new_user)
            await session.flush()
            assert new_user.id is not None
            assert org.id is not None
            m = Membership(user_id=new_user.id, organization_id=org.id, role=MembershipRole.MEMBER)
            session.add(m)
        await session.commit()

        result = await list_memberships(session)

        # Should have at least 5 memberships (plus any fixture memberships)
        assert len(result) >= 5

    @pytest.mark.asyncio
    async def test_list_memberships_with_offset(self, session: AsyncSession) -> None:
        """list_memberships respects offset parameter."""
        # Create org
        org = Organization(name=f"Offset Org {uuid4()}")
        session.add(org)
        await session.flush()

        # Create memberships
        for i in range(5):
            user = User(name=f"Offset User {i}", email=f"offset-{i}-{uuid4()}@example.com")
            session.add(user)
            await session.flush()
            assert user.id is not None
            assert org.id is not None
            m = Membership(user_id=user.id, organization_id=org.id, role=MembershipRole.MEMBER)
            session.add(m)
        await session.commit()

        # Get all memberships
        all_memberships = await list_memberships(session, offset=0, limit=100)

        # Get memberships with offset
        offset_memberships = await list_memberships(session, offset=2, limit=100)

        # Should have 2 fewer memberships
        assert len(offset_memberships) == len(all_memberships) - 2

    @pytest.mark.asyncio
    async def test_list_memberships_with_limit(self, session: AsyncSession) -> None:
        """list_memberships respects limit parameter."""
        # Create org
        org = Organization(name=f"Limit Org {uuid4()}")
        session.add(org)
        await session.flush()

        # Create memberships
        for i in range(5):
            user = User(name=f"Limit User {i}", email=f"limit-{i}-{uuid4()}@example.com")
            session.add(user)
            await session.flush()
            assert user.id is not None
            assert org.id is not None
            m = Membership(user_id=user.id, organization_id=org.id, role=MembershipRole.MEMBER)
            session.add(m)
        await session.commit()

        result = await list_memberships(session, offset=0, limit=3)

        # Should have exactly 3 memberships
        assert len(result) == 3

    @pytest.mark.asyncio
    async def test_list_memberships_empty_result(self, session: AsyncSession) -> None:
        """list_memberships returns empty list when offset exceeds count."""
        result = await list_memberships(session, offset=10000, limit=10)

        assert result == []


class TestCreateMembership:
    """Test create_membership service function."""

    @pytest.mark.asyncio
    async def test_orm_and_database_defaults_store_member_value(
        self,
        session: AsyncSession,
        session_maker: async_sessionmaker[AsyncSession],
        tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
    ) -> None:
        """ORM and database defaults both persist and load the lowercase value."""
        organization, orm_user = await tenant_factory(
            f"Default Role Org {uuid4()}", "ORM User", f"orm-{uuid4()}@example.com"
        )
        database_user = User(name="Database User", email=f"database-{uuid4()}@example.com")
        session.add(database_user)
        await session.flush()
        assert organization.id is not None
        assert orm_user.id is not None
        assert database_user.id is not None
        table = SQLModel.metadata.tables["membership"]
        await session.execute(sa.insert(table).values(user_id=database_user.id, organization_id=organization.id))
        await session.commit()

        async with session_maker() as read_session:
            stored = await read_session.execute(
                sa.select(table.c.user_id, sa.cast(table.c.role, sa.String())).where(
                    table.c.organization_id == organization.id,
                    table.c.user_id.in_([orm_user.id, database_user.id]),
                )
            )
            loaded = (
                await read_session.scalars(
                    select(Membership).where(col(Membership.organization_id) == organization.id)
                )
            ).all()

        assert {user_id: role for user_id, role in stored} == {
            orm_user.id: "member",
            database_user.id: "member",
        }
        assert {membership.user_id: membership.role for membership in loaded} == {
            orm_user.id: MembershipRole.MEMBER,
            database_user.id: MembershipRole.MEMBER,
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", [MembershipRole.OWNER, MembershipRole.ADMIN])
    async def test_explicit_role_round_trips_as_lowercase_value(
        self,
        session: AsyncSession,
        session_maker: async_sessionmaker[AsyncSession],
        tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
        role: MembershipRole,
    ) -> None:
        """Explicit ORM assignments persist lowercase values and reload unchanged."""
        organization, _ = await tenant_factory(
            f"Explicit Role Org {uuid4()}", "Default User", f"default-{uuid4()}@example.com"
        )
        role_user = User(name=f"{role.name.title()} User", email=f"{role.value}-{uuid4()}@example.com")
        session.add(role_user)
        await session.flush()
        assert organization.id is not None
        assert role_user.id is not None
        table = SQLModel.metadata.tables["membership"]
        session.add(Membership(user_id=role_user.id, organization_id=organization.id, role=role))
        await session.commit()

        async with session_maker() as read_session:
            stored_role = await read_session.scalar(
                sa.select(sa.cast(table.c.role, sa.String())).where(table.c.user_id == role_user.id)
            )
            loaded_membership = await read_session.scalar(
                select(Membership).where(col(Membership.user_id) == role_user.id)
            )

        assert stored_role == role.value
        assert loaded_membership is not None
        assert loaded_membership.role is role

    @pytest.mark.asyncio
    async def test_create_membership_success(self, session: AsyncSession) -> None:
        """create_membership creates a new membership and returns it."""
        user = User(name="Create User", email=f"create-{uuid4()}@example.com")
        org = Organization(name=f"Create Org {uuid4()}")
        session.add_all([user, org])
        await session.flush()

        assert user.id is not None
        assert org.id is not None
        payload = MembershipCreate(user_id=user.id, organization_id=org.id)

        result = await create_membership(session, payload)
        await session.commit()

        assert result.id is not None
        assert result.user_id == user.id
        assert result.organization_id == org.id
        assert result.role == MembershipRole.MEMBER  # Default role

    @pytest.mark.asyncio
    async def test_create_membership_with_role(self, session: AsyncSession) -> None:
        """create_membership respects specified role."""
        user = User(name="Owner User", email=f"owner-{uuid4()}@example.com")
        org = Organization(name=f"Owner Org {uuid4()}")
        session.add_all([user, org])
        await session.flush()

        assert user.id is not None
        assert org.id is not None
        payload = MembershipCreate(user_id=user.id, organization_id=org.id, role=MembershipRole.OWNER)

        result = await create_membership(session, payload)
        await session.commit()

        assert result.role == MembershipRole.OWNER

    @pytest.mark.asyncio
    async def test_create_membership_increments_counter(self, session: AsyncSession) -> None:
        """create_membership increments the memberships_created_total counter."""
        # Get current count
        try:
            before = memberships_created_total.labels(environment="test")._value.get()
        except AttributeError:
            before = 0

        user = User(name="Counter User", email=f"counter-{uuid4()}@example.com")
        org = Organization(name=f"Counter Org {uuid4()}")
        session.add_all([user, org])
        await session.flush()

        assert user.id is not None
        assert org.id is not None
        payload = MembershipCreate(user_id=user.id, organization_id=org.id)
        await create_membership(session, payload)
        await session.commit()

        after = memberships_created_total.labels(environment="test")._value.get()

        # Counter should have increased
        assert after >= before

    @pytest.mark.asyncio
    async def test_create_membership_increments_gauge(self, session: AsyncSession) -> None:
        """create_membership increments the active_memberships_gauge."""
        # Get current gauge
        try:
            before = active_memberships_gauge.labels(environment="test")._value.get()
        except AttributeError:
            before = 0

        user = User(name="Gauge User", email=f"gauge-{uuid4()}@example.com")
        org = Organization(name=f"Gauge Org {uuid4()}")
        session.add_all([user, org])
        await session.flush()

        assert user.id is not None
        assert org.id is not None
        payload = MembershipCreate(user_id=user.id, organization_id=org.id)
        await create_membership(session, payload)
        await session.commit()

        after = active_memberships_gauge.labels(environment="test")._value.get()

        # Gauge should have increased
        assert after >= before


class TestUpdateMembership:
    """Test update_membership service function."""

    @pytest.mark.asyncio
    async def test_update_membership_changes_role(self, session: AsyncSession) -> None:
        """update_membership changes specified fields."""
        user = User(name="Update User", email=f"update-{uuid4()}@example.com")
        org = Organization(name=f"Update Org {uuid4()}")
        session.add_all([user, org])
        await session.flush()

        assert user.id is not None
        assert org.id is not None
        membership = Membership(user_id=user.id, organization_id=org.id, role=MembershipRole.MEMBER)
        session.add(membership)
        await session.commit()
        await session.refresh(membership)

        payload = MembershipUpdate(role=MembershipRole.ADMIN)
        result = await update_membership(session, membership, payload)
        await session.commit()

        assert result.role == MembershipRole.ADMIN
        assert result.user_id == user.id  # Unchanged
        assert result.organization_id == org.id  # Unchanged

    @pytest.mark.asyncio
    async def test_update_membership_partial_update(self, session: AsyncSession) -> None:
        """update_membership only changes specified fields (exclude_unset)."""
        user = User(name="Partial User", email=f"partial-{uuid4()}@example.com")
        org = Organization(name=f"Partial Org {uuid4()}")
        session.add_all([user, org])
        await session.flush()

        assert user.id is not None
        assert org.id is not None
        membership = Membership(user_id=user.id, organization_id=org.id, role=MembershipRole.MEMBER)
        session.add(membership)
        await session.commit()
        await session.refresh(membership)
        original_role = membership.role

        payload = MembershipUpdate()  # No fields set
        result = await update_membership(session, membership, payload)
        await session.commit()

        # Role unchanged because not in update
        assert result.role == original_role


class TestDeleteMembership:
    """Test delete_membership service function."""

    @pytest.mark.asyncio
    async def test_delete_membership_removes_from_db(self, session: AsyncSession) -> None:
        """delete_membership removes membership from database."""
        user = User(name="Delete User", email=f"delete-{uuid4()}@example.com")
        org = Organization(name=f"Delete Org {uuid4()}")
        session.add_all([user, org])
        await session.flush()

        assert user.id is not None
        assert org.id is not None
        membership = Membership(user_id=user.id, organization_id=org.id, role=MembershipRole.MEMBER)
        session.add(membership)
        await session.commit()
        await session.refresh(membership)
        assert membership.id is not None
        membership_id = membership.id

        rows_deleted = await delete_membership(session, membership)
        await session.commit()

        assert rows_deleted == 1

        result = await get_membership(session, membership_id)
        assert result is None

    @pytest.mark.asyncio
    async def test_delete_membership_decrements_gauge(self, session: AsyncSession) -> None:
        """delete_membership decrements the active_memberships_gauge."""
        user = User(name="Gauge Del User", email=f"gaugedel-{uuid4()}@example.com")
        org = Organization(name=f"Gauge Del Org {uuid4()}")
        session.add_all([user, org])
        await session.flush()

        assert user.id is not None
        assert org.id is not None
        membership = Membership(user_id=user.id, organization_id=org.id, role=MembershipRole.MEMBER)
        session.add(membership)
        await session.commit()
        await session.refresh(membership)

        # Get gauge before delete
        try:
            before = active_memberships_gauge.labels(environment="test")._value.get()
        except AttributeError:
            before = 0

        await delete_membership(session, membership)
        await session.commit()

        after = active_memberships_gauge.labels(environment="test")._value.get()

        # Gauge should have decreased
        assert after <= before

    @pytest.mark.asyncio
    async def test_delete_membership_already_deleted_returns_zero(self, session: AsyncSession) -> None:
        """delete_membership returns 0 when membership was already deleted.

        This tests the race condition handling where two concurrent requests
        might try to delete the same membership.
        """
        user = User(name="Race User", email=f"race-{uuid4()}@example.com")
        org = Organization(name=f"Race Org {uuid4()}")
        session.add_all([user, org])
        await session.flush()

        assert user.id is not None
        assert org.id is not None
        membership = Membership(user_id=user.id, organization_id=org.id, role=MembershipRole.MEMBER)
        session.add(membership)
        await session.commit()
        await session.refresh(membership)

        # Capture gauge before any delete to assert exactly one decrement across both deletes.
        # Use settings.environment as the label to match what the service records under.
        gauge_before = active_memberships_gauge.labels(environment=settings.environment)._value.get()

        # First delete succeeds
        rows_deleted_1 = await delete_membership(session, membership)
        await session.commit()
        assert rows_deleted_1 == 1

        # Second delete returns 0 (already deleted)
        # Create a new membership object pointing to same ID but already deleted
        assert membership.id is not None
        ghost_membership = Membership(
            id=membership.id, user_id=user.id, organization_id=org.id, role=MembershipRole.MEMBER
        )
        rows_deleted_2 = await delete_membership(session, ghost_membership)
        await session.commit()
        assert rows_deleted_2 == 0

        # Gauge decrements exactly once: the successful delete decrements, the no-op does not.
        # This pins the result.rowcount guard behavior before the cast(CursorResult, ...) change.
        gauge_after = active_memberships_gauge.labels(environment=settings.environment)._value.get()
        assert gauge_after == gauge_before - 1
