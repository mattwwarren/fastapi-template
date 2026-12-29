"""Tests for race conditions in RBAC and membership operations."""

import asyncio
from collections.abc import AsyncGenerator
from http import HTTPStatus
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, Request
from httpx import AsyncClient, Response
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import col

from fastapi_template.db.session import get_session
from fastapi_template.models.membership import Membership, MembershipRole, MembershipUpdate
from fastapi_template.models.organization import Organization
from fastapi_template.models.user import User
from fastapi_template.services.membership_service import (
    LastOwnerError,
    SelfDisableLastOwnerError,
    delete_membership,
    update_membership,
)
from fastapi_template.services.organization_service import (
    OrganizationActionDeniedError,
    set_organization_enabled,
)
from fastapi_template.services.user_service import delete_user, disable_self
from fastapi_template.tests.conftest import SeedUser, created_org_headers, wait_for_session_blocker

LAST_OWNER_DETAIL = "Cannot remove the last owner of an organization. Assign another owner first."


async def _seed_shared_owner_organization(
    session_maker: async_sessionmaker[AsyncSession],
    seed_user: SeedUser,
) -> tuple[UUID, UUID, UUID, UUID, UUID]:
    """Create a fresh organization with two distinct owners."""
    first = await seed_user("Reciprocal Owner One", f"reciprocal-one-{uuid4()}@example.com")
    second = await seed_user("Reciprocal Owner Two", f"reciprocal-two-{uuid4()}@example.com")
    first_id = UUID(str(first["id"]))
    second_id = UUID(str(second["id"]))
    async with session_maker.begin() as session:
        organization = Organization(name=f"Reciprocal Owner Org {uuid4()}")
        session.add(organization)
        await session.flush()
        assert organization.id is not None
        first_membership = Membership(
            user_id=first_id,
            organization_id=organization.id,
            role=MembershipRole.OWNER,
        )
        second_membership = Membership(
            user_id=second_id,
            organization_id=organization.id,
            role=MembershipRole.OWNER,
        )
        session.add_all([first_membership, second_membership])
        await session.flush()
        assert first_membership.id is not None
        assert second_membership.id is not None
        return organization.id, first_id, second_id, first_membership.id, second_membership.id


async def _seed_service_owner_set(
    session_maker: async_sessionmaker[AsyncSession],
    organization_count: int,
) -> tuple[UUID, UUID, list[UUID], list[UUID], list[UUID]]:
    """Create two owners with OWNER memberships in each organization."""
    first = User(name="Service Owner One", email=f"service-one-{uuid4()}@example.com")
    second = User(name="Service Owner Two", email=f"service-two-{uuid4()}@example.com")
    async with session_maker.begin() as session:
        organizations = [Organization(name=f"Service Owner Org {uuid4()}") for _ in range(organization_count)]
        session.add_all([first, second, *organizations])
        await session.flush()
        assert first.id is not None
        assert second.id is not None
        organization_ids = [organization.id for organization in organizations]
        assert all(organization_id is not None for organization_id in organization_ids)
        first_memberships = [
            Membership(user_id=first.id, organization_id=organization_id, role=MembershipRole.OWNER)
            for organization_id in organization_ids
            if organization_id is not None
        ]
        second_memberships = [
            Membership(user_id=second.id, organization_id=organization_id, role=MembershipRole.OWNER)
            for organization_id in organization_ids
            if organization_id is not None
        ]
        session.add_all([*first_memberships, *second_memberships])
        await session.flush()
        first_membership_ids = [membership.id for membership in first_memberships]
        second_membership_ids = [membership.id for membership in second_memberships]
        assert all(membership_id is not None for membership_id in first_membership_ids)
        assert all(membership_id is not None for membership_id in second_membership_ids)
        return (
            first.id,
            second.id,
            [organization_id for organization_id in organization_ids if organization_id is not None],
            [membership_id for membership_id in first_membership_ids if membership_id is not None],
            [membership_id for membership_id in second_membership_ids if membership_id is not None],
        )


async def _wait_for_tagged_http_blockers(
    session_maker: async_sessionmaker[AsyncSession],
    tags: tuple[str, str],
    holder_pid: int,
) -> set[str]:
    """Prove both tagged HTTP backends wait directly or transitively on holder."""
    statement = text(
        """
        WITH RECURSIVE blocking(waiter_pid, blocker_pid) AS (
            SELECT activity.pid, unnest(pg_blocking_pids(activity.pid))
            FROM pg_stat_activity AS activity
            WHERE activity.application_name IN (:first_tag, :second_tag)
            UNION
            SELECT blocking.waiter_pid, unnest(pg_blocking_pids(activity.pid))
            FROM blocking
            JOIN pg_stat_activity AS activity ON activity.pid = blocking.blocker_pid
        )
        SELECT DISTINCT waiter.application_name
        FROM blocking
        JOIN pg_stat_activity AS waiter ON waiter.pid = blocking.waiter_pid
        WHERE blocking.blocker_pid = :holder_pid
        """
    )
    deadline = asyncio.get_running_loop().time() + 5
    while asyncio.get_running_loop().time() < deadline:
        async with session_maker() as observer:
            rows = await observer.scalars(
                statement,
                {"first_tag": tags[0], "second_tag": tags[1], "holder_pid": holder_pid},
            )
            blocked_tags = set(rows.all())
        if blocked_tags == set(tags):
            return blocked_tags
        await asyncio.sleep(0.01)
    pytest.fail(f"HTTP backends did not both block on holder {holder_pid}: {blocked_tags}")


async def _assert_one_owner_per_organization(
    session_maker: async_sessionmaker[AsyncSession],
    organization_ids: list[UUID],
) -> None:
    async with session_maker() as session:
        rows = await session.execute(
            select(col(Membership.organization_id), func.count())
            .join(User, col(User.id) == col(Membership.user_id))
            .where(
                col(Membership.organization_id).in_(organization_ids),
                col(Membership.role) == MembershipRole.OWNER,
                col(User.enabled).is_(True),
            )
            .group_by(col(Membership.organization_id))
        )
        counts = {organization_id: count for organization_id, count in rows.all()}
    assert counts == {organization_id: 1 for organization_id in organization_ids}


@pytest.mark.asyncio
async def test_concurrent_role_changes(
    client_bypass_auth: AsyncClient,
    seed_user: SeedUser,
) -> None:
    """Test that concurrent role changes don't cause inconsistencies.

    This test verifies that:
    1. Concurrent attempts to modify the same membership are idempotent
    2. The final state is consistent (ADMIN role)
    3. No database corruption or constraint violations occur
    """
    # Create dedicated user (will have membership in default org only)
    user_id = (await seed_user("Race Test User 1", "race-test-1@example.com"))["id"]

    # Create dedicated organization (default test user becomes OWNER)
    org_response = await client_bypass_auth.post(
        "/organizations",
        json={"name": "Race Test Org 1"},
    )
    assert org_response.status_code == HTTPStatus.CREATED
    org_id = org_response.json()["id"]
    headers = created_org_headers(org_id)

    # Create membership as MEMBER (no pre-existing membership between user and org)
    membership_response = await client_bypass_auth.post(
        "/memberships",
        json={
            "user_id": user_id,
            "organization_id": org_id,
            "role": MembershipRole.MEMBER.value,
        },
        headers=headers,
    )
    assert membership_response.status_code == HTTPStatus.CREATED
    membership_id = membership_response.json()["id"]

    # Try to promote to ADMIN twice concurrently
    async def promote_to_admin() -> Response:
        return await client_bypass_auth.patch(
            f"/memberships/{membership_id}",
            json={"role": MembershipRole.ADMIN.value},
            headers=headers,
        )

    results = await asyncio.gather(
        promote_to_admin(),
        promote_to_admin(),
        return_exceptions=True,
    )

    responses: list[Response] = []
    for result in results:
        if isinstance(result, BaseException):
            raise result
        responses.append(result)

    # Both should succeed (idempotent) or one should conflict
    assert all(response.status_code in (HTTPStatus.OK, HTTPStatus.CONFLICT) for response in responses)

    # Final state should be ADMIN (check via list endpoint)
    list_response = await client_bypass_auth.get("/memberships", headers=headers)
    memberships = [m for m in list_response.json()["items"] if m["id"] == str(membership_id)]
    assert len(memberships) == 1
    assert memberships[0]["role"] == MembershipRole.ADMIN.value


@pytest.mark.asyncio
async def test_concurrent_membership_creation(
    client_bypass_auth: AsyncClient,
    seed_user: SeedUser,
) -> None:
    """Test that concurrent membership creation handles duplicates properly.

    This test verifies that:
    1. Duplicate membership creation attempts are handled gracefully
    2. Only one membership is created (unique constraint enforced)
    3. No database corruption occurs
    """
    # Create dedicated user (will have membership in default org only)
    user_id = (await seed_user("Race Test User 2", "race-test-2@example.com"))["id"]

    # Create dedicated organization (default test user becomes OWNER)
    org_response = await client_bypass_auth.post(
        "/organizations",
        json={"name": "Race Test Org 2"},
    )
    assert org_response.status_code == HTTPStatus.CREATED
    org_id = org_response.json()["id"]
    headers = created_org_headers(org_id)

    # Try to create the same membership twice concurrently
    async def create_membership() -> Response:
        return await client_bypass_auth.post(
            "/memberships",
            json={
                "user_id": user_id,
                "organization_id": org_id,
                "role": MembershipRole.MEMBER.value,
            },
            headers=headers,
        )

    results = await asyncio.gather(
        create_membership(),
        create_membership(),
        return_exceptions=True,
    )

    responses: list[Response] = []
    for result in results:
        if isinstance(result, BaseException):
            raise result
        responses.append(result)

    # One should succeed, one should fail with conflict/bad request
    status_codes = [response.status_code for response in responses]
    assert HTTPStatus.CREATED in status_codes
    assert any(code in (HTTPStatus.BAD_REQUEST, HTTPStatus.CONFLICT) for code in status_codes)

    # Verify only one membership exists
    list_response = await client_bypass_auth.get("/memberships", headers=headers)
    assert list_response.status_code == HTTPStatus.OK
    memberships = [
        m for m in list_response.json()["items"] if m["user_id"] == user_id and m["organization_id"] == org_id
    ]
    assert len(memberships) == 1


@pytest.mark.asyncio
async def test_concurrent_role_changes_different_roles(
    client_bypass_auth: AsyncClient,
    seed_user: SeedUser,
) -> None:
    """Test concurrent changes to different roles.

    This test verifies that:
    1. Concurrent role changes to different target roles are handled
    2. Final state is one of the requested roles (not corrupted)
    3. No database errors occur
    """
    # Create dedicated user (will have membership in default org only)
    user_id = (await seed_user("Race Test User 3", "race-test-3@example.com"))["id"]

    # Create dedicated organization (default test user becomes OWNER)
    org_response = await client_bypass_auth.post(
        "/organizations",
        json={"name": "Race Test Org 3"},
    )
    assert org_response.status_code == HTTPStatus.CREATED
    org_id = org_response.json()["id"]
    headers = created_org_headers(org_id)

    # Create membership as MEMBER (no pre-existing membership between user and org)
    membership_response = await client_bypass_auth.post(
        "/memberships",
        json={
            "user_id": user_id,
            "organization_id": org_id,
            "role": MembershipRole.MEMBER.value,
        },
        headers=headers,
    )
    assert membership_response.status_code == HTTPStatus.CREATED
    membership_id = membership_response.json()["id"]

    # Try to change to ADMIN and OWNER concurrently
    async def promote_to_admin() -> Response:
        return await client_bypass_auth.patch(
            f"/memberships/{membership_id}",
            json={"role": MembershipRole.ADMIN.value},
            headers=headers,
        )

    async def promote_to_owner() -> Response:
        return await client_bypass_auth.patch(
            f"/memberships/{membership_id}",
            json={"role": MembershipRole.OWNER.value},
            headers=headers,
        )

    results = await asyncio.gather(
        promote_to_admin(),
        promote_to_owner(),
        return_exceptions=True,
    )

    responses: list[Response] = []
    for result in results:
        if isinstance(result, BaseException):
            raise result
        responses.append(result)

    # At least one should succeed
    assert any(response.status_code == HTTPStatus.OK for response in responses)

    # Final state should be one of the requested roles (check via list endpoint)
    list_response = await client_bypass_auth.get("/memberships", headers=headers)
    memberships = [m for m in list_response.json()["items"] if m["id"] == str(membership_id)]
    assert len(memberships) == 1
    final_role = memberships[0]["role"]
    assert final_role in (MembershipRole.ADMIN.value, MembershipRole.OWNER.value)


@pytest.mark.asyncio
async def test_concurrent_membership_deletion(
    client_bypass_auth: AsyncClient,
    seed_user: SeedUser,
) -> None:
    """Test that concurrent deletion attempts are idempotent.

    This test verifies that:
    1. Multiple deletion attempts on the same membership are safe
    2. First delete succeeds, subsequent ones fail gracefully (404)
    3. No database corruption occurs
    """
    # Create dedicated user (will have membership in default org only)
    user_id = (await seed_user("Race Test User 4", "race-test-4@example.com"))["id"]

    # Create dedicated organization (default test user becomes OWNER)
    org_response = await client_bypass_auth.post(
        "/organizations",
        json={"name": "Race Test Org 4"},
    )
    assert org_response.status_code == HTTPStatus.CREATED
    org_id = org_response.json()["id"]
    headers = created_org_headers(org_id)

    # Create membership (no pre-existing membership between user and org)
    membership_response = await client_bypass_auth.post(
        "/memberships",
        json={
            "user_id": user_id,
            "organization_id": org_id,
            "role": MembershipRole.MEMBER.value,
        },
        headers=headers,
    )
    assert membership_response.status_code == HTTPStatus.CREATED
    membership_id = membership_response.json()["id"]

    # Try to delete twice concurrently
    async def delete_membership() -> Response:
        return await client_bypass_auth.delete(f"/memberships/{membership_id}", headers=headers)

    results = await asyncio.gather(
        delete_membership(),
        delete_membership(),
        return_exceptions=True,
    )

    responses: list[Response] = []
    for result in results:
        if isinstance(result, BaseException):
            raise result
        responses.append(result)

    # One should succeed (NO_CONTENT), one should fail (NOT_FOUND)
    status_codes = [response.status_code for response in responses]
    assert HTTPStatus.NO_CONTENT in status_codes
    assert HTTPStatus.NOT_FOUND in status_codes

    # Verify membership is deleted (check via list endpoint)
    list_response = await client_bypass_auth.get("/memberships", headers=headers)
    memberships = [m for m in list_response.json()["items"] if m["id"] == str(membership_id)]
    assert len(memberships) == 0


# COPIER:PROFILE-INTEGRATION-BEGIN
@pytest.mark.asyncio
async def test_role_check_during_role_change(
    authenticated_client: AsyncClient,
    test_user: dict[str, object],
    test_organization: dict[str, object],
) -> None:
    """Test that permission checks are consistent during role changes.

    Note: This test uses authenticated_client to test real RBAC,
    but for now we skip it since it requires JWT token generation
    which is more complex. This is a placeholder for future enhancement.

    Future implementation should verify that:
    1. Permission checks during concurrent role changes are consistent
    2. No race condition allows unauthorized access
    3. Role changes are atomic with respect to permission checks
    """
    pass


# COPIER:PROFILE-INTEGRATION-END


@pytest.mark.asyncio
async def test_concurrent_create_and_delete(
    client_bypass_auth: AsyncClient,
    seed_user: SeedUser,
) -> None:
    """Test concurrent creation and deletion of memberships.

    This test verifies that:
    1. Creating and deleting the same membership concurrently is handled
    2. Final state is consistent (either exists or doesn't exist)
    3. No database corruption occurs
    """
    # Create dedicated user (will have membership in default org only)
    user_id = (await seed_user("Race Test User 5", "race-test-5@example.com"))["id"]

    # Create dedicated organization (default test user becomes OWNER)
    org_response = await client_bypass_auth.post(
        "/organizations",
        json={"name": "Race Test Org 5"},
    )
    assert org_response.status_code == HTTPStatus.CREATED
    org_id = org_response.json()["id"]
    headers = created_org_headers(org_id)

    # Create membership first
    membership_response = await client_bypass_auth.post(
        "/memberships",
        json={
            "user_id": user_id,
            "organization_id": org_id,
            "role": MembershipRole.MEMBER.value,
        },
        headers=headers,
    )
    assert membership_response.status_code == HTTPStatus.CREATED
    membership_id = membership_response.json()["id"]

    # Delete it
    delete_response = await client_bypass_auth.delete(f"/memberships/{membership_id}", headers=headers)
    assert delete_response.status_code == HTTPStatus.NO_CONTENT

    # Try to create and delete concurrently
    async def create_membership() -> Response:
        return await client_bypass_auth.post(
            "/memberships",
            json={
                "user_id": user_id,
                "organization_id": org_id,
                "role": MembershipRole.MEMBER.value,
            },
            headers=headers,
        )

    async def delete_if_exists() -> Response | None:
        # First check if it exists
        list_response = await client_bypass_auth.get("/memberships", headers=headers)
        memberships = [
            m for m in list_response.json()["items"] if m["user_id"] == user_id and m["organization_id"] == org_id
        ]
        if memberships:
            return await client_bypass_auth.delete(f"/memberships/{memberships[0]['id']}", headers=headers)
        return None

    results = await asyncio.gather(
        create_membership(),
        delete_if_exists(),
        return_exceptions=True,
    )

    # Type narrowing for mypy
    if isinstance(results[0], BaseException):
        raise results[0]
    if isinstance(results[1], BaseException):
        raise results[1]

    # Create should succeed
    assert results[0].status_code == HTTPStatus.CREATED

    # Final state check - membership might exist or not depending on timing
    list_response = await client_bypass_auth.get("/memberships", headers=headers)
    memberships = [
        m for m in list_response.json()["items"] if m["user_id"] == user_id and m["organization_id"] == org_id
    ]
    # Should be 0 or 1, never more
    assert len(memberships) in (0, 1)


@pytest.mark.parametrize("operation", ["delete", "demote"], ids=["reciprocal-delete", "reciprocal-demote"])
@pytest.mark.asyncio
async def test_reciprocal_owner_changes_wait_for_organization_lock(
    operation: str,
    app: FastAPI,
    client_bypass_auth: AsyncClient,
    seed_user: SeedUser,
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    """Two distinct owners serialize through the organization row lock.

    client_bypass_auth and seed_user are explicit here; autouse
    default_auth_user_in_org supplies the unrelated default test identity.
    """
    (
        organization_id,
        first_id,
        second_id,
        first_membership_id,
        second_membership_id,
    ) = await _seed_shared_owner_organization(session_maker, seed_user)
    request_token = uuid4().hex[:12]
    first_tag = f"race228-{request_token}-first"
    second_tag = f"race228-{request_token}-second"

    async def tagged_session(request: Request) -> AsyncGenerator[AsyncSession]:
        async with session_maker() as request_session:
            request_tag = request.headers.get("X-Test-Request-ID")
            if request_tag is not None:
                await request_session.execute(
                    text("SELECT set_config('application_name', :application_name, true)"),
                    {"application_name": request_tag},
                )
            try:
                yield request_session
            except Exception:
                await request_session.rollback()
                raise

    app.dependency_overrides[get_session] = tagged_session
    first_headers = {
        "X-Test-User-ID": str(first_id),
        "X-Test-Org-ID": str(organization_id),
        "X-Test-Request-ID": first_tag,
    }
    second_headers = {
        "X-Test-User-ID": str(second_id),
        "X-Test-Org-ID": str(organization_id),
        "X-Test-Request-ID": second_tag,
    }

    async def first_request() -> Response:
        if operation == "delete":
            return await client_bypass_auth.delete(
                f"/memberships/{second_membership_id}",
                headers=first_headers,
            )
        return await client_bypass_auth.patch(
            f"/memberships/{second_membership_id}",
            json={"role": MembershipRole.ADMIN.value},
            headers=first_headers,
        )

    async def second_request() -> Response:
        if operation == "delete":
            return await client_bypass_auth.delete(
                f"/memberships/{first_membership_id}",
                headers=second_headers,
            )
        return await client_bypass_auth.patch(
            f"/memberships/{first_membership_id}",
            json={"role": MembershipRole.ADMIN.value},
            headers=second_headers,
        )

    async with session_maker() as holder:
        await holder.scalar(
            select(col(Organization.id)).where(col(Organization.id) == organization_id).with_for_update()
        )
        holder_pid = await holder.scalar(text("SELECT pg_backend_pid()"))
        assert isinstance(holder_pid, int)
        tasks = [asyncio.create_task(first_request()), asyncio.create_task(second_request())]
        try:
            blocked_tags = await _wait_for_tagged_http_blockers(
                session_maker,
                (first_tag, second_tag),
                holder_pid,
            )
            assert blocked_tags == {first_tag, second_tag}
        finally:
            await holder.rollback()
            results = await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True),
                timeout=10,
            )

    responses: list[Response] = []
    for result in results:
        if isinstance(result, BaseException):
            raise result
        responses.append(result)
    success_status = HTTPStatus.NO_CONTENT if operation == "delete" else HTTPStatus.OK
    assert sorted(response.status_code for response in responses) == sorted([success_status, HTTPStatus.CONFLICT])
    conflict = next(response for response in responses if response.status_code == HTTPStatus.CONFLICT)
    assert conflict.json() == {"detail": LAST_OWNER_DETAIL}
    await _assert_one_owner_per_organization(session_maker, [organization_id])


@pytest.mark.asyncio
async def test_membership_removal_serializes_with_self_delete(
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    """Removing one owner first makes concurrent self-deletion of the other fail."""
    _first_id, second_id, organization_ids, first_memberships, _ = await _seed_service_owner_set(session_maker, 1)
    organization_id = organization_ids[0]
    async with session_maker() as first_session, session_maker() as second_session:
        first_membership = await first_session.get(Membership, first_memberships[0])
        second_user = await second_session.get(User, second_id)
        assert first_membership is not None
        assert second_user is not None
        assert await delete_membership(first_session, first_membership) == 1
        first_pid = await first_session.scalar(text("SELECT pg_backend_pid()"))
        second_pid = await second_session.scalar(text("SELECT pg_backend_pid()"))
        assert isinstance(first_pid, int)
        assert isinstance(second_pid, int)
        second_delete = asyncio.create_task(delete_user(second_session, second_user))
        try:
            await wait_for_session_blocker(session_maker, second_pid, first_pid)
        finally:
            await first_session.commit()
            await asyncio.wait_for(asyncio.gather(second_delete, return_exceptions=True), timeout=10)
        with pytest.raises(LastOwnerError, match="Cannot remove the last owner"):
            await asyncio.wait_for(second_delete, timeout=10)
        await second_session.rollback()
    await _assert_one_owner_per_organization(session_maker, [organization_id])


@pytest.mark.asyncio
async def test_organization_lock_does_not_block_referencing_inserts(
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    """An uncommitted membership removal leaves foreign-key inserts for the organization unblocked."""
    _, _, organization_ids, first_memberships, _ = await _seed_service_owner_set(session_maker, 1)
    newcomer = User(name="New Service Member", email=f"newcomer-{uuid4()}@example.com")
    async with session_maker.begin() as seed_session:
        seed_session.add(newcomer)
        await seed_session.flush()
        assert newcomer.id is not None

    async with session_maker() as first_session, session_maker() as second_session:
        first_membership = await first_session.get(Membership, first_memberships[0])
        assert first_membership is not None
        assert await delete_membership(first_session, first_membership) == 1
        second_session.add(
            Membership(user_id=newcomer.id, organization_id=organization_ids[0], role=MembershipRole.MEMBER)
        )
        insert = asyncio.create_task(second_session.flush())
        try:
            await asyncio.wait_for(asyncio.shield(insert), timeout=5)
        finally:
            await first_session.commit()
            await asyncio.wait_for(asyncio.gather(insert, return_exceptions=True), timeout=10)
        await second_session.commit()


@pytest.mark.asyncio
async def test_member_promotion_and_owner_removal_serializes_with_user_delete(
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    """Deleting the promoted user waits for the transaction that makes them sole owner."""
    original_owner = User(name="Original Service Owner", email=f"original-{uuid4()}@example.com")
    promoted_member = User(name="Promoted Service Member", email=f"promoted-{uuid4()}@example.com")
    organization = Organization(name=f"Promoted Service Org {uuid4()}")
    async with session_maker.begin() as seed_session:
        seed_session.add_all([original_owner, promoted_member, organization])
        await seed_session.flush()
        assert original_owner.id is not None
        assert promoted_member.id is not None
        assert organization.id is not None
        original_membership = Membership(
            user_id=original_owner.id,
            organization_id=organization.id,
            role=MembershipRole.OWNER,
        )
        promoted_membership = Membership(
            user_id=promoted_member.id,
            organization_id=organization.id,
            role=MembershipRole.MEMBER,
        )
        seed_session.add_all([original_membership, promoted_membership])
        await seed_session.flush()
        assert original_membership.id is not None
        assert promoted_membership.id is not None

    async with session_maker() as first_session, session_maker() as second_session:
        current_owner = await first_session.get(Membership, original_membership.id)
        current_member = await first_session.get(Membership, promoted_membership.id)
        promoted_user = await second_session.get(User, promoted_member.id)
        assert current_owner is not None
        assert current_member is not None
        assert promoted_user is not None
        await update_membership(first_session, current_member, MembershipUpdate(role=MembershipRole.OWNER))
        await update_membership(first_session, current_owner, MembershipUpdate(role=MembershipRole.MEMBER))
        first_pid = await first_session.scalar(text("SELECT pg_backend_pid()"))
        second_pid = await second_session.scalar(text("SELECT pg_backend_pid()"))
        assert isinstance(first_pid, int)
        assert isinstance(second_pid, int)
        user_delete = asyncio.create_task(delete_user(second_session, promoted_user))
        try:
            await wait_for_session_blocker(session_maker, second_pid, first_pid)
        finally:
            await first_session.commit()
            await asyncio.wait_for(asyncio.gather(user_delete, return_exceptions=True), timeout=10)
        with pytest.raises(LastOwnerError, match="Cannot remove the last owner"):
            await asyncio.wait_for(user_delete, timeout=10)
        await second_session.rollback()

    assert organization.id is not None
    await _assert_one_owner_per_organization(session_maker, [organization.id])


@pytest.mark.asyncio
async def test_user_deletions_lock_shared_organizations_in_order(
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    """Two user deletions sharing two organizations leave one owner in each."""
    first_id, second_id, organization_ids, _, _ = await _seed_service_owner_set(session_maker, 2)
    async with session_maker() as first_session, session_maker() as second_session:
        first_user = await first_session.get(User, first_id)
        second_user = await second_session.get(User, second_id)
        assert first_user is not None
        assert second_user is not None
        await delete_user(first_session, first_user)
        first_pid = await first_session.scalar(text("SELECT pg_backend_pid()"))
        second_pid = await second_session.scalar(text("SELECT pg_backend_pid()"))
        assert isinstance(first_pid, int)
        assert isinstance(second_pid, int)
        second_delete = asyncio.create_task(delete_user(second_session, second_user))
        try:
            await wait_for_session_blocker(session_maker, second_pid, first_pid)
        finally:
            await first_session.commit()
            await asyncio.wait_for(asyncio.gather(second_delete, return_exceptions=True), timeout=10)
        with pytest.raises(LastOwnerError, match="Cannot remove the last owner"):
            await asyncio.wait_for(second_delete, timeout=10)
        await second_session.rollback()
    await _assert_one_owner_per_organization(session_maker, organization_ids)


@pytest.mark.asyncio
async def test_two_owners_cannot_both_disable_themselves(
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    """Organization row locks and a fresh owner count preserve one enabled owner."""
    first_id, second_id, organization_ids, _, _ = await _seed_service_owner_set(session_maker, 1)
    async with session_maker() as first_session, session_maker() as second_session:
        first_user = await first_session.get(User, first_id)
        second_user = await second_session.get(User, second_id)
        assert first_user is not None
        assert second_user is not None
        await disable_self(first_session, first_id)
        first_pid = await first_session.scalar(text("SELECT pg_backend_pid()"))
        second_pid = await second_session.scalar(text("SELECT pg_backend_pid()"))
        assert isinstance(first_pid, int)
        assert isinstance(second_pid, int)
        second_disable = asyncio.create_task(disable_self(second_session, second_id))
        try:
            await wait_for_session_blocker(session_maker, second_pid, first_pid)
        finally:
            await first_session.commit()
            await asyncio.wait_for(asyncio.gather(second_disable, return_exceptions=True), timeout=10)
        with pytest.raises(SelfDisableLastOwnerError):
            await asyncio.wait_for(second_disable, timeout=10)
        await second_session.rollback()

    async with session_maker() as verification_session:
        enabled_users = list(
            (
                await verification_session.scalars(
                    select(User).where(col(User.id).in_([first_id, second_id]), col(User.enabled).is_(True))
                )
            ).all()
        )
    assert len(enabled_users) == 1
    await _assert_one_owner_per_organization(session_maker, organization_ids)


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["delete", "demote"])
async def test_self_disable_serializes_with_other_owner_removal(
    mutation: str,
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    """A concurrent delete or demotion cannot remove the remaining enabled owner."""
    first_id, second_id, organization_ids, _, second_membership_ids = await _seed_service_owner_set(session_maker, 1)
    async with session_maker() as disable_session, session_maker() as mutation_session:
        second_user = await mutation_session.get(User, second_id)
        second_membership = await mutation_session.get(Membership, second_membership_ids[0])
        assert second_user is not None
        assert second_membership is not None
        membership_to_demote = second_membership
        await disable_self(disable_session, first_id)
        disable_pid = await disable_session.scalar(text("SELECT pg_backend_pid()"))
        mutation_pid = await mutation_session.scalar(text("SELECT pg_backend_pid()"))
        assert isinstance(disable_pid, int)
        assert isinstance(mutation_pid, int)

        async def remove_owner() -> None:
            if mutation == "delete":
                await delete_user(mutation_session, second_user)
            else:
                await update_membership(
                    mutation_session,
                    membership_to_demote,
                    MembershipUpdate(role=MembershipRole.MEMBER),
                )

        owner_mutation = asyncio.create_task(remove_owner())
        try:
            await wait_for_session_blocker(session_maker, mutation_pid, disable_pid)
        finally:
            await disable_session.commit()
            await asyncio.wait_for(asyncio.gather(owner_mutation, return_exceptions=True), timeout=10)
        with pytest.raises(LastOwnerError):
            await asyncio.wait_for(owner_mutation, timeout=10)
        await mutation_session.rollback()

    async with session_maker() as verification_session:
        stored_first = await verification_session.get(User, first_id)
        stored_second = await verification_session.get(User, second_id)
        second_membership = await verification_session.scalar(
            select(Membership).where(
                col(Membership.user_id) == second_id,
                col(Membership.organization_id) == organization_ids[0],
            )
        )
    assert stored_first is not None
    assert stored_first.enabled is False
    assert stored_second is not None
    assert stored_second.enabled is True
    assert second_membership is not None
    assert second_membership.role is MembershipRole.OWNER


@pytest.mark.asyncio
async def test_self_disable_and_organization_enable_recheck_stale_authority(
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    """An enable waiting behind self-disable cannot use the now-disabled actor."""
    user = User(name="Racing Recovery Owner", email=f"racing-recovery-{uuid4()}@example.com")
    organization = Organization(name=f"Racing Disabled Org {uuid4()}", enabled=False)
    async with session_maker.begin() as seed_session:
        seed_session.add_all([user, organization])
        await seed_session.flush()
        assert user.id is not None
        assert organization.id is not None
        seed_session.add(Membership(user_id=user.id, organization_id=organization.id, role=MembershipRole.OWNER))

    async with session_maker() as disable_session, session_maker() as enable_session:
        await disable_self(disable_session, user.id)
        disable_pid = await disable_session.scalar(text("SELECT pg_backend_pid()"))
        enable_pid = await enable_session.scalar(text("SELECT pg_backend_pid()"))
        assert isinstance(disable_pid, int)
        assert isinstance(enable_pid, int)
        enable_task = asyncio.create_task(
            set_organization_enabled(enable_session, organization.id, user.id, enabled=True)
        )
        try:
            await wait_for_session_blocker(session_maker, enable_pid, disable_pid)
        finally:
            await disable_session.commit()
            await asyncio.wait_for(asyncio.gather(enable_task, return_exceptions=True), timeout=10)
        with pytest.raises(OrganizationActionDeniedError, match="User is disabled"):
            await asyncio.wait_for(enable_task, timeout=10)
        await enable_session.rollback()

    async with session_maker() as verification_session:
        stored_user = await verification_session.get(User, user.id)
        stored_organization = await verification_session.get(Organization, organization.id)
    assert stored_user is not None
    assert stored_user.enabled is False
    assert stored_organization is not None
    assert stored_organization.enabled is False
