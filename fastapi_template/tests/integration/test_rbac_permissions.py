"""Comprehensive Role-Based Access Control (RBAC) tests.

Tests verify that role-based permissions prevent unauthorized actions within
organizations. These tests ensure:

1. OWNER can perform all operations (delete org, change roles, manage members)
2. ADMIN can manage members and settings but not delete org or change roles
3. MEMBER can only use resources, not manage them
4. Role hierarchy is enforced (OWNER > ADMIN > MEMBER)
5. Users cannot escalate their own roles
"""

import logging
from dataclasses import dataclass
from http import HTTPStatus
from uuid import UUID

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import col

from fastapi_template.models.activity_log import ActivityAction, ActivityLog
from fastapi_template.models.membership import Membership, MembershipRole, MembershipUpdate
from fastapi_template.models.organization import Organization
from fastapi_template.models.user import User
from fastapi_template.tests.conftest import SeedUser, snapshot_tenant_state

# Test constants
NONEXISTENT_UUID = "ffffffff-ffff-ffff-ffff-ffffffffffff"
LAST_OWNER_DETAIL = "Cannot remove the last owner of an organization. Assign another owner first."


@pytest.fixture
async def org_b_with_owner_and_peer(
    org_b_with_user_b: tuple[Organization, User],
    seed_user: SeedUser,
    session: AsyncSession,
) -> tuple[Organization, User, User]:
    """Use existing B peer fixture and explicitly add a distinct B owner."""
    organization, peer = org_b_with_user_b
    assert organization.id is not None
    owner_data = await seed_user("B Owner", "b-owner@example.com")
    owner_id = UUID(owner_data["id"])
    owner = await session.get(User, owner_id)
    assert owner is not None
    session.add(Membership(user_id=owner_id, organization_id=organization.id, role=MembershipRole.OWNER))
    await session.commit()
    return organization, owner, peer


@dataclass
class CrossOrgWriteContext:
    client: AsyncClient
    session: AsyncSession
    session_maker: async_sessionmaker[AsyncSession]
    organization_a: Organization
    owner_a: User
    admin_a: User
    organization_b: Organization
    owner_b: User
    peer_b: User


@pytest.fixture
def cross_org_write_context(
    client: AsyncClient,
    session: AsyncSession,
    session_maker: async_sessionmaker[AsyncSession],
    org_with_owner_admin_member: tuple[Organization, User, User, User],
    org_b_with_owner_and_peer: tuple[Organization, User, User],
) -> CrossOrgWriteContext:
    organization_a, owner_a, admin_a, _member_a = org_with_owner_admin_member
    organization_b, owner_b, peer_b = org_b_with_owner_and_peer
    return CrossOrgWriteContext(
        client=client,
        session=session,
        session_maker=session_maker,
        organization_a=organization_a,
        owner_a=owner_a,
        admin_a=admin_a,
        organization_b=organization_b,
        owner_b=owner_b,
        peer_b=peer_b,
    )


@pytest.fixture
async def org_with_owner_admin_member(
    session: AsyncSession,
) -> tuple[Organization, User, User, User]:
    """Organization with OWNER, ADMIN, and MEMBER roles.

    Returns:
        Tuple of (org, owner_user, admin_user, member_user)
    """
    # Create organization
    org = Organization(name="Test Organization")
    session.add(org)
    await session.flush()

    # Create users
    owner_user = User(name="Owner User", email="owner@example.com")
    admin_user = User(name="Admin User", email="admin@example.com")
    member_user = User(name="Member User", email="member@example.com")
    session.add(owner_user)
    session.add(admin_user)
    session.add(member_user)
    await session.flush()

    # Create memberships with roles
    assert owner_user.id is not None
    assert org.id is not None
    owner_membership = Membership(
        user_id=owner_user.id,
        organization_id=org.id,
        role=MembershipRole.OWNER,
    )
    assert admin_user.id is not None
    admin_membership = Membership(
        user_id=admin_user.id,
        organization_id=org.id,
        role=MembershipRole.ADMIN,
    )
    assert member_user.id is not None
    member_membership = Membership(
        user_id=member_user.id,
        organization_id=org.id,
        role=MembershipRole.MEMBER,
    )
    session.add(owner_membership)
    session.add(admin_membership)
    session.add(member_membership)

    await session.commit()
    return org, owner_user, admin_user, member_user


@pytest.mark.asyncio
async def test_organization_reads_include_callers_own_role_and_audit_detail_reads(
    client: AsyncClient,
    session_maker: async_sessionmaker[AsyncSession],
    org_with_owner_admin_member: tuple[Organization, User, User, User],
) -> None:
    organization, owner, admin, member = org_with_owner_admin_member
    assert organization.id is not None
    callers = (
        (owner, MembershipRole.OWNER),
        (admin, MembershipRole.ADMIN),
        (member, MembershipRole.MEMBER),
    )

    for caller, expected_role in callers:
        headers = {"X-Test-User-ID": str(caller.id), "X-Test-Org-ID": str(organization.id)}
        listed = await client.get("/organizations", headers=headers)
        assert listed.status_code == HTTPStatus.OK, listed.text
        item = next(row for row in listed.json()["items"] if row["id"] == str(organization.id))
        assert item["caller_role"] == expected_role.value

        detail = await client.get(f"/organizations/{organization.id}", headers=headers)
        assert detail.status_code == HTTPStatus.OK, detail.text
        assert detail.json()["caller_role"] == expected_role.value

    async with session_maker() as verification_session:
        read_logs = list(
            (
                await verification_session.scalars(
                    select(ActivityLog).where(
                        col(ActivityLog.resource_id) == organization.id,
                        col(ActivityLog.resource_type) == "organization",
                        col(ActivityLog.action) == ActivityAction.READ,
                    )
                )
            ).all()
        )
    assert len(read_logs) == len(callers)
    assert all(log.resource_id == organization.id for log in read_logs)


class TestOrganizationDeletePermissions:
    """Test that only OWNER can delete organizations."""

    @pytest.mark.asyncio
    async def test_owner_can_delete_organization(
        self,
        client: AsyncClient,
        org_with_owner_admin_member: tuple[Organization, User, User, User],
    ) -> None:
        """OWNER can delete organization."""
        org, owner_user, _admin_user, _member_user = org_with_owner_admin_member

        # Owner attempts to delete org
        response = await client.delete(
            f"/organizations/{org.id}",
            headers={
                "X-Test-User-ID": str(owner_user.id),
                "X-Test-Org-ID": str(org.id),
            },
        )
        assert response.status_code == HTTPStatus.NO_CONTENT

    @pytest.mark.asyncio
    async def test_admin_cannot_delete_organization(
        self,
        client: AsyncClient,
        org_with_owner_admin_member: tuple[Organization, User, User, User],
    ) -> None:
        """ADMIN cannot delete organization (403 Forbidden)."""
        org, _owner_user, admin_user, _member_user = org_with_owner_admin_member

        # Admin attempts to delete org
        response = await client.delete(
            f"/organizations/{org.id}",
            headers={
                "X-Test-User-ID": str(admin_user.id),
                "X-Test-Org-ID": str(org.id),
            },
        )
        assert response.status_code == HTTPStatus.FORBIDDEN
        assert "Insufficient permissions" in response.json()["detail"]

    @pytest.mark.asyncio
    async def test_member_cannot_delete_organization(
        self,
        client: AsyncClient,
        org_with_owner_admin_member: tuple[Organization, User, User, User],
    ) -> None:
        """MEMBER cannot delete organization (403 Forbidden)."""
        org, _owner_user, _admin_user, member_user = org_with_owner_admin_member

        # Member attempts to delete org
        response = await client.delete(
            f"/organizations/{org.id}",
            headers={
                "X-Test-User-ID": str(member_user.id),
                "X-Test-Org-ID": str(org.id),
            },
        )
        assert response.status_code == HTTPStatus.FORBIDDEN
        assert "Insufficient permissions" in response.json()["detail"]


class TestOrganizationUpdatePermissions:
    """Test that ADMIN and OWNER can update organizations."""

    @pytest.mark.asyncio
    async def test_owner_can_update_organization(
        self,
        client: AsyncClient,
        org_with_owner_admin_member: tuple[Organization, User, User, User],
    ) -> None:
        """OWNER can update organization settings."""
        org, owner_user, _admin_user, _member_user = org_with_owner_admin_member

        response = await client.patch(
            f"/organizations/{org.id}",
            json={"name": "Updated by Owner"},
            headers={
                "X-Test-User-ID": str(owner_user.id),
                "X-Test-Org-ID": str(org.id),
            },
        )
        assert response.status_code == HTTPStatus.OK
        assert response.json()["name"] == "Updated by Owner"
        assert response.json()["caller_role"] == MembershipRole.OWNER.value

    @pytest.mark.asyncio
    async def test_admin_can_update_organization(
        self,
        client: AsyncClient,
        org_with_owner_admin_member: tuple[Organization, User, User, User],
    ) -> None:
        """ADMIN can update organization settings."""
        org, _owner_user, admin_user, _member_user = org_with_owner_admin_member

        response = await client.patch(
            f"/organizations/{org.id}",
            json={"name": "Updated by Admin"},
            headers={
                "X-Test-User-ID": str(admin_user.id),
                "X-Test-Org-ID": str(org.id),
            },
        )
        assert response.status_code == HTTPStatus.OK
        assert response.json()["name"] == "Updated by Admin"
        assert response.json()["caller_role"] == MembershipRole.ADMIN.value

    @pytest.mark.asyncio
    async def test_member_cannot_update_organization(
        self,
        client: AsyncClient,
        org_with_owner_admin_member: tuple[Organization, User, User, User],
    ) -> None:
        """MEMBER cannot update organization settings (403 Forbidden)."""
        org, _owner_user, _admin_user, member_user = org_with_owner_admin_member

        response = await client.patch(
            f"/organizations/{org.id}",
            json={"name": "Updated by Member"},
            headers={
                "X-Test-User-ID": str(member_user.id),
                "X-Test-Org-ID": str(org.id),
            },
        )
        assert response.status_code == HTTPStatus.FORBIDDEN
        assert "Insufficient permissions" in response.json()["detail"]


class TestMembershipAddPermissions:
    """Test that ADMIN and OWNER can add members."""

    @pytest.mark.asyncio
    async def test_owner_can_add_member(
        self,
        client: AsyncClient,
        session: AsyncSession,
        org_with_owner_admin_member: tuple[Organization, User, User, User],
    ) -> None:
        """OWNER can add new members."""
        org, owner_user, _admin_user, _member_user = org_with_owner_admin_member

        # Create new user to add
        new_user = User(name="New User", email="new@example.com")
        session.add(new_user)
        await session.commit()

        response = await client.post(
            "/memberships",
            json={
                "user_id": str(new_user.id),
                "organization_id": str(org.id),
                "role": "member",
            },
            headers={
                "X-Test-User-ID": str(owner_user.id),
                "X-Test-Org-ID": str(org.id),
            },
        )
        assert response.status_code == HTTPStatus.CREATED
        assert response.json()["role"] == "member"

    @pytest.mark.asyncio
    async def test_admin_can_add_member(
        self,
        client: AsyncClient,
        session: AsyncSession,
        org_with_owner_admin_member: tuple[Organization, User, User, User],
    ) -> None:
        """ADMIN can add new members."""
        org, _owner_user, admin_user, _member_user = org_with_owner_admin_member

        # Create new user to add
        new_user = User(name="New User 2", email="new2@example.com")
        session.add(new_user)
        await session.commit()

        response = await client.post(
            "/memberships",
            json={
                "user_id": str(new_user.id),
                "organization_id": str(org.id),
                "role": "member",
            },
            headers={
                "X-Test-User-ID": str(admin_user.id),
                "X-Test-Org-ID": str(org.id),
            },
        )
        assert response.status_code == HTTPStatus.CREATED
        assert response.json()["role"] == "member"

    @pytest.mark.asyncio
    async def test_member_cannot_add_member(
        self,
        client: AsyncClient,
        session: AsyncSession,
        org_with_owner_admin_member: tuple[Organization, User, User, User],
    ) -> None:
        """MEMBER cannot add new members (403 Forbidden)."""
        org, _owner_user, _admin_user, member_user = org_with_owner_admin_member

        # Create new user to add
        new_user = User(name="New User 3", email="new3@example.com")
        session.add(new_user)
        await session.commit()

        response = await client.post(
            "/memberships",
            json={
                "user_id": str(new_user.id),
                "organization_id": str(org.id),
                "role": "member",
            },
            headers={
                "X-Test-User-ID": str(member_user.id),
                "X-Test-Org-ID": str(org.id),
            },
        )
        assert response.status_code == HTTPStatus.FORBIDDEN
        assert "Insufficient permissions" in response.json()["detail"]


class TestMembershipRemovePermissions:
    """Test that ADMIN and OWNER can remove members."""

    @pytest.mark.asyncio
    async def test_owner_can_remove_member(
        self,
        client: AsyncClient,
        session: AsyncSession,
        org_with_owner_admin_member: tuple[Organization, User, User, User],
    ) -> None:
        """OWNER can remove members."""
        org, owner_user, _admin_user, member_user = org_with_owner_admin_member

        # Get member's membership ID

        stmt = select(Membership).where(
            col(Membership.user_id) == member_user.id,
            col(Membership.organization_id) == org.id,
        )
        result = await session.execute(stmt)
        membership = result.scalar_one()

        response = await client.delete(
            f"/memberships/{membership.id}",
            headers={
                "X-Test-User-ID": str(owner_user.id),
                "X-Test-Org-ID": str(org.id),
            },
        )
        assert response.status_code == HTTPStatus.NO_CONTENT

    @pytest.mark.asyncio
    async def test_admin_can_remove_member(
        self,
        client: AsyncClient,
        session: AsyncSession,
        org_with_owner_admin_member: tuple[Organization, User, User, User],
    ) -> None:
        """ADMIN can remove members."""
        org, _owner_user, admin_user, member_user = org_with_owner_admin_member

        # Get member's membership ID

        stmt = select(Membership).where(
            col(Membership.user_id) == member_user.id,
            col(Membership.organization_id) == org.id,
        )
        result = await session.execute(stmt)
        membership = result.scalar_one()

        response = await client.delete(
            f"/memberships/{membership.id}",
            headers={
                "X-Test-User-ID": str(admin_user.id),
                "X-Test-Org-ID": str(org.id),
            },
        )
        assert response.status_code == HTTPStatus.NO_CONTENT

    @pytest.mark.asyncio
    async def test_member_cannot_remove_member(
        self,
        client: AsyncClient,
        session: AsyncSession,
        org_with_owner_admin_member: tuple[Organization, User, User, User],
    ) -> None:
        """MEMBER cannot remove members (403 Forbidden)."""
        org, owner_user, _admin_user, member_user = org_with_owner_admin_member

        # Get owner's membership ID

        stmt = select(Membership).where(
            col(Membership.user_id) == owner_user.id,
            col(Membership.organization_id) == org.id,
        )
        result = await session.execute(stmt)
        membership = result.scalar_one()

        response = await client.delete(
            f"/memberships/{membership.id}",
            headers={
                "X-Test-User-ID": str(member_user.id),
                "X-Test-Org-ID": str(org.id),
            },
        )
        assert response.status_code == HTTPStatus.FORBIDDEN
        assert "Insufficient permissions" in response.json()["detail"]

    @pytest.mark.parametrize("requester", ["owner", "admin"])
    @pytest.mark.asyncio
    async def test_cannot_remove_last_owner(
        self,
        requester: str,
        client: AsyncClient,
        session: AsyncSession,
        session_maker: async_sessionmaker[AsyncSession],
        org_with_owner_admin_member: tuple[Organization, User, User, User],
    ) -> None:
        """Owner removal conflicts for both self-removal and an admin request."""
        org, owner_user, admin_user, _member_user = org_with_owner_admin_member
        assert org.id is not None
        assert owner_user.id is not None
        assert admin_user.id is not None

        unrelated_owner = User(name="Unrelated Owner", email="unrelated-owner@example.com")
        unrelated_org = Organization(name="Unrelated Owner Organization")
        session.add_all([unrelated_owner, unrelated_org])
        await session.flush()
        assert unrelated_owner.id is not None
        assert unrelated_org.id is not None
        session.add(
            Membership(
                user_id=unrelated_owner.id,
                organization_id=unrelated_org.id,
                role=MembershipRole.OWNER,
            )
        )
        target_membership = await session.scalar(
            select(Membership).where(
                col(Membership.user_id) == owner_user.id,
                col(Membership.organization_id) == org.id,
            )
        )
        assert target_membership is not None
        assert target_membership.id is not None
        await session.commit()

        actor = owner_user if requester == "owner" else admin_user
        response = await client.delete(
            f"/memberships/{target_membership.id}",
            headers={
                "X-Test-User-ID": str(actor.id),
                "X-Test-Org-ID": str(org.id),
            },
        )

        assert response.status_code == HTTPStatus.CONFLICT
        assert response.json() == {"detail": LAST_OWNER_DETAIL}
        async with session_maker() as verification_session:
            stored = await verification_session.get(Membership, target_membership.id)
            delete_activities = list(
                (
                    await verification_session.scalars(
                        select(ActivityLog).where(
                            col(ActivityLog.resource_type) == "membership",
                            col(ActivityLog.resource_id) == target_membership.id,
                            col(ActivityLog.action) == ActivityAction.DELETE,
                        )
                    )
                ).all()
            )
        assert stored is not None
        assert stored.role is MembershipRole.OWNER
        assert delete_activities == []

    @pytest.mark.asyncio
    async def test_owner_can_leave_after_another_owner_is_added(
        self,
        client: AsyncClient,
        session: AsyncSession,
        org_with_owner_admin_member: tuple[Organization, User, User, User],
    ) -> None:
        """A voluntary owner departure succeeds after another owner is assigned."""
        org, owner_user, _admin_user, member_user = org_with_owner_admin_member
        assert org.id is not None
        assert owner_user.id is not None
        assert member_user.id is not None
        member_membership = await session.scalar(
            select(Membership).where(
                col(Membership.user_id) == member_user.id,
                col(Membership.organization_id) == org.id,
            )
        )
        owner_membership = await session.scalar(
            select(Membership).where(
                col(Membership.user_id) == owner_user.id,
                col(Membership.organization_id) == org.id,
            )
        )
        assert member_membership is not None
        assert member_membership.id is not None
        assert owner_membership is not None
        assert owner_membership.id is not None

        promoted = await client.patch(
            f"/memberships/{member_membership.id}",
            json={"role": MembershipRole.OWNER.value},
            headers={
                "X-Test-User-ID": str(owner_user.id),
                "X-Test-Org-ID": str(org.id),
            },
        )
        assert promoted.status_code == HTTPStatus.OK
        departure = await client.delete(
            f"/memberships/{owner_membership.id}",
            headers={
                "X-Test-User-ID": str(owner_user.id),
                "X-Test-Org-ID": str(org.id),
            },
        )
        assert departure.status_code == HTTPStatus.NO_CONTENT

    @pytest.mark.asyncio
    async def test_owner_can_demote_another_owner_when_one_remains(
        self,
        client: AsyncClient,
        session: AsyncSession,
        org_with_owner_admin_member: tuple[Organization, User, User, User],
    ) -> None:
        """An owner can demote a peer while another owner remains."""
        org, owner_user, _admin_user, member_user = org_with_owner_admin_member
        assert org.id is not None
        assert owner_user.id is not None
        assert member_user.id is not None
        member_membership = await session.scalar(
            select(Membership).where(
                col(Membership.user_id) == member_user.id,
                col(Membership.organization_id) == org.id,
            )
        )
        owner_membership = await session.scalar(
            select(Membership).where(
                col(Membership.user_id) == owner_user.id,
                col(Membership.organization_id) == org.id,
            )
        )
        assert member_membership is not None
        assert member_membership.id is not None
        assert owner_membership is not None
        assert owner_membership.id is not None

        promoted = await client.patch(
            f"/memberships/{member_membership.id}",
            json={"role": MembershipRole.OWNER.value},
            headers={
                "X-Test-User-ID": str(owner_user.id),
                "X-Test-Org-ID": str(org.id),
            },
        )
        assert promoted.status_code == HTTPStatus.OK
        demoted = await client.patch(
            f"/memberships/{owner_membership.id}",
            json={"role": MembershipRole.ADMIN.value},
            headers={
                "X-Test-User-ID": str(member_user.id),
                "X-Test-Org-ID": str(org.id),
            },
        )
        assert demoted.status_code == HTTPStatus.OK
        assert demoted.json()["role"] == MembershipRole.ADMIN.value


class TestRoleChangePermissions:
    """Test that only OWNER can change roles."""

    @pytest.mark.asyncio
    async def test_owner_can_change_member_role_to_admin(
        self,
        client: AsyncClient,
        session: AsyncSession,
        org_with_owner_admin_member: tuple[Organization, User, User, User],
    ) -> None:
        """OWNER can promote MEMBER to ADMIN."""
        org, owner_user, _admin_user, member_user = org_with_owner_admin_member

        # Get member's membership ID

        stmt = select(Membership).where(
            col(Membership.user_id) == member_user.id,
            col(Membership.organization_id) == org.id,
        )
        result = await session.execute(stmt)
        membership = result.scalar_one()

        response = await client.patch(
            f"/memberships/{membership.id}",
            json={"role": "admin"},
            headers={
                "X-Test-User-ID": str(owner_user.id),
                "X-Test-Org-ID": str(org.id),
            },
        )
        assert response.status_code == HTTPStatus.OK
        assert response.json()["role"] == "admin"

    @pytest.mark.asyncio
    async def test_owner_can_change_admin_role_to_member(
        self,
        client: AsyncClient,
        session: AsyncSession,
        org_with_owner_admin_member: tuple[Organization, User, User, User],
    ) -> None:
        """OWNER can demote ADMIN to MEMBER."""
        org, owner_user, admin_user, _member_user = org_with_owner_admin_member

        # Get admin's membership ID

        stmt = select(Membership).where(
            col(Membership.user_id) == admin_user.id,
            col(Membership.organization_id) == org.id,
        )
        result = await session.execute(stmt)
        membership = result.scalar_one()

        response = await client.patch(
            f"/memberships/{membership.id}",
            json={"role": "member"},
            headers={
                "X-Test-User-ID": str(owner_user.id),
                "X-Test-Org-ID": str(org.id),
            },
        )
        assert response.status_code == HTTPStatus.OK
        assert response.json()["role"] == "member"

    @pytest.mark.asyncio
    async def test_admin_cannot_change_member_role(
        self,
        client: AsyncClient,
        session: AsyncSession,
        org_with_owner_admin_member: tuple[Organization, User, User, User],
    ) -> None:
        """ADMIN cannot change member roles (403 Forbidden)."""
        org, _owner_user, admin_user, member_user = org_with_owner_admin_member

        # Get member's membership ID

        stmt = select(Membership).where(
            col(Membership.user_id) == member_user.id,
            col(Membership.organization_id) == org.id,
        )
        result = await session.execute(stmt)
        membership = result.scalar_one()

        response = await client.patch(
            f"/memberships/{membership.id}",
            json={"role": "admin"},
            headers={
                "X-Test-User-ID": str(admin_user.id),
                "X-Test-Org-ID": str(org.id),
            },
        )
        assert response.status_code == HTTPStatus.FORBIDDEN
        assert "Insufficient permissions" in response.json()["detail"]

    @pytest.mark.asyncio
    async def test_member_cannot_change_role(
        self,
        client: AsyncClient,
        session: AsyncSession,
        org_with_owner_admin_member: tuple[Organization, User, User, User],
    ) -> None:
        """MEMBER cannot change roles (403 Forbidden)."""
        org, owner_user, _admin_user, member_user = org_with_owner_admin_member

        # Get owner's membership ID

        stmt = select(Membership).where(
            col(Membership.user_id) == owner_user.id,
            col(Membership.organization_id) == org.id,
        )
        result = await session.execute(stmt)
        membership = result.scalar_one()

        response = await client.patch(
            f"/memberships/{membership.id}",
            json={"role": "member"},
            headers={
                "X-Test-User-ID": str(member_user.id),
                "X-Test-Org-ID": str(org.id),
            },
        )
        assert response.status_code == HTTPStatus.FORBIDDEN
        assert "Insufficient permissions" in response.json()["detail"]

    @pytest.mark.asyncio
    async def test_missing_target_after_lock_returns_404(
        self,
        client: AsyncClient,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        org_with_owner_admin_member: tuple[Organization, User, User, User],
    ) -> None:
        org, owner_user, _admin_user, member_user = org_with_owner_admin_member
        assert org.id is not None
        assert owner_user.id is not None
        assert member_user.id is not None
        membership = await session.scalar(
            select(Membership).where(
                col(Membership.user_id) == member_user.id,
                col(Membership.organization_id) == org.id,
            )
        )
        assert membership is not None
        assert membership.id is not None

        async def missing_target(
            _session: AsyncSession,
            _membership: Membership,
            _payload: MembershipUpdate,
        ) -> Membership:
            raise NoResultFound

        monkeypatch.setattr("fastapi_template.api.memberships.update_membership", missing_target)
        response = await client.patch(
            f"/memberships/{membership.id}",
            json={"role": MembershipRole.ADMIN.value},
            headers={"X-Test-User-ID": str(owner_user.id), "X-Test-Org-ID": str(org.id)},
        )

        assert response.status_code == HTTPStatus.NOT_FOUND


class TestRoleHierarchy:
    """Test role hierarchy is enforced (OWNER > ADMIN > MEMBER)."""

    @pytest.mark.asyncio
    async def test_owner_has_admin_permissions(
        self,
        client: AsyncClient,
        org_with_owner_admin_member: tuple[Organization, User, User, User],
    ) -> None:
        """OWNER can perform ADMIN operations (hierarchy test)."""
        org, owner_user, _admin_user, _member_user = org_with_owner_admin_member

        # OWNER updates org (ADMIN permission)
        response = await client.patch(
            f"/organizations/{org.id}",
            json={"name": "Owner Acting as Admin"},
            headers={
                "X-Test-User-ID": str(owner_user.id),
                "X-Test-Org-ID": str(org.id),
            },
        )
        assert response.status_code == HTTPStatus.OK

    @pytest.mark.asyncio
    async def test_owner_has_member_permissions(
        self,
        client: AsyncClient,
        org_with_owner_admin_member: tuple[Organization, User, User, User],
    ) -> None:
        """OWNER can perform MEMBER operations (hierarchy test)."""
        org, owner_user, _admin_user, _member_user = org_with_owner_admin_member

        # OWNER reads org (MEMBER permission - everyone can read)
        response = await client.get(
            f"/organizations/{org.id}",
            headers={
                "X-Test-User-ID": str(owner_user.id),
                "X-Test-Org-ID": str(org.id),
            },
        )
        assert response.status_code == HTTPStatus.OK

    @pytest.mark.asyncio
    async def test_admin_has_member_permissions(
        self,
        client: AsyncClient,
        org_with_owner_admin_member: tuple[Organization, User, User, User],
    ) -> None:
        """ADMIN can perform MEMBER operations (hierarchy test)."""
        org, _owner_user, admin_user, _member_user = org_with_owner_admin_member

        # ADMIN reads org (MEMBER permission - everyone can read)
        response = await client.get(
            f"/organizations/{org.id}",
            headers={
                "X-Test-User-ID": str(admin_user.id),
                "X-Test-Org-ID": str(org.id),
            },
        )
        assert response.status_code == HTTPStatus.OK


class TestDataMigrationRoleAssignment:
    """Test that first member gets OWNER role during migration."""

    @pytest.mark.asyncio
    async def test_new_org_first_member_is_owner(
        self,
        client: AsyncClient,
        seed_user: SeedUser,
    ) -> None:
        """First member added to new organization should get OWNER role.

        Note: The default_auth_user_in_org fixture already creates the default
        test user with ID 00000000-0000-0000-0000-000000000001. This test uses
        that existing user as the authenticated user.

        POST /organizations auto-creates OWNER membership for the current user.
        This test verifies that we can then add additional members as OWNER.
        """
        # The default test user already exists from the fixture
        default_test_user_id = "00000000-0000-0000-0000-000000000001"

        # Create organization (auto-creates OWNER membership for default test user)
        org_response = await client.post(
            "/organizations",
            json={"name": "New Org"},
        )
        assert org_response.status_code == HTTPStatus.CREATED, org_response.text
        assert org_response.json()["caller_role"] == MembershipRole.OWNER.value
        org_id = org_response.json()["id"]

        # Create a new user to add as first explicit member
        user_id = (await seed_user("First User", "first@example.com"))["id"]

        # Add first member with default test user as the authenticated user (who owns the org)
        membership_response = await client.post(
            "/memberships",
            json={
                "user_id": user_id,
                "organization_id": org_id,
                "role": "owner",
            },
            headers={
                "X-Test-User-ID": default_test_user_id,
                "X-Test-Org-ID": org_id,
            },
        )
        assert membership_response.status_code == HTTPStatus.CREATED

        # Verify role
        membership_data = membership_response.json()
        assert membership_data["role"] == "owner"

    @pytest.mark.asyncio
    async def test_subsequent_members_are_member_by_default(
        self,
        client: AsyncClient,
        session: AsyncSession,
        org_with_owner_admin_member: tuple[Organization, User, User, User],
    ) -> None:
        """Subsequent members default to MEMBER role."""
        org, owner_user, _admin_user, _member_user = org_with_owner_admin_member

        # Create new user
        new_user = User(name="Fourth User", email="fourth@example.com")
        session.add(new_user)
        await session.commit()

        # Add new member without specifying role
        response = await client.post(
            "/memberships",
            json={
                "user_id": str(new_user.id),
                "organization_id": str(org.id),
            },
            headers={
                "X-Test-User-ID": str(owner_user.id),
                "X-Test-Org-ID": str(org.id),
            },
        )
        assert response.status_code == HTTPStatus.CREATED

        # Verify default role is MEMBER
        membership_data = response.json()
        assert membership_data["role"] == "member"


@pytest.mark.parametrize("actor_role_in_b", ["none", "member", "owner"])
@pytest.mark.parametrize(
    ("operation", "expected_status"),
    [
        ("organization-patch", HTTPStatus.NOT_FOUND),
        ("organization-delete", HTTPStatus.NOT_FOUND),
        ("membership-patch", HTTPStatus.NOT_FOUND),
        ("membership-delete", HTTPStatus.NOT_FOUND),
    ],
)
@pytest.mark.asyncio
async def test_privileged_path_writes_require_selecting_the_target_organization(
    operation: str,
    expected_status: HTTPStatus,
    actor_role_in_b: str,
    cross_org_write_context: CrossOrgWriteContext,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """B membership cannot lend its role to writes while caller selects A.

    org_b_with_user_b (backed by tenant_factory) supplies B and its peer. A
    separate seeded user is B's owner; the A actor's B role is explicit below.
    """
    organization_a = cross_org_write_context.organization_a
    owner_a = cross_org_write_context.owner_a
    admin_a = cross_org_write_context.admin_a
    organization_b = cross_org_write_context.organization_b
    peer_b = cross_org_write_context.peer_b
    actor = admin_a if operation in {"organization-patch", "membership-delete"} else owner_a
    assert organization_a.id is not None
    assert organization_b.id is not None
    assert actor.id is not None
    assert peer_b.id is not None

    if actor_role_in_b != "none":
        cross_org_write_context.session.add(
            Membership(
                user_id=actor.id,
                organization_id=organization_b.id,
                role=MembershipRole(actor_role_in_b),
            )
        )
        await cross_org_write_context.session.commit()

    peer_membership = await cross_org_write_context.session.scalar(
        select(Membership).where(
            col(Membership.user_id) == peer_b.id,
            col(Membership.organization_id) == organization_b.id,
        )
    )
    assert peer_membership is not None
    assert peer_membership.id is not None
    headers = {"X-Test-User-ID": str(actor.id), "X-Test-Org-ID": str(organization_a.id)}
    before = await snapshot_tenant_state(cross_org_write_context.session_maker)
    caplog.set_level(logging.DEBUG)
    caplog.clear()

    if operation == "organization-patch":
        response = await cross_org_write_context.client.patch(
            f"/organizations/{organization_b.id}",
            json={"name": "Must remain unchanged"},
            headers=headers,
        )
    elif operation == "organization-delete":
        response = await cross_org_write_context.client.delete(f"/organizations/{organization_b.id}", headers=headers)
    elif operation == "membership-patch":
        response = await cross_org_write_context.client.patch(
            f"/memberships/{peer_membership.id}",
            json={"role": MembershipRole.ADMIN.value},
            headers=headers,
        )
    else:
        response = await cross_org_write_context.client.delete(f"/memberships/{peer_membership.id}", headers=headers)

    assert response.status_code == expected_status, response.text
    assert await snapshot_tenant_state(cross_org_write_context.session_maker) == before
    assert not any(
        record.message == "access_refused" and record.__dict__.get("auth_source") == "trusted_headers"
        for record in caplog.records
    )


@pytest.mark.parametrize("actor_role_in_b", ["none", "member", "owner"])
@pytest.mark.parametrize("payload_role", [None, "member", "admin", "owner"])
@pytest.mark.asyncio
async def test_membership_creation_requires_selecting_the_target_organization(
    actor_role_in_b: str,
    payload_role: str | None,
    cross_org_write_context: CrossOrgWriteContext,
    seed_user: SeedUser,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Reject omitted and explicit membership roles before looking up targets."""
    organization_a = cross_org_write_context.organization_a
    admin_a = cross_org_write_context.admin_a
    organization_b = cross_org_write_context.organization_b
    assert organization_a.id is not None
    assert organization_b.id is not None
    assert admin_a.id is not None
    if actor_role_in_b != "none":
        cross_org_write_context.session.add(
            Membership(
                user_id=admin_a.id,
                organization_id=organization_b.id,
                role=MembershipRole(actor_role_in_b),
            )
        )
        await cross_org_write_context.session.commit()

    unassociated_user = await seed_user("Unassociated Member", "unassociated@example.com")
    payload: dict[str, str] = {
        "user_id": unassociated_user["id"],
        "organization_id": str(organization_b.id),
    }
    if payload_role is not None:
        payload["role"] = payload_role
    before = await snapshot_tenant_state(cross_org_write_context.session_maker)
    caplog.set_level(logging.DEBUG)
    caplog.clear()

    response = await cross_org_write_context.client.post(
        "/memberships",
        json=payload,
        headers={"X-Test-User-ID": str(admin_a.id), "X-Test-Org-ID": str(organization_a.id)},
    )

    assert response.status_code == HTTPStatus.FORBIDDEN, response.text
    assert await snapshot_tenant_state(cross_org_write_context.session_maker) == before
    assert not any(
        record.message == "access_refused" and record.__dict__.get("auth_source") == "trusted_headers"
        for record in caplog.records
    )


@pytest.mark.parametrize("selected_role", [MembershipRole.MEMBER, MembershipRole.OWNER])
@pytest.mark.asyncio
async def test_same_target_authority_comes_from_selected_organization_role(
    selected_role: MembershipRole,
    cross_org_write_context: CrossOrgWriteContext,
) -> None:
    organization_a = cross_org_write_context.organization_a
    owner_a = cross_org_write_context.owner_a
    organization_b = cross_org_write_context.organization_b
    assert organization_a.id is not None
    assert organization_b.id is not None
    assert owner_a.id is not None
    cross_org_write_context.session.add(
        Membership(user_id=owner_a.id, organization_id=organization_b.id, role=selected_role)
    )
    await cross_org_write_context.session.commit()
    before = await snapshot_tenant_state(cross_org_write_context.session_maker)

    response = await cross_org_write_context.client.patch(
        f"/organizations/{organization_b.id}",
        json={"name": f"Updated by {selected_role.value}"},
        headers={"X-Test-User-ID": str(owner_a.id), "X-Test-Org-ID": str(organization_b.id)},
    )

    if selected_role == MembershipRole.OWNER:
        assert response.status_code == HTTPStatus.OK, response.text
        assert response.json()["name"] == "Updated by owner"
    else:
        assert response.status_code == HTTPStatus.FORBIDDEN, response.text
        assert await snapshot_tenant_state(cross_org_write_context.session_maker) == before


@pytest.mark.asyncio
async def test_non_gateway_get_keeps_visible_cross_organization_read(
    cross_org_write_context: CrossOrgWriteContext,
) -> None:
    organization_a = cross_org_write_context.organization_a
    owner_a = cross_org_write_context.owner_a
    organization_b = cross_org_write_context.organization_b
    assert organization_a.id is not None
    assert organization_b.id is not None
    assert owner_a.id is not None
    cross_org_write_context.session.add(
        Membership(user_id=owner_a.id, organization_id=organization_b.id, role=MembershipRole.MEMBER)
    )
    await cross_org_write_context.session.commit()

    response = await cross_org_write_context.client.get(
        f"/organizations/{organization_b.id}",
        headers={"X-Test-User-ID": str(owner_a.id), "X-Test-Org-ID": str(organization_a.id)},
    )

    assert response.status_code == HTTPStatus.OK, response.text
    assert response.json()["id"] == str(organization_b.id)
    assert response.json()["caller_role"] == MembershipRole.MEMBER.value


@pytest.mark.parametrize("action", ["disable", "enable"])
@pytest.mark.asyncio
async def test_enable_disable_still_reject_another_selected_organization(
    action: str,
    client: AsyncClient,
    session_maker: async_sessionmaker[AsyncSession],
    org_with_owner_admin_member: tuple[Organization, User, User, User],
    org_b_with_owner_and_peer: tuple[Organization, User, User],
) -> None:
    organization_a, owner_a, _admin_a, _member_a = org_with_owner_admin_member
    organization_b, _owner_b, _peer_b = org_b_with_owner_and_peer
    assert organization_a.id is not None
    assert organization_b.id is not None
    assert owner_a.id is not None
    before = await snapshot_tenant_state(session_maker)

    response = await client.post(
        f"/organizations/{organization_b.id}/{action}",
        headers={"X-Test-User-ID": str(owner_a.id), "X-Test-Org-ID": str(organization_a.id)},
    )

    assert response.status_code == HTTPStatus.NOT_FOUND, response.text
    assert await snapshot_tenant_state(session_maker) == before
