"""Cross-tenant refusals with the optional auth and tenant middleware left off.

The gateway admits a subject to a service; it grants nothing inside a tenant.
These requests carry genuine gateway identity headers for a member of one
organization and aim every tenant route at another one.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass
from http import HTTPStatus
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import col

from fastapi_template.core.auth import AuthMiddleware
from fastapi_template.core.tenants import TenantIsolationMiddleware
from fastapi_template.models.document import Document
from fastapi_template.models.membership import Membership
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


@pytest.fixture
async def tenants(tenant_factory: TenantFactory, session: AsyncSession) -> Tenants:
    identity_id = uuid4()
    own, member = await tenant_factory("Own", "Member", "member@example.com", kratos_identity_id=identity_id)
    other, stranger = await tenant_factory("Other", "Stranger", "stranger@example.com", kratos_identity_id=uuid4())
    assert own.id is not None
    assert other.id is not None
    assert member.id is not None
    assert stranger.id is not None
    membership = await session.scalar(select(Membership).where(col(Membership.organization_id) == other.id))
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
async def gateway_client(app: FastAPI) -> AsyncGenerator[AsyncClient]:
    """The application as built, trusting its gateway, with no test identity injection."""
    app.state.settings = app.state.settings.model_copy(update={"trust_gateway_identity_headers": True})
    installed: list[object] = [middleware.cls for middleware in app.user_middleware]
    assert AuthMiddleware not in installed
    assert TenantIsolationMiddleware not in installed
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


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
        "GET /organizations",
        "GET /organizations/{other_org}",
        "PATCH /organizations/{other_org}",
        "DELETE /organizations/{other_org}",
        "POST /organizations",
        "GET /memberships",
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
        body = {"user_id": str(tenants.other_user), "organization_id": str(tenants.own_org), "role": "owner"}
    elif method in {"POST", "PATCH"}:
        body = {"name": "taken over", "role": "owner"}
    before = await _snapshot(session_maker)

    if path == "/documents":
        response = await gateway_client.post(url, headers=headers, files={"file": ("x.txt", b"x", "text/plain")})
    else:
        response = await gateway_client.request(method, url, headers=headers, json=body)

    # 401 without a tenant context; 500 where only the role dependency guards the route.
    assert response.status_code in {HTTPStatus.UNAUTHORIZED, HTTPStatus.INTERNAL_SERVER_ERROR}, response.text
    assert "Other" not in response.text
    assert "secret.txt" not in response.text
    assert await _snapshot(session_maker) == before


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


@pytest.mark.parametrize("method", ["PATCH", "DELETE"])
async def test_another_tenants_user_cannot_be_changed(
    gateway_client: AsyncClient,
    session_maker: async_sessionmaker[AsyncSession],
    tenants: Tenants,
    method: str,
) -> None:
    headers = {**tenants.headers, "X-Selected-Org": str(tenants.own_org)}
    before = await _snapshot(session_maker)

    response = await gateway_client.request(
        method, f"/users/{tenants.other_user}", headers=headers, json={"name": "taken over"}
    )

    assert response.status_code == HTTPStatus.FORBIDDEN, response.text
    assert await _snapshot(session_maker) == before
