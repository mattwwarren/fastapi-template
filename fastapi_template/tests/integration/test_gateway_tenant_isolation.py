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
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import col
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import Response
from starlette.types import Message, Receive, Scope, Send

from fastapi_template.core.auth import AuthMiddleware
from fastapi_template.core.storage import get_storage_service
from fastapi_template.core.storage_providers import LocalStorageService
from fastapi_template.core.tenants import TenantContext, TenantIsolationMiddleware, require_tenant_context
from fastapi_template.main import _restore_socket_slash
from fastapi_template.models.document import Document
from fastapi_template.models.membership import Membership, MembershipRole
from fastapi_template.models.organization import Organization
from fastapi_template.models.shared import CurrentUser
from fastapi_template.models.user import User
from fastapi_template.services.identity_service import IdentityResolver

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
    before_rows = await _snapshot(session_maker)
    before_files = _stored_files(storage_path)

    response = await gateway_client.post(
        "/documents",
        headers=headers,
        files={"file": ("unauthorized.txt", b"secret", "text/plain")},
    )

    assert response.status_code == expected_status, response.text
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
    before = await _snapshot(session_maker)

    response = await gateway_client.request(
        method, f"/users/{tenants.other_user}", headers=headers, json={"name": "taken over"}
    )

    assert response.status_code == HTTPStatus.FORBIDDEN, response.text
    assert await _snapshot(session_maker) == before


# Every registered route outside the public probes, by how the gateway scopes it.
TENANT_SELECTION_ROUTES = frozenset(
    {
        ("POST", "/organizations"),
        ("GET", "/organizations/{organization_id}"),
        ("PATCH", "/organizations/{organization_id}"),
        ("DELETE", "/organizations/{organization_id}"),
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
    before = await _snapshot(session_maker)

    response = await gateway_client.request(
        method, url, headers=tenants.headers, json=None if files else body, files=files
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST, response.text
    assert await _snapshot(session_maker) == before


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
    before = await _snapshot(session_maker)

    response = await gateway_client.request(
        method, f"/organizations/{multi_org_tenants.organization_b}", headers=headers, json=body
    )

    assert response.status_code == HTTPStatus.NOT_FOUND, response.text
    assert await _snapshot(session_maker) == before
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

    await gateway_client.get(path, headers=headers)

    refusals = [record for record in caplog.records if record.message == "access_refused"]
    assert [(str(record.__dict__["reason"]), record.__dict__["auth_source"]) for record in refusals] == [
        (reason, "trusted_headers")
    ]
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
    before = await _snapshot(session_maker)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/memberships",
            json={"user_id": str(target.id), "organization_id": str(organization_id), "role": "owner"},
        )
    app.dependency_overrides.pop(require_tenant_context)

    assert response.status_code == expected_status, response.text
    if expected_status != HTTPStatus.CREATED:
        assert await _snapshot(session_maker) == before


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
