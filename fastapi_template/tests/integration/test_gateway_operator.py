"""Authenticated operator identity and mandatory gateway audit tests."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import col

from fastapi_template.core.config import Settings
from fastapi_template.models.activity_log import ActivityAction, ActivityLog
from fastapi_template.models.gateway_policy import (
    GatewayIntentStatus,
    GatewayRemoteIntent,
    GatewayService,
    GatewaySubject,
    GatewaySubjectState,
)
from fastapi_template.services import gateway_provisioning, kratos_admin
from fastapi_template.services.gateway_provisioning import (
    GatewayOperationRejectedError,
    OperatorIdentityRejectedError,
)
from fastapi_template.services.kratos_admin import KratosIdentityEvidence
from fastapi_template.tests.conftest import (
    GatewayOperatorSessions,
    GatewayPolicyFactory,
    GatewayPolicySeedOptions,
    KratosIdentityTransport,
)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_operator_identity_owns_activity_log_and_untrusted_login_cannot_mutate(
    session_maker: async_sessionmaker[AsyncSession],
    gateway_operator_sessions: GatewayOperatorSessions,
    gateway_policy_factory: GatewayPolicyFactory,
) -> None:
    async with gateway_operator_sessions.operator_a() as session, session.begin():
        service = await gateway_provisioning.enroll_service(session, "audit-api")
        service_id = service.id
    seed = await gateway_policy_factory(GatewayPolicySeedOptions(service_id="audit-api"))
    async with gateway_operator_sessions.operator_a() as session, session.begin():
        await gateway_provisioning.update_subject_role(session, seed.subject_id, "operator", grant=True)
        await gateway_provisioning.set_subject_service_deny(session, seed.subject_id, "audit-api", denied=True)
        await gateway_provisioning.set_subject_service_deny(session, seed.subject_id, "audit-api", denied=False)
    assert service_id is not None

    async with session_maker() as session:
        audit = await session.scalar(
            select(ActivityLog).where(
                col(ActivityLog.resource_type) == "gateway_service",
                col(ActivityLog.resource_id) == service_id,
            )
        )
    assert audit is not None
    assert audit.action == ActivityAction.CREATE
    assert audit.details["operator_id"] == gateway_operator_sessions.logins[0].removeprefix("gateway_op_")
    assert audit.details["operation"] == "enroll_service"
    assert audit.details["phase"] == "mutation"
    assert audit.details["outcome"] == "enrolled"
    assert audit.resource_id == UUID(audit.details["record_id"])

    with pytest.raises(OperatorIdentityRejectedError):
        async with gateway_operator_sessions.unauthorized() as session, session.begin():
            await gateway_provisioning.enroll_service(session, "unauthorized-api")
    async with session_maker() as session:
        assert (
            await session.scalar(
                select(col(GatewayService.id)).where(col(GatewayService.service_id) == "unauthorized-api")
            )
            is None
        )
        records = list((await session.scalars(select(ActivityLog).order_by(col(ActivityLog.created_at)))).all())
    mapped = {(record.resource_type, str(record.details["operation"])): record for record in records}
    expected = {
        ("gateway_service", "enroll_service"): ActivityAction.CREATE,
        ("gateway_subject", "grant_role"): ActivityAction.UPDATE,
        ("gateway_deny", "revoke"): ActivityAction.CREATE,
        ("gateway_deny", "restore"): ActivityAction.UPDATE,
    }
    assert expected.keys() <= mapped.keys()
    for key, action in expected.items():
        record = mapped[key]
        assert record.resource_type == key[0]
        assert record.resource_id == UUID(record.details["record_id"])
        assert record.details["operator_id"] == gateway_operator_sessions.logins[0].removeprefix("gateway_op_")
        assert record.action == action


@pytest.mark.integration
@pytest.mark.asyncio
async def test_retry_reconciliation_records_executing_operator_and_original_initiator(
    gateway_operator_sessions: GatewayOperatorSessions,
    gateway_policy_factory: GatewayPolicyFactory,
    kratos_identity_transport: KratosIdentityTransport,
    test_settings_factory: Callable[..., Settings],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed = await gateway_policy_factory(GatewayPolicySeedOptions(service_id="api"))
    kratos_identity_transport.add_identity(seed.identity_id, seed.email, "active")
    configuration = test_settings_factory(
        kratos_admin_url="http://kratos.test",
        gateway_policy_token="policy-test-token-3e62113f-8bca-4fc0-9fe4",
    )

    async with gateway_operator_sessions.operator_a() as session, session.begin():
        intents = await gateway_provisioning.transition_subject(
            session,
            seed.subject_id,
            target=GatewaySubjectState.DISABLED,
        )
    state_intent = intents[0]
    intent_id = state_intent.id
    assert intent_id is not None

    async def failed_state_change(*_args: object) -> None:
        message = "synthetic transport failure"
        raise RuntimeError(message)

    monkeypatch.setattr(kratos_admin, "set_identity_state", failed_state_change)
    with pytest.raises(GatewayOperationRejectedError):
        await gateway_provisioning.dispatch_intent(
            gateway_operator_sessions.operator_a,
            configuration,
            intent_id,
        )
    kratos_identity_transport.identities[str(seed.identity_id)]["state"] = "inactive"

    reconciled = await gateway_provisioning.reconcile_intent(
        gateway_operator_sessions.operator_b,
        configuration,
        intent_id,
    )
    assert reconciled["status"] == "completed"

    async with gateway_operator_sessions.operator_b() as session:
        audits = list(
            (
                await session.scalars(
                    select(ActivityLog)
                    .where(
                        col(ActivityLog.resource_type) == "gateway_remote_intent",
                        col(ActivityLog.resource_id) == intent_id,
                    )
                    .order_by(col(ActivityLog.created_at))
                )
            ).all()
        )
        current = await session.get(GatewayRemoteIntent, intent_id)

    phase_records = {str(record.details["phase"]): record for record in audits}
    phases = {phase: record.details for phase, record in phase_records.items()}
    operator_a = gateway_operator_sessions.logins[0].removeprefix("gateway_op_")
    operator_b = gateway_operator_sessions.logins[1].removeprefix("gateway_op_")
    assert current is not None
    assert current.status == GatewayIntentStatus.COMPLETED
    expected_actions = {
        "intent_created": ActivityAction.CREATE,
        "attempt_claimed": ActivityAction.UPDATE,
        "uncertain": ActivityAction.UPDATE,
        "reconciled": ActivityAction.UPDATE,
    }
    for phase, action in expected_actions.items():
        record = phase_records[phase]
        assert record.resource_type == "gateway_remote_intent"
        assert record.resource_id == intent_id
        assert record.action == action
    assert phases["attempt_claimed"]["operator_id"] == operator_a
    assert phases["uncertain"]["operator_id"] == operator_a
    assert phases["reconciled"]["operator_id"] == operator_b
    assert phases["reconciled"]["initiated_by"] == operator_a
    assert phases["reconciled"]["intent_id"] == str(intent_id)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_invitation_activation_is_bound_verified_and_one_time(
    gateway_operator_sessions: GatewayOperatorSessions,
) -> None:
    email = "invite-activation@example.com"
    identity_id = UUID("c170a157-0011-4000-8000-000000000157")
    async with gateway_operator_sessions.operator_a() as session, session.begin():
        invited_subject, _intent = await gateway_provisioning.invite_subject(session, email)
        subject_id = invited_subject.id
    assert subject_id is not None

    async with gateway_operator_sessions.operator_a() as session, session.begin():
        locked_subject = await session.get(GatewaySubject, subject_id)
        assert locked_subject is not None
        locked_subject.kratos_identity_id = identity_id

    wrong_address = KratosIdentityEvidence(identity_id, True, "other@example.com", True, True)
    with pytest.raises(GatewayOperationRejectedError, match="identity evidence changed"):
        async with gateway_operator_sessions.operator_a() as session, session.begin():
            await gateway_provisioning.activate_subject(session, subject_id, wrong_address)

    verified = KratosIdentityEvidence(identity_id, True, email, True, True)
    async with gateway_operator_sessions.operator_a() as session, session.begin():
        activated = await gateway_provisioning.activate_subject(session, subject_id, verified)
        assert activated.state == GatewaySubjectState.ACTIVE

    with pytest.raises(GatewayOperationRejectedError, match="no longer pending"):
        async with gateway_operator_sessions.operator_a() as session, session.begin():
            await gateway_provisioning.activate_subject(session, subject_id, verified)

    async with gateway_operator_sessions.operator_a() as session:
        current_subject = await session.get(GatewaySubject, subject_id)
        activation_audits = list(
            (
                await session.scalars(
                    select(ActivityLog).where(
                        col(ActivityLog.resource_type) == "gateway_subject",
                        col(ActivityLog.resource_id) == subject_id,
                        col(ActivityLog.details)["operation"].as_string() == "activate",
                    )
                )
            ).all()
        )
    assert current_subject is not None
    assert current_subject.state == GatewaySubjectState.ACTIVE
    assert len(activation_audits) == 1


@pytest.mark.integration
@pytest.mark.asyncio
async def test_expired_invitation_completion_does_not_bind_or_deliver_recovery(
    gateway_operator_sessions: GatewayOperatorSessions,
    test_settings_factory: Callable[..., Settings],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    email = "delayed-invitation@example.com"
    identity_id = UUID("c170a157-0022-4000-8000-000000000157")
    async with gateway_operator_sessions.operator_a() as session, session.begin():
        invited_subject, created_intent = await gateway_provisioning.invite_subject(session, email)
        subject_id = invited_subject.id
        intent_id = created_intent.id
    assert subject_id is not None
    assert intent_id is not None

    async def delayed_create(_configuration: Settings, _email: str) -> UUID:
        async with gateway_operator_sessions.operator_a() as session, session.begin():
            locked_subject = await session.get(GatewaySubject, subject_id)
            assert locked_subject is not None
            locked_subject.invitation_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        return identity_id

    monkeypatch.setattr(kratos_admin, "create_identity", delayed_create)
    result = await gateway_provisioning.dispatch_intent(
        gateway_operator_sessions.operator_a,
        test_settings_factory(),
        intent_id,
    )
    assert result["status"] == "uncertain"

    async with gateway_operator_sessions.operator_a() as session:
        current_subject = await session.get(GatewaySubject, subject_id)
        current_intent = await session.get(GatewayRemoteIntent, intent_id)
        followup = await session.scalar(
            select(GatewayRemoteIntent).where(
                col(GatewayRemoteIntent.subject_id) == subject_id,
                col(GatewayRemoteIntent.step) == "issue_recovery_code",
            )
        )
    assert current_subject is not None
    assert current_subject.kratos_identity_id is None
    assert current_subject.remote_sync_status == "uncertain"
    assert current_intent is not None
    assert current_intent.status == GatewayIntentStatus.SUPERSEDED
    assert followup is None


@pytest.mark.integration
@pytest.mark.asyncio
async def test_deactivation_revokes_sessions_only_after_identity_state_commits(
    gateway_operator_sessions: GatewayOperatorSessions,
    gateway_policy_factory: GatewayPolicyFactory,
    kratos_identity_transport: KratosIdentityTransport,
    test_settings_factory: Callable[..., Settings],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed = await gateway_policy_factory(GatewayPolicySeedOptions(service_id="api"))
    kratos_identity_transport.add_identity(seed.identity_id, seed.email, "active", email_verified=True)
    configuration = test_settings_factory(
        kratos_admin_url="http://kratos.test",
        gateway_policy_token="policy-test-token-3e62113f-8bca-4fc0-9fe4",
    )
    calls: list[str] = []

    async def set_state(*_args: object) -> None:
        calls.append("set_identity_state")

    async def revoke_sessions(*_args: object) -> None:
        calls.append("revoke_sessions")

    monkeypatch.setattr(kratos_admin, "set_identity_state", set_state)
    monkeypatch.setattr(kratos_admin, "revoke_identity_sessions", revoke_sessions)
    async with gateway_operator_sessions.operator_a() as session, session.begin():
        intents = await gateway_provisioning.transition_subject(
            session,
            seed.subject_id,
            target=GatewaySubjectState.DISABLED,
        )
    assert [intent.step for intent in intents] == ["set_identity_state", "revoke_sessions"]
    state_intent_id, revoke_intent_id = (intent.id for intent in intents)
    assert state_intent_id is not None
    assert revoke_intent_id is not None

    with pytest.raises(GatewayOperationRejectedError, match="must complete before session revocation"):
        await gateway_provisioning.dispatch_intent(
            gateway_operator_sessions.operator_a,
            configuration,
            revoke_intent_id,
        )
    assert calls == []

    await gateway_provisioning.dispatch_intent(
        gateway_operator_sessions.operator_a,
        configuration,
        state_intent_id,
    )
    await gateway_provisioning.dispatch_intent(
        gateway_operator_sessions.operator_a,
        configuration,
        revoke_intent_id,
    )
    assert calls == ["set_identity_state", "revoke_sessions"]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_late_remote_completion_preserves_current_revision_work(
    gateway_operator_sessions: GatewayOperatorSessions,
    gateway_policy_factory: GatewayPolicyFactory,
) -> None:
    seed = await gateway_policy_factory(GatewayPolicySeedOptions(service_id="api"))
    async with gateway_operator_sessions.operator_a() as session, session.begin():
        intents = await gateway_provisioning.transition_subject(
            session,
            seed.subject_id,
            target=GatewaySubjectState.DISABLED,
        )
    state_intent = next(intent for intent in intents if intent.step == "set_identity_state")
    assert state_intent.id is not None
    claim = await gateway_provisioning._claim_remote_intent(
        gateway_operator_sessions.operator_a,
        state_intent.id,
    )
    assert isinstance(claim, gateway_provisioning.RemoteAttempt)

    async with gateway_operator_sessions.operator_a() as session, session.begin():
        await gateway_provisioning.update_subject_role(session, seed.subject_id, "support", grant=True)

    result = await gateway_provisioning._record_remote_success(
        gateway_operator_sessions.operator_a,
        claim,
        {},
    )
    assert result["status"] == "uncertain"
    async with gateway_operator_sessions.operator_a() as session:
        current_subject = await session.get(GatewaySubject, seed.subject_id)
        assert current_subject is not None
        current_intents = list(
            (
                await session.scalars(
                    select(GatewayRemoteIntent).where(
                        col(GatewayRemoteIntent.subject_id) == seed.subject_id,
                        col(GatewayRemoteIntent.expected_subject_revision) == current_subject.revision,
                    )
                )
            ).all()
        )
        old_intent = await session.get(GatewayRemoteIntent, state_intent.id)

    assert current_subject.remote_sync_status == "pending"
    assert old_intent is not None
    assert old_intent.status == GatewayIntentStatus.SUPERSEDED
    assert {(intent.step, intent.status) for intent in current_intents} == {
        ("set_identity_state", GatewayIntentStatus.PENDING),
        ("revoke_sessions", GatewayIntentStatus.PENDING),
    }
