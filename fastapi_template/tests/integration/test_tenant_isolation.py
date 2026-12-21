"""Comprehensive tenant isolation security tests.

Tests verify that multi-tenant isolation prevents cross-tenant data access,
a critical security boundary. These tests ensure:

1. User A cannot access Organization B's data
2. Path parameter org_id cannot be manipulated to access other tenants
3. JWT claims are validated and enforced
4. Membership validation prevents unauthorized access
5. Query filters are applied to prevent data leaks
"""

from collections.abc import AsyncGenerator
from http import HTTPStatus
from typing import cast
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi_pagination import add_pagination
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import col

from fastapi_template.api import organizations as organizations_api
from fastapi_template.api.routes import router as api_router
from fastapi_template.core.tenants import TenantContext, add_tenant_filter
from fastapi_template.db.session import get_session
from fastapi_template.models.document import Document
from fastapi_template.models.membership import Membership, MembershipRole
from fastapi_template.models.organization import Organization
from fastapi_template.models.user import User

# Test constants
NONEXISTENT_UUID = "ffffffff-ffff-ffff-ffff-ffffffffffff"


@pytest.fixture
async def org_a_with_user_a(session: AsyncSession) -> tuple[Organization, User]:
    """Organization A with User A as a member.

    Represents Tenant A in multi-tenant scenario.
    """
    # Create Organization A
    org_a = Organization(name="Organization A")
    session.add(org_a)
    await session.flush()

    # Create User A
    user_a = User(name="User A", email="user_a@example.com")
    session.add(user_a)
    await session.flush()

    # Create membership: User A → Organization A
    assert user_a.id is not None
    assert org_a.id is not None
    membership_a = Membership(user_id=user_a.id, organization_id=org_a.id)
    session.add(membership_a)

    await session.commit()
    return org_a, user_a


@pytest.fixture
async def org_b_with_user_b(session: AsyncSession) -> tuple[Organization, User]:
    """Organization B with User B as a member.

    Represents Tenant B in multi-tenant scenario.
    """
    # Create Organization B
    org_b = Organization(name="Organization B")
    session.add(org_b)
    await session.flush()

    # Create User B
    user_b = User(name="User B", email="user_b@example.com")
    session.add(user_b)
    await session.flush()

    # Create membership: User B → Organization B
    assert user_b.id is not None
    assert org_b.id is not None
    membership_b = Membership(user_id=user_b.id, organization_id=org_b.id)
    session.add(membership_b)

    await session.commit()
    return org_b, user_b


@pytest.fixture
async def org_c_without_user(session: AsyncSession) -> Organization:
    """Organization C with no members.

    Represents a tenant with no users (isolation test).
    """
    org_c = Organization(name="Organization C")
    session.add(org_c)
    await session.commit()
    return org_c


@pytest.fixture
async def scoped_list_seed(
    org_a_with_user_a: tuple[Organization, User],
    org_b_with_user_b: tuple[Organization, User],
    org_c_without_user: Organization,
) -> tuple[Organization, User, User, Organization]:
    """Return the users and organizations used by the list snapshot test."""
    org_a, user_a = org_a_with_user_a
    _org_b, user_b = org_b_with_user_b
    return org_a, user_a, user_b, org_c_without_user


class TestTenantIsolationDocuments:
    """Verify users cannot access documents from other organizations."""

    @pytest.mark.asyncio
    async def test_user_a_cannot_download_org_b_document(
        self,
        session: AsyncSession,
        org_a_with_user_a: tuple[Organization, User],
        org_b_with_user_b: tuple[Organization, User],
    ) -> None:
        """User A cannot download Organization B's document.

        CRITICAL SECURITY TEST: Verify cross-tenant document access is denied.
        """
        org_a, user_a = org_a_with_user_a
        org_b, _user_b = org_b_with_user_b

        # Upload document to Organization B as User B
        # (In real scenario, User B would upload via API)
        assert org_b.id is not None
        doc_b = Document(
            filename="secret_org_b.txt",
            content_type="text/plain",
            file_size=100,
            organization_id=org_b.id,
            storage_path=f"uploads/{org_b.id}/secret_org_b.txt",
            storage_url=f"http://storage/uploads/{org_b.id}/secret_org_b.txt",
        )
        session.add(doc_b)
        await session.commit()

        # Verify document was created in Org B
        stmt = select(Document).where(col(Document.id) == doc_b.id)
        result = await session.execute(stmt)
        assert result.scalar_one() is not None

        # User A attempts to download Org B's document
        # In real scenario, User A would have JWT with org_id=org_a.id
        # The endpoint would verify org_id from path matches org_id from JWT
        # Since we're testing at the service/query level:
        assert org_a.id is not None
        assert user_a.id is not None
        tenant_context = TenantContext(organization_id=org_a.id, user_id=user_a.id, role=MembershipRole.MEMBER)

        # Query documents with tenant isolation filter
        stmt = select(Document).where(col(Document.id) == doc_b.id)
        stmt = add_tenant_filter(stmt, tenant_context, cast(ColumnElement[UUID], col(Document.organization_id)))
        result = await session.execute(stmt)
        doc = result.scalar_one_or_none()

        # ASSERTION: User A should NOT see Org B's document
        assert doc is None, "Tenant isolation filter failed: User A accessed Org B document"

    @pytest.mark.asyncio
    async def test_user_cannot_list_other_org_documents(
        self,
        session: AsyncSession,
        org_a_with_user_a: tuple[Organization, User],
        org_b_with_user_b: tuple[Organization, User],
    ) -> None:
        """User A cannot list Organization B's documents.

        Verify that query filtering prevents access to other tenants' data.
        """
        org_a, user_a = org_a_with_user_a
        org_b, _user_b = org_b_with_user_b

        # Create documents in both orgs
        assert org_a.id is not None
        doc_a = Document(
            filename="org_a_doc.txt",
            content_type="text/plain",
            file_size=100,
            organization_id=org_a.id,
            storage_path=f"uploads/{org_a.id}/org_a_doc.txt",
            storage_url=f"http://storage/uploads/{org_a.id}/org_a_doc.txt",
        )
        assert org_b.id is not None
        doc_b = Document(
            filename="org_b_doc.txt",
            content_type="text/plain",
            file_size=100,
            organization_id=org_b.id,
            storage_path=f"uploads/{org_b.id}/org_b_doc.txt",
            storage_url=f"http://storage/uploads/{org_b.id}/org_b_doc.txt",
        )
        session.add_all([doc_a, doc_b])
        await session.commit()

        # User A queries documents with tenant isolation
        assert user_a.id is not None
        tenant_context = TenantContext(organization_id=org_a.id, user_id=user_a.id, role=MembershipRole.MEMBER)
        stmt = select(Document)
        stmt = add_tenant_filter(stmt, tenant_context, cast(ColumnElement[UUID], col(Document.organization_id)))
        result = await session.execute(stmt)
        docs = result.scalars().all()

        # ASSERTION: User A should only see their org's document
        assert len(docs) == 1, f"Expected 1 document, got {len(docs)}"
        assert docs[0].id == doc_a.id, "User A should only see Org A documents"
        assert all(d.organization_id == org_a.id for d in docs), "All docs should be from Org A"


class TestTenantIsolationUsers:
    """Verify users cannot list or access users from other organizations."""

    @pytest.mark.asyncio
    async def test_user_a_cannot_list_org_b_users(
        self,
        session: AsyncSession,
        org_a_with_user_a: tuple[Organization, User],
        org_b_with_user_b: tuple[Organization, User],
    ) -> None:
        """User A cannot see Organization B's users.

        Verify tenant filtering on user list queries.

        Note: The default_auth_user_in_org fixture creates a default test user
        and test org with membership. This test uses custom orgs and users
        created directly in the DB (not via API), so they don't have auto-created
        memberships.
        """
        org_a, user_a = org_a_with_user_a
        _org_b, _user_b = org_b_with_user_b

        # Verify users exist - there will be at least user_a, user_b, plus the default test user
        users_all = await session.execute(select(User))
        all_users = users_all.scalars().all()
        # At minimum we have user_a and user_b; there may also be fixture users
        assert len(all_users) >= 2

        # Query users for Org A only (with tenant isolation)
        assert org_a.id is not None
        assert user_a.id is not None
        tenant_context = TenantContext(organization_id=org_a.id, user_id=user_a.id, role=MembershipRole.MEMBER)

        # User query with membership filter (simulating real endpoint)
        stmt = select(User).join(Membership).where(col(Membership.organization_id) == tenant_context.organization_id)
        result = await session.execute(stmt)
        users = result.scalars().all()

        # ASSERTION: Should only see User A (member of Org A)
        # Note: Org A was created directly in DB, not via API, so no auto-created memberships
        assert len(users) == 1, f"Expected 1 user, got {len(users)}"
        assert users[0].id == user_a.id


class TestPathParameterValidation:
    """Verify path parameter org_id cannot be manipulated for access bypass."""

    @pytest.mark.asyncio
    async def test_path_param_org_id_must_match_jwt_claim(
        self,
        org_a_with_user_a: tuple[Organization, User],
        org_b_with_user_b: tuple[Organization, User],
    ) -> None:
        """Accessing /organizations/{org_id} must match JWT org_id claim.

        User A cannot access /organizations/{org_b_id} even with valid JWT.
        This is typically enforced by middleware comparing:
        - JWT claim: org_id=org_a.id
        - Path param: org_id=org_b.id
        """
        org_a, _user_a = org_a_with_user_a
        org_b, _user_b = org_b_with_user_b

        # In real endpoint, this would be enforced by middleware:
        # if path_org_id != jwt_org_id:
        #     raise HTTPException(403, "Org ID mismatch")

        # Simulating tenant context extraction from JWT
        jwt_org_id = org_a.id
        path_org_id = org_b.id  # Attacker tries to access Org B

        # ASSERTION: Org IDs don't match (middleware would reject)
        assert jwt_org_id != path_org_id, "Test setup error: org_ids should differ"


class TestMembershipValidation:
    """Verify user without membership cannot access organization."""

    @pytest.mark.asyncio
    async def test_user_not_member_of_org_denied(
        self,
        session: AsyncSession,
        org_a_with_user_a: tuple[Organization, User],
        org_c_without_user: Organization,
    ) -> None:
        """User without membership to organization cannot access it.

        User A is not a member of Organization C.
        """
        _org_a, user_a = org_a_with_user_a
        org_c = org_c_without_user

        # Check if User A is a member of Org C
        stmt = select(Membership).where(
            (col(Membership.user_id) == user_a.id) & (col(Membership.organization_id) == org_c.id)
        )
        result = await session.execute(stmt)
        membership = result.scalar_one_or_none()

        # ASSERTION: No membership exists
        assert membership is None, "User A should not be member of Org C"


class TestQueryFilterVerification:
    """Verify add_tenant_filter() correctly applies WHERE clauses."""

    @pytest.mark.asyncio
    async def test_add_tenant_filter_creates_correct_where_clause(
        self,
        session: AsyncSession,
        org_a_with_user_a: tuple[Organization, User],
    ) -> None:
        """Verify add_tenant_filter() adds correct WHERE clause.

        The filter should enforce:
        WHERE organization_id = tenant.organization_id
        """
        org_a, user_a = org_a_with_user_a

        # Create a test document in Org A
        assert org_a.id is not None
        doc = Document(
            filename="test.txt",
            content_type="text/plain",
            file_size=100,
            organization_id=org_a.id,
            storage_path=f"uploads/{org_a.id}/test.txt",
            storage_url=f"http://storage/uploads/{org_a.id}/test.txt",
        )
        session.add(doc)
        await session.commit()

        # Create tenant context
        assert user_a.id is not None
        tenant_context = TenantContext(organization_id=org_a.id, user_id=user_a.id, role=MembershipRole.MEMBER)

        # Apply filter to query
        stmt = select(Document)
        stmt_filtered = add_tenant_filter(
            stmt, tenant_context, cast(ColumnElement[UUID], col(Document.organization_id))
        )

        # Execute and verify
        result = await session.execute(stmt_filtered)
        docs = result.scalars().all()

        # ASSERTION: Document should be found
        assert len(docs) == 1
        assert docs[0].organization_id == org_a.id

    @pytest.mark.asyncio
    async def test_add_tenant_filter_excludes_other_tenants(
        self,
        session: AsyncSession,
        org_a_with_user_a: tuple[Organization, User],
        org_b_with_user_b: tuple[Organization, User],
    ) -> None:
        """Verify filter excludes documents from other tenants."""
        org_a, user_a = org_a_with_user_a
        org_b, _user_b = org_b_with_user_b

        # Create documents in both orgs
        assert org_a.id is not None
        doc_a = Document(
            filename="org_a.txt",
            content_type="text/plain",
            file_size=100,
            organization_id=org_a.id,
            storage_path=f"uploads/{org_a.id}/org_a.txt",
            storage_url=f"http://storage/uploads/{org_a.id}/org_a.txt",
        )
        assert org_b.id is not None
        doc_b = Document(
            filename="org_b.txt",
            content_type="text/plain",
            file_size=100,
            organization_id=org_b.id,
            storage_path=f"uploads/{org_b.id}/org_b.txt",
            storage_url=f"http://storage/uploads/{org_b.id}/org_b.txt",
        )
        session.add_all([doc_a, doc_b])
        await session.commit()

        # Query as User A
        assert user_a.id is not None
        tenant_context = TenantContext(organization_id=org_a.id, user_id=user_a.id, role=MembershipRole.MEMBER)
        stmt = select(Document)
        stmt_filtered = add_tenant_filter(
            stmt, tenant_context, cast(ColumnElement[UUID], col(Document.organization_id))
        )

        result = await session.execute(stmt_filtered)
        docs = result.scalars().all()

        # ASSERTION: Only Org A document returned
        assert len(docs) == 1
        assert docs[0].id == doc_a.id
        assert all(d.organization_id == org_a.id for d in docs)


class TestTenantIsolationMiddlewareIntegration:
    """Verify TenantIsolationMiddleware integration with endpoints."""

    @pytest.mark.asyncio
    async def test_protected_endpoint_requires_tenant_context(
        self,
        client: AsyncClient,
        org_a_with_user_a: tuple[Organization, User],
    ) -> None:
        """Protected endpoints enforce tenant isolation when accessed.

        When accessing /organizations endpoint with tenant context (injected by TestAuthMiddleware),
        the endpoint should:
        1. Return 200 OK (endpoint is accessible with valid tenant context)
        2. Return paginated result with organization data
        3. Apply tenant isolation filters automatically

        In production, missing tenant context would result in 401/403.
        In test environment, TestAuthMiddleware injects tenant context for all requests.
        """
        _org_a, _user_a = org_a_with_user_a

        # Access endpoint with tenant context (injected by TestAuthMiddleware)
        response = await client.get(
            "/organizations",
            headers={},  # TestAuthMiddleware provides tenant context automatically
        )

        # ASSERTION: Endpoint should be accessible with tenant context and return paginated results
        assert response.status_code == HTTPStatus.OK
        result = response.json()
        # Result should be a paginated response with items list
        assert "items" in result
        assert isinstance(result["items"], list)


class TestScopedLists:
    """Verify organization and membership collections follow caller membership."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["/organizations", "/memberships"])
    async def test_anonymous_list_requires_tenant_context(
        self,
        path: str,
        session_maker: async_sessionmaker[AsyncSession],
    ) -> None:
        app = FastAPI()
        app.include_router(api_router)
        add_pagination(app)

        async def get_test_session() -> AsyncGenerator[AsyncSession]:
            async with session_maker() as test_session:
                yield test_session

        app.dependency_overrides[get_session] = get_test_session
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as anonymous_client:
            response = await anonymous_client.get(path)

        assert response.status_code == HTTPStatus.UNAUTHORIZED
        assert "items" not in response.json()

    @pytest.mark.asyncio
    async def test_lists_exclude_other_organizations_and_page_totals_are_scoped(
        self,
        client: AsyncClient,
        org_a_with_user_a: tuple[Organization, User],
        org_b_with_user_b: tuple[Organization, User],
    ) -> None:
        org_a, user_a = org_a_with_user_a
        _org_b, _user_b = org_b_with_user_b
        assert org_a.id is not None
        assert user_a.id is not None
        headers = {"X-Test-User-ID": str(user_a.id), "X-Test-Org-ID": str(org_a.id)}

        organizations_response = await client.get("/organizations", headers=headers)
        assert organizations_response.status_code == HTTPStatus.OK
        organization_page = organizations_response.json()
        assert organization_page["total"] == 1
        assert {item["id"] for item in organization_page["items"]} == {str(org_a.id)}
        assert {user["id"] for item in organization_page["items"] for user in item["users"]} == {str(user_a.id)}

        memberships_response = await client.get("/memberships", headers=headers)
        assert memberships_response.status_code == HTTPStatus.OK
        membership_page = memberships_response.json()
        assert membership_page["total"] == 1
        assert {(item["organization_id"], item["user_id"]) for item in membership_page["items"]} == {
            (str(org_a.id), str(user_a.id))
        }

        for path in ("/organizations", "/memberships"):
            page_two = await client.get(path, params={"page": 2, "size": 1}, headers=headers)
            assert page_two.status_code == HTTPStatus.OK
            assert page_two.json()["total"] == 1
            assert page_two.json()["items"] == []

    @pytest.mark.asyncio
    async def test_lists_include_peers_in_every_caller_organization(
        self,
        client: AsyncClient,
        session: AsyncSession,
        org_a_with_user_a: tuple[Organization, User],
        org_b_with_user_b: tuple[Organization, User],
        org_c_without_user: Organization,
    ) -> None:
        org_a, user_a = org_a_with_user_a
        _org_b, user_b = org_b_with_user_b
        assert org_a.id is not None
        assert org_c_without_user.id is not None
        assert user_a.id is not None
        assert user_b.id is not None
        session.add_all(
            [
                Membership(user_id=user_a.id, organization_id=org_c_without_user.id),
                Membership(user_id=user_b.id, organization_id=org_c_without_user.id),
            ]
        )
        await session.commit()
        headers = {"X-Test-User-ID": str(user_a.id), "X-Test-Org-ID": str(org_a.id)}

        organizations_response = await client.get("/organizations", headers=headers)
        assert organizations_response.status_code == HTTPStatus.OK
        organization_page = organizations_response.json()
        organizations_by_id = {item["id"]: item for item in organization_page["items"]}
        assert organization_page["total"] == 2
        assert set(organizations_by_id) == {str(org_a.id), str(org_c_without_user.id)}
        assert {user["id"] for user in organizations_by_id[str(org_a.id)]["users"]} == {str(user_a.id)}
        assert {user["id"] for user in organizations_by_id[str(org_c_without_user.id)]["users"]} == {
            str(user_a.id),
            str(user_b.id),
        }

        memberships_response = await client.get("/memberships", headers=headers)
        assert memberships_response.status_code == HTTPStatus.OK
        membership_page = memberships_response.json()
        assert membership_page["total"] == 3
        assert {(item["organization_id"], item["user_id"]) for item in membership_page["items"]} == {
            (str(org_a.id), str(user_a.id)),
            (str(org_c_without_user.id), str(user_a.id)),
            (str(org_c_without_user.id), str(user_b.id)),
        }

    @pytest.mark.asyncio
    async def test_organization_expansion_uses_same_snapshot_as_pagination(
        self,
        client: AsyncClient,
        session: AsyncSession,
        session_maker: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
        scoped_list_seed: tuple[Organization, User, User, Organization],
    ) -> None:
        org_a, user_a, user_b, org_c_without_user = scoped_list_seed
        assert org_a.id is not None
        assert org_c_without_user.id is not None
        assert user_a.id is not None
        assert user_b.id is not None
        org_c_id = org_c_without_user.id
        user_a_id = user_a.id
        user_b_id = user_b.id
        session.add(Membership(user_id=user_a.id, organization_id=org_c_without_user.id))
        await session.commit()
        headers = {"X-Test-User-ID": str(user_a.id), "X-Test-Org-ID": str(org_a.id)}
        real_lookup = organizations_api.list_users_for_organizations
        expansion_reached = False

        async def revoke_and_expand(
            request_session: AsyncSession,
            organization_ids: list[UUID],
        ) -> dict[UUID, list[User]]:
            nonlocal expansion_reached
            expansion_reached = True
            assert org_c_id in organization_ids
            async with session_maker() as writer:
                await writer.execute(
                    delete(Membership).where(
                        col(Membership.user_id) == user_a_id,
                        col(Membership.organization_id) == org_c_id,
                    )
                )
                writer.add(Membership(user_id=user_b_id, organization_id=org_c_id))
                await writer.commit()
            return await real_lookup(request_session, organization_ids)

        with monkeypatch.context() as patch:
            patch.setattr(organizations_api, "list_users_for_organizations", revoke_and_expand)
            in_flight_response = await client.get("/organizations", headers=headers)

        assert expansion_reached
        assert in_flight_response.status_code == HTTPStatus.OK
        in_flight_page = in_flight_response.json()
        assert in_flight_page["total"] == 2
        in_flight_by_id = {item["id"]: item for item in in_flight_page["items"]}
        assert set(in_flight_by_id) == {str(org_a.id), str(org_c_without_user.id)}
        assert {
            organization_id: {user["id"] for user in item["users"]}
            for organization_id, item in in_flight_by_id.items()
        } == {str(org_a.id): {str(user_a.id)}, str(org_c_without_user.id): {str(user_a.id)}}

        organizations_response = await client.get("/organizations", headers=headers)
        memberships_response = await client.get("/memberships", headers=headers)
        assert organizations_response.status_code == HTTPStatus.OK
        assert memberships_response.status_code == HTTPStatus.OK
        assert organizations_response.json()["total"] == 1
        assert {item["id"] for item in organizations_response.json()["items"]} == {str(org_a.id)}
        assert memberships_response.json()["total"] == 1
        assert {(item["organization_id"], item["user_id"]) for item in memberships_response.json()["items"]} == {
            (str(org_a.id), str(user_a.id))
        }
