"""Integration tests for the Kratos registration webhook.

Exercises ``handle_registration`` in ``api/admin.py`` end-to-end through the
mounted ``/_admin/webhooks/kratos/registration`` route. These tests pin the
current, correct behaviour (user/org/owner-membership creation and idempotency)
so the ``col()`` typing wraps applied to the handler's queries can be verified
as pure no-ops.

Uses the plain ``client`` fixture (not ``authenticated_client``): this is an
admin/system webhook, intentionally unauthenticated by design, and the
handler depends only on ``payload``/``session``. ``AuthMiddleware`` is also
disabled by default in this template (see ``main.py``), so no 401 currently
occurs regardless.
"""

import logging
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AbstractContextManager
from http import HTTPStatus
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from fastapi_template import services
from fastapi_template.api import admin
from fastapi_template.core import auth
from fastapi_template.core.config import Settings
from fastapi_template.models.membership import Membership, MembershipRole
from fastapi_template.models.organization import Organization
from fastapi_template.models.user import User

REGISTRATION_URL = "/_admin/webhooks/kratos/registration"


@pytest.fixture
async def app_client_pair(app: FastAPI) -> AsyncGenerator[tuple[FastAPI, AsyncClient]]:
    """The app without test auth, which would inject identity headers and query membership."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield app, http


def _payload(identity_id: str, email: str) -> dict[str, object]:
    return {
        "identity": {
            "id": identity_id,
            "traits": {
                "email": email,
                "name": {"first": "Jane", "last": "Doe"},
            },
        }
    }


class TestKratosRegistrationWebhook:
    """Test handle_registration end-to-end."""

    @pytest.mark.asyncio
    async def test_registration_creates_user_org_and_owner_membership(
        self, client: AsyncClient, session: AsyncSession
    ) -> None:
        """A fresh identity creates a user, an organization, and an OWNER membership."""
        identity_id = uuid4()
        email = f"webhook-{identity_id}@example.com"

        response = await client.post(REGISTRATION_URL, json=_payload(str(identity_id), email))

        assert response.status_code == HTTPStatus.OK
        body = response.json()
        assert body["status"] == "created"

        user = (await session.execute(select(User).where(col(User.kratos_identity_id) == identity_id))).scalar_one()
        assert str(user.id) == body["user_id"]
        assert user.email == email

        org = (
            await session.execute(select(Organization).where(col(Organization.id) == UUID(body["organization_id"])))
        ).scalar_one_or_none()
        assert org is not None
        assert str(org.id) == body["organization_id"]

        membership = (
            await session.execute(
                select(Membership).where(
                    col(Membership.user_id) == user.id,
                    col(Membership.organization_id) == org.id,
                )
            )
        ).scalar_one()
        assert membership.role == MembershipRole.OWNER

    @pytest.mark.asyncio
    async def test_registration_is_idempotent_for_existing_identity(
        self, client: AsyncClient, session: AsyncSession
    ) -> None:
        """Repeated registration for the same identity returns the same ids and no duplicates."""
        identity_id = uuid4()
        email = f"webhook-idem-{identity_id}@example.com"

        first = await client.post(REGISTRATION_URL, json=_payload(str(identity_id), email))
        assert first.status_code == HTTPStatus.OK
        first_body = first.json()
        assert first_body["status"] == "created"

        second = await client.post(REGISTRATION_URL, json=_payload(str(identity_id), email))
        assert second.status_code == HTTPStatus.OK
        second_body = second.json()

        assert second_body["status"] == "already_exists"
        assert second_body["user_id"] == first_body["user_id"]
        assert second_body["organization_id"] == first_body["organization_id"]

        users = (
            (await session.execute(select(User).where(col(User.kratos_identity_id) == identity_id))).scalars().all()
        )
        assert len(users) == 1

        memberships = (
            (await session.execute(select(Membership).where(col(Membership.user_id) == users[0].id))).scalars().all()
        )
        assert len(memberships) == 1


@pytest.mark.asyncio
async def test_internal_membership_check_resolves_kratos_identity(
    app_client_pair: tuple[FastAPI, AsyncClient],
    tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
    count_identity_queries: Callable[[], AbstractContextManager[dict[str, int]]],
    test_settings_factory: Callable[..., Settings],
) -> None:
    app, client = app_client_pair
    organization, member = await tenant_factory(
        "Admin Webhook Organization",
        "Admin Webhook Member",
        "admin-member@example.com",
        kratos_identity_id=uuid4(),
    )
    _other_organization, nonmember = await tenant_factory(
        "Admin Other Organization",
        "Admin Webhook Nonmember",
        "admin-nonmember@example.com",
        kratos_identity_id=uuid4(),
    )
    assert organization.id is not None
    assert member.kratos_identity_id is not None
    assert nonmember.kratos_identity_id is not None

    app.state.settings = test_settings_factory(trust_gateway_identity_headers=False)
    with count_identity_queries() as untrusted_counts:
        untrusted_response = await client.get(
            "/_admin/internal/check-org-membership",
            headers={
                "X-User-ID": str(member.kratos_identity_id),
                "X-Selected-Org": str(organization.id),
            },
        )
    assert untrusted_response.status_code == HTTPStatus.UNAUTHORIZED
    assert untrusted_response.json() == {"detail": "Identity headers are not trusted"}
    assert untrusted_counts == {"kratos": 0, "provider": 0, "membership": 0}

    app.state.settings = test_settings_factory(trust_gateway_identity_headers=True)

    member_response = await client.get(
        "/_admin/internal/check-org-membership",
        headers={
            "X-User-ID": str(member.kratos_identity_id),
            "X-Selected-Org": str(organization.id),
        },
    )
    unknown_response = await client.get(
        "/_admin/internal/check-org-membership",
        headers={"X-User-ID": str(uuid4()), "X-Selected-Org": str(organization.id)},
    )
    malformed_response = await client.get(
        "/_admin/internal/check-org-membership",
        headers={"X-User-ID": "malformed", "X-Selected-Org": str(organization.id)},
    )
    nonmember_response = await client.get(
        "/_admin/internal/check-org-membership",
        headers={
            "X-User-ID": str(nonmember.kratos_identity_id),
            "X-Selected-Org": str(organization.id),
        },
    )

    assert member_response.status_code == HTTPStatus.OK
    assert member_response.json() == {"allowed": True}
    assert unknown_response.status_code == HTTPStatus.UNAUTHORIZED
    assert malformed_response.status_code == HTTPStatus.BAD_REQUEST
    assert nonmember_response.status_code == HTTPStatus.FORBIDDEN


@pytest.mark.asyncio
async def test_internal_membership_post_uses_session_subject_and_has_no_callback_audit(
    app_client_pair: tuple[FastAPI, AsyncClient],
    tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
    test_settings_factory: Callable[..., Settings],
    count_identity_queries: Callable[[], AbstractContextManager[dict[str, int]]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    app, client = app_client_pair
    organization, member = await tenant_factory(
        "Gateway Callback Organization",
        "Gateway Callback Member",
        "gateway-callback-member@example.com",
        kratos_identity_id=uuid4(),
    )
    _other_organization, nonmember = await tenant_factory(
        "Gateway Callback Other Organization",
        "Gateway Callback Nonmember",
        "gateway-callback-nonmember@example.com",
        kratos_identity_id=uuid4(),
    )
    assert organization.id is not None
    assert member.kratos_identity_id is not None
    assert nonmember.kratos_identity_id is not None

    callback_headers = {
        "X-User-ID": str(nonmember.kratos_identity_id),
        "X-Email": "caller@example.com",
    }
    app.state.settings = test_settings_factory(trust_gateway_identity_headers=False)
    caplog.set_level(logging.DEBUG)
    caplog.clear()
    with count_identity_queries() as untrusted_counts:
        untrusted = await client.post(
            "/_admin/internal/check-org-membership",
            json={"subject": str(member.kratos_identity_id), "org_id": str(organization.id)},
            headers=callback_headers,
        )
    assert untrusted.status_code == HTTPStatus.UNAUTHORIZED
    assert untrusted.json() == {"detail": "Identity headers are not trusted"}
    assert untrusted_counts == {"kratos": 0, "provider": 0, "membership": 0}

    app.state.settings = test_settings_factory(trust_gateway_identity_headers=True)
    selected = await client.post(
        "/_admin/internal/check-org-membership",
        json={"subject": str(member.kratos_identity_id), "org_id": str(organization.id)},
        headers=callback_headers,
    )
    absent = await client.post(
        "/_admin/internal/check-org-membership",
        json={"subject": str(member.kratos_identity_id)},
        headers=callback_headers,
    )
    empty = await client.post(
        "/_admin/internal/check-org-membership",
        json={"subject": str(member.kratos_identity_id), "org_id": ""},
        headers=callback_headers,
    )
    unmapped = await client.post(
        "/_admin/internal/check-org-membership",
        json={"subject": str(uuid4()), "org_id": None},
        headers=callback_headers,
    )
    malformed_selector = await client.post(
        "/_admin/internal/check-org-membership",
        json={"subject": str(member.kratos_identity_id), "org_id": "not-a-uuid"},
        headers=callback_headers,
    )
    nonmember_response = await client.post(
        "/_admin/internal/check-org-membership",
        json={"subject": str(nonmember.kratos_identity_id), "org_id": str(organization.id)},
        headers=callback_headers,
    )

    assert selected.status_code == HTTPStatus.OK
    assert selected.json() == {"allowed": True}
    assert absent.status_code == HTTPStatus.OK
    assert absent.json() == {"allowed": True}
    assert empty.status_code == HTTPStatus.OK
    assert empty.json() == {"allowed": True}
    assert unmapped.status_code == HTTPStatus.FORBIDDEN
    assert malformed_selector.status_code == HTTPStatus.FORBIDDEN
    assert nonmember_response.status_code == HTTPStatus.FORBIDDEN
    assert not [record for record in caplog.records if record.message in {"organization_selected", "access_refused"}]
    # Any message from the callback's own modules counts; request lifecycle loggers stay allowed.
    assert not [
        record
        for record in caplog.records
        if record.name in {admin.__name__, auth.__name__} or record.name.startswith(f"{services.__name__}.")
    ]
