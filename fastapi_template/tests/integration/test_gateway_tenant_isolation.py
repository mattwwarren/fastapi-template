"""Cross-tenant refusals with the optional auth and tenant middleware left off.

The gateway admits a subject to a service; it grants nothing inside a tenant.
These requests carry genuine gateway identity headers for a member of one
organization and aim every tenant route at another one.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import col
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import Response
from starlette.types import Message, Receive, Scope, Send

from fastapi_template.api import organizations as organizations_api
from fastapi_template.api import users as users_api
from fastapi_template.core.activity_logging import log_activity
from fastapi_template.core.auth import AuthMiddleware
from fastapi_template.core.storage import get_storage_service
from fastapi_template.core.storage_providers import LocalStorageService
from fastapi_template.core.tenants import TenantContext, TenantIsolationMiddleware, require_tenant_context
from fastapi_template.main import _restore_socket_slash
from fastapi_template.models.activity_log import ActivityAction, ActivityLog
from fastapi_template.models.document import Document
from fastapi_template.models.membership import Membership, MembershipRole
from fastapi_template.models.organization import Organization, OrganizationRead
from fastapi_template.models.shared import CurrentUser
from fastapi_template.models.user import User
from fastapi_template.services.identity_service import IdentityResolver
from fastapi_template.services.organization_service import (
    list_users_for_organization,
    list_users_for_organizations,
)
from fastapi_template.tests.conftest import snapshot_tenant_state

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

TenantFactory = Callable[..., Awaitable[tuple[Organization, User]]]


@dataclass(frozen=True)
class Tenants:
    """A member of one organization and another organization to attack."""

    headers: dict[str, str]
    own_org: UUID
    own_user: UUID
    other_org: UUID
    other_user: UUID
    other_membership: UUID
    other_document: UUID


@dataclass(frozen=True)
class MultiOrgTenants:
    """Mapped caller with distinguishable populations in two organizations."""

    headers: dict[str, str]
    organization_a: UUID
    organization_b: UUID
    caller_id: UUID
    peer_a_name: str
    peer_a_email: str
    peer_b_name: str
    peer_b_email: str


@pytest.fixture
async def tenants(tenant_factory: TenantFactory, session: AsyncSession) -> Tenants:
    identity_id = uuid4()
    own, member = await tenant_factory("Own", "Member", "member@example.com", kratos_identity_id=identity_id)
    other, stranger = await tenant_factory("Other", "Stranger", "stranger@example.com", kratos_identity_id=uuid4())
    assert own.id is not None
    assert other.id is not None
    assert member.id is not None
    assert stranger.id is not None
    own_membership = await session.scalar(select(Membership).where(col(Membership.organization_id) == own.id))
    membership = await session.scalar(select(Membership).where(col(Membership.organization_id) == other.id))
    assert own_membership is not None
    own_membership.role = MembershipRole.OWNER
    assert membership is not None
    assert membership.id is not None
    document = Document(
        filename="secret.txt",
        content_type="text/plain",
        file_size=6,
        organization_id=other.id,
        storage_path=f"{other.id}/secret.txt",
        storage_url="file:///secret.txt",
    )
    session.add(document)
    await session.commit()
    assert document.id is not None
    return Tenants(
        headers={"X-User-ID": str(identity_id), "X-Email": "member@example.com"},
        own_org=own.id,
        own_user=member.id,
        other_org=other.id,
        other_user=stranger.id,
        other_membership=membership.id,
        other_document=document.id,
    )


@pytest.fixture
async def gateway_client(app: FastAPI, tmp_path: Path) -> AsyncGenerator[AsyncClient]:
    """The application as built, trusting its gateway, with no test identity injection."""
    app.state.settings = app.state.settings.model_copy(update={"trust_gateway_identity_headers": True})
    installed: list[object] = [middleware.cls for middleware in app.user_middleware]
    assert AuthMiddleware not in installed
    assert TenantIsolationMiddleware not in installed
    storage_path = tmp_path / "gateway-storage"
    app.dependency_overrides[get_storage_service] = lambda: LocalStorageService(base_path=str(storage_path))
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
    finally:
        app.dependency_overrides.pop(get_storage_service, None)


@pytest.fixture
async def multi_org_tenants(tenant_factory: TenantFactory, session: AsyncSession) -> MultiOrgTenants:
    identity_id = uuid4()
    organization_b, _peer_b = await tenant_factory("Org B", "First B Peer", "first-b@example.com")
    assert organization_b.id is not None
    organization_a, caller = await tenant_factory(
        "Org A",
        "Mapped Caller",
        "mapped-caller@example.com",
        kratos_identity_id=identity_id,
        additional_organization_ids=[organization_b.id],
    )
    assert organization_a.id is not None
    assert caller.id is not None

    peer_a_name = "A Only Peer"
    peer_a_email = "a-only@example.com"
    peer_b_name = "B Only Peer"
    peer_b_email = "b-only@example.com"
    peer_a = User(name=peer_a_name, email=peer_a_email)
    peer_b = User(name=peer_b_name, email=peer_b_email)
    session.add_all([peer_a, peer_b])
    await session.flush()
    assert peer_a.id is not None
    assert peer_b.id is not None
    session.add_all(
        [
            Membership(user_id=peer_a.id, organization_id=organization_a.id),
            Membership(user_id=peer_b.id, organization_id=organization_b.id),
        ]
    )
    await session.commit()
    return MultiOrgTenants(
        headers={"X-User-ID": str(identity_id), "X-Email": "mapped-caller@example.com"},
        organization_a=organization_a.id,
        organization_b=organization_b.id,
        caller_id=caller.id,
        peer_a_name=peer_a_name,
        peer_a_email=peer_a_email,
        peer_b_name=peer_b_name,
        peer_b_email=peer_b_email,
    )


@pytest.mark.parametrize("selector", ["none", "own", "other"])
@pytest.mark.parametrize(
    "route",
    [
        "GET /organizations/{other_org}",
        "PATCH /organizations/{other_org}",
        "DELETE /organizations/{other_org}",
        "POST /memberships",
        "PATCH /memberships/{other_membership}",
        "DELETE /memberships/{other_membership}",
        "GET /documents/{other_document}",
        "DELETE /documents/{other_document}",
    ],
)
async def test_tenant_routes_stay_closed_without_the_optional_middleware(
    gateway_client: AsyncClient,
    session_maker: async_sessionmaker[AsyncSession],
    tenants: Tenants,
    selector: str,
    route: str,
) -> None:
    method, path = route.split()
    headers = dict(tenants.headers)
    if selector != "none":
        headers["X-Selected-Org"] = str(tenants.own_org if selector == "own" else tenants.other_org)
    url = path.format(
        other_org=tenants.other_org,
        other_membership=tenants.other_membership,
        other_document=tenants.other_document,
    )
    body: dict[str, str] | None = None
    if method == "POST" and path == "/memberships":
        body = {"user_id": str(tenants.other_user), "organization_id": str(tenants.other_org), "role": "member"}
    elif method in {"POST", "PATCH"}:
        body = {"name": "taken over", "role": "owner"}
    before = await snapshot_tenant_state(session_maker)

    response = await gateway_client.request(method, url, headers=headers, json=body)

    expected_status = {
        "none": HTTPStatus.BAD_REQUEST,
        "own": HTTPStatus.NOT_FOUND,
        "other": HTTPStatus.FORBIDDEN,
    }[selector]
    assert response.status_code == expected_status, response.text
    assert "Other" not in response.text
    assert "secret.txt" not in response.text
    assert await snapshot_tenant_state(session_maker) == before


async def test_gateway_organization_discovery_is_metadata_only_until_selection(
    gateway_client: AsyncClient,
    multi_org_tenants: MultiOrgTenants,
) -> None:
    response = await gateway_client.get("/organizations", headers=multi_org_tenants.headers)

    assert response.status_code == HTTPStatus.OK, response.text
    body = response.json()
    organizations = {item["id"]: item for item in body["items"]}
    assert set(organizations) == {
        str(multi_org_tenants.organization_a),
        str(multi_org_tenants.organization_b),
    }
    assert body["total"] == 2
    assert all(item["users"] == [] for item in organizations.values())
    assert multi_org_tenants.peer_a_name not in response.text
    assert multi_org_tenants.peer_a_email not in response.text
    assert multi_org_tenants.peer_b_name not in response.text
    assert multi_org_tenants.peer_b_email not in response.text

    selected = await gateway_client.get(
        "/organizations",
        headers={**multi_org_tenants.headers, "X-Selected-Org": str(multi_org_tenants.organization_a)},
    )

    assert selected.status_code == HTTPStatus.OK, selected.text
    selected_organizations = {item["id"]: item for item in selected.json()["items"]}
    assert any(
        user["name"] == multi_org_tenants.peer_a_name
        for user in selected_organizations[str(multi_org_tenants.organization_a)]["users"]
    )
    assert selected_organizations[str(multi_org_tenants.organization_b)]["users"] == []
    assert multi_org_tenants.peer_b_name not in selected.text
    assert multi_org_tenants.peer_b_email not in selected.text


@dataclass(frozen=True)
class _OrganizationRecoveryDependencies:
    session: AsyncSession
    session_maker: async_sessionmaker[AsyncSession]
    tenant_factory: TenantFactory
    tmp_path: Path
    monkeypatch: pytest.MonkeyPatch


@pytest.fixture
def organization_recovery_dependencies(
    session: AsyncSession,
    session_maker: async_sessionmaker[AsyncSession],
    tenant_factory: TenantFactory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> _OrganizationRecoveryDependencies:
    return _OrganizationRecoveryDependencies(session, session_maker, tenant_factory, tmp_path, monkeypatch)


@dataclass(frozen=True)
class _GatewayRecoveryCase:
    organization_a: Organization
    caller: User
    organization_b: Organization
    peer_b: User
    owner_two: User
    peer_a: User
    admin_a_identity: UUID
    admin_a: User
    member_a: User
    peer_a_membership: Membership
    expansion: AsyncMock
    single_expansion: AsyncMock
    caller_headers: dict[str, str]
    owner_two_headers: dict[str, str]
    count_member_queries: Callable[[], AbstractContextManager[dict[str, int]]]


@dataclass(frozen=True)
class _RetainedDocument:
    document_id: UUID
    document_bytes: bytes
    storage_path: Path
    stored_files: set[Path]


async def _seed_gateway_recovery_case(
    dependencies: _OrganizationRecoveryDependencies,
    count_member_queries: Callable[[], AbstractContextManager[dict[str, int]]],
) -> _GatewayRecoveryCase:
    identity_id = uuid4()
    organization_a, caller = await dependencies.tenant_factory(
        "Recovery Organization A",
        "Recovery Owner",
        "recovery-owner@example.com",
        kratos_identity_id=identity_id,
    )
    organization_b, peer_b = await dependencies.tenant_factory(
        "Recovery Organization B",
        "Recovery B Peer",
        "recovery-b-peer@example.com",
        kratos_identity_id=uuid4(),
    )
    owner_two_identity = uuid4()
    owner_two = User(
        name="Second Recovery Owner",
        email="recovery-owner-two@example.com",
        kratos_identity_id=owner_two_identity,
    )
    peer_a = User(name="Recovery A Peer", email="recovery-a-peer@example.com")
    admin_a_identity = uuid4()
    admin_a = User(
        name="Recovery A Admin",
        email="recovery-a-admin@example.com",
        kratos_identity_id=admin_a_identity,
    )
    member_a = User(
        name="Recovery A Member",
        email="recovery-a-member@example.com",
        kratos_identity_id=uuid4(),
    )
    session = dependencies.session
    session.add_all([owner_two, peer_a, admin_a, member_a])
    await session.flush()
    assert organization_a.id is not None
    assert organization_b.id is not None
    assert caller.id is not None
    assert owner_two.id is not None
    assert peer_a.id is not None
    assert admin_a.id is not None
    assert member_a.id is not None
    caller_membership = await session.scalar(
        select(Membership).where(
            col(Membership.user_id) == caller.id,
            col(Membership.organization_id) == organization_a.id,
        )
    )
    assert caller_membership is not None
    caller_membership.role = MembershipRole.OWNER
    session.add_all(
        [
            Membership(user_id=owner_two.id, organization_id=organization_a.id, role=MembershipRole.OWNER),
            Membership(user_id=peer_a.id, organization_id=organization_a.id),
            Membership(user_id=admin_a.id, organization_id=organization_a.id, role=MembershipRole.ADMIN),
            Membership(user_id=caller.id, organization_id=organization_b.id, role=MembershipRole.MEMBER),
            Membership(user_id=member_a.id, organization_id=organization_a.id),
        ]
    )
    await session.commit()
    assert peer_b.id is not None
    peer_a_membership = await session.scalar(
        select(Membership).where(
            col(Membership.user_id) == peer_a.id,
            col(Membership.organization_id) == organization_a.id,
        )
    )
    assert peer_a_membership is not None
    assert peer_a_membership.id is not None

    expansion = AsyncMock(wraps=list_users_for_organizations)
    single_expansion = AsyncMock(wraps=list_users_for_organization)
    dependencies.monkeypatch.setattr(organizations_api, "list_users_for_organizations", expansion)
    dependencies.monkeypatch.setattr(organizations_api, "list_users_for_organization", single_expansion)
    caller_headers = {"X-User-ID": str(identity_id), "X-Email": caller.email}
    owner_two_headers = {"X-User-ID": str(owner_two_identity), "X-Email": owner_two.email}
    return _GatewayRecoveryCase(
        organization_a,
        caller,
        organization_b,
        peer_b,
        owner_two,
        peer_a,
        admin_a_identity,
        admin_a,
        member_a,
        peer_a_membership,
        expansion,
        single_expansion,
        caller_headers,
        owner_two_headers,
        count_member_queries,
    )


async def _assert_gateway_initial_discovery(client: AsyncClient, case: _GatewayRecoveryCase) -> None:
    absent_credentials = await client.get("/organizations")
    assert absent_credentials.status_code == HTTPStatus.UNAUTHORIZED
    with case.count_member_queries() as unselected_queries:
        unselected = await client.get("/organizations", headers=case.caller_headers)
    assert unselected_queries["members"] == 0
    assert unselected.status_code == HTTPStatus.OK, unselected.text
    assert all(item["users"] == [] for item in unselected.json()["items"])
    unselected_items = {item["id"]: item for item in unselected.json()["items"]}
    assert unselected_items[str(case.organization_a.id)]["caller_role"] == MembershipRole.OWNER.value
    assert unselected_items[str(case.organization_b.id)]["caller_role"] == MembershipRole.MEMBER.value
    assert case.peer_a.name not in unselected.text
    assert case.peer_b.name not in unselected.text
    case.expansion.assert_not_awaited()

    with case.count_member_queries() as selected_queries:
        selected_enabled = await client.get(
            "/organizations",
            headers={**case.caller_headers, "X-Selected-Org": str(case.organization_b.id)},
        )
    # Positive control: the counter sees the expansion of a selected, enabled organization.
    assert selected_queries["members"] == 1
    assert selected_enabled.status_code == HTTPStatus.OK, selected_enabled.text
    enabled_items = {item["id"]: item for item in selected_enabled.json()["items"]}
    assert enabled_items[str(case.organization_a.id)]["caller_role"] == MembershipRole.OWNER.value
    assert enabled_items[str(case.organization_b.id)]["caller_role"] == MembershipRole.MEMBER.value
    assert any(user["name"] == case.peer_b.name for user in enabled_items[str(case.organization_b.id)]["users"])
    assert enabled_items[str(case.organization_a.id)]["users"] == []
    assert case.peer_a.name not in selected_enabled.text
    assert case.expansion.await_count == 1


async def _upload_retained_document(
    client: AsyncClient,
    case: _GatewayRecoveryCase,
    dependencies: _OrganizationRecoveryDependencies,
) -> _RetainedDocument:
    storage_path = dependencies.tmp_path / "gateway-storage"
    document_bytes = b"retained while organization is disabled"
    upload = await client.post(
        "/documents",
        headers={**case.caller_headers, "X-Selected-Org": str(case.organization_a.id)},
        files={"file": ("retained.txt", document_bytes, "text/plain")},
    )
    assert upload.status_code == HTTPStatus.CREATED, upload.text
    stored_files = _stored_files(storage_path)
    assert stored_files
    return _RetainedDocument(UUID(upload.json()["id"]), document_bytes, storage_path, stored_files)


async def _assert_gateway_disable_refusals_and_disable(client: AsyncClient, case: _GatewayRecoveryCase) -> None:
    organization_a = case.organization_a
    caller_headers = case.caller_headers
    missing_selection = await client.post(f"/organizations/{organization_a.id}/disable", headers=caller_headers)
    wrong_target = await client.post(
        f"/organizations/{organization_a.id}/disable",
        headers={**caller_headers, "X-Selected-Org": str(case.organization_b.id)},
    )
    conflicting_selection = await client.get(
        f"/organizations?org_id={organization_a.id}",
        headers={**caller_headers, "X-Selected-Org": str(case.organization_b.id)},
    )
    member_disable = await client.post(
        f"/organizations/{organization_a.id}/disable",
        headers={
            "X-User-ID": str(case.member_a.kratos_identity_id),
            "X-Email": case.member_a.email,
            "X-Selected-Org": str(organization_a.id),
        },
    )
    assert missing_selection.status_code == HTTPStatus.BAD_REQUEST
    # The caller is only a MEMBER of the selected organization.
    assert wrong_target.status_code == HTTPStatus.FORBIDDEN
    assert conflicting_selection.status_code == HTTPStatus.FORBIDDEN
    assert member_disable.status_code == HTTPStatus.FORBIDDEN

    selected_headers = {**caller_headers, "X-Selected-Org": str(organization_a.id)}
    disabled = await client.post(f"/organizations/{organization_a.id}/disable", headers=selected_headers)
    repeated_disable = await client.post(f"/organizations/{organization_a.id}/disable", headers=selected_headers)
    assert disabled.status_code == HTTPStatus.NO_CONTENT, disabled.text
    assert repeated_disable.status_code == HTTPStatus.NO_CONTENT, repeated_disable.text


async def _assert_gateway_disabled_resource_denials(
    client: AsyncClient,
    case: _GatewayRecoveryCase,
    document: _RetainedDocument,
    session: AsyncSession,
) -> None:
    organization_a = case.organization_a
    organization_b = case.organization_b
    caller_headers = case.caller_headers
    member_headers = {"X-User-ID": str(case.member_a.kratos_identity_id), "X-Email": case.member_a.email}
    member_selection = {**member_headers, "X-Selected-Org": str(organization_a.id)}
    failed_recovery = await client.post(f"/organizations/{organization_a.id}/enable", headers=member_selection)
    disabled_member_get = await client.get(f"/organizations/{organization_a.id}", headers=member_selection)
    assert failed_recovery.status_code == HTTPStatus.FORBIDDEN
    assert disabled_member_get.status_code == HTTPStatus.FORBIDDEN

    denied_download = await client.get(
        f"/documents/{document.document_id}", headers={**caller_headers, "X-Selected-Org": str(organization_a.id)}
    )
    denied_delete = await client.delete(
        f"/documents/{document.document_id}", headers={**caller_headers, "X-Selected-Org": str(organization_a.id)}
    )
    cross_tenant_document = await client.get(
        f"/documents/{document.document_id}", headers={**caller_headers, "X-Selected-Org": str(organization_b.id)}
    )
    cross_tenant_organization = await client.get(
        f"/organizations/{organization_a.id}",
        headers={**caller_headers, "X-Selected-Org": str(organization_b.id)},
    )
    cross_tenant_memberships = await client.get(
        "/memberships", headers={**caller_headers, "X-Selected-Org": str(organization_b.id)}
    )
    cross_tenant_user = await client.get(
        f"/users/{case.peer_a.id}", headers={**caller_headers, "X-Selected-Org": str(organization_b.id)}
    )
    assert denied_download.status_code == HTTPStatus.FORBIDDEN
    assert denied_delete.status_code == HTTPStatus.FORBIDDEN
    assert cross_tenant_document.status_code == HTTPStatus.NOT_FOUND
    assert cross_tenant_organization.status_code == HTTPStatus.NOT_FOUND
    assert cross_tenant_memberships.status_code == HTTPStatus.OK, cross_tenant_memberships.text
    assert all(item["organization_id"] == str(organization_b.id) for item in cross_tenant_memberships.json()["items"])
    assert case.peer_a_membership.id not in {item["id"] for item in cross_tenant_memberships.json()["items"]}
    assert cross_tenant_user.status_code == HTTPStatus.NOT_FOUND

    disabled_selection = {**caller_headers, "X-Selected-Org": str(organization_a.id)}
    denied_upload = await client.post(
        "/documents",
        headers=disabled_selection,
        files={"file": ("blocked.txt", b"must stay out", "text/plain")},
    )
    disabled_memberships = await client.get("/memberships", headers=disabled_selection)
    disabled_member_expansion = await client.get(f"/users/{case.peer_a.id}", headers=disabled_selection)
    disabled_membership_create = await client.post(
        "/memberships",
        headers=disabled_selection,
        json={"user_id": str(case.peer_b.id), "organization_id": str(organization_a.id), "role": "member"},
    )
    disabled_membership_patch = await client.patch(
        f"/memberships/{case.peer_a_membership.id}", headers=disabled_selection, json={"role": "member"}
    )
    disabled_membership_delete = await client.delete(
        f"/memberships/{case.peer_a_membership.id}", headers=disabled_selection
    )
    assert await session.get(Document, document.document_id) is not None
    assert denied_upload.status_code == HTTPStatus.FORBIDDEN
    assert disabled_memberships.status_code == HTTPStatus.FORBIDDEN
    assert disabled_member_expansion.status_code == HTTPStatus.FORBIDDEN
    assert disabled_membership_create.status_code == HTTPStatus.FORBIDDEN
    assert disabled_membership_patch.status_code == HTTPStatus.FORBIDDEN
    assert disabled_membership_delete.status_code == HTTPStatus.FORBIDDEN
    assert _stored_files(document.storage_path) == document.stored_files


async def _assert_gateway_disabled_discovery(client: AsyncClient, case: _GatewayRecoveryCase) -> UUID:
    first_page = await client.get("/organizations?page=1&size=1", headers=case.caller_headers)
    second_page = await client.get("/organizations?page=2&size=1", headers=case.caller_headers)
    assert first_page.status_code == HTTPStatus.OK, first_page.text
    assert second_page.status_code == HTTPStatus.OK, second_page.text
    assert first_page.json()["total"] == 2
    assert second_page.json()["total"] == 2
    assert len(first_page.json()["items"]) == 1
    assert len(second_page.json()["items"]) == 1
    assert all(item["users"] == [] for item in first_page.json()["items"])
    assert all(item["users"] == [] for item in second_page.json()["items"])
    paged_items = {item["id"]: item for page in (first_page, second_page) for item in page.json()["items"]}
    assert paged_items[str(case.organization_a.id)]["caller_role"] == MembershipRole.OWNER.value
    assert paged_items[str(case.organization_b.id)]["caller_role"] == MembershipRole.MEMBER.value

    recovery = await client.get("/organizations", headers=case.owner_two_headers)
    assert recovery.status_code == HTTPStatus.OK, recovery.text
    disabled_item = next(item for item in recovery.json()["items"] if item["id"] == str(case.organization_a.id))
    assert disabled_item["enabled"] is False
    assert disabled_item["caller_role"] == MembershipRole.OWNER.value
    assert disabled_item["users"] == []
    listed_id = UUID(disabled_item["id"])

    member_headers = {"X-User-ID": str(case.member_a.kratos_identity_id), "X-Email": case.member_a.email}
    hidden_from_member = await client.get("/organizations", headers=member_headers)
    assert hidden_from_member.status_code == HTTPStatus.OK, hidden_from_member.text
    assert hidden_from_member.json()["total"] == 0
    admin_headers = {"X-User-ID": str(case.admin_a_identity), "X-Email": case.admin_a.email}
    hidden_from_admin = await client.get("/organizations", headers=admin_headers)
    assert hidden_from_admin.status_code == HTTPStatus.OK, hidden_from_admin.text
    assert hidden_from_admin.json()["total"] == 0
    assert str(case.organization_a.id) not in hidden_from_admin.text
    stranger_headers = {"X-User-ID": str(case.peer_b.kratos_identity_id), "X-Email": case.peer_b.email}
    hidden_from_stranger = await client.get("/organizations", headers=stranger_headers)
    assert hidden_from_stranger.status_code == HTTPStatus.OK, hidden_from_stranger.text
    assert str(case.organization_a.id) not in hidden_from_stranger.text

    expansions_before = case.expansion.await_count
    with case.count_member_queries() as disabled_queries:
        metadata_selection = await client.get(
            "/organizations", headers={**case.owner_two_headers, "X-Selected-Org": str(listed_id)}
        )
    assert disabled_queries["members"] == 0
    assert metadata_selection.status_code == HTTPStatus.OK, metadata_selection.text
    assert all(item["users"] == [] for item in metadata_selection.json()["items"])
    assert case.peer_a.name not in metadata_selection.text
    assert case.peer_b.name not in metadata_selection.text
    assert case.expansion.await_count == expansions_before
    disabled_get = await client.get(
        f"/organizations/{listed_id}", headers={**case.owner_two_headers, "X-Selected-Org": str(listed_id)}
    )
    assert disabled_get.status_code == HTTPStatus.OK, disabled_get.text
    assert disabled_get.json()["enabled"] is False
    assert disabled_get.json()["caller_role"] == MembershipRole.OWNER.value
    assert disabled_get.json()["users"] == []
    case.single_expansion.assert_not_awaited()
    return listed_id


async def _restore_gateway_organization(
    client: AsyncClient,
    case: _GatewayRecoveryCase,
    document: _RetainedDocument,
    listed_id: UUID,
) -> None:
    owner_selection = {**case.owner_two_headers, "X-Selected-Org": str(listed_id)}
    restored = await client.post(f"/organizations/{listed_id}/enable", headers=owner_selection)
    repeated_enable = await client.post(f"/organizations/{listed_id}/enable", headers=owner_selection)
    assert restored.status_code == HTTPStatus.NO_CONTENT, restored.text
    assert repeated_enable.status_code == HTTPStatus.NO_CONTENT, repeated_enable.text
    restored_get = await client.get(f"/organizations/{listed_id}", headers=owner_selection)
    assert restored_get.status_code == HTTPStatus.OK, restored_get.text
    assert restored_get.json()["enabled"] is True
    assert restored_get.json()["caller_role"] == MembershipRole.OWNER.value
    assert any(user["name"] == case.peer_a.name for user in restored_get.json()["users"])
    assert case.single_expansion.await_count == 1
    retained_download = await client.get(
        f"/documents/{document.document_id}",
        headers={**case.caller_headers, "X-Selected-Org": str(case.organization_a.id)},
    )
    assert retained_download.status_code == HTTPStatus.OK, retained_download.text
    assert retained_download.content == document.document_bytes
    assert _stored_files(document.storage_path) == document.stored_files


async def _assert_gateway_self_disable_and_audit(
    client: AsyncClient,
    session_maker: async_sessionmaker[AsyncSession],
    case: _GatewayRecoveryCase,
    listed_id: UUID,
) -> None:
    self_disable = await client.post("/users/me/disable", headers=case.caller_headers)
    retry_disabled_user = await client.get("/organizations", headers=case.caller_headers)
    assert self_disable.status_code == HTTPStatus.NO_CONTENT, self_disable.text
    assert retry_disabled_user.status_code == HTTPStatus.UNAUTHORIZED

    assert case.caller.id is not None
    assert case.owner_two.id is not None
    async with session_maker() as verification_session:
        organization_updates = list(
            (
                await verification_session.scalars(
                    select(ActivityLog).where(
                        col(ActivityLog.resource_id) == listed_id,
                        col(ActivityLog.resource_type) == "organization",
                        col(ActivityLog.action) == ActivityAction.UPDATE,
                    )
                )
            ).all()
        )
        stored_user = await verification_session.get(User, case.caller.id)
        user_updates = list(
            (
                await verification_session.scalars(
                    select(ActivityLog).where(
                        col(ActivityLog.resource_id) == case.caller.id,
                        col(ActivityLog.resource_type) == "user",
                        col(ActivityLog.action) == ActivityAction.UPDATE,
                    )
                )
            ).all()
        )
        stored_memberships = list(
            (
                await verification_session.scalars(
                    select(Membership).where(col(Membership.organization_id) == listed_id)
                )
            ).all()
        )
    assert len(organization_updates) == 2
    assert stored_user is not None
    assert stored_user.enabled is False
    assert len(user_updates) == 1
    assert user_updates[0].details == {"actor_user_id": str(case.caller.id), "enabled": False}
    assert {(row.details["actor_user_id"], row.details["enabled"]) for row in organization_updates} == {
        (str(case.caller.id), False),
        (str(case.owner_two.id), True),
    }
    assert {
        (membership.user_id, membership.role)
        for membership in stored_memberships
        if membership.user_id in {case.caller.id, case.owner_two.id}
    } == {
        (case.caller.id, MembershipRole.OWNER),
        (case.owner_two.id, MembershipRole.OWNER),
    }


async def test_gateway_owner_can_disable_discover_and_restore_organization(
    gateway_client: AsyncClient,
    organization_recovery_dependencies: _OrganizationRecoveryDependencies,
    count_member_queries: Callable[[], AbstractContextManager[dict[str, int]]],
) -> None:
    case = await _seed_gateway_recovery_case(organization_recovery_dependencies, count_member_queries)
    await _assert_gateway_initial_discovery(gateway_client, case)
    document = await _upload_retained_document(gateway_client, case, organization_recovery_dependencies)
    await _assert_gateway_disable_refusals_and_disable(gateway_client, case)
    await _assert_gateway_disabled_resource_denials(
        gateway_client,
        case,
        document,
        organization_recovery_dependencies.session,
    )
    listed_id = await _assert_gateway_disabled_discovery(gateway_client, case)
    await _restore_gateway_organization(gateway_client, case, document, listed_id)
    await _assert_gateway_self_disable_and_audit(
        gateway_client,
        organization_recovery_dependencies.session_maker,
        case,
        listed_id,
    )


async def test_access_operations_have_bodyless_openapi_contract(gateway_client: AsyncClient) -> None:
    openapi = (await gateway_client.get("/openapi.json")).json()
    expected = {
        ("/organizations/{organization_id}/disable", "post"): (
            "Disable the selected organization. Only an enabled owner can disable it. Members lose access to its "
            "resources, while enabled owners can still find the organization and re-enable it. Data and memberships "
            "are retained."
        ),
        ("/organizations/{organization_id}/enable", "post"): (
            "Re-enable the selected organization using the ID returned by organization discovery. Only an enabled "
            "owner can restore access. Existing memberships and roles are preserved."
        ),
        ("/users/me/disable", "post"): (
            "Disable your application account and access through all linked identities. No organization selection is "
            "required. Returns 409 if you are the only enabled owner of any enabled organization. Assign another "
            "enabled owner or disable that organization first."
        ),
    }
    for (path, method), description in expected.items():
        operation = openapi["paths"][path][method]
        assert operation["description"] == description
        assert "requestBody" not in operation
        assert "204" in operation["responses"]

    schemas = openapi["components"]["schemas"]
    assert schemas["OrganizationRead"]["properties"]["enabled"]["readOnly"] is True
    assert "OrganizationDiscoveryRead" not in schemas
    organization_schema = schemas["OrganizationRead"]
    caller_role_schema = organization_schema["properties"]["caller_role"]
    assert "caller_role" not in organization_schema["required"]
    assert OrganizationRead.model_fields["caller_role"].default is None
    assert caller_role_schema["description"] == (
        "The signed-in caller's membership role in this organization, regardless of which tenant is selected. "
        "Create and update responses include the role when known; otherwise this field is null, including for "
        "anonymous standalone access."
    )
    assert caller_role_schema["readOnly"] is True
    assert {"$ref": "#/components/schemas/MembershipRole"} in caller_role_schema["anyOf"]
    assert {"type": "null"} in caller_role_schema["anyOf"]
    assert schemas["MembershipRole"]["enum"] == ["owner", "admin", "member"]
    assert "enabled" not in schemas["OrganizationCreate"]["properties"]
    assert "enabled" not in schemas["OrganizationUpdate"]["properties"]
    assert "caller_role" not in schemas["OrganizationCreate"]["properties"]
    assert "caller_role" not in schemas["OrganizationUpdate"]["properties"]
    organization_path = openapi["paths"]["/organizations"]
    detail_path = openapi["paths"]["/organizations/{organization_id}"]
    list_schema_ref = organization_path["get"]["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
    detail_schema_ref = detail_path["get"]["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
    assert schemas[list_schema_ref.rsplit("/", 1)[-1]]["properties"]["items"]["items"]["$ref"] == (
        "#/components/schemas/OrganizationRead"
    )
    assert detail_schema_ref == "#/components/schemas/OrganizationRead"
    create_schema_ref = organization_path["post"]["responses"]["201"]["content"]["application/json"]["schema"]["$ref"]
    update_schema_ref = detail_path["patch"]["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
    assert create_schema_ref == "#/components/schemas/OrganizationRead"
    assert update_schema_ref == "#/components/schemas/OrganizationRead"
    assert "enabled" not in schemas["UserCreate"]["properties"]
    assert "enabled" not in schemas["UserUpdate"]["properties"]


async def test_flag_bearing_crud_payloads_cannot_change_access_state(
    gateway_client: AsyncClient,
    session: AsyncSession,
    tenant_factory: TenantFactory,
) -> None:
    organization, user = await tenant_factory(
        "Immutable Access Inputs", "Immutable Access Owner", "immutable-access@example.com", kratos_identity_id=uuid4()
    )
    assert organization.id is not None
    assert user.id is not None
    assert user.kratos_identity_id is not None
    headers = {
        "X-User-ID": str(user.kratos_identity_id),
        "X-Email": user.email,
        "X-Selected-Org": str(organization.id),
    }

    created = await gateway_client.post(
        "/organizations", headers=headers, json={"name": "Input Flag Org", "enabled": False}
    )
    assert created.status_code == HTTPStatus.CREATED, created.text
    created_id = UUID(created.json()["id"])
    assert created.json()["enabled"] is True
    updated_org = await gateway_client.patch(
        f"/organizations/{created_id}",
        headers={**headers, "X-Selected-Org": str(created_id)},
        json={"name": "Updated Input Flag Org", "enabled": False},
    )
    updated_user = await gateway_client.patch(
        f"/users/{user.id}", headers=headers, json={"name": "Still Enabled Owner", "enabled": False}
    )

    assert updated_org.status_code == HTTPStatus.OK, updated_org.text
    assert updated_org.json()["enabled"] is True
    assert updated_user.status_code == HTTPStatus.OK, updated_user.text
    assert "enabled" not in updated_user.json()
    # Column selects read the database; session.get would return the seeded identity-map object.
    assert await session.scalar(select(col(User.enabled)).where(col(User.id) == user.id)) is True
    assert await session.scalar(select(col(Organization.enabled)).where(col(Organization.id) == created_id)) is True


@pytest.mark.parametrize("operation", ["organization", "self"])
async def test_disable_rolls_back_when_the_activity_write_fails(
    gateway_client: AsyncClient,
    session_maker: async_sessionmaker[AsyncSession],
    tenant_factory: TenantFactory,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    organization, owner = await tenant_factory(
        "Rollback Organization", "Rollback Owner", "rollback-owner@example.com", kratos_identity_id=uuid4()
    )
    assert organization.id is not None
    assert owner.id is not None
    assert owner.kratos_identity_id is not None
    async with session_maker() as session:
        second_owner = User(name="Rollback Co-owner", email="rollback-co-owner@example.com")
        session.add(second_owner)
        await session.flush()
        assert second_owner.id is not None
        membership = await session.scalar(select(Membership).where(col(Membership.user_id) == owner.id))
        assert membership is not None
        membership.role = MembershipRole.OWNER
        session.add(Membership(user_id=second_owner.id, organization_id=organization.id, role=MembershipRole.OWNER))
        await session.commit()

    async def stage_then_fail(
        action: ActivityAction,
        resource_type: str,
        resource_id: UUID,
        details: dict[str, object],
        *,
        session: AsyncSession,
    ) -> None:
        # The flag change and the activity row are both in the transaction when it fails.
        await log_activity(action, resource_type, resource_id, details, session=session)
        await session.flush()
        message = "activity write failed"
        raise RuntimeError(message)

    failing = AsyncMock(side_effect=stage_then_fail)
    monkeypatch.setattr(organizations_api, "log_activity", failing)
    monkeypatch.setattr(users_api, "log_activity", failing)
    path = f"/organizations/{organization.id}/disable" if operation == "organization" else "/users/me/disable"
    headers = {
        "X-User-ID": str(owner.kratos_identity_id),
        "X-Email": owner.email,
        "X-Selected-Org": str(organization.id),
    }

    response = await gateway_client.post(path, headers=headers)

    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR, response.text
    failing.assert_awaited_once()
    async with session_maker() as verification_session:
        organization_enabled = await verification_session.scalar(
            select(col(Organization.enabled)).where(col(Organization.id) == organization.id)
        )
        owner_enabled = await verification_session.scalar(select(col(User.enabled)).where(col(User.id) == owner.id))
        activity_count = await verification_session.scalar(
            select(func.count())
            .select_from(ActivityLog)
            .where(
                col(ActivityLog.action) == ActivityAction.UPDATE,
                col(ActivityLog.resource_id).in_([organization.id, owner.id]),
            )
        )
    assert organization_enabled is True
    assert owner_enabled is True
    assert activity_count == 0


@pytest.mark.parametrize("organization_field", ["organization_a", "organization_b"])
async def test_gateway_membership_rows_and_totals_follow_selected_organization(
    gateway_client: AsyncClient,
    multi_org_tenants: MultiOrgTenants,
    organization_field: str,
) -> None:
    organization_id = (
        multi_org_tenants.organization_a
        if organization_field == "organization_a"
        else multi_org_tenants.organization_b
    )
    expected_total = 2 if organization_field == "organization_a" else 3
    response = await gateway_client.get(
        "/memberships?page=1&size=100",
        headers={**multi_org_tenants.headers, "X-Selected-Org": str(organization_id)},
    )

    assert response.status_code == HTTPStatus.OK, response.text
    body = response.json()
    assert body["total"] == expected_total
    assert {item["organization_id"] for item in body["items"]} == {str(organization_id)}

    empty_later_page = await gateway_client.get(
        f"/memberships?page={expected_total + 1}&size=1",
        headers={**multi_org_tenants.headers, "X-Selected-Org": str(organization_id)},
    )
    assert empty_later_page.status_code == HTTPStatus.OK, empty_later_page.text
    assert empty_later_page.json()["items"] == []
    assert empty_later_page.json()["total"] == expected_total


async def test_gateway_owner_role_grant_requires_selected_organization_owner(
    gateway_client: AsyncClient,
    session: AsyncSession,
    session_maker: async_sessionmaker[AsyncSession],
    tenant_factory: TenantFactory,
) -> None:
    identity_id = uuid4()
    organization, caller = await tenant_factory(
        "Role Grant Organization",
        "Role Grant Caller",
        "role-grant-caller@example.com",
        kratos_identity_id=identity_id,
    )
    other_organization, target = await tenant_factory("Role Grant Other", "Target", "role-target@example.com")
    assert organization.id is not None
    assert caller.id is not None
    assert other_organization.id is not None
    assert target.id is not None
    caller_membership = await session.scalar(
        select(Membership).where(
            col(Membership.user_id) == caller.id,
            col(Membership.organization_id) == organization.id,
        )
    )
    assert caller_membership is not None
    caller_membership.role = MembershipRole.ADMIN
    await session.commit()

    headers = {
        "X-User-ID": str(identity_id),
        "X-Email": caller.email,
        "X-Selected-Org": str(organization.id),
    }
    payload = {"user_id": str(target.id), "organization_id": str(organization.id), "role": "owner"}
    before = await snapshot_tenant_state(session_maker)
    refused = await gateway_client.post("/memberships", headers=headers, json=payload)
    assert refused.status_code == HTTPStatus.FORBIDDEN, refused.text
    assert refused.json()["detail"] == "Only an owner can grant the owner role"
    assert await snapshot_tenant_state(session_maker) == before

    caller_membership.role = MembershipRole.OWNER
    await session.commit()
    allowed = await gateway_client.post("/memberships", headers=headers, json=payload)
    assert allowed.status_code == HTTPStatus.CREATED, allowed.text
    assert allowed.json()["role"] == MembershipRole.OWNER


def _stored_files(storage_path: Path) -> set[Path]:
    """Inventory local gateway-test storage recursively, including empty ancestors."""
    if not storage_path.exists():
        return set()
    return {path.relative_to(storage_path) for path in storage_path.rglob("*") if path.is_file()}


@pytest.mark.parametrize("selector", ["none", "other"])
async def test_gateway_denied_upload_has_no_storage_or_database_side_effects(
    gateway_client: AsyncClient,
    session_maker: async_sessionmaker[AsyncSession],
    tenants: Tenants,
    tmp_path: Path,
    selector: str,
) -> None:
    expected_status = HTTPStatus.BAD_REQUEST if selector == "none" else HTTPStatus.FORBIDDEN
    storage_path = tmp_path / "gateway-storage"
    headers = dict(tenants.headers)
    if selector == "other":
        headers["X-Selected-Org"] = str(tenants.other_org)
    before_rows = await snapshot_tenant_state(session_maker)
    before_files = _stored_files(storage_path)

    response = await gateway_client.post(
        "/documents",
        headers=headers,
        files={"file": ("unauthorized.txt", b"secret", "text/plain")},
    )

    assert response.status_code == expected_status, response.text
    assert await snapshot_tenant_state(session_maker) == before_rows
    assert _stored_files(storage_path) == before_files


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/users"),
        ("GET", "/users/{other_user}"),
        ("POST", "/users"),
        ("PATCH", "/users/{other_user}"),
        ("DELETE", "/users/{other_user}"),
    ],
)
async def test_selecting_another_organization_is_refused(
    gateway_client: AsyncClient,
    session_maker: async_sessionmaker[AsyncSession],
    tenants: Tenants,
    method: str,
    path: str,
) -> None:
    headers = {**tenants.headers, "X-Selected-Org": str(tenants.other_org)}
    body = {"name": "taken over", "email": "new@example.com"} if method in {"POST", "PATCH"} else None
    before = await snapshot_tenant_state(session_maker)

    response = await gateway_client.request(
        method, path.format(other_user=tenants.other_user), headers=headers, json=body
    )

    assert response.status_code == HTTPStatus.FORBIDDEN, response.text
    assert response.json()["detail"] == "User is not a member of the selected organization"
    assert await snapshot_tenant_state(session_maker) == before


async def test_gateway_selector_failures_are_logged_without_input_values(
    gateway_client: AsyncClient,
    tenants: Tenants,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    empty_selector = await gateway_client.get(
        "/memberships",
        headers={**tenants.headers, "X-Selected-Org": ""},
    )
    duplicate_selector = await gateway_client.get(
        "/memberships",
        headers=[
            ("X-User-ID", tenants.headers["X-User-ID"]),
            ("X-Email", tenants.headers["X-Email"]),
            ("X-Selected-Org", str(tenants.own_org)),
            ("X-Selected-Org", str(tenants.own_org)),
        ],
    )

    assert empty_selector.status_code == HTTPStatus.BAD_REQUEST
    assert duplicate_selector.status_code == HTTPStatus.BAD_REQUEST
    refusals = [record for record in caplog.records if record.message == "access_refused"]
    assert [str(record.__dict__["reason"]) for record in refusals] == [
        "missing_org_selector",
        "invalid_org_selector",
    ]
    assert all(record.levelno == logging.WARNING for record in refusals)
    for record in refusals:
        assert not hasattr(record, "email")
        assert not hasattr(record, "subject")
        assert not hasattr(record, "token")
        assert not hasattr(record, "headers")


@pytest.mark.parametrize("method", ["PATCH", "DELETE"])
async def test_another_tenants_user_cannot_be_changed(
    gateway_client: AsyncClient,
    session_maker: async_sessionmaker[AsyncSession],
    tenants: Tenants,
    method: str,
) -> None:
    """Cover fastapi_template/api/users.py:160 (update) and :194 (delete) checks."""
    headers = {**tenants.headers, "X-Selected-Org": str(tenants.own_org)}
    before = await snapshot_tenant_state(session_maker)

    response = await gateway_client.request(
        method, f"/users/{tenants.other_user}", headers=headers, json={"name": "taken over"}
    )

    assert response.status_code == HTTPStatus.FORBIDDEN, response.text
    assert await snapshot_tenant_state(session_maker) == before


# Every registered route outside the public probes, by how the gateway scopes it.
TENANT_SELECTION_ROUTES = frozenset(
    {
        ("POST", "/organizations"),
        ("GET", "/organizations/{organization_id}"),
        ("PATCH", "/organizations/{organization_id}"),
        ("DELETE", "/organizations/{organization_id}"),
        ("POST", "/organizations/{organization_id}/disable"),
        ("POST", "/organizations/{organization_id}/enable"),
        ("POST", "/memberships"),
        ("GET", "/memberships"),
        ("PATCH", "/memberships/{membership_id}"),
        ("DELETE", "/memberships/{membership_id}"),
        ("POST", "/documents"),
        ("GET", "/documents/{document_id}"),
        ("DELETE", "/documents/{document_id}"),
    }
)
# Selection is optional here; users are scoped by their own queries.
SELECTION_OPTIONAL_ROUTES = frozenset(
    {
        ("GET", "/organizations"),
        ("POST", "/users/me/disable"),
        ("POST", "/users"),
        ("GET", "/users"),
        ("GET", "/users/{user_id}"),
        ("PATCH", "/users/{user_id}"),
        ("DELETE", "/users/{user_id}"),
        ("GET", "/users/debug/headers"),
    }
)
TENANT_ROUTE_PREFIXES = ("/organizations", "/memberships", "/documents", "/users")


async def test_every_gateway_tenant_route_is_classified(app: FastAPI) -> None:
    """A new tenant route must be added to a class, and so gets its refusals tested."""
    registered = {
        (method.upper(), path)
        for path, operations in app.openapi()["paths"].items()
        if path.startswith(TENANT_ROUTE_PREFIXES)
        for method in operations
    }
    # debug/headers is registered even where it is hidden from the schema.
    assert registered | {("GET", "/users/debug/headers")} == TENANT_SELECTION_ROUTES | SELECTION_OPTIONAL_ROUTES


@pytest.mark.parametrize("action", ["disable", "enable"])
async def test_gateway_owner_cannot_toggle_an_unselected_organization(
    gateway_client: AsyncClient,
    session: AsyncSession,
    tenants: Tenants,
    action: str,
) -> None:
    response = await gateway_client.post(
        f"/organizations/{tenants.other_org}/{action}",
        headers={**tenants.headers, "X-Selected-Org": str(tenants.own_org)},
    )

    assert response.status_code == HTTPStatus.NOT_FOUND, response.text
    assert await session.scalar(select(col(Organization.enabled)).where(col(Organization.id) == tenants.other_org))


@pytest.mark.parametrize("path", ["/organizations", "/users/me/disable"])
async def test_optional_selection_middleware_refuses_a_disabled_header_identity(
    app: FastAPI,
    session: AsyncSession,
    tenants: Tenants,
    path: str,
) -> None:
    """The middleware resolves headers itself here, and must answer 401 rather than fail."""
    app.state.settings = app.state.settings.model_copy(
        update={"trust_gateway_identity_headers": True, "enforce_tenant_isolation": True}
    )
    app.add_middleware(TenantIsolationMiddleware, configuration=app.state.settings)
    user = await session.scalar(select(User).where(col(User.email) == tenants.headers["X-Email"]))
    assert user is not None
    user.enabled = False
    await session.commit()
    method = "GET" if path == "/organizations" else "POST"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.request(method, path, headers=tenants.headers)

    assert response.status_code == HTTPStatus.UNAUTHORIZED, response.text


@pytest.mark.parametrize(("method", "path"), sorted(TENANT_SELECTION_ROUTES))
async def test_tenant_routes_require_a_selection(
    gateway_client: AsyncClient,
    session_maker: async_sessionmaker[AsyncSession],
    tenants: Tenants,
    method: str,
    path: str,
) -> None:
    url = path.format(organization_id=tenants.own_org, membership_id=uuid4(), document_id=uuid4())
    body = {"name": "x", "role": "member", "user_id": str(uuid4()), "organization_id": str(tenants.own_org)}
    files = {"file": ("x.txt", b"x", "text/plain")} if (method, path) == ("POST", "/documents") else None
    before = await snapshot_tenant_state(session_maker)

    response = await gateway_client.request(
        method, url, headers=tenants.headers, json=None if files else body, files=files
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST, response.text
    assert await snapshot_tenant_state(session_maker) == before


@pytest.mark.parametrize("repeated", ["X-User-ID", "X-Email"])
async def test_gateway_duplicate_identity_headers_are_refused(
    gateway_client: AsyncClient,
    tenants: Tenants,
    repeated: str,
) -> None:
    headers = [*tenants.headers.items(), ("X-Selected-Org", str(tenants.own_org))]
    control = await gateway_client.get("/memberships", headers=headers)

    response = await gateway_client.get("/memberships", headers=[*headers, (repeated, tenants.headers[repeated])])

    assert control.status_code == HTTPStatus.OK, control.text
    assert response.status_code == HTTPStatus.BAD_REQUEST, response.text


@pytest.mark.parametrize(
    ("disagreement", "expected_status"),
    [
        (None, HTTPStatus.OK),
        ("organization", HTTPStatus.FORBIDDEN),
        # The identity check refuses another user before the tenant comparison is reached.
        ("user", HTTPStatus.UNAUTHORIZED),
    ],
    ids=["matching", "other-organization", "other-user"],
)
async def test_gateway_headers_must_agree_with_the_tenant_middleware(
    app: FastAPI,
    multi_org_tenants: MultiOrgTenants,
    session: AsyncSession,
    disagreement: str | None,
    expected_status: HTTPStatus,
) -> None:
    other_identity = uuid4()
    session.add(User(name="Other Caller", email="other-caller@example.com", kratos_identity_id=other_identity))
    await session.commit()
    app.state.settings = app.state.settings.model_copy(
        update={"trust_gateway_identity_headers": True, "enforce_tenant_isolation": True}
    )
    app.add_middleware(TenantIsolationMiddleware, configuration=app.state.settings)

    @app.middleware("http")
    async def authenticated(request: Request, call_next: RequestResponseEndpoint) -> Response:
        request.state.user = CurrentUser(
            id=multi_org_tenants.caller_id, subject="token-subject", email="mapped-caller@example.com"
        )
        return await call_next(request)

    headers = dict(multi_org_tenants.headers)
    if disagreement == "organization":
        headers["X-Selected-Org"] = str(multi_org_tenants.organization_b)
    if disagreement == "user":
        headers = {"X-User-ID": str(other_identity), "X-Email": "other-caller@example.com"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/memberships?org_id={multi_org_tenants.organization_a}", headers=headers)

    assert response.status_code == expected_status, response.text


@pytest.mark.parametrize("identity", ["absent", "other"])
async def test_gateway_discovery_checks_headers_behind_an_authenticated_principal(
    app: FastAPI,
    session: AsyncSession,
    multi_org_tenants: MultiOrgTenants,
    identity: str,
) -> None:
    other_identity = uuid4()
    session.add(User(name="Other Caller", email="other-caller@example.com", kratos_identity_id=other_identity))
    await session.commit()
    app.state.settings = app.state.settings.model_copy(update={"trust_gateway_identity_headers": True})

    @app.middleware("http")
    async def authenticated(request: Request, call_next: RequestResponseEndpoint) -> Response:
        request.state.user = CurrentUser(
            id=multi_org_tenants.caller_id, subject="token-subject", email="mapped-caller@example.com"
        )
        return await call_next(request)

    headers = {}
    if identity == "other":
        headers = {"X-User-ID": str(other_identity), "X-Email": "other-caller@example.com"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/organizations", headers=headers)

    assert response.status_code == HTTPStatus.UNAUTHORIZED, response.text


@pytest.mark.parametrize("method", ["GET", "PATCH", "DELETE"])
async def test_gateway_owner_role_does_not_reach_another_membership(
    gateway_client: AsyncClient,
    session: AsyncSession,
    session_maker: async_sessionmaker[AsyncSession],
    multi_org_tenants: MultiOrgTenants,
    method: str,
) -> None:
    """Owner of the selected organization A, plain member of B: B stays out of reach."""
    membership = await session.scalar(
        select(Membership).where(
            col(Membership.user_id) == multi_org_tenants.caller_id,
            col(Membership.organization_id) == multi_org_tenants.organization_a,
        )
    )
    assert membership is not None
    membership.role = MembershipRole.OWNER
    await session.commit()
    headers = {**multi_org_tenants.headers, "X-Selected-Org": str(multi_org_tenants.organization_a)}
    body = {"name": "taken over"} if method == "PATCH" else None
    before = await snapshot_tenant_state(session_maker)

    response = await gateway_client.request(
        method, f"/organizations/{multi_org_tenants.organization_b}", headers=headers, json=body
    )

    assert response.status_code == HTTPStatus.NOT_FOUND, response.text
    assert await snapshot_tenant_state(session_maker) == before
    control = await gateway_client.request(
        method, f"/organizations/{multi_org_tenants.organization_a}", headers=headers, json=body
    )
    assert control.status_code == (HTTPStatus.NO_CONTENT if method == "DELETE" else HTTPStatus.OK), control.text


@pytest.mark.parametrize("path", ["/memberships", "/organizations"])
async def test_gateway_list_reads_the_snapshot_its_membership_was_checked_in(
    gateway_client: AsyncClient,
    session_maker: async_sessionmaker[AsyncSession],
    multi_org_tenants: MultiOrgTenants,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    """A membership committed after authorization must not appear in rows, totals or expanded users."""
    headers = {**multi_org_tenants.headers, "X-Selected-Org": str(multi_org_tenants.organization_a)}
    before = (await gateway_client.get(path, headers=headers)).json()
    resolve = IdentityResolver.membership_role
    committed: list[UUID] = []

    async def resolve_then_commit(
        resolver: IdentityResolver, session: AsyncSession, user_id: UUID, organization_id: UUID
    ) -> MembershipRole | None:
        role = await resolve(resolver, session, user_id, organization_id)
        if not committed:
            async with session_maker() as writer:
                late = User(name="Late Peer", email="late-peer@example.com")
                writer.add(late)
                await writer.flush()
                assert late.id is not None
                writer.add(Membership(user_id=late.id, organization_id=multi_org_tenants.organization_a))
                await writer.commit()
                committed.append(late.id)
        return role

    monkeypatch.setattr(IdentityResolver, "membership_role", resolve_then_commit)

    during = await gateway_client.get(path, headers=headers)

    assert committed
    assert during.status_code == HTTPStatus.OK, during.text
    assert during.json() == before
    after = await gateway_client.get(path, headers=headers)
    assert after.json() != before


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("bad-subject", "invalid_identity"),
        ("no-email", "invalid_identity"),
        ("unknown-subject", "unknown_identity"),
        ("bad-selector", "invalid_org_selector"),
        ("foreign-selector", "not_member"),
        ("foreign-target", "target_mismatch"),
    ],
)
async def test_gateway_refusals_name_their_reason_and_keep_input_values_out(
    gateway_client: AsyncClient,
    tenants: Tenants,
    caplog: pytest.LogCaptureFixture,
    case: str,
    reason: str,
) -> None:
    sentinel_email = "sentinel-email@example.com"
    sentinel_subject = "sentinel-subject" if case == "bad-subject" else str(uuid4())
    subject = tenants.headers["X-User-ID"]
    headers = {"X-User-ID": subject, "X-Email": sentinel_email, "X-Selected-Org": str(tenants.own_org)}
    path = "/memberships"
    sentinels = [sentinel_email, subject]
    if case in {"bad-subject", "unknown-subject"}:
        headers["X-User-ID"] = sentinel_subject
        sentinels.append(sentinel_subject)
    elif case == "no-email":
        del headers["X-Email"]
    elif case == "bad-selector":
        headers["X-Selected-Org"] = "sentinel-selector"
        sentinels.append("sentinel-selector")
    elif case == "foreign-selector":
        headers["X-Selected-Org"] = str(tenants.other_org)
    elif case == "foreign-target":
        path = f"/organizations/{tenants.other_org}"
    caplog.set_level(logging.DEBUG)

    if case == "foreign-target":
        headers["X-Request-ID"] = "request-correlation-sentinel"
    await gateway_client.get(path, headers=headers)

    refusals = [record for record in caplog.records if record.message == "access_refused"]
    assert [(str(record.__dict__["reason"]), record.__dict__["auth_source"]) for record in refusals] == [
        (reason, "trusted_headers")
    ]
    if case == "foreign-target":
        assert refusals[0].__dict__["user_id"] == str(tenants.own_user)
        assert refusals[0].__dict__["organization_id"] == str(tenants.own_org)
        assert refusals[0].__dict__["request_id"] == "request-correlation-sentinel"
    application = [record for record in caplog.records if record.name.startswith("fastapi_template")]
    logged = [str(value) for record in application for value in record.__dict__.values()]
    assert not [value for value in logged for sentinel in sentinels if sentinel in value]


async def test_discovery_without_memberships_is_empty_and_bad_selectors_are_not_absent(
    gateway_client: AsyncClient,
    session: AsyncSession,
) -> None:
    identity_id = uuid4()
    session.add(User(name="Lonely", email="lonely@example.com", kratos_identity_id=identity_id))
    await session.commit()
    headers = {"X-User-ID": str(identity_id), "X-Email": "lonely@example.com"}

    empty = await gateway_client.get("/organizations", headers=headers)
    malformed = await gateway_client.get("/organizations", headers={**headers, "X-Selected-Org": "nope"})
    anonymous = await gateway_client.get("/organizations")

    assert empty.status_code == HTTPStatus.OK, empty.text
    assert empty.json()["items"] == []
    assert empty.json()["total"] == 0
    assert malformed.status_code == HTTPStatus.BAD_REQUEST
    assert anonymous.status_code == HTTPStatus.UNAUTHORIZED


async def test_revoked_membership_closes_selection_and_discovery(
    gateway_client: AsyncClient,
    session: AsyncSession,
    multi_org_tenants: MultiOrgTenants,
) -> None:
    selected = {**multi_org_tenants.headers, "X-Selected-Org": str(multi_org_tenants.organization_a)}
    assert (await gateway_client.get("/memberships", headers=selected)).status_code == HTTPStatus.OK
    membership = await session.scalar(
        select(Membership).where(
            col(Membership.user_id) == multi_org_tenants.caller_id,
            col(Membership.organization_id) == multi_org_tenants.organization_a,
        )
    )
    assert membership is not None
    await session.delete(membership)
    await session.commit()

    refused = await gateway_client.get("/memberships", headers=selected)
    discovery = await gateway_client.get("/organizations", headers=multi_org_tenants.headers)

    assert refused.status_code == HTTPStatus.FORBIDDEN, refused.text
    assert [item["id"] for item in discovery.json()["items"]] == [str(multi_org_tenants.organization_b)]


async def test_selection_is_logged_once_and_only_after_validation(
    gateway_client: AsyncClient,
    multi_org_tenants: MultiOrgTenants,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    await gateway_client.get("/organizations", headers=multi_org_tenants.headers)
    await gateway_client.get("/memberships", headers={**multi_org_tenants.headers, "X-Selected-Org": str(uuid4())})
    assert not [record for record in caplog.records if record.message == "organization_selected"]

    await gateway_client.get(
        "/memberships",
        headers={**multi_org_tenants.headers, "X-Selected-Org": str(multi_org_tenants.organization_a)},
    )

    selections = [record for record in caplog.records if record.message == "organization_selected"]
    assert len(selections) == 1
    assert selections[0].levelno == logging.DEBUG
    assert selections[0].__dict__["user_id"] == str(multi_org_tenants.caller_id)
    assert selections[0].__dict__["organization_id"] == str(multi_org_tenants.organization_a)


async def test_authorized_upload_and_delete_reach_storage(
    gateway_client: AsyncClient,
    tenants: Tenants,
    tmp_path: Path,
) -> None:
    """Control for the denial checks: the observed directory receives real writes."""
    storage_path = tmp_path / "gateway-storage"
    headers = {**tenants.headers, "X-Selected-Org": str(tenants.own_org)}

    created = await gateway_client.post("/documents", headers=headers, files={"file": ("ok.txt", b"ok", "text/plain")})

    assert created.status_code == HTTPStatus.CREATED, created.text
    assert len(_stored_files(storage_path)) == 1
    deleted = await gateway_client.delete(f"/documents/{created.json()['id']}", headers=headers)
    assert deleted.status_code == HTTPStatus.NO_CONTENT, deleted.text
    assert _stored_files(storage_path) == set()


async def test_trust_off_refuses_gateway_headers_on_tenant_routes(
    app: FastAPI,
    multi_org_tenants: MultiOrgTenants,
) -> None:
    headers = {**multi_org_tenants.headers, "X-Selected-Org": str(multi_org_tenants.organization_a)}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        listing = await client.get("/organizations", headers=headers)
        members = await client.get("/memberships", headers=headers)

    assert listing.status_code == HTTPStatus.UNAUTHORIZED, listing.text
    assert members.status_code == HTTPStatus.UNAUTHORIZED, members.text


@pytest.mark.parametrize(
    "case",
    [
        (MembershipRole.OWNER, "organization_b", HTTPStatus.FORBIDDEN),
        (MembershipRole.ADMIN, "organization_a", HTTPStatus.FORBIDDEN),
        (MembershipRole.OWNER, "organization_a", HTTPStatus.CREATED),
    ],
    ids=["owner-elsewhere", "admin", "owner"],
)
async def test_owner_grant_without_gateway_trust_stays_inside_the_selected_organization(
    app: FastAPI,
    session: AsyncSession,
    session_maker: async_sessionmaker[AsyncSession],
    multi_org_tenants: MultiOrgTenants,
    case: tuple[MembershipRole, str, HTTPStatus],
) -> None:
    """The middleware's tenant decides which organization the caller's role covers."""
    caller_role, target_field, expected_status = case
    target = User(name="New Owner", email="new-owner@example.com")
    session.add(target)
    await session.commit()

    async def selected_tenant(request: Request) -> TenantContext:
        tenant = TenantContext(
            organization_id=multi_org_tenants.organization_a,
            user_id=multi_org_tenants.caller_id,
            role=caller_role,
        )
        request.state.tenant = tenant
        return tenant

    app.dependency_overrides[require_tenant_context] = selected_tenant
    organization_id = (
        multi_org_tenants.organization_a if target_field == "organization_a" else multi_org_tenants.organization_b
    )
    before = await snapshot_tenant_state(session_maker)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/memberships",
            json={"user_id": str(target.id), "organization_id": str(organization_id), "role": "owner"},
        )
    app.dependency_overrides.pop(require_tenant_context)

    assert response.status_code == expected_status, response.text
    if expected_status != HTTPStatus.CREATED:
        assert await snapshot_tenant_state(session_maker) == before


@pytest.mark.parametrize(
    ("kind", "requested", "served"),
    [
        ("websocket", "/ws/socket.io", "/ws/socket.io/"),
        ("http", "/ws/socket.io", "/ws/socket.io/"),
        ("websocket", "/ws/socket.io/", "/ws/socket.io/"),
        ("http", "/ws/socket.iox", "/ws/socket.iox"),
    ],
)
async def test_socket_endpoint_survives_a_dropped_trailing_slash(kind: str, requested: str, served: str) -> None:
    seen: list[str] = []

    async def inner(scope: Scope, _receive: Receive, _send: Send) -> None:
        seen.append(scope["path"])

    async def receive() -> Message:
        return {"type": f"{kind}.disconnect"}

    async def send(_message: Message) -> None:
        return None

    await _restore_socket_slash(inner)({"type": kind, "path": requested}, receive, send)

    assert seen == [served]
