"""Unit contracts for strict internal service policy and fail-closed decisions."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import cast
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from fastapi_template.api import admin as admin_api
from fastapi_template.api.admin import GatewayServiceCheck, _unique_json_object
from fastapi_template.core.config import Settings
from fastapi_template.db.session import get_session
from fastapi_template.machine_api import create_machine_app
from fastapi_template.models.gateway_policy import (
    GatewayDeny,
    GatewayService,
    GatewaySubject,
    GatewaySubjectState,
    GatewaySyncStatus,
)
from fastapi_template.services import gateway_policy, gateway_provisioning
from fastapi_template.services.kratos_admin import KratosIdentityEvidence, KratosIdentityNotFoundError

CANONICAL_SUBJECT = "1e3e4567-e89b-42d3-a456-426614174000"
POLICY_TEST_TIMEOUT_SECONDS = 0.02
# The application default is 100 requests a minute for one client address.
REQUESTS_OVER_DEFAULT_LIMIT = 101


@dataclass(frozen=True)
class PolicyRowOptions:
    """Input state for constructing one isolated policy tuple."""

    state: GatewaySubjectState = GatewaySubjectState.ACTIVE
    roles: tuple[str, ...] | None = None
    required_role: str = "member"
    enabled: bool = True
    denied: bool = False
    sync_status: GatewaySyncStatus = GatewaySyncStatus.RESOLVED
    bound: bool = True


def _policy_row(options: PolicyRowOptions | None = None) -> tuple[GatewaySubject, GatewayService, GatewayDeny | None]:
    selected = options if options is not None else PolicyRowOptions()
    subject = GatewaySubject(
        kratos_identity_id=UUID(CANONICAL_SUBJECT) if selected.bound else None,
        invited_email="policy-user@example.com",
        state=selected.state,
        invitation_expires_at=datetime.now(UTC) + timedelta(days=1),
        roles=list(selected.roles) if selected.roles is not None else ["member"],
        remote_sync_status=selected.sync_status,
    )
    service = GatewayService(service_id="api", required_role=selected.required_role, enabled=selected.enabled)
    deny = GatewayDeny(subject_id=uuid4(), service_id=uuid4(), denied=selected.denied) if selected.denied else None
    return subject, service, deny


@pytest.mark.parametrize(
    ("options", "reason"),
    [
        pytest.param(PolicyRowOptions(enabled=False), "service_disabled", id="disabled-service"),
        pytest.param(PolicyRowOptions(state=GatewaySubjectState.PENDING), "subject_inactive", id="pending-subject"),
        pytest.param(PolicyRowOptions(state=GatewaySubjectState.DISABLED), "subject_inactive", id="disabled-subject"),
        pytest.param(
            PolicyRowOptions(sync_status=GatewaySyncStatus.PENDING), "remote_state_unresolved", id="pending-sync"
        ),
        pytest.param(
            PolicyRowOptions(sync_status=GatewaySyncStatus.UNCERTAIN), "remote_state_unresolved", id="uncertain-sync"
        ),
        pytest.param(PolicyRowOptions(roles=("bad role",)), "invalid_policy", id="malformed-role"),
        pytest.param(PolicyRowOptions(roles=()), "invalid_policy", id="no-role"),
        pytest.param(PolicyRowOptions(roles=("operator",)), "invalid_policy", id="missing-member"),
        pytest.param(PolicyRowOptions(roles=("member", "member")), "invalid_policy", id="duplicate-role"),
        pytest.param(PolicyRowOptions(required_role="operator"), "role_required", id="restricted-role-missing"),
        pytest.param(PolicyRowOptions(bound=False), "identity_unbound", id="unbound-subject"),
        pytest.param(PolicyRowOptions(denied=True, roles=()), "explicit_deny", id="deny-overrides-role"),
    ],
)
def test_policy_refuses_incomplete_or_restricted_rows(options: PolicyRowOptions, reason: str) -> None:
    row = _policy_row(options)
    decision = gateway_policy._policy_refusal(row)
    assert decision is not None
    assert decision.reason == reason
    assert not decision.allowed


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({"subject": "", "service_id": "api"}, id="empty-subject"),
        pytest.param({"subject": "not-a-uuid", "service_id": "api"}, id="non-uuid"),
        pytest.param({"subject": CANONICAL_SUBJECT.upper(), "service_id": "api"}, id="uppercase-uuid"),
        pytest.param({"subject": CANONICAL_SUBJECT.replace("-", ""), "service_id": "api"}, id="compact-uuid"),
        pytest.param({"subject": CANONICAL_SUBJECT, "service_id": ""}, id="empty-service"),
        pytest.param({"subject": CANONICAL_SUBJECT, "service_id": "API"}, id="uppercase-service"),
        pytest.param({"subject": CANONICAL_SUBJECT, "service_id": "api/other"}, id="path-service"),
        pytest.param({"subject": CANONICAL_SUBJECT, "service_id": "api?x=y"}, id="query-service"),
        pytest.param({"subject": CANONICAL_SUBJECT, "service_id": "api value"}, id="spaced-service"),
        pytest.param({"subject": CANONICAL_SUBJECT, "service_id": "_api"}, id="prefixed-service"),
        pytest.param({"subject": CANONICAL_SUBJECT, "service_id": "a" * 64}, id="long-service"),
        pytest.param({"subject": 3, "service_id": "api"}, id="numeric-subject"),
        pytest.param({"subject": None, "service_id": "api"}, id="null-subject"),
        pytest.param({"subject": CANONICAL_SUBJECT, "service_id": 3}, id="numeric-service"),
        pytest.param({"subject": CANONICAL_SUBJECT}, id="missing-service"),
        pytest.param({"service_id": "api"}, id="missing-subject"),
        pytest.param({"subject": CANONICAL_SUBJECT, "service_id": "api", "role": "member"}, id="extra-role"),
        pytest.param({"subject": CANONICAL_SUBJECT, "service_id": "api", "org_id": CANONICAL_SUBJECT}, id="extra-org"),
        pytest.param([CANONICAL_SUBJECT, "api"], id="array-body"),
        pytest.param("api", id="string-body"),
    ],
)
def test_internal_policy_payload_rejects_invalid_shapes(payload: object) -> None:
    with pytest.raises(ValidationError):
        GatewayServiceCheck.model_validate(payload)


def test_internal_policy_payload_accepts_only_canonical_subject_and_literal_service() -> None:
    checked = GatewayServiceCheck.model_validate({"subject": CANONICAL_SUBJECT, "service_id": "api-v2"})
    assert checked.subject == CANONICAL_SUBJECT
    assert checked.service_id == "api-v2"


def test_duplicate_json_keys_are_rejected() -> None:
    with pytest.raises(ValueError, match="duplicate JSON key"):
        _unique_json_object([("subject", CANONICAL_SUBJECT), ("subject", str(uuid4()))])


@pytest.mark.asyncio
async def test_live_identity_and_password_evidence_are_required(monkeypatch: pytest.MonkeyPatch) -> None:
    row = _policy_row()
    identity_id = UUID(CANONICAL_SUBJECT)
    configuration = Settings.model_construct(kratos_admin_url="http://kratos.test", gateway_policy_token="x" * 40)

    async def verified(*_args: object) -> KratosIdentityEvidence:
        return KratosIdentityEvidence(identity_id, True, "policy-user@example.com", True, True)

    monkeypatch.setattr(gateway_policy, "get_identity_evidence", verified)
    allowed = await gateway_policy._decide_from_row(configuration, identity_id, row)
    assert allowed.allowed

    async def unverified(*_args: object) -> KratosIdentityEvidence:
        return KratosIdentityEvidence(identity_id, True, "policy-user@example.com", False, True)

    monkeypatch.setattr(gateway_policy, "get_identity_evidence", unverified)
    denied = await gateway_policy._decide_from_row(configuration, identity_id, row)
    assert denied.reason == "identity_unverified"

    async def passwordless(*_args: object) -> KratosIdentityEvidence:
        return KratosIdentityEvidence(identity_id, True, "policy-user@example.com", True, False)

    monkeypatch.setattr(gateway_policy, "get_identity_evidence", passwordless)
    denied = await gateway_policy._decide_from_row(configuration, identity_id, row)
    assert denied.reason == "password_not_enrolled"


@pytest.mark.asyncio
async def test_a_deleted_identity_is_a_refusal_not_an_outage(monkeypatch: pytest.MonkeyPatch) -> None:
    configuration = Settings.model_construct(kratos_admin_url="http://kratos.test", gateway_policy_token="x" * 40)

    async def missing(*_args: object) -> KratosIdentityEvidence:
        message = "Kratos identity was not found"
        raise KratosIdentityNotFoundError(message)

    monkeypatch.setattr(gateway_policy, "get_identity_evidence", missing)
    denied = await gateway_policy._decide_from_row(configuration, UUID(CANONICAL_SUBJECT), _policy_row())
    assert not denied.allowed
    assert denied.reason == "identity_not_found"


@pytest.mark.asyncio
async def test_service_check_fails_closed_when_policy_authority_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def slow_decision(*_args: object) -> gateway_policy.GatewayPolicyDecision:
        await asyncio.sleep(POLICY_TEST_TIMEOUT_SECONDS * 4)
        return gateway_policy.GatewayPolicyDecision(True, gateway_policy.GatewayDecisionReason.ALLOWED, 1, 1, 0)

    monkeypatch.setattr(gateway_policy, "_decide", slow_decision)
    monkeypatch.setattr(gateway_policy, "POLICY_DECISION_TIMEOUT_SECONDS", POLICY_TEST_TIMEOUT_SECONDS)
    configuration = Settings.model_construct(kratos_admin_url="http://kratos.test", gateway_policy_token="x" * 40)
    denied = await gateway_policy.check_service_access(
        cast(AsyncSession, object()), configuration, UUID(CANONICAL_SUBJECT), "api"
    )
    assert not denied.allowed
    assert denied.reason == "authority_unavailable"


@pytest.mark.asyncio
async def test_unconfigured_policy_refuses_before_database_lookup() -> None:
    configuration = Settings.model_construct(kratos_admin_url=None, gateway_policy_token=None)
    denied = await gateway_policy.check_service_access(
        cast(AsyncSession, object()), configuration, UUID(CANONICAL_SUBJECT), "api"
    )
    assert denied.reason == "policy_not_configured"


@pytest.mark.asyncio
async def test_internal_route_authenticates_before_policy_and_is_not_public_schema(
    test_settings_factory: Callable[..., Settings],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy_token = "a" * 40 + "bcdefghijk"
    configuration = test_settings_factory(kratos_admin_url="http://kratos.test", gateway_policy_token=policy_token)
    application = create_machine_app(configuration)

    async def fake_session() -> AsyncGenerator[AsyncSession]:
        yield cast(AsyncSession, object())

    application.dependency_overrides[get_session] = fake_session
    checked: list[tuple[UUID, str]] = []

    async def allowed(
        _session: AsyncSession,
        _configuration: Settings,
        subject_id: UUID,
        service_id: str,
    ) -> gateway_policy.GatewayPolicyDecision:
        checked.append((subject_id, service_id))
        return gateway_policy.GatewayPolicyDecision(True, gateway_policy.GatewayDecisionReason.ALLOWED, 1, 1, 0)

    monkeypatch.setattr(admin_api, "check_service_access", allowed)
    assert "/_admin/internal/check-service" not in application.openapi()["paths"]
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client:
        denied = await client.post(
            "/_admin/internal/check-service",
            json={"subject": CANONICAL_SUBJECT, "service_id": "api"},
        )
        # Doubled braces would be read as template syntax when the project is rendered.
        subject_pair = f'"subject":"{CANONICAL_SUBJECT}"'
        body = "{" + f'{subject_pair},{subject_pair},"service_id":"api"' + "}"
        json_type = ("content-type", "application/json")
        duplicate_key = await client.post(
            "/_admin/internal/check-service",
            content=body,
            headers=[json_type, ("x-gateway-policy", policy_token)],
        )
        duplicate_header = await client.post(
            "/_admin/internal/check-service",
            json={"subject": CANONICAL_SUBJECT, "service_id": "api"},
            headers=[("x-gateway-policy", policy_token), ("x-gateway-policy", policy_token)],
        )
        registration_secret = await client.post(
            "/_admin/internal/check-service",
            json={"subject": CANONICAL_SUBJECT, "service_id": "api"},
            headers={"x-kratos-registration": "registration-only-token-0123456789"},
        )
        accepted = await client.post(
            "/_admin/internal/check-service",
            json={"subject": CANONICAL_SUBJECT, "service_id": "api"},
            headers={"x-gateway-policy": policy_token},
        )

        async def unavailable(
            _session: AsyncSession,
            _configuration: Settings,
            _subject_id: UUID,
            _service_id: str,
        ) -> gateway_policy.GatewayPolicyDecision:
            return gateway_policy.GatewayPolicyDecision(
                False, gateway_policy.GatewayDecisionReason.AUTHORITY_UNAVAILABLE, 0, 0, 0
            )

        monkeypatch.setattr(admin_api, "check_service_access", unavailable)
        service_unavailable = await client.post(
            "/_admin/internal/check-service",
            json={"subject": CANONICAL_SUBJECT, "service_id": "api"},
            headers={"x-gateway-policy": policy_token},
        )

    assert denied.status_code == 403
    assert duplicate_key.status_code == 422
    assert duplicate_header.status_code == 403
    assert registration_secret.status_code == 403
    assert accepted.status_code == 200
    assert accepted.json() == {"allowed": True}
    assert service_unavailable.status_code == 503
    assert checked == [(UUID(CANONICAL_SUBJECT), "api")]


@pytest.mark.asyncio
async def test_policy_route_is_not_capped_by_the_per_address_rate_limit(
    test_settings_factory: Callable[..., Settings],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Oathkeeper is the only caller: its address must not cap every user together.

    Today the default limit never matches an included router's route. This fails
    if an upgrade changes that, and the route then needs an explicit exemption.
    """
    policy_token = "a" * 40 + "bcdefghijk"
    configuration = test_settings_factory(kratos_admin_url="http://kratos.test", gateway_policy_token=policy_token)
    application = create_machine_app(configuration)

    async def fake_session() -> AsyncGenerator[AsyncSession]:
        yield cast(AsyncSession, object())

    async def allowed(*_args: object) -> gateway_policy.GatewayPolicyDecision:
        return gateway_policy.GatewayPolicyDecision(True, gateway_policy.GatewayDecisionReason.ALLOWED, 1, 1, 0)

    application.dependency_overrides[get_session] = fake_session
    monkeypatch.setattr(admin_api, "check_service_access", allowed)
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client:
        statuses = [
            (
                await client.post(
                    "/_admin/internal/check-service",
                    json={"subject": CANONICAL_SUBJECT, "service_id": "api"},
                    headers={"x-gateway-policy": policy_token},
                )
            ).status_code
            for _ in range(REQUESTS_OVER_DEFAULT_LIMIT)
        ]

    assert set(statuses) == {200}


@pytest.mark.parametrize("method", ["scram-sha-256", "md5", "trust", None])
@pytest.mark.asyncio
async def test_operator_login_requires_scram_authentication_evidence(method: str | None) -> None:
    login = f"gateway_op_{'0f' * 16}"
    evidence = None if method is None else f"{method}:{login}"
    session = MagicMock(spec=AsyncSession)
    # login, current user, evidence, can login, five privilege flags, direct member
    session.execute.return_value.one_or_none = MagicMock(
        return_value=(login, login, evidence, True, False, False, False, False, False, True)
    )

    if method == "scram-sha-256":
        assert await gateway_provisioning.resolve_operator_id(session) == "0f" * 16
    else:
        with pytest.raises(gateway_provisioning.OperatorIdentityRejectedError):
            await gateway_provisioning.resolve_operator_id(session)


@pytest.mark.parametrize(
    ("suffix", "replication", "bypass_rls"),
    [("0f" * 16, True, False), ("0f" * 16, False, True), ("0" * 32, False, False)],
    ids=["replication", "bypassrls", "nil-uuid"],
)
@pytest.mark.asyncio
async def test_operator_login_rejects_privileged_and_nil_identities(
    suffix: str, replication: bool, bypass_rls: bool
) -> None:
    login = f"gateway_op_{suffix}"
    session = MagicMock(spec=AsyncSession)
    # login, current user, evidence, can login, five privilege flags, direct member
    session.execute.return_value.one_or_none = MagicMock(
        return_value=(login, login, f"scram-sha-256:{login}", True, False, False, False, replication, bypass_rls, True)
    )

    with pytest.raises(gateway_provisioning.OperatorIdentityRejectedError):
        await gateway_provisioning.resolve_operator_id(session)
