"""Authenticated operator identity and mandatory gateway audit tests."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import LiteralString
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from sqlmodel import col

from fastapi_template import gateway_operator
from fastapi_template.core.config import Settings
from fastapi_template.core.config import settings as app_settings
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
    GatewayIntentBusyError,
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
        gateway_operator_sessions.operator_b,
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
        late_audits = list(
            await session.scalars(
                select(ActivityLog).where(
                    col(ActivityLog.resource_id) == state_intent.id,
                    col(ActivityLog.details)["phase"].as_string() == "late_result",
                )
            )
        )

    operator_a, operator_b = (login.removeprefix("gateway_op_") for login in gateway_operator_sessions.logins[:2])
    [late] = [audit.details for audit in late_audits]
    assert (late["outcome"], late["operator_id"], late["initiated_by"], late["expected_revision"]) == (
        "late_remote_result",
        operator_b,
        operator_a,
        state_intent.expected_subject_revision,
    )
    assert current_subject.remote_sync_status == "pending"
    assert old_intent is not None
    assert old_intent.status == GatewayIntentStatus.SUPERSEDED
    assert {(intent.step, intent.status) for intent in current_intents} == {
        ("set_identity_state", GatewayIntentStatus.PENDING),
        ("revoke_sessions", GatewayIntentStatus.PENDING),
    }


QueuedDisable = tuple[Settings, UUID]


@pytest.fixture
async def queued_disable(
    gateway_operator_sessions: GatewayOperatorSessions,
    gateway_policy_factory: GatewayPolicyFactory,
    kratos_identity_transport: KratosIdentityTransport,
    test_settings_factory: Callable[..., Settings],
) -> QueuedDisable:
    """An undispatched deactivation of a seeded subject, and its state intent."""
    configuration = test_settings_factory(kratos_admin_url="http://kratos.test", gateway_policy_token="x1y2z3w4" * 5)
    seed = await gateway_policy_factory()
    kratos_identity_transport.add_identity(seed.identity_id, seed.email, "active", email_verified=True)
    async with gateway_operator_sessions.operator_a() as session, session.begin():
        [state, _revoke] = await gateway_provisioning.transition_subject(
            session, seed.subject_id, target=GatewaySubjectState.DISABLED
        )
    assert state.id is not None
    return configuration, state.id


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_second_operator_owns_the_retry_attempt_and_its_completion(
    gateway_operator_sessions: GatewayOperatorSessions,
    queued_disable: QueuedDisable,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configuration, intent_id = queued_disable
    change_state = kratos_admin.set_identity_state

    async def failed_state_change(*_args: object) -> None:
        message = "synthetic transport failure"
        raise RuntimeError(message)

    monkeypatch.setattr(kratos_admin, "set_identity_state", failed_state_change)
    with pytest.raises(GatewayOperationRejectedError):
        await gateway_provisioning.dispatch_intent(gateway_operator_sessions.operator_a, configuration, intent_id)
    monkeypatch.setattr(kratos_admin, "set_identity_state", change_state)

    # Kratos never changed, so reconciling retries the step as the reconciling operator.
    result = await gateway_provisioning.reconcile_intent(
        gateway_operator_sessions.operator_b, configuration, intent_id
    )
    assert result["status"] == "completed"

    async with gateway_operator_sessions.operator_b() as session:
        audits = list(await session.scalars(select(ActivityLog).where(col(ActivityLog.resource_id) == intent_id)))
    operator_a, operator_b = (login.removeprefix("gateway_op_") for login in gateway_operator_sessions.logins[:2])
    retried = [audit.details for audit in audits if audit.details.get("attempt_number") == 2]
    assert sorted(str(details["phase"]) for details in retried) == ["attempt_claimed", "completion"]
    for details in retried:
        assert details["operator_id"] == operator_b
        assert details["initiated_by"] == operator_a
        assert details["intent_id"] == str(intent_id)


POLICY_GRANTS = sql.SQL("GRANT SELECT, INSERT, UPDATE ON TABLE gateway_service, gateway_subject TO {}")


def _admin_connection(database_url: str) -> psycopg.Connection:
    dsn = make_url(database_url).set(drivername="postgresql").render_as_string(hide_password=False)
    return psycopg.connect(dsn, autocommit=True)


@contextlib.contextmanager
def _login(database_url: str, name: str, attributes: LiteralString = "") -> Iterator[str]:
    """A real SCRAM login in the operator group; yields its connection URL."""
    password = secrets.token_urlsafe(32)
    with _admin_connection(database_url) as admin:
        admin.execute(
            sql.SQL("CREATE ROLE {} LOGIN " + attributes + " PASSWORD {}").format(
                sql.Identifier(name), sql.Literal(password)
            )
        )
        admin.execute(sql.SQL("GRANT gateway_policy_operators TO {}").format(sql.Identifier(name)))
        admin.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(sql.Identifier(name)))
        admin.execute(POLICY_GRANTS.format(sql.Identifier(name)))
    try:
        url = make_url(database_url).set(username=name, password=password)
        yield url.render_as_string(hide_password=False)
    finally:
        with _admin_connection(database_url) as admin:
            admin.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(name)))
            admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(name)))


async def _assert_rejected(url: str, *statements: str) -> None:
    engine = create_async_engine(url, poolclass=NullPool, hide_parameters=True)
    try:
        async with AsyncSession(engine) as session, session.begin():
            for statement in statements:
                await session.execute(text(statement))
            with pytest.raises(OperatorIdentityRejectedError):
                await gateway_provisioning.resolve_operator_id(session)
    finally:
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.usefixtures("gateway_operator_sessions")
@pytest.mark.parametrize(
    ("prefix", "attributes"),
    [("gateway_op_", "CREATEDB"), ("gateway_op_", "CREATEROLE"), ("gateway_oper_", "")],
    ids=["createdb", "createrole", "badly-named"],
)
async def test_group_member_with_unacceptable_login_is_rejected(
    database_url: str, prefix: str, attributes: LiteralString
) -> None:
    with _login(database_url, f"{prefix}{uuid4().hex}", attributes) as url:
        await _assert_rejected(url)


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.usefixtures("gateway_operator_sessions")
async def test_shared_application_login_is_rejected(database_url: str) -> None:
    await _assert_rejected(database_url)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_switched_role_is_rejected(
    database_url: str, gateway_operator_sessions: GatewayOperatorSessions
) -> None:
    first, second, _ = gateway_operator_sessions.logins
    with _admin_connection(database_url) as admin:
        admin.execute(sql.SQL("GRANT {} TO {}").format(sql.Identifier(second), sql.Identifier(first)))
    engine = gateway_operator_sessions.operator_a.kw["bind"]
    await _assert_rejected(engine.url.render_as_string(hide_password=False), f'SET LOCAL ROLE "{second}"')


@pytest.mark.integration
@pytest.mark.asyncio
async def test_login_authenticated_as_someone_else_is_rejected(
    database_url: str, gateway_operator_sessions: GatewayOperatorSessions
) -> None:
    """``system_user`` still names the superuser whose password opened the session."""
    login = gateway_operator_sessions.logins[0]
    await _assert_rejected(database_url, f'SET LOCAL SESSION AUTHORIZATION "{login}"')


@pytest.mark.integration
@pytest.mark.asyncio
async def test_membership_is_checked_again_in_every_transaction(
    database_url: str, gateway_operator_sessions: GatewayOperatorSessions
) -> None:
    login = gateway_operator_sessions.logins[0]
    async with gateway_operator_sessions.operator_a() as session:
        async with session.begin():
            await gateway_provisioning.resolve_operator_id(session)
        with _admin_connection(database_url) as admin:
            admin.execute(sql.SQL("REVOKE gateway_policy_operators FROM {}").format(sql.Identifier(login)))
        with pytest.raises(OperatorIdentityRejectedError):
            async with session.begin():
                await gateway_provisioning.enroll_service(session, "after-revocation")


def _set_audit_insert(database_url: str, login: str, *, allowed: bool) -> None:
    statement = (
        "GRANT INSERT ON TABLE activity_log TO {}" if allowed else "REVOKE INSERT ON TABLE activity_log FROM {}"
    )
    with _admin_connection(database_url) as admin:
        admin.execute(sql.SQL(statement).format(sql.Identifier(login)))


@pytest.mark.integration
@pytest.mark.asyncio
async def test_failed_audit_rolls_back_the_change_and_blocks_dispatch(
    database_url: str,
    gateway_operator_sessions: GatewayOperatorSessions,
    gateway_policy_factory: GatewayPolicyFactory,
    kratos_identity_transport: KratosIdentityTransport,
) -> None:
    seed = await gateway_policy_factory()
    _set_audit_insert(database_url, gateway_operator_sessions.logins[0], allowed=False)

    with pytest.raises(ProgrammingError, match="activity_log"):
        async with gateway_operator_sessions.operator_a() as session, session.begin():
            await gateway_provisioning.transition_subject(
                session, seed.subject_id, target=GatewaySubjectState.DISABLED
            )

    async with gateway_operator_sessions.operator_a() as session:
        subject = await session.get(GatewaySubject, seed.subject_id)
        intents = list(await session.scalars(select(GatewayRemoteIntent)))
    assert subject is not None
    assert (subject.state, subject.revision) == (GatewaySubjectState.ACTIVE, 1)
    assert intents == []
    assert kratos_identity_transport.requests == []


@pytest.mark.integration
@pytest.mark.asyncio
async def test_audit_failure_after_dispatch_leaves_the_intent_reconcilable(
    database_url: str,
    gateway_operator_sessions: GatewayOperatorSessions,
    queued_disable: QueuedDisable,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configuration, intent_id = queued_disable
    login = gateway_operator_sessions.logins[0]
    change_state = kratos_admin.set_identity_state

    async def change_then_lose_audit(selected: Settings, identity_id: UUID, value: str) -> None:
        await change_state(selected, identity_id, value)
        _set_audit_insert(database_url, login, allowed=False)

    monkeypatch.setattr(kratos_admin, "set_identity_state", change_then_lose_audit)
    with pytest.raises(ProgrammingError, match="activity_log"):
        await gateway_provisioning.dispatch_intent(gateway_operator_sessions.operator_a, configuration, intent_id)

    _set_audit_insert(database_url, login, allowed=True)
    async with gateway_operator_sessions.operator_a() as session, session.begin():
        current = await session.get(GatewayRemoteIntent, intent_id)
        assert current is not None
        assert current.status == GatewayIntentStatus.IN_FLIGHT
        current.claim_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    result = await gateway_provisioning.reconcile_intent(
        gateway_operator_sessions.operator_a, configuration, intent_id
    )
    assert result["status"] == "completed"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_policy_audit_survives_disabled_activity_logging(
    gateway_operator_sessions: GatewayOperatorSessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app_settings, "activity_logging_enabled", False)

    async with gateway_operator_sessions.operator_a() as session, session.begin():
        service = await gateway_provisioning.enroll_service(session, "quiet-api")

    async with gateway_operator_sessions.operator_a() as session:
        audit = await session.scalar(select(ActivityLog).where(col(ActivityLog.resource_id) == service.id))
    assert audit is not None


@pytest.mark.integration
@pytest.mark.asyncio
async def test_concurrent_retries_of_one_intent_reach_kratos_once(
    gateway_operator_sessions: GatewayOperatorSessions,
    queued_disable: QueuedDisable,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configuration, intent_id = queued_disable
    release = asyncio.Event()
    calls: list[str] = []

    async def held(_configuration: Settings, _identity_id: UUID, value: str) -> None:
        calls.append(value)
        await release.wait()

    monkeypatch.setattr(kratos_admin, "set_identity_state", held)
    attempts = {
        asyncio.create_task(gateway_provisioning.dispatch_intent(maker, configuration, intent_id))
        for maker in (gateway_operator_sessions.operator_a, gateway_operator_sessions.operator_b)
    }
    refused, waiting = await asyncio.wait(attempts, return_when=asyncio.FIRST_COMPLETED, timeout=10)
    release.set()
    [loser], [winner] = refused, waiting

    assert isinstance(loser.exception(), GatewayIntentBusyError)
    assert (await winner)["status"] == "completed"
    assert calls == ["inactive"]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_concurrent_role_grants_are_both_kept(
    gateway_operator_sessions: GatewayOperatorSessions, gateway_policy_factory: GatewayPolicyFactory
) -> None:
    seed = await gateway_policy_factory()

    async def grant(maker: async_sessionmaker[AsyncSession], role: str) -> None:
        async with maker() as session, session.begin():
            await gateway_provisioning.update_subject_role(session, seed.subject_id, role, grant=True)

    await asyncio.gather(
        grant(gateway_operator_sessions.operator_a, "auditor"),
        grant(gateway_operator_sessions.operator_b, "support"),
    )

    async with gateway_operator_sessions.operator_a() as session:
        subject = await session.get(GatewaySubject, seed.subject_id)
    assert subject is not None
    assert subject.roles == ["auditor", "member", "support"]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_concurrent_invite_and_adopt_of_one_address_create_one_subject(
    gateway_operator_sessions: GatewayOperatorSessions,
) -> None:
    email = "contested@example.com"
    evidence = KratosIdentityEvidence(uuid4(), True, email, email_verified=True, password_enrolled=True)

    async def invite() -> None:
        async with gateway_operator_sessions.operator_a() as session, session.begin():
            await gateway_provisioning.invite_subject(session, email)

    async def adopt() -> None:
        async with gateway_operator_sessions.operator_b() as session, session.begin():
            await gateway_provisioning.adopt_identity(session, evidence)

    outcomes = await asyncio.gather(invite(), adopt(), return_exceptions=True)

    [refused] = [outcome for outcome in outcomes if outcome is not None]
    assert isinstance(refused, GatewayOperationRejectedError)
    async with gateway_operator_sessions.operator_a() as session:
        subjects = list(
            await session.scalars(select(GatewaySubject).where(col(GatewaySubject.invited_email) == email))
        )
    assert len(subjects) == 1


async def _change_policy_behind_intent(sessions: GatewayOperatorSessions, intent_id: UUID) -> None:
    """Advance the subject without retiring its queued or claimed work."""
    async with sessions.operator_a() as session, session.begin():
        intent = await session.get(GatewayRemoteIntent, intent_id)
        assert intent is not None
        subject = await session.get(GatewaySubject, intent.subject_id)
        assert subject is not None
        subject.revision += 1


async def _supersede_on_role_change(
    sessions: GatewayOperatorSessions, _configuration: Settings, intent_id: UUID
) -> None:
    async with sessions.operator_a() as session, session.begin():
        intent = await session.get(GatewayRemoteIntent, intent_id)
        assert intent is not None
        await gateway_provisioning.update_subject_role(session, intent.subject_id, "support", grant=True)


async def _supersede_at_claim(sessions: GatewayOperatorSessions, configuration: Settings, intent_id: UUID) -> None:
    await _change_policy_behind_intent(sessions, intent_id)
    await gateway_provisioning.dispatch_intent(sessions.operator_a, configuration, intent_id)


async def _expire_claim(sessions: GatewayOperatorSessions, configuration: Settings, intent_id: UUID) -> None:
    await gateway_provisioning._claim_remote_intent(sessions.operator_a, intent_id)
    async with sessions.operator_a() as session, session.begin():
        intent = await session.get(GatewayRemoteIntent, intent_id)
        assert intent is not None
        intent.claim_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    await gateway_provisioning.dispatch_intent(sessions.operator_a, configuration, intent_id)


async def _supersede_at_reconcile(sessions: GatewayOperatorSessions, configuration: Settings, intent_id: UUID) -> None:
    await _expire_claim(sessions, configuration, intent_id)
    await _change_policy_behind_intent(sessions, intent_id)
    await gateway_provisioning.reconcile_intent(sessions.operator_a, configuration, intent_id)


RetireCase = tuple[Callable[[GatewayOperatorSessions, Settings, UUID], Awaitable[None]], str, str]


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        (_supersede_on_role_change, "gateway_remote_intent_superseded", "subject_revision_changed"),
        (_supersede_at_claim, "gateway_remote_intent_superseded", "current_policy_mismatch"),
        (_expire_claim, "gateway_remote_intent_unresolved", "claim_expired_requires_reconcile"),
        (_supersede_at_reconcile, "gateway_remote_intent_superseded", "current_policy_mismatch"),
    ],
    ids=["role-change", "claim", "claim-expired", "reconcile"],
)
async def test_retired_or_abandoned_intent_is_logged_with_its_reason(
    gateway_operator_sessions: GatewayOperatorSessions,
    queued_disable: QueuedDisable,
    caplog: pytest.LogCaptureFixture,
    case: RetireCase,
) -> None:
    retire, event, reason = case
    configuration, intent_id = queued_disable
    caplog.set_level(logging.WARNING, logger=gateway_provisioning.__name__)

    await retire(gateway_operator_sessions, configuration, intent_id)

    logged = [
        (record.levelno, record.getMessage(), vars(record).get("reason"))
        for record in caplog.records
        if vars(record).get("intent_id") == str(intent_id)
    ]
    assert (logging.WARNING, event, reason) in logged


@pytest.mark.integration
@pytest.mark.parametrize("option", ["--actor", "--operator-id"])
@pytest.mark.parametrize("position", ["before-command", "after-command"])
def test_cli_rejects_a_caller_supplied_actor(option: str, position: str, capsys: pytest.CaptureFixture[str]) -> None:
    claimed = f"{option}={uuid4()}"
    command = ["enroll", "api"]
    argv = [claimed, *command] if position == "before-command" else [*command, claimed]

    with pytest.raises(SystemExit):
        gateway_operator._parser().parse_args(argv)

    assert f"unrecognized arguments: {claimed}" in capsys.readouterr().err


@pytest.mark.integration
@pytest.mark.asyncio
async def test_environment_labels_cannot_change_the_audited_operator(
    session_maker: async_sessionmaker[AsyncSession],
    gateway_operator_sessions: GatewayOperatorSessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    operator_a, operator_b = (login.removeprefix("gateway_op_") for login in gateway_operator_sessions.logins[:2])
    for label in ("USER", "LOGNAME", "SUDO_USER"):
        monkeypatch.setenv(label, operator_b)
    engine = gateway_operator_sessions.operator_a.kw["bind"]
    monkeypatch.setenv("GATEWAY_OPERATOR_DATABASE_URL", engine.url.render_as_string(hide_password=False))

    await gateway_operator._run(gateway_operator._parser().parse_args(["enroll", "labelled-api"]))

    async with session_maker() as session:
        [audit] = list(
            await session.scalars(select(ActivityLog).where(col(ActivityLog.resource_type) == "gateway_service"))
        )
    assert (audit.details["operator_id"], audit.details["initiated_by"]) == (operator_a, operator_a)
