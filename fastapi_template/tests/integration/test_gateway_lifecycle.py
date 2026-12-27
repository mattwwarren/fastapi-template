"""Operator CLI lifecycle against real Postgres and a Kratos-shaped transport."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import os
import sys
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import Literal, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import col

from fastapi_template import gateway_operator
from fastapi_template.core.auth import AuthMiddleware
from fastapi_template.core.config import Settings
from fastapi_template.core.tenants import TenantIsolationMiddleware
from fastapi_template.models.activity_log import ActivityAction, ActivityLog
from fastapi_template.models.gateway_policy import (
    GatewayIntentStatus,
    GatewayIntentStep,
    GatewayRemoteIntent,
    GatewayService,
    GatewaySubject,
    GatewaySubjectState,
    GatewaySyncStatus,
)
from fastapi_template.models.membership import Membership
from fastapi_template.models.organization import Organization
from fastapi_template.models.user import User
from fastapi_template.realtime.revocation import (
    RENEWAL_INTERVAL_SECONDS,
    SocketPolicySnapshot,
    SocketRevocationWatcher,
    check_clock,
)
from fastapi_template.services import gateway_provisioning, kratos_admin
from fastapi_template.services.gateway_policy import check_service_access
from fastapi_template.services.gateway_provisioning import (
    GatewayIntentBusyError,
    GatewayOperationRejectedError,
    OperatorIdentityRejectedError,
)
from fastapi_template.services.kratos_admin import KratosAuthorityUnavailableError, KratosIdentityEvidence
from fastapi_template.tests.conftest import (
    GatewayOperatorSessions,
    GatewayPolicyFactory,
    GatewayPolicySeed,
    KratosIdentityTransport,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

REFERENCE_KEY = "audit-reference-key-for-tests-0123456789"


@pytest.fixture
def configuration(
    test_settings_factory: Callable[..., Settings],
    monkeypatch: pytest.MonkeyPatch,
) -> Settings:
    selected = test_settings_factory(
        kratos_admin_url="http://kratos.test",
        gateway_policy_token="policy-test-token-3e62113f-8bca-4fc0-9fe4",
        gateway_audit_reference_key=REFERENCE_KEY,
    )
    monkeypatch.setattr(gateway_operator, "settings", selected)
    return selected


class Operator:
    """Run operator commands exactly as the module CLI parses them."""

    def __init__(self, sessions: GatewayOperatorSessions, transport: KratosIdentityTransport) -> None:
        self.maker = sessions.operator_a
        self.transport = transport

    async def run(self, *argv: object) -> dict[str, str]:
        args = gateway_operator._parser().parse_args([str(value) for value in argv])
        return await gateway_operator._execute(args, self.maker)

    async def subject(self, subject_id: str) -> GatewaySubject:
        async with self.maker() as session:
            found = await session.get(GatewaySubject, UUID(subject_id))
        assert found is not None
        return found

    async def intents(self, subject_id: str) -> list[GatewayRemoteIntent]:
        async with self.maker() as session:
            statement = (
                select(GatewayRemoteIntent)
                .where(col(GatewayRemoteIntent.subject_id) == UUID(subject_id))
                .order_by(col(GatewayRemoteIntent.created_at))
            )
            return list((await session.scalars(statement)).all())

    async def admitted(self, subject_id: str, configuration: Settings) -> str:
        subject = await self.subject(subject_id)
        assert subject.kratos_identity_id is not None
        async with self.maker() as session:
            decision = await check_service_access(session, configuration, subject.kratos_identity_id, "api")
        return decision.reason

    async def expire_codes(self, subject_id: str) -> None:
        """Stand in for waiting out the lifetime of every issued recovery code."""
        past = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        async with self.maker() as session, session.begin():
            intents = await session.scalars(
                select(GatewayRemoteIntent).where(col(GatewayRemoteIntent.subject_id) == UUID(subject_id))
            )
            for intent in intents:
                if intent.reconciliation_metadata:
                    intent.reconciliation_metadata = {"code_redeemable_until": past}

    async def active_subject(self) -> str:
        await self.run("enroll", "api")
        invited = await self.run("invite", f"{uuid4().hex}@example.com")
        self.transport.complete_enrollment(UUID(invited["identity_id"]))
        await self.run("activate", invited["subject_id"])
        return invited["subject_id"]


@pytest.fixture
def operator(
    gateway_operator_sessions: GatewayOperatorSessions,
    kratos_identity_transport: KratosIdentityTransport,
    configuration: Settings,
) -> Operator:
    del configuration  # requested so the CLI never reads process settings
    return Operator(gateway_operator_sessions, kratos_identity_transport)


async def test_invitee_cannot_be_activated_until_password_and_email_are_done(
    operator: Operator, configuration: Settings
) -> None:
    await operator.run("enroll", "api")
    invited = await operator.run("invite", "new-person@example.com")
    subject_id = invited["subject_id"]
    assert invited["recovery_code"]

    with pytest.raises(GatewayOperationRejectedError, match="password-enabled"):
        await operator.run("activate", subject_id)
    assert await operator.admitted(subject_id, configuration) == "subject_inactive"
    with pytest.raises(GatewayOperationRejectedError, match="only be activated"):
        await operator.run("reactivate", subject_id)

    operator.transport.complete_enrollment(UUID(invited["identity_id"]))
    assert (await operator.run("activate", subject_id))["status"] == "active"
    assert await operator.admitted(subject_id, configuration) == "allowed"


async def test_cli_changes_admission_for_each_policy_command(operator: Operator, configuration: Settings) -> None:
    subject_id = await operator.active_subject()

    await operator.run("restrict", "api", "auditor")
    assert await operator.admitted(subject_id, configuration) == "role_required"
    await operator.run("grant-role", subject_id, "auditor")
    assert await operator.admitted(subject_id, configuration) == "allowed"
    await operator.run("remove-role", subject_id, "auditor")
    assert await operator.admitted(subject_id, configuration) == "role_required"
    await operator.run("enroll", "api")
    assert await operator.admitted(subject_id, configuration) == "role_required"
    await operator.run("restrict", "api", "member")
    await operator.run("revoke", "api", subject_id)
    assert await operator.admitted(subject_id, configuration) == "explicit_deny"
    await operator.run("revoke", "api", subject_id)
    await operator.run("restore", "api", subject_id)
    assert await operator.admitted(subject_id, configuration) == "allowed"

    mapped = await operator.run("map-user", subject_id)
    assert (await operator.run("map-user", subject_id))["user_id"] == mapped["user_id"]
    with pytest.raises(GatewayOperationRejectedError, match="another application user"):
        await operator.run("map-user", subject_id, "--user-id", uuid4())


async def test_deactivate_reactivate_and_recover_converge_with_kratos(
    operator: Operator, configuration: Settings
) -> None:
    subject_id = await operator.active_subject()
    identity_id = str((await operator.subject(subject_id)).kratos_identity_id)
    identities = operator.transport.identities

    await operator.run("deactivate", subject_id)
    assert identities[identity_id]["state"] == "inactive"
    assert await operator.admitted(subject_id, configuration) == "subject_inactive"
    assert await operator.run("deactivate", subject_id) == {"status": "already_converged"}

    await operator.run("reactivate", subject_id)
    assert identities[identity_id]["state"] == "active"
    assert await operator.admitted(subject_id, configuration) == "allowed"
    assert await operator.run("reactivate", subject_id) == {"status": "already_converged"}

    await operator.expire_codes(subject_id)
    assert (await operator.run("recover", subject_id))["recovery_link"]
    assert await operator.admitted(subject_id, configuration) == "subject_inactive"
    # Recovery left Kratos active, so deactivation still has to reach it.
    await operator.run("deactivate", subject_id)
    assert identities[identity_id]["state"] == "inactive"
    assert operator.transport.requests[-1] == ("DELETE", f"/admin/identities/{identity_id}/sessions")


async def test_each_lifecycle_command_audits_the_subject_mutation_under_its_operator(
    operator: Operator, gateway_operator_sessions: GatewayOperatorSessions
) -> None:
    await operator.run("enroll", "api")
    invited = await operator.run("invite", "audited@example.com")
    subject_id = invited["subject_id"]
    await operator.expire_codes(subject_id)
    await operator.run("reinvite", subject_id)
    operator.transport.complete_enrollment(UUID(invited["identity_id"]))
    await operator.run("activate", subject_id)
    await operator.run("deactivate", subject_id)
    await operator.run("reactivate", subject_id)
    await operator.expire_codes(subject_id)
    await operator.run("recover", subject_id)

    async with operator.maker() as session:
        statement = (
            select(ActivityLog)
            .where(
                col(ActivityLog.resource_type) == "gateway_subject",
                col(ActivityLog.details)["phase"].as_string() == "mutation",
            )
            .order_by(col(ActivityLog.created_at))
        )
        audits = list((await session.scalars(statement)).all())

    operator_a = gateway_operator_sessions.logins[0].removeprefix("gateway_op_")
    assert [
        (
            audit.details["operation"],
            audit.action,
            audit.details["outcome"],
            audit.resource_id,
            audit.details["operator_id"],
        )
        for audit in audits
    ] == [
        (operation, action, outcome, UUID(subject_id), operator_a)
        for operation, action, outcome in (
            ("invite", ActivityAction.CREATE, "pending"),
            ("reinvite", ActivityAction.UPDATE, "pending"),
            ("activate", ActivityAction.UPDATE, "active"),
            ("deactivate", ActivityAction.UPDATE, "remote_sync_pending"),
            ("reactivate", ActivityAction.UPDATE, "remote_sync_pending"),
            ("recover", ActivityAction.UPDATE, "access_denied"),
        )
    ]


async def test_second_deactivation_cannot_revoke_sessions_before_identity_is_inactive(operator: Operator) -> None:
    subject_id = await operator.active_subject()
    await operator.run("deactivate", subject_id)
    await operator.run("reactivate", subject_id)
    async with operator.maker() as session, session.begin():
        intents = await gateway_provisioning.transition_subject(
            session, UUID(subject_id), target=GatewaySubjectState.DISABLED
        )
    revoke_id = next(intent.id for intent in intents if intent.step == "revoke_sessions")

    with pytest.raises(GatewayOperationRejectedError, match="must complete before session revocation"):
        await operator.run("retry", revoke_id)


async def test_expired_invitation_is_renewed_by_reinvite(operator: Operator, configuration: Settings) -> None:
    await operator.run("enroll", "api")
    invited = await operator.run("invite", "late@example.com", "--role", "auditor")
    subject_id = invited["subject_id"]
    operator.transport.complete_enrollment(UUID(invited["identity_id"]))
    async with operator.maker() as session, session.begin():
        stale = await session.get(GatewaySubject, UUID(subject_id))
        assert stale is not None
        stale.invitation_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    await operator.expire_codes(subject_id)
    with pytest.raises(GatewayOperationRejectedError, match="expired"):
        await operator.run("activate", subject_id)

    assert (await operator.run("reinvite", subject_id))["recovery_code"]
    renewed = await operator.subject(subject_id)
    assert renewed.invitation_generation == 2
    assert renewed.invitation_expires_at > datetime.now(UTC)
    await operator.run("activate", subject_id)
    assert await operator.admitted(subject_id, configuration) == "allowed"
    with pytest.raises(GatewayOperationRejectedError, match="requires a pending invitation"):
        await operator.run("reinvite", subject_id)


async def test_failed_remote_step_keeps_access_denied_until_reconciled(
    operator: Operator, configuration: Settings
) -> None:
    subject_id = await operator.active_subject()
    identity_id = str((await operator.subject(subject_id)).kratos_identity_id)
    await operator.run("deactivate", subject_id)
    async with operator.maker() as session, session.begin():
        revoke, state_change = await gateway_provisioning.transition_subject(
            session,
            UUID(subject_id),
            target=GatewaySubjectState.ACTIVE,
            verified_evidence=KratosIdentityEvidence(
                UUID(identity_id), False, "ignored@example.com", email_verified=True, password_enrolled=True
            ),
        )
    await operator.run("retry", revoke.id)
    working = dict(operator.transport.identities)
    operator.transport.identities.clear()
    intent_id = state_change.id
    with pytest.raises(GatewayOperationRejectedError, match="only an uncertain"):
        await operator.run("reconcile", intent_id)

    with pytest.raises(GatewayOperationRejectedError, match=str(intent_id)):
        await operator.run("retry", intent_id)
    assert await operator.admitted(subject_id, configuration) == "remote_state_unresolved"
    with pytest.raises(GatewayOperationRejectedError, match="requires reconciliation"):
        await operator.run("retry", intent_id)

    operator.transport.identities.update(working)
    assert (await operator.run("reconcile", intent_id))["status"] == "completed"
    assert operator.transport.identities[identity_id]["state"] == "active"
    assert await operator.admitted(subject_id, configuration) == "allowed"
    assert (await operator.run("reconcile", intent_id))["status"] == "completed"
    assert (await operator.run("retry", intent_id))["status"] == "completed"


async def test_abandoned_claim_is_uncertain_and_live_claim_is_left_alone(operator: Operator) -> None:
    subject_id = await operator.active_subject()
    async with operator.maker() as session, session.begin():
        intents = await gateway_provisioning.transition_subject(
            session, UUID(subject_id), target=GatewaySubjectState.DISABLED
        )
    intent_id = intents[0].id
    assert intent_id is not None
    claim = await gateway_provisioning._claim_remote_intent(operator.maker, intent_id)
    assert isinstance(claim, gateway_provisioning.RemoteAttempt)
    with pytest.raises(GatewayIntentBusyError):
        await operator.run("retry", intent_id)
    with pytest.raises(GatewayOperationRejectedError, match="only an uncertain"):
        await operator.run("reconcile", intent_id)

    async with operator.maker() as session, session.begin():
        claimed = await session.get(GatewayRemoteIntent, intent_id)
        assert claimed is not None
        claimed.claim_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    assert (await operator.run("retry", intent_id))["status"] == "uncertain"
    assert (await operator.subject(subject_id)).remote_sync_status == GatewaySyncStatus.UNCERTAIN
    assert (await operator.run("reconcile", intent_id))["status"] == "completed"


async def test_policy_change_supersedes_stale_recovery_delivery(
    operator: Operator, gateway_operator_sessions: GatewayOperatorSessions
) -> None:
    subject_id = await operator.active_subject()
    await operator.expire_codes(subject_id)
    async with operator.maker() as session, session.begin():
        _revoke, issue = await gateway_provisioning.recover_subject(session, UUID(subject_id))
    assert issue.id is not None
    async with gateway_operator_sessions.operator_b() as session, session.begin():
        await gateway_provisioning.update_subject_role(session, UUID(subject_id), "auditor", grant=True)

    with pytest.raises(GatewayOperationRejectedError, match="not dispatchable"):
        await operator.run("retry", issue.id)
    statuses = {intent.id: intent.status for intent in await operator.intents(subject_id)}
    assert statuses[issue.id] == GatewayIntentStatus.SUPERSEDED
    operator_a, operator_b = _operator_ids(gateway_operator_sessions)
    assert await _audit_attribution(operator, issue.id, "superseded") == (
        "subject_revision_changed",
        operator_b,
        operator_a,
        issue.expected_subject_revision,
    )


async def test_claim_time_supersession_is_audited(
    operator: Operator, gateway_operator_sessions: GatewayOperatorSessions, configuration: Settings
) -> None:
    async with operator.maker() as session, session.begin():
        subject, intent = await gateway_provisioning.invite_subject(session, "lapsed@example.com")
    assert intent.id is not None
    async with operator.maker() as session, session.begin():
        stale = await session.get(GatewaySubject, subject.id)
        assert stale is not None
        stale.invitation_expires_at = datetime.now(UTC) - timedelta(seconds=1)

    result = await gateway_provisioning.dispatch_intent(gateway_operator_sessions.operator_b, configuration, intent.id)

    assert result["status"] == "superseded"
    operator_a, operator_b = _operator_ids(gateway_operator_sessions)
    assert await _audit_attribution(operator, intent.id, "superseded") == (
        "current_policy_mismatch",
        operator_b,
        operator_a,
        intent.expected_subject_revision,
    )


async def test_a_role_change_carries_the_queued_recovery_code_step(operator: Operator) -> None:
    subject_id = await operator.active_subject()
    await operator.expire_codes(subject_id)
    async with operator.maker() as session, session.begin():
        await gateway_provisioning.recover_subject(session, UUID(subject_id))

    await operator.run("grant-role", subject_id, "auditor")

    revision = (await operator.subject(subject_id)).revision
    carried = {
        intent.step
        for intent in await operator.intents(subject_id)
        if intent.status == GatewayIntentStatus.PENDING and intent.expected_subject_revision == revision
    }
    assert carried == {"revoke_sessions", "issue_recovery_code"}


async def test_a_role_change_before_the_code_claim_still_delivers_the_invitation(
    operator: Operator, monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatch = gateway_provisioning.dispatch_intent

    async def role_changes_after_creation(
        maker: async_sessionmaker[AsyncSession], selected: Settings, intent_id: UUID
    ) -> dict[str, str]:
        monkeypatch.setattr(gateway_provisioning, "dispatch_intent", dispatch)
        result = await dispatch(maker, selected, intent_id)
        async with maker() as session:
            intent = await session.get(GatewayRemoteIntent, intent_id)
        assert intent is not None
        await operator.run("grant-role", intent.subject_id, "auditor")
        return result

    monkeypatch.setattr(gateway_provisioning, "dispatch_intent", role_changes_after_creation)

    assert (await operator.run("invite", "carried@example.com"))["recovery_code"]


async def _pending_ids(operator: Operator, subject_id: str) -> list[str]:
    """Undispatched work at the subject's current revision."""
    revision = (await operator.subject(subject_id)).revision
    return [
        str(intent.id)
        for intent in await operator.intents(subject_id)
        if intent.status == GatewayIntentStatus.PENDING and intent.expected_subject_revision == revision
    ]


@pytest.mark.parametrize(
    ("command", "call"), [("deactivate", "set_identity_state"), ("recover", "revoke_identity_sessions")]
)
async def test_a_failed_step_names_the_steps_that_did_not_run(
    operator: Operator, monkeypatch: pytest.MonkeyPatch, command: str, call: str
) -> None:
    subject_id = await operator.active_subject()
    await operator.expire_codes(subject_id)

    async def unavailable(*_args: object) -> None:
        message = "synthetic outage"
        raise KratosAuthorityUnavailableError(message)

    monkeypatch.setattr(kratos_admin, call, unavailable)

    with pytest.raises(GatewayOperationRejectedError) as refused:
        await operator.run(command, subject_id)

    [not_run] = await _pending_ids(operator, subject_id)
    assert not_run in str(refused.value)


async def test_a_role_change_before_identity_creation_names_the_carried_step(
    operator: Operator, monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatch = gateway_provisioning.dispatch_intent

    async def role_changes_before_creation(
        maker: async_sessionmaker[AsyncSession], selected: Settings, intent_id: UUID
    ) -> dict[str, str]:
        monkeypatch.setattr(gateway_provisioning, "dispatch_intent", dispatch)
        async with maker() as session:
            intent = await session.get(GatewayRemoteIntent, intent_id)
        assert intent is not None
        await operator.run("grant-role", intent.subject_id, "auditor")
        return await dispatch(maker, selected, intent_id)

    monkeypatch.setattr(gateway_provisioning, "dispatch_intent", role_changes_before_creation)

    with pytest.raises(GatewayOperationRejectedError) as refused:
        await operator.run("invite", "carried-create@example.com")

    async with operator.maker() as session:
        subject_id = await session.scalar(
            select(col(GatewaySubject.id)).where(col(GatewaySubject.invited_email) == "carried-create@example.com")
        )
    [carried] = await _pending_ids(operator, str(subject_id))
    assert carried in str(refused.value)


async def test_a_role_change_before_recovery_delivery_names_the_carried_step(
    operator: Operator, monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatch = gateway_provisioning.dispatch_intent

    async def role_changes_before_delivery(
        maker: async_sessionmaker[AsyncSession], selected: Settings, intent_id: UUID
    ) -> dict[str, str]:
        async with maker() as session:
            intent = await session.get(GatewayRemoteIntent, intent_id)
        assert intent is not None
        if intent.step == GatewayIntentStep.ISSUE_RECOVERY_CODE:
            monkeypatch.setattr(gateway_provisioning, "dispatch_intent", dispatch)
            await operator.run("grant-role", intent.subject_id, "auditor")
        return await dispatch(maker, selected, intent_id)

    monkeypatch.setattr(gateway_provisioning, "dispatch_intent", role_changes_before_delivery)

    with pytest.raises(GatewayOperationRejectedError) as refused:
        await operator.run("invite", "carried-delivery@example.com")

    async with operator.maker() as session:
        subject_id = await session.scalar(
            select(col(GatewaySubject.id)).where(col(GatewaySubject.invited_email) == "carried-delivery@example.com")
        )
    [carried] = await _pending_ids(operator, str(subject_id))
    assert carried in str(refused.value)


async def test_a_role_change_during_deactivation_lists_dispatchable_steps(
    operator: Operator, monkeypatch: pytest.MonkeyPatch
) -> None:
    subject_id = await operator.active_subject()
    change_state = kratos_admin.set_identity_state
    reached, release = asyncio.Event(), asyncio.Event()

    async def held(selected: Settings, identity_id: UUID, value: str) -> None:
        reached.set()
        await release.wait()
        await change_state(selected, identity_id, value)

    monkeypatch.setattr(kratos_admin, "set_identity_state", held)
    running = asyncio.create_task(operator.run("deactivate", subject_id))
    await asyncio.wait_for(reached.wait(), timeout=10)
    await operator.run("grant-role", subject_id, "auditor")
    release.set()

    listed = (await running)["not_run_intent_ids"].split(",")

    assert sorted(listed) == sorted(await _pending_ids(operator, subject_id))
    for intent_id in listed:
        assert (await operator.run("retry", intent_id))["status"] == "completed"


async def test_unresolved_creation_is_not_replayed_or_reinvited(operator: Operator) -> None:
    async with operator.maker() as session, session.begin():
        subject, intent = await gateway_provisioning.invite_subject(session, "lost@example.com")
    assert intent.id is not None
    claim = await gateway_provisioning._claim_remote_intent(operator.maker, intent.id)
    assert isinstance(claim, gateway_provisioning.RemoteAttempt)
    await gateway_provisioning._record_remote_failure(operator.maker, claim)

    with pytest.raises(GatewayOperationRejectedError, match="manual Kratos evidence"):
        await operator.run("reconcile", intent.id)
    with pytest.raises(GatewayOperationRejectedError, match="bound identity"):
        await operator.run("reinvite", subject.id)


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (("invite", "taken@example.com"), "already exists"),
        (("invite", "past@example.com", "--expires-at", "2000-01-01T00:00:00+00:00"), "future UTC"),
        (("restrict", "unknown", "member"), "not enrolled"),
        (("revoke", "unknown", "SUBJECT"), "not enrolled"),
        (("restore", "api", "SUBJECT"), "no deny to restore"),
        (("remove-role", "SUBJECT", "member"), "cannot be removed"),
        (("grant-role", "MISSING", "auditor"), "subject not found"),
        (("activate", "MISSING"), "not bound"),
        (("retry", "MISSING"), "intent not found"),
        (("reconcile", "MISSING"), "intent not found"),
        (("recover", "PENDING"), "previously bound identity"),
        (("deactivate", "MISSING"), "subject not found"),
        (("map-user", "PENDING"), "matching verified identity"),
    ],
)
async def test_invalid_operations_are_refused(operator: Operator, argv: tuple[str, ...], message: str) -> None:
    subject_id = await operator.active_subject()
    pending = await operator.run("invite", "taken@example.com")
    names = {"SUBJECT": subject_id, "PENDING": pending["subject_id"], "MISSING": str(uuid4())}

    with pytest.raises(GatewayOperationRejectedError, match=message):
        await operator.run(*(names.get(value, value) for value in argv))


async def test_mapping_never_takes_over_an_existing_account(operator: Operator) -> None:
    subject_id = await operator.active_subject()
    subject = await operator.subject(subject_id)
    async with operator.maker() as session, session.begin():
        collision = User(email=subject.invited_email, name="collision")
        linked = User(email="linked@example.com", name="linked", kratos_identity_id=uuid4())
        session.add_all([collision, linked])

    with pytest.raises(GatewayOperationRejectedError, match="email already exists"):
        await operator.run("map-user", subject_id)
    with pytest.raises(GatewayOperationRejectedError, match="linked to another identity"):
        await operator.run("map-user", subject_id, "--user-id", linked.id)
    with pytest.raises(GatewayOperationRejectedError, match="does not exist"):
        await operator.run("map-user", subject_id, "--user-id", uuid4())
    assert (await operator.run("map-user", subject_id, "--user-id", collision.id))["user_id"] == str(collision.id)


@pytest.mark.parametrize(
    "write_case",
    [("create", False), ("create", True), ("patch", False), ("patch", True)],
    ids=["post-original-case", "post-case-variant", "self-patch-original-case", "self-patch-case-variant"],
)
async def test_gateway_user_writes_leave_invitee_email_available_for_mapping(
    write_case: tuple[Literal["create", "patch"], bool],
    app: FastAPI,
    operator: Operator,
    tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    """Denied gateway writes cannot reserve an active invitee's address."""
    write_kind, case_variant = write_case
    subject_id = await operator.active_subject()
    invitee = await operator.subject(subject_id)
    _organization, caller = await tenant_factory(
        "Gateway Write Caller Organization",
        "Gateway Write Caller",
        "gateway-write-caller@example.com",
        kratos_identity_id=uuid4(),
    )
    assert caller.id is not None
    assert caller.kratos_identity_id is not None
    assert invitee.kratos_identity_id is not None

    app.state.settings = app.state.settings.model_copy(update={"trust_gateway_identity_headers": True})
    installed: list[object] = [middleware.cls for middleware in app.user_middleware]
    assert AuthMiddleware not in installed
    assert TenantIsolationMiddleware not in installed
    attempted_email = invitee.invited_email.upper() if case_variant else invitee.invited_email
    headers = {"X-User-ID": str(caller.kratos_identity_id), "X-Email": str(caller.email)}
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    method = "POST" if write_kind == "create" else "PATCH"
    path = "/users" if write_kind == "create" else f"/users/{caller.id}"
    payload = (
        {"name": "Gateway Attempt", "email": attempted_email} if write_kind == "create" else {"email": attempted_email}
    )
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.request(method, path, json=payload, headers=headers)

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert attempted_email not in response.text
    mapped = await operator.run("map-user", subject_id)
    async with session_maker() as verification_session:
        mapped_user = await verification_session.get(User, UUID(mapped["user_id"]))

    assert mapped_user is not None
    assert mapped_user.id != caller.id
    assert mapped_user.email == invitee.invited_email
    assert mapped_user.kratos_identity_id == invitee.kratos_identity_id


async def test_kratos_outage_leaves_the_subject_unchanged(operator: Operator, configuration: Settings) -> None:
    subject_id = await operator.active_subject()
    operator.transport.identities.clear()

    with pytest.raises(KratosAuthorityUnavailableError):
        await operator.run("map-user", subject_id)
    assert await operator.admitted(subject_id, configuration) == "identity_not_found"


async def test_service_layer_validates_input_without_the_cli(
    gateway_operator_sessions: GatewayOperatorSessions,
    gateway_policy_factory: GatewayPolicyFactory,
) -> None:
    seed: GatewayPolicySeed = await gateway_policy_factory()
    unverified = KratosIdentityEvidence(seed.identity_id, True, seed.email, False, True)
    calls: list[tuple[str, Callable[[AsyncSession], Awaitable[object]]]] = [
        ("literal slug", lambda session: gateway_provisioning.enroll_service(session, "Bad Slug")),
        ("email is invalid", lambda session: gateway_provisioning.invite_subject(session, "nope")),
        (
            "timezone-aware",
            lambda session: gateway_provisioning.invite_subject(
                session,
                "naive@example.com",
                expires_at=datetime.fromisoformat("2999-01-01T00:00:00"),
            ),
        ),
        (
            "activated or disabled",
            lambda session: gateway_provisioning.transition_subject(
                session, seed.subject_id, target=GatewaySubjectState.PENDING
            ),
        ),
        (
            "current verified Kratos evidence",
            lambda session: gateway_provisioning.transition_subject(
                session, seed.subject_id, target=GatewaySubjectState.ACTIVE, verified_evidence=unverified
            ),
        ),
    ]
    for message, call in calls:
        with pytest.raises(GatewayOperationRejectedError, match=message):
            async with gateway_operator_sessions.operator_a() as session, session.begin():
                await call(session)


@pytest.mark.parametrize(
    "argv",
    [
        ["enroll", "Bad"],
        ["grant-role", str(uuid4()), "Bad"],
        ["invite", "nope"],
        ["invite", "a@example.com", "--expires-at", "soon"],
        ["invite", "a@example.com", "--expires-at", "2999-01-01T00:00:00"],
    ],
)
async def test_cli_rejects_malformed_arguments(argv: list[str]) -> None:
    with pytest.raises(SystemExit):
        gateway_operator._parser().parse_args(argv)


async def test_cli_requires_its_own_database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GATEWAY_OPERATOR_DATABASE_URL", raising=False)
    args = gateway_operator._parser().parse_args(["enroll", "api"])
    with pytest.raises(GatewayOperationRejectedError, match="GATEWAY_OPERATOR_DATABASE_URL"):
        await gateway_operator._run(args)


async def test_cli_runs_with_the_operator_database_url(
    gateway_operator_sessions: GatewayOperatorSessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = gateway_operator_sessions.operator_a.kw["bind"]
    monkeypatch.setenv("GATEWAY_OPERATOR_DATABASE_URL", engine.url.render_as_string(hide_password=False))
    args = gateway_operator._parser().parse_args(["enroll", "api"])

    assert json.dumps(await gateway_operator._run(args)) == '{"status": "enrolled", "service_id": "api"}'


def _existing_user(operator: Operator, template: str = "active") -> UUID:
    """An identity created before the gateway policy existed."""
    identity_id = uuid4()
    operator.transport.add_identity(identity_id, f"{identity_id.hex}@example.com", template, email_verified=True)
    return identity_id


async def _audit_rows(operator: Operator, record_id: str) -> list[ActivityLog]:
    async with operator.maker() as session:
        statement = select(ActivityLog).where(col(ActivityLog.resource_id) == UUID(record_id))
        return list((await session.scalars(statement)).all())


def _operator_ids(sessions: GatewayOperatorSessions) -> tuple[str, str]:
    """The operator IDs behind ``operator_a`` and ``operator_b``."""
    first, second = (login.removeprefix("gateway_op_") for login in sessions.logins[:2])
    return first, second


async def _audit_attribution(operator: Operator, intent_id: UUID, phase: str) -> tuple[object, ...]:
    """Outcome, actor, initiator and revision of the one audit row an intent has for a phase."""
    [row] = [item for item in await _audit_rows(operator, str(intent_id)) if item.details["phase"] == phase]
    return tuple(row.details[key] for key in ("outcome", "operator_id", "initiated_by", "expected_revision"))


async def test_adopt_admits_exactly_the_named_identity_and_is_audited(
    operator: Operator, configuration: Settings
) -> None:
    await operator.run("enroll", "api")
    identity_id = _existing_user(operator)
    bystander = _existing_user(operator)

    adopted = await operator.run("adopt", identity_id, "--role", "auditor")

    subject = await operator.subject(adopted["subject_id"])
    assert subject.kratos_identity_id == identity_id
    assert subject.roles == ["auditor", "member"]
    assert await operator.admitted(adopted["subject_id"], configuration) == "allowed"
    async with operator.maker() as session:
        decision = await check_service_access(session, configuration, bystander, "api")
    assert not decision.allowed
    [audit] = await _audit_rows(operator, adopted["subject_id"])
    assert audit.details["operation"] == "adopt"
    assert str(identity_id) not in json.dumps(audit.details)
    assert audit.details["operator_id"]
    # Only the lookup by ID reached Kratos: nothing was created, changed or searched.
    assert {method for method, _ in operator.transport.requests} == {"GET"}
    with pytest.raises(GatewayOperationRejectedError, match="already exists"):
        await operator.run("adopt", identity_id)


@pytest.mark.parametrize("missing", ["password", "verification", "active"])
async def test_adopt_requires_an_enrolled_identity(operator: Operator, missing: str) -> None:
    identity_id = _existing_user(operator, "inactive" if missing == "active" else "active")
    identity = operator.transport.identities[str(identity_id)]
    if missing == "password":
        cast(dict[str, dict[str, object]], identity["credentials"])["password"]["config"] = {}
    if missing == "verification":
        cast(list[dict[str, object]], identity["verifiable_addresses"])[0]["verified"] = False

    with pytest.raises(GatewayOperationRejectedError, match="active, verified and password-enabled"):
        await operator.run("adopt", identity_id)

    async with operator.maker() as session:
        found = await session.scalar(
            select(GatewaySubject).where(col(GatewaySubject.kratos_identity_id) == identity_id)
        )
    assert found is None


async def test_adopt_never_takes_over_an_invitation_for_the_same_address(operator: Operator) -> None:
    async with operator.maker() as session, session.begin():
        await gateway_provisioning.invite_subject(session, "held@example.com")
    identity_id = uuid4()
    operator.transport.add_identity(identity_id, "Held@example.com", email_verified=True)

    with pytest.raises(GatewayOperationRejectedError, match="already exists"):
        await operator.run("adopt", identity_id)


async def _stuck_invitation(operator: Operator, email: str) -> str:
    """Invite an address Kratos already holds, leaving the creation unresolved."""
    with pytest.raises(GatewayOperationRejectedError, match="create_identity failed") as failed:
        await operator.run("invite", email)
    async with operator.maker() as session:
        subject = await session.scalar(select(GatewaySubject).where(col(GatewaySubject.invited_email) == email))
    assert subject is not None
    assert f"run cancel {subject.id}" in str(failed.value)
    with pytest.raises(GatewayOperationRejectedError, match=f"subject {subject.id}"):
        await operator.run("invite", email)
    return str(subject.id)


async def test_cancel_frees_the_address_so_the_real_account_can_be_adopted(operator: Operator) -> None:
    identity_id = _existing_user(operator)
    email = f"{identity_id.hex}@example.com"
    subject_id = await _stuck_invitation(operator, email)
    with pytest.raises(GatewayOperationRejectedError, match="adopt it instead"):
        await operator.run("cancel", subject_id, "--delete-orphan", identity_id)

    cancelled = await operator.run("cancel", subject_id)

    assert cancelled["status"] == "cancelled"
    assert str(identity_id) in operator.transport.identities
    assert await operator.intents(subject_id) == []
    assert "cancel" in {row.details["operation"] for row in await _audit_rows(operator, subject_id)}
    assert (await operator.run("adopt", identity_id))["status"] == "active"


async def test_cancel_deletes_only_the_named_empty_leftover(operator: Operator) -> None:
    orphan = uuid4()
    operator.transport.add_identity(orphan, "orphan@example.com", "unverified")
    cast(dict[str, dict[str, object]], operator.transport.identities[str(orphan)]["credentials"])["password"][
        "config"
    ] = {}
    subject_id = await _stuck_invitation(operator, "orphan@example.com")
    unrelated = _existing_user(operator)
    with pytest.raises(GatewayOperationRejectedError, match="does not match"):
        await operator.run("cancel", subject_id, "--delete-orphan", unrelated)

    result = await operator.run("cancel", subject_id, "--delete-orphan", orphan)

    assert result["deleted_identity_id"] == str(orphan)
    assert set(operator.transport.identities) == {str(unrelated)}
    rows = await _audit_rows(operator, subject_id)
    assert {"delete_orphan_identity", "cancel"} <= {row.details["operation"] for row in rows}
    reference = hmac.new(REFERENCE_KEY.encode(), str(orphan).encode(), hashlib.sha256).hexdigest()
    references = [row.details["identity_reference"] for row in rows if "identity_reference" in row.details]
    assert references == [reference, reference]
    assert str(orphan) not in json.dumps([row.details for row in rows])
    assert (await operator.run("invite", "orphan@example.com"))["subject_id"] != subject_id


@pytest.mark.parametrize("kind", ["active", "bound_invitation", "live_claim"])
async def test_cancel_refuses_anything_but_an_unresolved_creation(operator: Operator, kind: str) -> None:
    message = "without a bound identity"
    if kind == "active":
        subject_id = await operator.active_subject()
    elif kind == "bound_invitation":
        subject_id = (await operator.run("invite", "bound@example.com"))["subject_id"]
    else:
        async with operator.maker() as session, session.begin():
            subject, intent = await gateway_provisioning.invite_subject(session, "live@example.com")
        assert intent.id is not None
        await gateway_provisioning._claim_remote_intent(operator.maker, intent.id)
        subject_id, message = str(subject.id), "still in flight"

    with pytest.raises(GatewayOperationRejectedError, match=message):
        await operator.run("cancel", subject_id)

    assert await operator.subject(subject_id)


async def test_recover_refuses_reissue_until_the_earlier_code_has_expired(
    operator: Operator, configuration: Settings
) -> None:
    subject_id = await operator.active_subject()
    sent = len(operator.transport.requests)
    before = await operator.subject(subject_id)

    with pytest.raises(GatewayOperationRejectedError, match=r"retry after \d{4}-.*\+00:00.*use deactivate"):
        await operator.run("recover", subject_id)

    assert len(operator.transport.requests) == sent
    assert (await operator.subject(subject_id)).revision == before.revision
    assert await operator.admitted(subject_id, configuration) == "allowed"

    await operator.expire_codes(subject_id)
    assert (await operator.run("recover", subject_id))["recovery_code"]


async def test_reinvite_refuses_reissue_until_the_earlier_code_has_expired(operator: Operator) -> None:
    await operator.run("enroll", "api")
    invited = await operator.run("invite", "waiting@example.com")

    with pytest.raises(GatewayOperationRejectedError, match="may still be redeemable"):
        await operator.run("reinvite", invited["subject_id"])
    assert (await operator.subject(invited["subject_id"])).invitation_generation == 1

    await operator.expire_codes(invited["subject_id"])
    assert (await operator.run("reinvite", invited["subject_id"]))["recovery_code"]


async def test_an_unanswered_code_request_also_blocks_reissue(
    operator: Operator, monkeypatch: pytest.MonkeyPatch
) -> None:
    subject_id = await operator.active_subject()
    await operator.expire_codes(subject_id)

    async def lost(*_args: object) -> dict[str, str]:
        raise KratosAuthorityUnavailableError

    monkeypatch.setattr(kratos_admin, "issue_recovery_code", lost)
    with pytest.raises(GatewayOperationRejectedError, match=f"code lifetime, run reinvite {subject_id}"):
        await operator.run("recover", subject_id)
    with pytest.raises(GatewayOperationRejectedError, match="may still be redeemable"):
        await operator.run("recover", subject_id)


async def test_recover_revokes_sessions_before_issuing_the_code(operator: Operator) -> None:
    subject_id = await operator.active_subject()
    identity_id = str((await operator.subject(subject_id)).kratos_identity_id)
    await operator.expire_codes(subject_id)
    operator.transport.requests.clear()

    await operator.run("recover", subject_id)

    calls = [call for call in operator.transport.requests if call[0] != "GET"]
    assert calls == [("DELETE", f"/admin/identities/{identity_id}/sessions"), ("POST", "/admin/recovery/code")]


@pytest.mark.parametrize("command", ["deactivate", "recover"])
async def test_an_identity_without_sessions_can_still_be_contained(
    operator: Operator, configuration: Settings, command: str
) -> None:
    subject_id = await operator.active_subject()
    await operator.expire_codes(subject_id)
    operator.transport.sessionless = True

    result = await operator.run(command, subject_id)

    assert result["status"] == "completed"
    assert {intent.status for intent in await operator.intents(subject_id)} == {GatewayIntentStatus.COMPLETED}
    await operator.run("reactivate", subject_id)
    assert await operator.admitted(subject_id, configuration) == "allowed"


async def test_reactivate_waits_for_the_recovery_session_revocation(
    operator: Operator, configuration: Settings
) -> None:
    subject_id = await operator.active_subject()
    await operator.expire_codes(subject_id)
    operator.transport.fail_session_revocation = True
    with pytest.raises(GatewayOperationRejectedError, match="reconcile the durable intent"):
        await operator.run("recover", subject_id)
    revoke, issue = (await operator.intents(subject_id))[-2:]
    if revoke.step != "revoke_sessions":
        revoke, issue = issue, revoke
    assert issue.status == GatewayIntentStatus.PENDING
    with pytest.raises(GatewayOperationRejectedError, match="before access is restored"):
        await operator.run("retry", issue.id)
    operator.transport.fail_session_revocation = False
    assert (await operator.run("reconcile", revoke.id))["status"] == "completed"
    assert (await operator.run("retry", issue.id))["recovery_code"]
    await operator.run("reactivate", subject_id)
    assert await operator.admitted(subject_id, configuration) == "allowed"


@pytest.mark.parametrize("failed_step", ["revoke_sessions", "set_identity_state"])
async def test_reactivate_never_revives_sessions_a_failed_deactivation_left_alive(
    operator: Operator, configuration: Settings, monkeypatch: pytest.MonkeyPatch, failed_step: str
) -> None:
    subject_id = await operator.active_subject()
    identity_id = str((await operator.subject(subject_id)).kratos_identity_id)
    operator.transport.live_sessions.add(identity_id)
    if failed_step == "revoke_sessions":
        operator.transport.fail_session_revocation = True
        with pytest.raises(GatewayOperationRejectedError, match="reconcile the durable intent"):
            await operator.run("deactivate", subject_id)
    else:
        await _fail_state_change(operator, monkeypatch, "deactivate", subject_id)
        operator.transport.fail_session_revocation = True

    # Revocation still fails, so reactivation must not admit the account.
    with contextlib.suppress(GatewayOperationRejectedError):
        await operator.run("reactivate", subject_id)
    assert await operator.admitted(subject_id, configuration) != "allowed"
    assert identity_id in operator.transport.live_sessions

    operator.transport.fail_session_revocation = False
    for intent_id in [key for key in await operator.run("reconcile") if key != "status"]:
        with contextlib.suppress(GatewayOperationRejectedError):
            await operator.run("reconcile", intent_id)
    await operator.run("reactivate", subject_id)
    assert await operator.admitted(subject_id, configuration) == "allowed"
    assert identity_id not in operator.transport.live_sessions


async def test_reactivate_revokes_before_it_restores_an_unrevoked_recovery(
    operator: Operator, configuration: Settings
) -> None:
    subject_id = await operator.active_subject()
    identity_id = str((await operator.subject(subject_id)).kratos_identity_id)
    operator.transport.live_sessions.add(identity_id)
    await operator.expire_codes(subject_id)
    operator.transport.fail_session_revocation = True
    for command in ("recover", "reactivate"):
        with pytest.raises(GatewayOperationRejectedError, match="reconcile the durable intent"):
            await operator.run(command, subject_id)
    assert await operator.admitted(subject_id, configuration) != "allowed"

    operator.transport.fail_session_revocation = False
    operator.transport.requests.clear()
    await operator.run("deactivate", subject_id)
    await operator.run("reactivate", subject_id)
    assert await operator.admitted(subject_id, configuration) == "allowed"
    assert identity_id not in operator.transport.live_sessions


async def test_invite_reports_the_identity_of_a_creation_that_did_not_complete(
    operator: Operator, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_create = kratos_admin.create_identity
    created: list[UUID] = []

    async def answered_after_expiry(selected: Settings, email: str) -> UUID:
        created.append(await real_create(selected, email))
        async with operator.maker() as session, session.begin():
            subject = await session.scalar(select(GatewaySubject).where(col(GatewaySubject.invited_email) == email))
            assert subject is not None
            subject.invitation_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        return created[-1]

    monkeypatch.setattr(kratos_admin, "create_identity", answered_after_expiry)

    result = await operator.run("invite", f"{uuid4().hex}@example.com")

    assert result["status"] == "uncertain"
    assert result["identity_id"] == str(created[0])
    assert (await operator.subject(result["subject_id"])).kratos_identity_id is None


async def test_reactivate_revokes_a_sign_in_made_after_the_recovery_revocation(
    operator: Operator, configuration: Settings
) -> None:
    subject_id = await operator.active_subject()
    identity_id = str((await operator.subject(subject_id)).kratos_identity_id)
    await operator.expire_codes(subject_id)
    await operator.run("recover", subject_id)
    # Recovery leaves the identity active, so the old password still signs in.
    operator.transport.live_sessions.add(identity_id)

    await operator.run("reactivate", subject_id)

    assert await operator.admitted(subject_id, configuration) == "allowed"
    assert identity_id not in operator.transport.live_sessions


async def test_an_unanswered_code_request_is_retired_once_its_code_has_expired(operator: Operator) -> None:
    subject_id = await operator.active_subject()
    await operator.expire_codes(subject_id)
    async with operator.maker() as session, session.begin():
        revoke, issue = await gateway_provisioning.recover_subject(session, UUID(subject_id))
    await operator.run("retry", revoke.id)
    claim = await _claim(operator, issue)
    await gateway_provisioning._record_remote_failure(operator.maker, claim)
    operator.transport.requests.clear()

    with pytest.raises(GatewayOperationRejectedError, match=r"after \d{4}-.* to retire it"):
        await operator.run("reconcile", issue.id)
    await operator.expire_codes(subject_id)
    assert (await operator.run("reconcile", issue.id))["status"] == "superseded"

    assert operator.transport.requests == []
    assert await operator.run("reconcile") == {"status": "listed"}
    [audit] = [row for row in await _audit_rows(operator, str(issue.id)) if row.details["phase"] == "superseded"]
    assert audit.details["outcome"] == "unanswered_code_expired"


async def test_cancel_finishes_after_the_orphan_was_already_deleted(
    operator: Operator, monkeypatch: pytest.MonkeyPatch
) -> None:
    await operator.run("enroll", "api")
    leftover = uuid4()
    operator.transport.add_identity(leftover, "leftover@example.com", "unverified")
    cast(dict[str, dict[str, object]], operator.transport.identities[str(leftover)]["credentials"])["password"][
        "config"
    ] = {}
    subject_id = await _stuck_invitation(operator, "leftover@example.com")
    delete = kratos_admin.delete_identity

    async def answer_lost(selected: Settings, identity_id: UUID) -> None:
        await delete(selected, identity_id)
        msg = "lost"
        raise KratosAuthorityUnavailableError(msg)

    with monkeypatch.context() as patched:
        patched.setattr(gateway_operator, "delete_identity", answer_lost)
        with pytest.raises(KratosAuthorityUnavailableError):
            await operator.run("cancel", subject_id, "--delete-orphan", leftover)
    assert str(leftover) not in operator.transport.identities

    # Only the identity this invitation's deletion was recorded for is accepted as gone.
    with pytest.raises(GatewayOperationRejectedError, match="no earlier deletion"):
        await operator.run("cancel", subject_id, "--delete-orphan", uuid4())
    result = await operator.run("cancel", subject_id, "--delete-orphan", leftover)

    assert result["deleted_identity_id"] == str(leftover)
    assert await operator.run("reconcile") == {"status": "listed"}


async def test_a_changed_email_is_a_refusal_not_an_outage(operator: Operator, configuration: Settings) -> None:
    subject_id = await operator.active_subject()
    identity_id = str((await operator.subject(subject_id)).kratos_identity_id)
    cast(dict[str, str], operator.transport.identities[identity_id]["traits"])["email"] = "moved@example.com"

    assert await operator.admitted(subject_id, configuration) == "identity_email_mismatch"


async def test_enroll_never_changes_an_enrolled_service(operator: Operator, configuration: Settings) -> None:
    subject_id = await operator.active_subject()
    await operator.run("restrict", "api", "auditor")

    await operator.run("enroll", "api")
    await operator.run("enroll", "api", "--required-role", "auditor")
    with pytest.raises(GatewayOperationRejectedError, match="use restrict"):
        await operator.run("enroll", "api", "--required-role", "member")
    assert await operator.admitted(subject_id, configuration) == "role_required"

    async with operator.maker() as session, session.begin():
        service = await session.scalar(select(GatewayService).where(col(GatewayService.service_id) == "api"))
        assert service is not None
        service.enabled = False
    with pytest.raises(GatewayOperationRejectedError, match="disabled"):
        await operator.run("enroll", "api")


async def test_audit_rows_say_what_changed(operator: Operator) -> None:
    subject_id = await operator.active_subject()
    await operator.run("restrict", "api", "auditor")
    await operator.run("grant-role", subject_id, "auditor")
    await operator.run("remove-role", subject_id, "auditor")
    mapped = await operator.run("map-user", subject_id)

    async with operator.maker() as session:
        rows = list((await session.scalars(select(ActivityLog))).all())
    details = {(row.resource_id, row.details["operation"]): row.details for row in rows}
    subject = UUID(subject_id)
    assert details[subject, "grant_role"]["role"] == "auditor"
    assert details[subject, "remove_role"]["role"] == "auditor"
    assert details[subject, "map_user"]["user_id"] == mapped["user_id"]
    restricted = next(row.details for row in rows if row.details["operation"] == "restrict_service")
    assert (restricted["previous_required_role"], restricted["required_role"]) == ("member", "auditor")


async def test_cancel_audit_identifies_the_invitation_without_its_address(operator: Operator) -> None:
    await operator.run("enroll", "api")
    identity_id = _existing_user(operator)
    email = f"{identity_id.hex}@example.com"
    with pytest.raises(GatewayOperationRejectedError, match="create_identity failed"):
        await operator.run("invite", email, "--role", "auditor")
    async with operator.maker() as session:
        subject = await session.scalar(select(GatewaySubject).where(col(GatewaySubject.invited_email) == email))
    assert subject is not None
    subject_id = str(subject.id)
    await operator.run("revoke", "api", subject_id)

    await operator.run("cancel", subject_id)

    [cancel] = [row for row in await _audit_rows(operator, subject_id) if row.details["operation"] == "cancel"]
    assert cancel.details["removed_roles"] == ["auditor", "member"]
    assert cancel.details["denied_services"] == ["api"]
    expected = hmac.new(REFERENCE_KEY.encode(), email.encode(), hashlib.sha256).hexdigest()
    assert cancel.details["invitation_reference"] == expected
    assert email not in json.dumps([row.details for row in await _audit_rows(operator, subject_id)])


@pytest.mark.parametrize("key", [None, "too-short"])
async def test_cancel_refuses_without_an_audit_reference_key(
    operator: Operator, configuration: Settings, monkeypatch: pytest.MonkeyPatch, key: str | None
) -> None:
    monkeypatch.setenv("GATEWAY_OPERATOR_DATABASE_URL", "postgresql+psycopg://unused.invalid/app")
    monkeypatch.setattr(configuration, "gateway_audit_reference_key", key)
    orphan = uuid4()
    args = gateway_operator._parser().parse_args(["cancel", str(uuid4()), "--delete-orphan", str(orphan)])

    with pytest.raises(GatewayOperationRejectedError, match="GATEWAY_AUDIT_REFERENCE_KEY"):
        await gateway_operator._run(args)
    with pytest.raises(GatewayOperationRejectedError, match="GATEWAY_AUDIT_REFERENCE_KEY"):
        async with operator.maker() as session, session.begin():
            gateway_provisioning.require_reference_key(key)
    assert operator.transport.requests == []


@pytest.mark.parametrize(
    "argv",
    [
        ["invite", "a@example.com"],
        ["adopt", str(uuid4())],
        ["activate", str(uuid4())],
        ["deactivate", str(uuid4())],
        ["reactivate", str(uuid4())],
        ["recover", str(uuid4())],
        ["reinvite", str(uuid4())],
        ["map-user", str(uuid4())],
        ["retry", str(uuid4())],
        ["reconcile", str(uuid4())],
        ["cancel", str(uuid4()), "--delete-orphan", str(uuid4())],
    ],
    ids=lambda argv: str(argv[0]),
)
async def test_cli_refuses_kratos_commands_without_an_admin_url_before_any_write(
    configuration: Settings, monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    # An unreachable database proves the refusal comes before any connection.
    monkeypatch.setenv("GATEWAY_OPERATOR_DATABASE_URL", "postgresql+psycopg://unused.invalid/app")
    monkeypatch.setattr(configuration, "kratos_admin_url", None)

    with pytest.raises(GatewayOperationRejectedError, match="KRATOS_ADMIN_URL is required"):
        await gateway_operator._run(gateway_operator._parser().parse_args(argv))


async def test_expired_invitation_cannot_be_reactivated_through_deactivation(operator: Operator) -> None:
    await operator.run("enroll", "api")
    invited = await operator.run("invite", "skipped@example.com")
    subject_id = invited["subject_id"]
    operator.transport.complete_enrollment(UUID(invited["identity_id"]))
    async with operator.maker() as session, session.begin():
        stale = await session.get(GatewaySubject, UUID(subject_id))
        assert stale is not None
        stale.invitation_expires_at = datetime.now(UTC) - timedelta(seconds=1)

    for command in ("deactivate", "reactivate"):
        with pytest.raises(GatewayOperationRejectedError, match="pending invitation is already denied"):
            await operator.run(command, subject_id)
    assert (await operator.subject(subject_id)).state == GatewaySubjectState.PENDING
    with pytest.raises(GatewayOperationRejectedError, match="requires a previously bound identity"):
        await operator.run("recover", subject_id)


async def test_rerun_deactivate_finishes_the_session_revocation(operator: Operator) -> None:
    subject_id = await operator.active_subject()
    identity_id = str((await operator.subject(subject_id)).kratos_identity_id)
    working = dict(operator.transport.identities)
    operator.transport.identities.clear()
    with pytest.raises(GatewayOperationRejectedError, match="reconcile the durable intent"):
        await operator.run("deactivate", subject_id)
    state, revoke = sorted((await operator.intents(subject_id))[-2:], key=lambda item: item.step, reverse=True)

    # Uncertain work cannot be replayed blindly: every outstanding ID is named.
    with pytest.raises(GatewayOperationRejectedError, match=f"set_identity_state={state.id}.*={revoke.id}"):
        await operator.run("deactivate", subject_id)

    operator.transport.identities.update(working)
    await operator.run("reconcile", state.id)
    operator.transport.requests.clear()
    assert (await operator.run("deactivate", subject_id))["status"] == "completed"
    assert operator.transport.requests[-1] == ("DELETE", f"/admin/identities/{identity_id}/sessions")
    assert (await operator.subject(subject_id)).remote_sync_status == GatewaySyncStatus.RESOLVED


def _verified(identity_id: UUID) -> KratosIdentityEvidence:
    return KratosIdentityEvidence(identity_id, True, "unused@example.com", email_verified=True, password_enrolled=True)


async def _queue(operator: Operator, subject_id: str, target: GatewaySubjectState) -> list[GatewayRemoteIntent]:
    identity_id = (await operator.subject(subject_id)).kratos_identity_id
    assert identity_id is not None
    async with operator.maker() as session, session.begin():
        return await gateway_provisioning.transition_subject(
            session, UUID(subject_id), target=target, verified_evidence=_verified(identity_id)
        )


async def _claim(operator: Operator, intent: GatewayRemoteIntent) -> gateway_provisioning.RemoteAttempt:
    assert intent.id is not None
    claim = await gateway_provisioning._claim_remote_intent(operator.maker, intent.id)
    assert isinstance(claim, gateway_provisioning.RemoteAttempt)
    return claim


async def _reenable(operator: Operator, subject_id: str) -> None:
    """Reactivate over a deactivation that never revoked: revocation runs first."""
    queued = await _queue(operator, subject_id, GatewaySubjectState.ACTIVE)
    assert [intent.step for intent in queued] == ["revoke_sessions", "set_identity_state"]
    for intent in queued:
        await operator.run("retry", intent.id)


async def test_late_disable_after_reactivation_queues_a_correction(
    operator: Operator, configuration: Settings
) -> None:
    subject_id = await operator.active_subject()
    identity_id = str((await operator.subject(subject_id)).kratos_identity_id)
    disable = (await _queue(operator, subject_id, GatewaySubjectState.DISABLED))[0]
    claim = await _claim(operator, disable)
    await _reenable(operator, subject_id)
    # The delayed disable now lands in Kratos and answers.
    operator.transport.identities[identity_id]["state"] = "inactive"
    result = await gateway_provisioning._record_remote_success(operator.maker, claim, {})

    assert result["status"] == "uncertain"
    assert await operator.admitted(subject_id, configuration) == "remote_state_unresolved"
    correction = result["corrective_intent_ids"]
    [row] = [item for item in await operator.intents(subject_id) if str(item.id) == correction]
    assert (row.operation, row.intended_remote_state) == ("correct", "active")
    assert row.initiated_by == claim.initiated_by
    await operator.run("retry", correction)
    assert operator.transport.identities[identity_id]["state"] == "active"
    assert await operator.admitted(subject_id, configuration) == "allowed"


async def test_late_enable_after_deactivation_queues_a_correction(operator: Operator) -> None:
    subject_id = await operator.active_subject()
    identity_id = str((await operator.subject(subject_id)).kratos_identity_id)
    await operator.run("deactivate", subject_id)
    revoke, enable = await _queue(operator, subject_id, GatewaySubjectState.ACTIVE)
    await operator.run("retry", revoke.id)
    claim = await _claim(operator, enable)
    await operator.run("deactivate", subject_id)
    operator.transport.identities[identity_id]["state"] = "active"

    result = await gateway_provisioning._record_remote_success(operator.maker, claim, {})

    state_id, revoke_id = result["corrective_intent_ids"].split(",")
    await operator.run("retry", state_id)
    await operator.run("retry", revoke_id)
    assert operator.transport.identities[identity_id]["state"] == "inactive"
    subject = await operator.subject(subject_id)
    assert (subject.state, subject.remote_sync_status) == ("disabled", GatewaySyncStatus.RESOLVED)


@pytest.mark.parametrize("landed", [True, False], ids=["applied", "not-applied"])
async def test_reconciling_a_stale_disable_converges_after_reactivation(
    operator: Operator,
    gateway_operator_sessions: GatewayOperatorSessions,
    configuration: Settings,
    landed: bool,
) -> None:
    subject_id = await operator.active_subject()
    identity_id = str((await operator.subject(subject_id)).kratos_identity_id)
    disable = (await _queue(operator, subject_id, GatewaySubjectState.DISABLED))[0]
    claim = await _claim(operator, disable)
    await gateway_provisioning._record_remote_failure(operator.maker, claim)
    await _reenable(operator, subject_id)
    if landed:
        operator.transport.identities[identity_id]["state"] = "inactive"

    assert disable.id is not None
    result = await gateway_provisioning.reconcile_intent(
        gateway_operator_sessions.operator_b, configuration, disable.id
    )

    assert result["status"] == "superseded"
    operator_a, operator_b = _operator_ids(gateway_operator_sessions)
    assert await _audit_attribution(operator, disable.id, "superseded") == (
        "current_policy_mismatch",
        operator_b,
        operator_a,
        disable.expected_subject_revision,
    )
    assert ("corrective_intent_ids" in result) is landed
    if landed:
        await operator.run("retry", result["corrective_intent_ids"])
    assert await operator.admitted(subject_id, configuration) == "allowed"


async def test_reactivate_repairs_an_active_subject_that_kratos_holds_inactive(
    operator: Operator, configuration: Settings
) -> None:
    subject_id = await operator.active_subject()
    identity_id = str((await operator.subject(subject_id)).kratos_identity_id)
    operator.transport.identities[identity_id]["state"] = "inactive"

    assert (await operator.run("reactivate", subject_id))["status"] == "completed"
    assert await operator.admitted(subject_id, configuration) == "allowed"


async def test_deny_on_one_service_leaves_the_subject_revision_alone(operator: Operator) -> None:
    subject_id = await operator.active_subject()
    await operator.run("enroll", "reports")
    before = (await operator.subject(subject_id)).revision

    await operator.run("revoke", "reports", subject_id)
    await operator.run("restore", "reports", subject_id)

    assert (await operator.subject(subject_id)).revision == before


async def test_audit_rows_name_the_subject_after_cancel_removes_the_live_rows(operator: Operator) -> None:
    await operator.run("enroll", "api")
    email = f"{uuid4().hex}@example.com"
    operator.transport.add_identity(uuid4(), email, "unverified")
    subject_id = await _stuck_invitation(operator, email)
    await operator.run("revoke", "api", subject_id)
    await operator.run("restore", "api", subject_id)
    [intent] = await operator.intents(subject_id)
    await operator.run("cancel", subject_id)

    async with operator.maker() as session:
        rows = list((await session.scalars(select(ActivityLog))).all())
    child_rows = [row for row in rows if row.resource_type in {"gateway_deny", "gateway_remote_intent"}]
    assert {row.details["operation"] for row in child_rows} == {"revoke", "restore", "invite"}
    assert {row.details["subject_id"] for row in child_rows} == {subject_id}
    assert {row.resource_id for row in child_rows if row.resource_type == "gateway_remote_intent"} == {intent.id}


@pytest.mark.parametrize("superseded", [False, True], ids=["completed", "late"])
async def test_late_and_completed_creation_audits_omit_the_identity(operator: Operator, superseded: bool) -> None:
    async with operator.maker() as session, session.begin():
        subject, intent = await gateway_provisioning.invite_subject(session, "traced@example.com")
    assert intent.id is not None
    claim = await _claim(operator, intent)
    if superseded:
        async with operator.maker() as session, session.begin():
            stale = await session.get(GatewaySubject, subject.id)
            assert stale is not None
            stale.invitation_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    identity_id = uuid4()

    result = await gateway_provisioning._record_remote_success(
        operator.maker, claim, {"identity_id": str(identity_id)}
    )

    # A late identity is bound nowhere, so the operator still learns it from the command.
    assert result.get("identity_id") == str(identity_id)
    phase = "late_result" if superseded else "completion"
    [row] = [item for item in await _audit_rows(operator, str(intent.id)) if item.details["phase"] == phase]
    assert str(identity_id) not in json.dumps(row.details)
    assert row.details["subject_id"] == str(subject.id)


def _change_email(operator: Operator, identity_id: str) -> None:
    """What the account holder can do through the Kratos settings flow."""
    identity = operator.transport.identities[identity_id]
    cast(dict[str, str], identity["traits"])["email"] = "moved@example.com"


@pytest.mark.parametrize("command", ["deactivate", "recover"])
async def test_a_changed_email_does_not_block_containment(
    operator: Operator, configuration: Settings, command: str
) -> None:
    subject_id = await operator.active_subject()
    identity_id = str((await operator.subject(subject_id)).kratos_identity_id)
    await operator.expire_codes(subject_id)
    _change_email(operator, identity_id)
    operator.transport.requests.clear()

    if command == "deactivate":
        assert (await operator.run("deactivate", subject_id))["status"] == "completed"
        assert operator.transport.identities[identity_id]["state"] == "inactive"
    else:
        # Sessions are revoked, but no code is issued to an address that moved.
        with pytest.raises(GatewayOperationRejectedError, match="issue_recovery_code failed"):
            await operator.run("recover", subject_id)
        assert ("POST", "/admin/recovery/code") not in operator.transport.requests
    assert ("DELETE", f"/admin/identities/{identity_id}/sessions") in operator.transport.requests
    assert await operator.admitted(subject_id, configuration) == "subject_inactive"
    with pytest.raises(KratosAuthorityUnavailableError):
        await operator.run("reactivate", subject_id)


async def test_an_abandoned_disable_reconciles_after_the_email_changed(operator: Operator) -> None:
    subject_id = await operator.active_subject()
    identity_id = str((await operator.subject(subject_id)).kratos_identity_id)
    disable = (await _queue(operator, subject_id, GatewaySubjectState.DISABLED))[0]
    claim = await _claim(operator, disable)
    await gateway_provisioning._record_remote_failure(operator.maker, claim)
    _change_email(operator, identity_id)

    assert (await operator.run("reconcile", disable.id))["status"] == "completed"
    assert operator.transport.identities[identity_id]["state"] == "inactive"


@pytest.mark.parametrize(("call", "step"), [("create_identity", "invite"), ("issue_recovery_code", "recover")])
async def test_a_role_change_cannot_discard_an_unrepeatable_answer(
    operator: Operator, monkeypatch: pytest.MonkeyPatch, call: str, step: str
) -> None:
    if step == "recover":
        subject_id = await operator.active_subject()
        await operator.expire_codes(subject_id)
    original = getattr(kratos_admin, call)
    reached, release = asyncio.Event(), asyncio.Event()

    async def held(*args: object) -> object:
        reached.set()
        await release.wait()
        return await original(*args)

    monkeypatch.setattr(kratos_admin, call, held)
    argv = ("invite", "barrier@example.com") if step == "invite" else ("recover", subject_id)
    running = asyncio.create_task(operator.run(*argv))
    await asyncio.wait_for(reached.wait(), timeout=10)
    if step == "invite":
        async with operator.maker() as session:
            found = await session.scalar(
                select(col(GatewaySubject.id)).where(col(GatewaySubject.invited_email) == "barrier@example.com")
            )
        subject_id = str(found)

    with pytest.raises(GatewayIntentBusyError, match="still in flight"):
        await operator.run("grant-role", subject_id, "auditor")
    release.set()

    assert (await running)["recovery_code"]
    await operator.run("grant-role", subject_id, "auditor")


async def test_a_late_recovery_answer_releases_no_secret(operator: Operator) -> None:
    subject_id = await operator.active_subject()
    await operator.expire_codes(subject_id)
    async with operator.maker() as session, session.begin():
        revoke, issue = await gateway_provisioning.recover_subject(session, UUID(subject_id))
    await operator.run("retry", revoke.id)
    claim = await _claim(operator, issue)
    await operator.run("deactivate", subject_id)

    result = await gateway_provisioning._record_remote_success(
        operator.maker, claim, {"recovery_code": "late-code-canary", "recovery_link": "late-link-canary"}
    )

    assert result == {"status": "uncertain", "intent_id": str(issue.id)}


async def test_reconcile_audits_the_reset_even_when_the_retry_never_starts(
    operator: Operator, monkeypatch: pytest.MonkeyPatch
) -> None:
    subject_id = await operator.active_subject()
    disable = (await _queue(operator, subject_id, GatewaySubjectState.DISABLED))[0]
    claim = await _claim(operator, disable)
    await gateway_provisioning._record_remote_failure(operator.maker, claim)

    async def never_starts(*_args: object) -> dict[str, str]:
        message = "process died before the claim"
        raise RuntimeError(message)

    monkeypatch.setattr(gateway_provisioning, "dispatch_intent", never_starts)
    with pytest.raises(RuntimeError, match="before the claim"):
        await operator.run("reconcile", disable.id)

    [row] = [item for item in await _audit_rows(operator, str(disable.id)) if item.details["phase"] == "reconciled"]
    assert row.details["outcome"] == "remote_state_requires_current_retry"
    assert row.details["operator_id"]
    assert row.details["initiated_by"] == claim.initiated_by
    assert row.details["attempt_id"] == str(claim.attempt_id)
    assert row.details["expected_revision"] == disable.expected_subject_revision


async def test_a_reactivation_during_deactivation_reports_the_corrections(
    operator: Operator, monkeypatch: pytest.MonkeyPatch
) -> None:
    subject_id = await operator.active_subject()
    change_state = kratos_admin.set_identity_state

    async def reactivated_meanwhile(selected: Settings, identity_id: UUID, value: str) -> None:
        monkeypatch.setattr(kratos_admin, "set_identity_state", change_state)
        await _queue(operator, subject_id, GatewaySubjectState.ACTIVE)
        await change_state(selected, identity_id, value)

    monkeypatch.setattr(kratos_admin, "set_identity_state", reactivated_meanwhile)

    result = await operator.run("deactivate", subject_id)

    intents = {str(intent.id): intent for intent in await operator.intents(subject_id)}
    assert result["status"] == "uncertain"
    corrections = [intents[item] for item in result["corrective_intent_ids"].split(",")]
    assert [item.intended_remote_state for item in corrections] == ["sessions_revoked", "active"]
    # Everything queued earlier was superseded, so only the correction is left to run.
    assert result["not_run_intent_ids"] == result["corrective_intent_ids"]


@pytest.mark.parametrize(
    "argv",
    [
        ("adopt", "IDENTITY"),
        ("map-user", "SUBJECT"),
        ("activate", "SUBJECT"),
        ("reactivate", "SUBJECT"),
        ("cancel", "SUBJECT", "--delete-orphan", "IDENTITY"),
    ],
    ids=lambda argv: str(argv[0]),
)
async def test_an_unauthorized_login_never_reaches_kratos(
    operator: Operator,
    gateway_operator_sessions: GatewayOperatorSessions,
    gateway_policy_factory: GatewayPolicyFactory,
    argv: tuple[str, ...],
) -> None:
    seed = await gateway_policy_factory()
    operator.transport.add_identity(seed.identity_id, seed.email, "active", email_verified=True)
    names = {"SUBJECT": str(seed.subject_id), "IDENTITY": str(seed.identity_id)}
    operator.maker = gateway_operator_sessions.unauthorized

    with pytest.raises(OperatorIdentityRejectedError):
        await operator.run(*(names.get(value, value) for value in argv))

    assert operator.transport.requests == []


async def _tenant_counts(session_maker: async_sessionmaker[AsyncSession]) -> tuple[int, int]:
    async with session_maker() as session:
        organizations = await session.scalar(select(func.count()).select_from(Organization))
        memberships = await session.scalar(select(func.count()).select_from(Membership))
    assert organizations is not None
    assert memberships is not None
    return organizations, memberships


async def test_provisioning_never_grants_a_tenant(
    operator: Operator, session_maker: async_sessionmaker[AsyncSession]
) -> None:
    before = await _tenant_counts(session_maker)
    await operator.run("enroll", "api")
    invited = await operator.run("invite", "no-tenant@example.com")
    assert await _tenant_counts(session_maker) == before
    operator.transport.complete_enrollment(UUID(invited["identity_id"]))
    await operator.run("activate", invited["subject_id"])
    assert await _tenant_counts(session_maker) == before
    await operator.run("map-user", invited["subject_id"])
    assert await _tenant_counts(session_maker) == before

    adopted = await operator.run("adopt", _existing_user(operator))
    await operator.run("map-user", adopted["subject_id"])

    assert await _tenant_counts(session_maker) == before


async def test_logs_and_audit_details_carry_no_secret_or_external_identity(
    operator: Operator,
    configuration: Settings,
    gateway_operator_sessions: GatewayOperatorSessions,
    session_maker: async_sessionmaker[AsyncSession],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    invited_email, held_email = "canary-invitee@example.com", "canary-held@example.com"
    operator.transport.add_identity(uuid4(), held_email, "unverified")

    await operator.run("enroll", "api")
    invited = await operator.run("invite", invited_email)
    subject_id, identity_id = invited["subject_id"], UUID(invited["identity_id"])
    operator.transport.complete_enrollment(identity_id)
    await operator.run("activate", subject_id)
    await operator.expire_codes(subject_id)
    recovered = await operator.run("recover", subject_id)
    with pytest.raises(GatewayOperationRejectedError):
        await operator.run("invite", held_email)
    assert await operator.admitted(subject_id, configuration) == "subject_inactive"
    await operator.run("reactivate", subject_id)

    subject = await operator.subject(subject_id)
    server = MagicMock(leave_room=AsyncMock(), disconnect=AsyncMock())
    watcher = SocketRevocationWatcher(server, session_maker, configuration)
    stale_revisions = (subject.revision - 1, 1, 0)
    due = check_clock() - RENEWAL_INTERVAL_SECONDS
    await watcher.watch("sid", SocketPolicySnapshot(identity_id, uuid4(), uuid4(), stale_revisions, due))
    await asyncio.wait_for(watcher._tasks["sid"], timeout=10)

    operator.maker = gateway_operator_sessions.unauthorized
    with pytest.raises(OperatorIdentityRejectedError):
        await operator.run("enroll", "reports")

    events = {record.getMessage() for record in caplog.records}
    assert events >= {
        "gateway_policy_refused",
        "socketio_policy_revoked",
        "gateway_operator_identity_rejected",
        "gateway_remote_intent_unresolved",
        "gateway_operator_operation_completed",
    }
    assert configuration.gateway_policy_token is not None
    canaries = [
        recovered["recovery_code"],
        recovered["recovery_link"],
        invited_email,
        held_email,
        configuration.gateway_policy_token,
        *operator.transport.identities,
    ]
    logged = "\n".join(f"{record.getMessage()} {vars(record)!r}" for record in caplog.records)
    assert [canary for canary in canaries if canary in logged] == []
    async with session_maker() as session:
        rows = list((await session.scalars(select(ActivityLog))).all())
    details = json.dumps([row.details for row in rows])
    assert [canary for canary in canaries if canary in details] == []


async def _update_row(
    operator: Operator,
    model: type[GatewaySubject | GatewayRemoteIntent],
    row_id: UUID | None,
    changes: dict[str, object],
) -> None:
    async with operator.maker() as session, session.begin():
        row = await session.get(model, row_id)
        assert row is not None
        for name, value in changes.items():
            setattr(row, name, value)


async def _run_module(database_url: str, *argv: str) -> tuple[int, str, list[dict[str, object]]]:
    """Run the CLI as deployed, in its own process with no test logging handlers."""
    environment = os.environ | {
        "GATEWAY_OPERATOR_DATABASE_URL": database_url,
        "KRATOS_ADMIN_URL": "http://kratos.invalid",
        "GATEWAY_POLICY_TOKEN": "policy-test-token-3e62113f-8bca-4fc0-9fe4",
    }
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        gateway_operator.__name__,
        *argv,
        env=environment,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    output, errors = await asyncio.wait_for(process.communicate(), timeout=60)
    assert process.returncode is not None
    events = [json.loads(line) for line in errors.decode().splitlines() if line.startswith("{")]
    return process.returncode, output.decode(), events


async def test_cli_process_prints_ecs_events_on_stderr_and_only_the_result_on_stdout(
    operator: Operator,
) -> None:
    async with operator.maker() as session, session.begin():
        subject, intent = await gateway_provisioning.invite_subject(session, "process@example.com")
    async with operator.maker() as session, session.begin():
        stale = await session.get(GatewaySubject, subject.id)
        assert stale is not None
        stale.invitation_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    bind = operator.maker.kw["bind"]
    database_url = bind.url.render_as_string(hide_password=False)

    code, output, events = await _run_module(database_url, "retry", str(intent.id))

    assert code == 0
    assert json.loads(output) == {"intent_id": str(intent.id), "status": "superseded"}
    [retired] = [event for event in events if event["message"] == "gateway_remote_intent_superseded"]
    assert (retired["reason"], retired["intent_id"]) == ("current_policy_mismatch", str(intent.id))
    assert "ecs" in retired or "ecs.version" in retired

    code, output, events = await _run_module(database_url, "enroll", "api")

    assert code == 0
    assert json.loads(output)["status"] == "enrolled"
    [completed] = [event for event in events if event["message"] == "gateway_operator_operation_completed"]
    assert completed["operation"] == "enroll"


async def _fail_state_change(operator: Operator, monkeypatch: pytest.MonkeyPatch, *argv: object) -> None:
    async def timed_out(*_args: object) -> None:
        msg = "ambiguous timeout"
        raise KratosAuthorityUnavailableError(msg)

    with monkeypatch.context() as patched:
        patched.setattr(kratos_admin, "set_identity_state", timed_out)
        with pytest.raises(GatewayOperationRejectedError, match="set_identity_state failed"):
            await operator.run(*argv)


async def test_retrying_an_obsolete_uncertain_disable_supersedes_it_without_sending_it(
    operator: Operator, configuration: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    subject_id = await operator.active_subject()
    identity_id = str((await operator.subject(subject_id)).kratos_identity_id)
    await _fail_state_change(operator, monkeypatch, "deactivate", subject_id)
    [disable] = [item for item in await operator.intents(subject_id) if item.status == GatewayIntentStatus.UNCERTAIN]
    reactivated = await operator.run("reactivate", subject_id)
    # The old attempt may still reach Kratos, so admission stays closed.
    assert reactivated["blocking_intent_ids"] == str(disable.id)
    assert await operator.admitted(subject_id, configuration) == "remote_state_unresolved"
    operator.transport.requests.clear()

    result = await operator.run("retry", disable.id)

    assert result["status"] == "superseded"
    assert [method for method, _path in operator.transport.requests if method != "GET"] == []
    assert operator.transport.identities[identity_id]["state"] == "active"
    assert await operator.admitted(subject_id, configuration) == "allowed"
    assert "superseded" in {row.details["phase"] for row in await _audit_rows(operator, str(disable.id))}


async def test_a_failed_reconciliation_stays_listed_and_denied(
    operator: Operator,
    configuration: Settings,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    subject_id = await operator.active_subject()
    await _fail_state_change(operator, monkeypatch, "deactivate", subject_id)
    await operator.run("reactivate", subject_id)
    [disable] = [item for item in await operator.intents(subject_id) if item.status == GatewayIntentStatus.UNCERTAIN]

    async def unavailable(*_args: object) -> KratosIdentityEvidence:
        msg = "down"
        raise KratosAuthorityUnavailableError(msg)

    with monkeypatch.context() as patched:
        patched.setattr(kratos_admin, "get_identity_evidence", unavailable)
        with pytest.raises(KratosAuthorityUnavailableError):
            await operator.run("reconcile", disable.id)

    assert "reconcile_evidence_unavailable" in [getattr(record, "reason", None) for record in caplog.records]
    listed = await operator.run("reconcile")
    assert "status=uncertain" in listed[str(disable.id)]
    assert f"subject={subject_id}" in listed[str(disable.id)]
    assert await operator.admitted(subject_id, configuration) == "remote_state_unresolved"


async def test_a_late_failure_never_reopens_retired_work(operator: Operator) -> None:
    subject_id = await operator.active_subject()
    [disable, _revoke] = await _queue(operator, subject_id, GatewaySubjectState.DISABLED)
    claim = await _claim(operator, disable)
    await _queue(operator, subject_id, GatewaySubjectState.ACTIVE)
    await gateway_provisioning._record_remote_failure(operator.maker, claim)
    await operator.run("reconcile", disable.id)

    await gateway_provisioning._record_remote_failure(operator.maker, claim)

    [row] = [item for item in await operator.intents(subject_id) if item.id == disable.id]
    assert row.status == GatewayIntentStatus.SUPERSEDED
    assert "late_remote_error" in {item.details["outcome"] for item in await _audit_rows(operator, str(disable.id))}
    with pytest.raises(ValueError, match="cannot move from superseded to uncertain"):
        await _update_row(operator, GatewayRemoteIntent, disable.id, {"status": GatewayIntentStatus.UNCERTAIN})


async def test_retrying_identity_creation_names_the_queued_recovery_step(operator: Operator) -> None:
    async with operator.maker() as session, session.begin():
        subject, intent = await gateway_provisioning.invite_subject(session, "queued@example.com")

    result = await operator.run("retry", intent.id)

    [queued] = [item for item in await operator.intents(str(subject.id)) if item.id != intent.id]
    assert result["queued_intent_id"] == str(queued.id)
    assert queued.step == "issue_recovery_code"


async def test_work_recorded_for_another_invitation_window_is_superseded(operator: Operator) -> None:
    async with operator.maker() as session, session.begin():
        subject, intent = await gateway_provisioning.invite_subject(session, "window@example.com")
    assert intent.invitation_expires_at == subject.invitation_expires_at
    async with operator.maker() as session, session.begin():
        moved = await session.get(GatewaySubject, subject.id)
        assert moved is not None
        moved.invitation_expires_at += timedelta(hours=1)

    assert (await operator.run("retry", intent.id))["status"] == "superseded"


@pytest.mark.parametrize(
    ("changes", "constraint"),
    [
        ({"kratos_identity_id": None}, "ck_gateway_subject_bound"),
        ({"roles": ["operator"]}, "ck_gateway_subject_roles_member"),
    ],
)
async def test_the_database_refuses_an_unbound_account_or_one_without_member(
    operator: Operator, changes: dict[str, object], constraint: str
) -> None:
    subject_id = await operator.active_subject()

    with pytest.raises(IntegrityError, match=constraint):
        await _update_row(operator, GatewaySubject, UUID(subject_id), changes)
