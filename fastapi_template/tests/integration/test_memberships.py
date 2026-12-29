"""Membership endpoint tests for CRUD, constraints, cascade delete, and errors."""

from http import HTTPStatus
from uuid import UUID

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from fastapi_template.models.user import User
from fastapi_template.tests.conftest import SeedUser, created_org_headers

# Test constants
EXPECTED_USER_COUNT = 3


class TestMembershipCRUD:
    """Test basic membership CRUD operations."""

    @pytest.mark.asyncio
    async def test_create_membership_success(self, client: AsyncClient, seed_user: SeedUser) -> None:
        """Create a membership with valid user and organization."""
        # Create organization
        org_response = await client.post("/organizations", json={"name": "Acme"})
        assert org_response.status_code == HTTPStatus.CREATED
        organization_id = org_response.json()["id"]
        headers = created_org_headers(organization_id)

        # Create user
        user_id = (await seed_user("Jane Doe", "jane@example.com"))["id"]

        # Create membership
        create_response = await client.post(
            "/memberships",
            json={"user_id": user_id, "organization_id": organization_id},
            headers=headers,
        )
        assert create_response.status_code == HTTPStatus.CREATED
        membership = create_response.json()
        assert membership["user_id"] == user_id
        assert membership["organization_id"] == organization_id
        assert "id" in membership
        assert "created_at" in membership
        assert "updated_at" in membership

    @pytest.mark.asyncio
    async def test_delete_membership(self, client: AsyncClient, seed_user: SeedUser, session: AsyncSession) -> None:
        """Delete a membership without deleting its user or organization."""
        # Create organization - auto-creates OWNER membership for current test user
        org_response = await client.post("/organizations", json={"name": "Acme"})
        assert org_response.status_code == HTTPStatus.CREATED
        organization_id = org_response.json()["id"]
        headers = created_org_headers(organization_id)
        user_id = (await seed_user("Jane Doe", "jane@example.com"))["id"]
        create_response = await client.post(
            "/memberships",
            json={"user_id": user_id, "organization_id": organization_id},
            headers=headers,
        )
        assert create_response.status_code == HTTPStatus.CREATED
        membership_id = create_response.json()["id"]
        org_before = await client.get(f"/organizations/{organization_id}", headers=headers)
        initial_user_count = len(org_before.json()["users"])

        delete_response = await client.delete(f"/memberships/{membership_id}", headers=headers)
        assert delete_response.status_code == HTTPStatus.NO_CONTENT

        list_response = await client.get("/memberships", headers=headers)
        assert membership_id not in [item["id"] for item in list_response.json()["items"]]
        # Jane leaves Acme; the test user remains as OWNER.
        org_after = await client.get(f"/organizations/{organization_id}", headers=headers)
        assert org_after.status_code == HTTPStatus.OK
        assert len(org_after.json()["users"]) == initial_user_count - 1
        assert await session.get(User, UUID(user_id)) is not None

    @pytest.mark.asyncio
    async def test_list_memberships(self, client: AsyncClient, seed_user: SeedUser) -> None:
        """List all memberships with pagination.

        Note: POST /organizations auto-creates OWNER membership for the current
        user (default test user). So when we create test users and add them to
        the org, the org will have EXPECTED_USER_COUNT + 1 memberships.
        """
        # Create organization (auto-creates OWNER membership for default test user)
        org_response = await client.post("/organizations", json={"name": "Acme"})
        assert org_response.status_code == HTTPStatus.CREATED
        organization_id = org_response.json()["id"]
        headers = created_org_headers(organization_id)

        # Create multiple users and memberships
        created_user_ids = []
        for i in range(EXPECTED_USER_COUNT):
            user_id = (await seed_user(f"User {i}", f"user{i}@example.com"))["id"]
            created_user_ids.append(user_id)

            await client.post(
                "/memberships",
                json={"user_id": user_id, "organization_id": organization_id},
                headers=headers,
            )

        # List memberships
        # Note: Total will include the default fixture membership plus test memberships
        list_response = await client.get("/memberships", headers=headers)
        assert list_response.status_code == HTTPStatus.OK
        data = list_response.json()
        # Should see at least EXPECTED_USER_COUNT memberships (plus fixture memberships)
        assert data["total"] >= EXPECTED_USER_COUNT
        assert len(data["items"]) >= EXPECTED_USER_COUNT

        # Verify that the created users' memberships are in the response
        # Note: Org also has the default test user's OWNER membership
        org_memberships = [item for item in data["items"] if item["organization_id"] == organization_id]
        # Should have EXPECTED_USER_COUNT + 1 (default test user as OWNER)
        assert len(org_memberships) >= EXPECTED_USER_COUNT
        # Verify all our created users have memberships
        org_user_ids = {item["user_id"] for item in org_memberships}
        for user_id in created_user_ids:
            assert user_id in org_user_ids


class TestMembershipConstraints:
    """Test membership database constraints."""

    @pytest.mark.asyncio
    async def test_duplicate_membership_fails(self, client: AsyncClient, seed_user: SeedUser) -> None:
        """Creating duplicate membership (same user+org) should fail."""
        # Create organization and user
        org_response = await client.post("/organizations", json={"name": "Acme"})
        assert org_response.status_code == HTTPStatus.CREATED
        organization_id = org_response.json()["id"]
        headers = created_org_headers(organization_id)

        user_id = (await seed_user("Jane Doe", "jane@example.com"))["id"]

        # Create first membership
        create_response1 = await client.post(
            "/memberships",
            json={"user_id": user_id, "organization_id": organization_id},
            headers=headers,
        )
        assert create_response1.status_code == HTTPStatus.CREATED

        # Try to create duplicate membership
        create_response2 = await client.post(
            "/memberships",
            json={"user_id": user_id, "organization_id": organization_id},
            headers=headers,
        )
        # Should fail with unique constraint violation
        assert create_response2.status_code in (
            HTTPStatus.BAD_REQUEST,
            HTTPStatus.CONFLICT,
        )

    @pytest.mark.asyncio
    async def test_create_membership_nonexistent_user(self, client: AsyncClient) -> None:
        """Creating membership with nonexistent user should fail."""
        # Create organization
        org_response = await client.post("/organizations", json={"name": "Acme"})
        assert org_response.status_code == HTTPStatus.CREATED
        organization_id = org_response.json()["id"]
        headers = created_org_headers(organization_id)

        # Try to create membership with fake user
        create_response = await client.post(
            "/memberships",
            json={
                "user_id": "ffffffff-ffff-ffff-ffff-ffffffffffff",
                "organization_id": organization_id,
            },
            headers=headers,
        )
        assert create_response.status_code == HTTPStatus.BAD_REQUEST

    @pytest.mark.asyncio
    async def test_create_membership_nonexistent_organization(self, client: AsyncClient, seed_user: SeedUser) -> None:
        """Creating membership with nonexistent organization should fail."""
        # Create user
        user_id = (await seed_user("Jane Doe", "jane@example.com"))["id"]

        # Try to create membership with fake organization
        create_response = await client.post(
            "/memberships",
            json={
                "user_id": user_id,
                "organization_id": "ffffffff-ffff-ffff-ffff-ffffffffffff",
            },
        )
        assert create_response.status_code == HTTPStatus.FORBIDDEN


class TestMembershipCascadeDelete:
    """Test cascade delete behavior for memberships."""

    @pytest.mark.asyncio
    async def test_cascade_delete_organization(
        self, client: AsyncClient, seed_user: SeedUser, session: AsyncSession
    ) -> None:
        """Deleting organization should cascade delete memberships."""
        # Create organization and user
        org_response = await client.post("/organizations", json={"name": "Acme"})
        assert org_response.status_code == HTTPStatus.CREATED
        organization_id = org_response.json()["id"]
        headers = created_org_headers(organization_id)

        user_id = (await seed_user("Jane Doe", "jane@example.com"))["id"]

        # Create membership
        membership_response = await client.post(
            "/memberships",
            json={"user_id": user_id, "organization_id": organization_id},
            headers=headers,
        )
        assert membership_response.status_code == HTTPStatus.CREATED

        # Delete organization
        delete_org = await client.delete(f"/organizations/{organization_id}", headers=headers)
        assert delete_org.status_code == HTTPStatus.NO_CONTENT

        # Verify membership is cascade deleted
        list_response = await client.get("/memberships", headers=headers)
        assert list_response.status_code == HTTPStatus.OK
        # Check that the membership for the created org is deleted
        # (but fixture membership in default org will still exist)
        items = list_response.json()["items"]
        org_items = [item for item in items if item["organization_id"] == organization_id]
        assert org_items == []

        # Verify user still exists
        assert await session.get(User, UUID(user_id)) is not None

    # COPIER:PROFILE-INTEGRATION-BEGIN
    @pytest.mark.asyncio
    async def test_cascade_delete_user(self, client: AsyncClient, seed_user: SeedUser) -> None:
        """Deleting user should cascade delete memberships.

        Note: POST /organizations auto-creates OWNER membership for the current
        user (default test user). So the org will have memberships for:
        1. Default test user (OWNER, auto-created)
        2. Jane (added explicitly)

        After deleting Jane, only the default test user's membership remains.
        """
        # Create organization (auto-creates OWNER membership for default test user)
        org_response = await client.post("/organizations", json={"name": "Acme"})
        assert org_response.status_code == HTTPStatus.CREATED
        organization_id = org_response.json()["id"]
        headers = created_org_headers(organization_id)

        user_id = (await seed_user("Jane Doe", "jane@example.com"))["id"]

        # Create membership for Jane
        membership_response = await client.post(
            "/memberships",
            json={"user_id": user_id, "organization_id": organization_id},
            headers=headers,
        )
        assert membership_response.status_code == HTTPStatus.CREATED

        # Delete user Jane (pass X-User-ID header matching the user being deleted)
        delete_user = await client.delete(
            f"/users/{user_id}",
            headers={
                **headers,
                "X-User-ID": str(user_id),
                "X-Email": "jane@example.com",
            },
        )
        assert delete_user.status_code == HTTPStatus.NO_CONTENT

        # Verify Jane's membership is cascade deleted
        list_response = await client.get("/memberships", headers=headers)
        assert list_response.status_code == HTTPStatus.OK
        # Check that Jane's membership for the org is deleted
        # Note: The org still has the default test user's OWNER membership
        items = list_response.json()["items"]
        jane_memberships = [
            item for item in items if item["organization_id"] == organization_id and item["user_id"] == user_id
        ]
        assert jane_memberships == []

        # Verify organization still exists
        org_get = await client.get(f"/organizations/{organization_id}", headers=headers)
        assert org_get.status_code == HTTPStatus.OK

    # COPIER:PROFILE-INTEGRATION-END


class TestMembershipErrorHandling:
    """Test membership error scenarios."""

    @pytest.mark.asyncio
    async def test_delete_nonexistent_membership(self, client: AsyncClient) -> None:
        """Deleting nonexistent membership should return 404."""
        response = await client.delete("/memberships/ffffffff-ffff-ffff-ffff-ffffffffffff")
        assert response.status_code == HTTPStatus.NOT_FOUND

    @pytest.mark.asyncio
    async def test_create_membership_invalid_uuid(self, client: AsyncClient) -> None:
        """Creating membership with invalid UUIDs should fail."""
        # Create valid organization
        org_response = await client.post("/organizations", json={"name": "Acme"})
        assert org_response.status_code == HTTPStatus.CREATED
        organization_id = org_response.json()["id"]
        headers = created_org_headers(organization_id)

        # Try to create with invalid user UUID
        response = await client.post(
            "/memberships",
            json={
                "user_id": "not-a-uuid",
                "organization_id": organization_id,
            },
            headers=headers,
        )
        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
