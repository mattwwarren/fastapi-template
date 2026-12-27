"""Cross-tenant refusals with the optional auth and tenant middleware left off.

The gateway admits a subject to a service; it grants nothing inside a tenant.
These requests carry genuine gateway identity headers for a member of one
organization and aim every tenant route at another one.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import col

from fastapi_template.core.auth import AuthMiddleware
from fastapi_template.core.storage import get_storage_service
from fastapi_template.core.storage_providers import LocalStorageService
from fastapi_template.core.tenants import TenantIsolationMiddleware
from fastapi_template.models.document import Document
from fastapi_template.models.membership import Membership, MembershipRole
from fastapi_template.models.organization import Organization
from fastapi_template.models.user import User

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

TenantFactory = Callable[..., Awaitable[tuple[Organization, User]]]


@dataclass(frozen=True)
class Tenants:
    """A member of one organization and another organization to attack."""

    headers: dict[str, str]
    own_org: UUID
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


async def _snapshot(session_maker: async_sessionmaker[AsyncSession]) -> list[object]:
    async with session_maker() as session:
        counts = [
            await session.scalar(select(func.count()).select_from(model))
            for model in (Organization, Membership, Document, User)
        ]
        names = list((await session.scalars(select(col(Organization.name)).order_by(col(Organization.name)))).all())
        roles = list(
            (
                await session.execute(select(col(Membership.id), col(Membership.role)).order_by(col(Membership.id)))
            ).all()
        )
    return [counts, names, roles]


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
        "POST /documents",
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
    before = await _snapshot(session_maker)

    if path == "/documents":
        response = await gateway_client.post(url, headers=headers, files={"file": ("x.txt", b"x", "text/plain")})
    else:
        response = await gateway_client.request(method, url, headers=headers, json=body)

    expected_status = {
        "none": HTTPStatus.BAD_REQUEST,
        "own": HTTPStatus.NOT_FOUND,
        "other": HTTPStatus.FORBIDDEN,
    }[selector]
    assert response.status_code == expected_status, response.text
    assert "Other" not in response.text
    assert "secret.txt" not in response.text
    assert await _snapshot(session_maker) == before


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
        "/memberships?page=3&size=1",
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
    before = await _snapshot(session_maker)
    refused = await gateway_client.post("/memberships", headers=headers, json=payload)
    assert refused.status_code == HTTPStatus.FORBIDDEN, refused.text
    assert refused.json()["detail"] == "Only an owner can grant the owner role"
    assert await _snapshot(session_maker) == before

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


async def test_gateway_denied_upload_has_no_storage_or_database_side_effects(
    gateway_client: AsyncClient,
    session_maker: async_sessionmaker[AsyncSession],
    tenants: Tenants,
    tmp_path: Path,
) -> None:
    storage_path = tmp_path / "gateway-storage"
    before_rows = await _snapshot(session_maker)
    before_files = _stored_files(storage_path)

    response = await gateway_client.post(
        "/documents",
        headers=tenants.headers,
        files={"file": ("unauthorized.txt", b"secret", "text/plain")},
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST, response.text
    assert await _snapshot(session_maker) == before_rows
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
    before = await _snapshot(session_maker)

    response = await gateway_client.request(
        method, path.format(other_user=tenants.other_user), headers=headers, json=body
    )

    assert response.status_code == HTTPStatus.FORBIDDEN, response.text
    assert response.json()["detail"] == "User is not a member of the selected organization"
    assert await _snapshot(session_maker) == before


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
        "invalid_org_selector",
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
    before = await _snapshot(session_maker)

    response = await gateway_client.request(
        method, f"/users/{tenants.other_user}", headers=headers, json={"name": "taken over"}
    )

    assert response.status_code == HTTPStatus.FORBIDDEN, response.text
    assert await _snapshot(session_maker) == before
