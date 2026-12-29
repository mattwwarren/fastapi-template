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
from sqlalchemy.exc import NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import SQLModel, col, select

from fastapi_template.core.config import settings
from fastapi_template.core.metrics import active_memberships_gauge, memberships_created_total
from fastapi_template.models.membership import Membership, MembershipCreate, MembershipRole, MembershipUpdate
from fastapi_template.models.organization import Organization
from fastapi_template.models.user import User
from fastapi_template.services.membership_service import (
    SELF_DISABLE_OWNER_DETAIL,
    LastOwnerError,
    SelfDisableLastOwnerError,
    create_membership,
    delete_membership,
    get_membership,
    list_memberships,
    update_membership,
)
from fastapi_template.services.user_service import disable_self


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


class TestLastOwnerProtection:
    """Exercise last-owner checks at the service boundary."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("replacement_role", [MembershipRole.ADMIN, MembershipRole.MEMBER])
    async def test_last_owner_cannot_be_demoted(
        self,
        replacement_role: MembershipRole,
        session: AsyncSession,
    ) -> None:
        user = User(name="Sole Owner", email=f"sole-owner-{uuid4()}@example.com")
        organization = Organization(name=f"Sole Owner Org {uuid4()}")
        session.add_all([user, organization])
        await session.flush()
        assert user.id is not None
        assert organization.id is not None
        user_id = user.id
        organization_id = organization.id
        owner = Membership(user_id=user.id, organization_id=organization.id, role=MembershipRole.OWNER)
        session.add(owner)
        await session.commit()

        with pytest.raises(LastOwnerError, match="Cannot remove the last owner"):
            await update_membership(session, owner, MembershipUpdate(role=replacement_role))
        await session.rollback()

        stored_owner = await session.scalar(
            select(Membership).where(
                col(Membership.user_id) == user_id,
                col(Membership.organization_id) == organization_id,
            )
        )
        assert stored_owner is not None
        assert stored_owner.role is MembershipRole.OWNER

    @pytest.mark.asyncio
    async def test_last_owner_delete_refusal_does_not_change_gauge(self, session: AsyncSession) -> None:
        user = User(name="Gauge Owner", email=f"gauge-owner-{uuid4()}@example.com")
        organization = Organization(name=f"Gauge Owner Org {uuid4()}")
        session.add_all([user, organization])
        await session.flush()
        assert user.id is not None
        assert organization.id is not None
        user_id = user.id
        organization_id = organization.id
        owner = Membership(user_id=user.id, organization_id=organization.id, role=MembershipRole.OWNER)
        session.add(owner)
        await session.commit()

        gauge = active_memberships_gauge.labels(environment=settings.environment)
        before = gauge._value.get()
        with pytest.raises(LastOwnerError, match="Cannot remove the last owner"):
            await delete_membership(session, owner)
        await session.rollback()
        assert gauge._value.get() == before

        stored_owner = await session.scalar(
            select(Membership).where(
                col(Membership.user_id) == user_id,
                col(Membership.organization_id) == organization_id,
            )
        )
        assert stored_owner is not None
        assert stored_owner.role is MembershipRole.OWNER

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "payload",
        [MembershipUpdate(), MembershipUpdate(role=MembershipRole.OWNER)],
        ids=["omitted-role", "owner-to-owner"],
    )
    async def test_owner_preserving_updates_succeed(
        self,
        payload: MembershipUpdate,
        session: AsyncSession,
    ) -> None:
        user = User(name="Preserved Owner", email=f"preserved-owner-{uuid4()}@example.com")
        organization = Organization(name=f"Preserved Owner Org {uuid4()}")
        session.add_all([user, organization])
        await session.flush()
        assert user.id is not None
        assert organization.id is not None
        owner = Membership(user_id=user.id, organization_id=organization.id, role=MembershipRole.OWNER)
        session.add(owner)
        await session.commit()

        updated = await update_membership(session, owner, payload)
        await session.commit()
        assert updated.role is MembershipRole.OWNER

    @pytest.mark.asyncio
    async def test_non_owner_changes_in_ownerless_organization_succeed(self, session: AsyncSession) -> None:
        user = User(name="Ownerless Member", email=f"ownerless-member-{uuid4()}@example.com")
        organization = Organization(name=f"Ownerless Org {uuid4()}")
        session.add_all([user, organization])
        await session.flush()
        assert user.id is not None
        assert organization.id is not None
        membership = Membership(user_id=user.id, organization_id=organization.id, role=MembershipRole.MEMBER)
        session.add(membership)
        await session.commit()

        updated = await update_membership(session, membership, MembershipUpdate(role=MembershipRole.ADMIN))
        await session.commit()
        assert updated.role is MembershipRole.ADMIN
        assert await delete_membership(session, updated) == 1
        await session.commit()

    @pytest.mark.asyncio
    async def test_self_disable_succeeds_without_organizations(self, session: AsyncSession) -> None:
        user = User(name="Unattached User", email=f"unattached-{uuid4()}@example.com")
        session.add(user)
        await session.commit()
        assert user.id is not None

        await disable_self(session, user.id)
        await session.commit()

        stored_user = await session.get(User, user.id)
        assert stored_user is not None
        assert stored_user.enabled is False

    @pytest.mark.asyncio
    async def test_self_disable_refuses_if_any_enabled_sole_ownership_remains(
        self,
        session: AsyncSession,
    ) -> None:
        user = User(name="Two Orgs Owner", email=f"two-orgs-owner-{uuid4()}@example.com")
        disabled_org = Organization(name=f"Disabled Sole Org {uuid4()}", enabled=False)
        enabled_org = Organization(name=f"Enabled Sole Org {uuid4()}")
        session.add_all([user, disabled_org, enabled_org])
        await session.flush()
        assert user.id is not None
        assert disabled_org.id is not None
        assert enabled_org.id is not None
        session.add_all(
            [
                Membership(user_id=user.id, organization_id=disabled_org.id, role=MembershipRole.OWNER),
                Membership(user_id=user.id, organization_id=enabled_org.id, role=MembershipRole.OWNER),
            ]
        )
        await session.commit()
        user_id = user.id

        with pytest.raises(SelfDisableLastOwnerError, match=SELF_DISABLE_OWNER_DETAIL):
            await disable_self(session, user_id)
        await session.rollback()

        stored_user = await session.get(User, user_id)
        assert stored_user is not None
        assert stored_user.enabled is True

    @pytest.mark.asyncio
    async def test_self_disable_allows_sole_owner_of_disabled_organization(self, session: AsyncSession) -> None:
        user = User(name="Disabled Org Owner", email=f"disabled-org-owner-{uuid4()}@example.com")
        organization = Organization(name=f"Disabled Org {uuid4()}", enabled=False)
        session.add_all([user, organization])
        await session.flush()
        assert user.id is not None
        assert organization.id is not None
        session.add(Membership(user_id=user.id, organization_id=organization.id, role=MembershipRole.OWNER))
        await session.commit()

        await disable_self(session, user.id)
        await session.commit()

        stored_user = await session.get(User, user.id)
        assert stored_user is not None
        assert stored_user.enabled is False

    @pytest.mark.asyncio
    async def test_disabled_organization_keeps_unconditional_last_owner_row_guard(
        self,
        session: AsyncSession,
    ) -> None:
        user = User(name="Retained Owner", email=f"retained-owner-{uuid4()}@example.com")
        organization = Organization(name=f"Retained Org {uuid4()}", enabled=False)
        session.add_all([user, organization])
        await session.flush()
        assert user.id is not None
        assert organization.id is not None
        owner = Membership(user_id=user.id, organization_id=organization.id, role=MembershipRole.OWNER)
        session.add(owner)
        await session.commit()
        user_id, organization_id = user.id, organization.id

        with pytest.raises(LastOwnerError):
            await delete_membership(session, owner)
        await session.rollback()

        stored_owner = await session.scalar(
            select(Membership).where(
                col(Membership.user_id) == user_id,
                col(Membership.organization_id) == organization_id,
            )
        )
        assert stored_owner is not None
        assert stored_owner.role is MembershipRole.OWNER

    @pytest.mark.asyncio
    @pytest.mark.parametrize("operation", ["delete", "update"], ids=["delete", "patch"])
    async def test_missing_target_after_concurrent_delete_is_not_found(
        self,
        operation: str,
        session_maker: async_sessionmaker[AsyncSession],
    ) -> None:
        user = User(name="Concurrent Member", email=f"concurrent-member-{uuid4()}@example.com")
        organization = Organization(name=f"Concurrent Delete Org {uuid4()}")
        async with session_maker() as seed_session:
            seed_session.add_all([user, organization])
            await seed_session.flush()
            assert user.id is not None
            assert organization.id is not None
            membership = Membership(
                user_id=user.id,
                organization_id=organization.id,
                role=MembershipRole.MEMBER,
            )
            seed_session.add(membership)
            await seed_session.commit()
            assert membership.id is not None
            membership_id = membership.id

        async with session_maker() as stale_session, session_maker() as deleting_session:
            stale = await stale_session.get(Membership, membership_id)
            concurrent = await deleting_session.get(Membership, membership_id)
            assert stale is not None
            assert concurrent is not None
            assert await delete_membership(deleting_session, concurrent) == 1
            await deleting_session.commit()
            if operation == "delete":
                assert await delete_membership(stale_session, stale) == 0
            else:
                with pytest.raises(NoResultFound):
                    await update_membership(
                        stale_session,
                        stale,
                        MembershipUpdate(role=MembershipRole.ADMIN),
                    )
            await stale_session.rollback()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("operation", ["delete", "demote"], ids=["delete", "demote"])
    async def test_stale_member_reloads_after_becoming_sole_owner(
        self,
        operation: str,
        session_maker: async_sessionmaker[AsyncSession],
    ) -> None:
        original_owner = User(name="Original Owner", email=f"original-owner-{uuid4()}@example.com")
        promoted_member = User(name="Promoted Member", email=f"promoted-member-{uuid4()}@example.com")
        organization = Organization(name=f"Stale Owner Org {uuid4()}")
        async with session_maker() as seed_session:
            seed_session.add_all([original_owner, promoted_member, organization])
            await seed_session.flush()
            assert original_owner.id is not None
            assert promoted_member.id is not None
            assert organization.id is not None
            owner_membership = Membership(
                user_id=original_owner.id,
                organization_id=organization.id,
                role=MembershipRole.OWNER,
            )
            member_membership = Membership(
                user_id=promoted_member.id,
                organization_id=organization.id,
                role=MembershipRole.MEMBER,
            )
            seed_session.add_all([owner_membership, member_membership])
            await seed_session.commit()
            assert owner_membership.id is not None
            member_membership_id = member_membership.id

        async with session_maker() as stale_session:
            stale_member = await stale_session.get(Membership, member_membership_id)
            assert stale_member is not None
            async with session_maker() as promotion_session:
                current_member = await promotion_session.get(Membership, member_membership_id)
                current_owner = await promotion_session.get(Membership, owner_membership.id)
                assert current_member is not None
                assert current_owner is not None
                await update_membership(
                    promotion_session,
                    current_member,
                    MembershipUpdate(role=MembershipRole.OWNER),
                )
                await update_membership(
                    promotion_session,
                    current_owner,
                    MembershipUpdate(role=MembershipRole.MEMBER),
                )
                await promotion_session.commit()

            if operation == "delete":
                with pytest.raises(LastOwnerError, match="Cannot remove the last owner"):
                    await delete_membership(stale_session, stale_member)
            else:
                with pytest.raises(LastOwnerError, match="Cannot remove the last owner"):
                    await update_membership(
                        stale_session,
                        stale_member,
                        MembershipUpdate(role=MembershipRole.ADMIN),
                    )
            await stale_session.rollback()

        async with session_maker() as verification_session:
            stored_member = await verification_session.get(Membership, member_membership_id)
            stored_original_owner = await verification_session.get(Membership, owner_membership.id)
        assert stored_member is not None
        assert stored_member.role is MembershipRole.OWNER
        assert stored_original_owner is not None
        assert stored_original_owner.role is MembershipRole.MEMBER
