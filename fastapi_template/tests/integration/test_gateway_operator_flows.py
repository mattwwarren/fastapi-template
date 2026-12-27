"""Operator command behaviour in the default test selection.

The command runs as the CLI does, against the suite's Postgres with a real
operator login. Only Kratos is replaced, at its HTTP boundary.
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import SQLModel, col

from fastapi_template import gateway_operator
from fastapi_template.core.config import settings
from fastapi_template.models.activity_log import ActivityLog
from fastapi_template.models.base import TimestampedTable
from fastapi_template.models.gateway_policy import (
    GatewayDeny,
    GatewayIntentStatus,
    GatewayIntentStep,
    GatewayRemoteIntent,
    GatewayService,
    GatewaySubject,
    GatewaySubjectState,
    GatewaySyncStatus,
)
from fastapi_template.models.user import User
from fastapi_template.services import gateway_provisioning
from fastapi_template.tests.conftest import GatewayOperatorSessions, KratosIdentityTransport

EMAIL = "invitee@example.com"
# The user the suite seeds into every test database.
SEEDED_USER_EMAIL = "testuser@example.com"
REFERENCE_KEY = "audit-reference-key-for-flow-tests-0123456789"
PAST = datetime(2020, 1, 1, tzinfo=UTC)


def _url(maker: async_sessionmaker[AsyncSession]) -> str:
    return str(maker.kw["bind"].url.render_as_string(hide_password=False))


@dataclass
class Operator:
    """The CLI under one operator login, plus the arrangements its tests repeat."""

    database: async_sessionmaker[AsyncSession]
    logins: GatewayOperatorSessions
    kratos: KratosIdentityTransport
    capsys: pytest.CaptureFixture[str]
    monkeypatch: pytest.MonkeyPatch

    async def invoke(self, *argv: object) -> tuple[int, str, str]:
        self.monkeypatch.setattr(sys, "argv", ["gateway_operator", *map(str, argv)])
        self.capsys.readouterr()
        # main() owns an event loop, so give it a thread without one.
        code = await asyncio.to_thread(gateway_operator.main)
        captured = self.capsys.readouterr()
        return code, captured.out, captured.err

    async def run(self, *argv: object) -> dict[str, str]:
        code, out, err = await self.invoke(*argv)
        assert code == 0, err
        result: dict[str, str] = json.loads(out)
        return result

    async def refused(self, *argv: object) -> str:
        code, out, err = await self.invoke(*argv)
        assert code == 1, out
        assert out == ""
        return err

    async def rows[Model: TimestampedTable](self, model: type[Model], **where: object) -> list[Model]:
        statement = select(model).filter_by(**where).order_by(col(model.created_at))
        async with self.database() as session:
            return list((await session.scalars(statement)).all())

    async def one[Model: TimestampedTable](self, model: type[Model], **where: object) -> Model:
        found = await self.rows(model, **where)
        assert len(found) == 1, f"expected one {model.__name__} for {where}, found {len(found)}"
        return found[0]

    async def change(self, model: type[TimestampedTable], record_id: UUID | None, **values: object) -> None:
        """Arrange state directly, as time passing or another actor would."""
        async with self.database() as session, session.begin():
            await session.execute(update(model).where(col(model.id) == record_id).values(**values))

    async def add(self, record: SQLModel) -> None:
        async with self.database() as session, session.begin():
            session.add(record)

    async def sql(self, statement: str) -> None:
        async with self.database() as session, session.begin():
            await session.execute(text(statement))

    async def subject(self) -> GatewaySubject:
        return await self.one(GatewaySubject)

    async def intent(self, step: GatewayIntentStep, status: GatewayIntentStatus) -> GatewayRemoteIntent:
        return await self.one(GatewayRemoteIntent, step=step, status=status)

    async def identity(self) -> dict[str, object]:
        return self.kratos.identities[str((await self.subject()).kratos_identity_id)]

    async def invite(self) -> UUID:
        return UUID((await self.run("invite", EMAIL))["subject_id"])

    async def activated(self) -> UUID:
        subject_id = await self.invite()
        identity_id = (await self.subject()).kratos_identity_id
        assert identity_id is not None
        self.kratos.complete_enrollment(identity_id)
        await self.run("activate", subject_id)
        return subject_id

    async def expire_codes(self) -> None:
        for intent in await self.rows(GatewayRemoteIntent):
            if intent.reconciliation_metadata:
                bound = {"code_redeemable_until": PAST.isoformat()}
                await self.change(GatewayRemoteIntent, intent.id, reconciliation_metadata=bound)

    def disrupt(
        self,
        method: str,
        path_end: str = "",
        *,
        applied: bool = False,
        before_answer: Callable[[], Awaitable[object]] | None = None,
    ) -> Callable[[], None]:
        """Interfere with matching Kratos requests and return how to stop.

        ``before_answer`` runs while the request is outstanding. Otherwise the
        answer is lost, after Kratos acted on it when ``applied`` is true.
        """
        original = self.kratos.handle

        async def handle(request: httpx.Request) -> httpx.Response:
            if request.method != method or not request.url.path.endswith(path_end):
                return await original(request)
            if before_answer is not None:
                response = await original(request)
                await before_answer()
                return response
            if applied:
                await original(request)
            return httpx.Response(503)

        def restore() -> None:
            self.monkeypatch.setattr(self.kratos, "handle", original)

        self.monkeypatch.setattr(self.kratos, "handle", handle)
        return restore

    async def audit_text(self) -> str:
        return json.dumps([row.details for row in await self.rows(ActivityLog)])


@pytest.fixture
def operator(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    session_maker: async_sessionmaker[AsyncSession],
    gateway_operator_sessions: GatewayOperatorSessions,
    kratos_identity_transport: KratosIdentityTransport,
) -> Operator:
    monkeypatch.setenv("GATEWAY_OPERATOR_DATABASE_URL", _url(gateway_operator_sessions.operator_a))
    monkeypatch.setattr(settings, "kratos_admin_url", "http://kratos.test")
    monkeypatch.setattr(settings, "gateway_audit_reference_key", REFERENCE_KEY)
    return Operator(session_maker, gateway_operator_sessions, kratos_identity_transport, capsys, monkeypatch)


async def test_invite_creates_identity_and_delivers_code_without_admitting(operator: Operator) -> None:
    result = await operator.run("invite", EMAIL, "--role", "editor")

    subject = await operator.subject()
    assert result["status"] == "completed"
    assert result["recovery_code"] == "synthetic-recovery-code-canary"
    assert result["identity_id"] == str(subject.kratos_identity_id)
    assert (subject.state, subject.roles) == (GatewaySubjectState.PENDING, ["editor", "member"])
    assert subject.remote_sync_status == GatewaySyncStatus.RESOLVED
    statuses = [intent.status for intent in await operator.rows(GatewayRemoteIntent)]
    assert statuses == [GatewayIntentStatus.COMPLETED, GatewayIntentStatus.COMPLETED]
    audit = await operator.audit_text()
    assert operator.logins.logins[0].removeprefix("gateway_op_") in audit
    assert EMAIL not in audit
    assert "synthetic-recovery-code-canary" not in audit


async def test_invite_refuses_a_second_subject_for_the_same_address(operator: Operator) -> None:
    subject_id = await operator.invite()

    error = await operator.refused("invite", EMAIL.upper())

    assert f"subject {subject_id}" in error
    assert len(await operator.rows(GatewaySubject)) == 1


async def test_invite_refuses_an_expiry_in_the_past(operator: Operator) -> None:
    error = await operator.refused("invite", EMAIL, "--expires-at", PAST.isoformat())

    assert "future UTC timestamp" in error
    assert await operator.rows(GatewaySubject) == []
    assert operator.kratos.requests == []


async def test_activation_requires_enrollment_and_a_live_invitation(operator: Operator) -> None:
    subject_id = await operator.invite()

    assert "active, verified and password-enabled" in await operator.refused("activate", subject_id)
    identity_id = (await operator.subject()).kratos_identity_id
    assert identity_id is not None
    operator.kratos.complete_enrollment(identity_id)
    await operator.change(GatewaySubject, subject_id, invitation_expires_at=PAST)
    assert "expired or no longer pending" in await operator.refused("activate", subject_id)
    assert (await operator.subject()).state == GatewaySubjectState.PENDING

    await operator.change(GatewaySubject, subject_id, invitation_expires_at=datetime.now(UTC) + timedelta(hours=1))
    assert await operator.run("activate", subject_id) == {"status": "active", "subject_id": str(subject_id)}
    assert (await operator.subject()).state == GatewaySubjectState.ACTIVE


async def test_pending_invitation_cannot_be_deactivated_or_recovered(operator: Operator) -> None:
    subject_id = await operator.invite()

    assert "already denied" in await operator.refused("deactivate", subject_id)
    assert "previously bound identity" in await operator.refused("recover", subject_id)
    assert (await operator.subject()).state == GatewaySubjectState.PENDING


async def test_map_user_creates_one_mapping_and_refuses_another_target(operator: Operator) -> None:
    subject_id = await operator.activated()

    first = await operator.run("map-user", subject_id)
    again = await operator.run("map-user", subject_id)
    error = await operator.refused("map-user", subject_id, "--user-id", uuid4())

    user = await operator.one(User, email=EMAIL)
    assert first["user_id"] == again["user_id"] == str(user.id)
    assert user.kratos_identity_id == (await operator.subject()).kratos_identity_id
    assert "linked to another application user" in error


@pytest.mark.parametrize(
    ("user_email", "linked", "use_id", "message"),
    [
        pytest.param(EMAIL.upper(), None, False, "email already exists", id="email-collision"),
        pytest.param("other@example.com", uuid4(), True, "linked to another identity", id="foreign-link"),
        pytest.param(None, None, True, "does not exist", id="missing-user"),
    ],
)
async def test_map_user_refuses_unsafe_application_users(
    operator: Operator, user_email: str | None, linked: UUID | None, use_id: bool, message: str
) -> None:
    subject_id = await operator.activated()
    user_id = uuid4()
    if user_email is not None:
        await operator.add(User(id=user_id, email=user_email, name="Existing", kratos_identity_id=linked))

    error = await operator.refused("map-user", subject_id, *(["--user-id", user_id] if use_id else []))

    assert message in error
    added = [user for user in await operator.rows(User) if user.email != SEEDED_USER_EMAIL]
    assert [user.kratos_identity_id for user in added] == ([linked] if user_email else [])


async def test_deactivate_then_reactivate_revokes_sessions_before_restoring(operator: Operator) -> None:
    subject_id = await operator.activated()

    assert (await operator.run("deactivate", subject_id))["status"] == "completed"
    assert (await operator.identity())["state"] == "inactive"
    assert (await operator.subject()).state == GatewaySubjectState.DISABLED
    assert (await operator.run("deactivate", subject_id)) == {"status": "already_converged"}

    operator.kratos.requests.clear()
    assert (await operator.run("reactivate", subject_id))["status"] == "completed"
    writes = [method for method, _path in operator.kratos.requests if method != "GET"]
    assert writes == ["DELETE", "PATCH"]
    assert (await operator.identity())["state"] == "active"
    assert (await operator.subject()).remote_sync_status == GatewaySyncStatus.RESOLVED
    assert (await operator.run("reactivate", subject_id)) == {"status": "already_converged"}


async def test_lost_revocation_keeps_access_closed_until_reconciled(operator: Operator) -> None:
    subject_id = await operator.activated()
    operator.kratos.fail_session_revocation = True

    error = await operator.refused("deactivate", subject_id)

    failed = await operator.intent(GatewayIntentStep.REVOKE_SESSIONS, GatewayIntentStatus.UNCERTAIN)
    assert f"reconcile the durable intent {failed.id}" in error
    assert (await operator.subject()).remote_sync_status == GatewaySyncStatus.UNCERTAIN
    assert "requires reconciliation" in await operator.refused("retry", failed.id)
    assert "unresolved" in await operator.refused("deactivate", subject_id)
    listed = await operator.run("reconcile")
    assert listed["status"] == "listed"
    assert f"step={GatewayIntentStep.REVOKE_SESSIONS} status=uncertain" in listed[str(failed.id)]

    operator.kratos.fail_session_revocation = False
    assert (await operator.run("reconcile", failed.id))["status"] == "completed"
    assert (await operator.subject()).remote_sync_status == GatewaySyncStatus.RESOLVED
    assert (await operator.run("retry", failed.id))["status"] == "completed"
    assert (await operator.run("reconcile", failed.id))["status"] == "completed"
    assert await operator.run("reconcile") == {"status": "listed"}


async def test_applied_change_with_lost_answer_is_confirmed_without_replay(operator: Operator) -> None:
    subject_id = await operator.activated()
    restore = operator.disrupt("PATCH", applied=True)

    error = await operator.refused("deactivate", subject_id)

    pending = await operator.intent(GatewayIntentStep.REVOKE_SESSIONS, GatewayIntentStatus.PENDING)
    assert f"retry in this order: {pending.id}" in error
    restore()
    uncertain = await operator.intent(GatewayIntentStep.SET_IDENTITY_STATE, GatewayIntentStatus.UNCERTAIN)
    operator.kratos.requests.clear()
    assert (await operator.run("reconcile", uncertain.id))["status"] == "completed"
    assert [method for method, _path in operator.kratos.requests] == ["GET"]
    assert (await operator.subject()).remote_sync_status == GatewaySyncStatus.UNCERTAIN
    assert (await operator.run("retry", pending.id))["status"] == "completed"
    assert (await operator.subject()).remote_sync_status == GatewaySyncStatus.RESOLVED


async def test_restoring_steps_wait_for_session_revocation(operator: Operator) -> None:
    subject_id = await operator.activated()
    await operator.run("deactivate", subject_id)
    operator.kratos.fail_session_revocation = True
    await operator.refused("reactivate", subject_id)

    activation = await operator.intent(GatewayIntentStep.SET_IDENTITY_STATE, GatewayIntentStatus.PENDING)
    error = await operator.refused("retry", activation.id)

    assert "session revocation must complete" in error
    assert (await operator.identity())["state"] == "inactive"


async def test_revocation_waits_for_the_disable_it_belongs_to(operator: Operator) -> None:
    subject_id = await operator.activated()
    operator.disrupt("PATCH")
    await operator.refused("deactivate", subject_id)

    revocation = await operator.intent(GatewayIntentStep.REVOKE_SESSIONS, GatewayIntentStatus.PENDING)

    assert "identity state update must complete" in await operator.refused("retry", revocation.id)


async def test_role_change_carries_unfinished_work_to_the_new_revision(operator: Operator) -> None:
    subject_id = await operator.activated()
    operator.disrupt("PATCH")
    await operator.refused("deactivate", subject_id)
    revision = (await operator.subject()).revision

    await operator.run("grant-role", subject_id, "editor")

    current = await operator.rows(GatewayRemoteIntent, expected_subject_revision=revision + 1)
    assert sorted(intent.step for intent in current) == ["revoke_sessions", "set_identity_state"]
    assert {intent.status for intent in current} == {GatewayIntentStatus.PENDING}
    superseded = await operator.rows(GatewayRemoteIntent, status=GatewayIntentStatus.SUPERSEDED)
    assert [intent.step for intent in superseded] == ["revoke_sessions"]
    assert "not dispatchable" in await operator.refused("retry", superseded[0].id)


async def test_role_change_waits_for_an_unreplayable_request(operator: Operator) -> None:
    subject_id = await operator.invite()
    code = await operator.intent(GatewayIntentStep.ISSUE_RECOVERY_CODE, GatewayIntentStatus.COMPLETED)
    await operator.change(
        GatewayRemoteIntent,
        code.id,
        status=GatewayIntentStatus.IN_FLIGHT,
        claim_expires_at=datetime.now(UTC) + timedelta(minutes=1),
    )

    error = await operator.refused("grant-role", subject_id, "editor")

    assert "still in flight" in error
    assert (await operator.subject()).roles == ["member"]
    assert "already in flight" in await operator.refused("retry", code.id)


async def test_expired_claim_becomes_uncertain_instead_of_being_replayed(operator: Operator) -> None:
    await operator.invite()
    code = await operator.intent(GatewayIntentStep.ISSUE_RECOVERY_CODE, GatewayIntentStatus.COMPLETED)
    await operator.change(GatewayRemoteIntent, code.id, status=GatewayIntentStatus.IN_FLIGHT, claim_expires_at=PAST)
    operator.kratos.requests.clear()

    result = await operator.run("retry", code.id)

    assert result == {"status": "uncertain", "intent_id": str(code.id)}
    assert (await operator.subject()).remote_sync_status == GatewaySyncStatus.UNCERTAIN
    assert operator.kratos.requests == []


async def test_work_for_a_lapsed_invitation_is_superseded(operator: Operator) -> None:
    operator.disrupt("POST", "/recovery/code")
    await operator.refused("invite", EMAIL)
    subject = await operator.subject()
    code = await operator.intent(GatewayIntentStep.ISSUE_RECOVERY_CODE, GatewayIntentStatus.UNCERTAIN)
    await operator.change(GatewayRemoteIntent, code.id, status=GatewayIntentStatus.PENDING)
    await operator.change(GatewaySubject, subject.id, invitation_expires_at=PAST)

    result = await operator.run("retry", code.id)

    assert result["status"] == "superseded"
    assert (await operator.one(GatewayRemoteIntent, id=code.id)).safe_outcome == "current_policy_mismatch"


async def test_recovery_denies_revokes_and_refuses_an_early_second_code(operator: Operator) -> None:
    subject_id = await operator.activated()
    identity_id = (await operator.subject()).kratos_identity_id
    operator.kratos.live_sessions.add(str(identity_id))

    # The invitation code must expire before a recovery code may be issued.
    assert "may still be redeemable" in await operator.refused("recover", subject_id)
    await operator.expire_codes()
    result = await operator.run("recover", subject_id)

    assert result["recovery_code"] == "synthetic-recovery-code-canary"
    assert (await operator.subject()).state == GatewaySubjectState.DISABLED
    assert operator.kratos.live_sessions == set()
    assert "may still be redeemable" in await operator.refused("recover", subject_id)
    assert (await operator.run("reactivate", subject_id))["status"] == "completed"
    assert (await operator.subject()).state == GatewaySubjectState.ACTIVE


async def test_deactivate_after_recovery_still_reaches_kratos(operator: Operator) -> None:
    subject_id = await operator.activated()
    await operator.expire_codes()
    await operator.run("recover", subject_id)

    result = await operator.run("deactivate", subject_id)

    assert result["status"] == "completed"
    assert (await operator.identity())["state"] == "inactive"


async def test_reinvite_waits_for_the_earlier_code_then_renews(operator: Operator) -> None:
    subject_id = await operator.invite()
    assert "may still be redeemable" in await operator.refused("reinvite", subject_id)
    await operator.expire_codes()

    result = await operator.run("reinvite", subject_id)

    assert result["recovery_code"] == "synthetic-recovery-code-canary"
    assert (await operator.subject()).invitation_generation == 2
    assert (await operator.subject()).state == GatewaySubjectState.PENDING


async def test_reinvite_is_only_for_pending_invitations(operator: Operator) -> None:
    subject_id = await operator.activated()

    assert "pending invitation with a bound identity" in await operator.refused("reinvite", subject_id)


async def test_unanswered_code_request_is_retired_only_after_the_code_expires(operator: Operator) -> None:
    restore = operator.disrupt("POST", "/recovery/code")
    error = await operator.refused("invite", EMAIL)
    restore()
    code = await operator.intent(GatewayIntentStep.ISSUE_RECOVERY_CODE, GatewayIntentStatus.UNCERTAIN)
    assert f"run reinvite {code.subject_id}" in error
    operator.kratos.requests.clear()

    assert "cannot be replayed" in await operator.refused("reconcile", code.id)
    await operator.expire_codes()
    result = await operator.run("reconcile", code.id)

    assert result["status"] == "superseded"
    assert operator.kratos.requests == []


async def test_failed_creation_can_only_be_cancelled(operator: Operator) -> None:
    restore = operator.disrupt("POST", "/admin/identities")
    error = await operator.refused("invite", EMAIL)
    restore()
    subject = await operator.subject()
    creation = await operator.intent(GatewayIntentStep.CREATE_IDENTITY, GatewayIntentStatus.UNCERTAIN)
    assert f"run cancel {subject.id}" in error
    assert "manual Kratos evidence" in await operator.refused("reconcile", creation.id)
    assert "not bound" in await operator.refused("activate", subject.id)

    result = await operator.run("cancel", subject.id)

    assert result == {"status": "cancelled", "subject_id": str(subject.id)}
    assert await operator.rows(GatewaySubject) == []
    assert await operator.rows(GatewayRemoteIntent) == []
    assert "invitation_reference" in await operator.audit_text()
    assert EMAIL not in await operator.audit_text()


async def test_cancel_refuses_without_a_reference_key_or_while_claimed(operator: Operator) -> None:
    operator.disrupt("POST", "/admin/identities")
    await operator.refused("invite", EMAIL)
    subject = await operator.subject()
    creation = await operator.intent(GatewayIntentStep.CREATE_IDENTITY, GatewayIntentStatus.UNCERTAIN)
    await operator.change(
        GatewayRemoteIntent,
        creation.id,
        status=GatewayIntentStatus.IN_FLIGHT,
        claim_expires_at=datetime.now(UTC) + timedelta(minutes=1),
    )
    assert "still in flight" in await operator.refused("cancel", subject.id)

    operator.monkeypatch.setattr(settings, "gateway_audit_reference_key", "short")
    assert "GATEWAY_AUDIT_REFERENCE_KEY" in await operator.refused("cancel", subject.id)
    assert (await operator.subject()).id == subject.id


async def _orphaned_invitation(operator: Operator) -> tuple[UUID, UUID]:
    """An identity Kratos created although the operator never received its ID."""
    restore = operator.disrupt("POST", "/admin/identities", applied=True)
    await operator.refused("invite", EMAIL)
    restore()
    subject_id = (await operator.subject()).id
    assert subject_id is not None
    return subject_id, UUID(next(iter(operator.kratos.identities)))


async def test_cancel_deletes_the_never_enrolled_leftover_identity(operator: Operator) -> None:
    subject_id, identity_id = await _orphaned_invitation(operator)

    result = await operator.run("cancel", subject_id, "--delete-orphan", identity_id)

    assert result["deleted_identity_id"] == str(identity_id)
    assert operator.kratos.identities == {}
    assert await operator.rows(GatewaySubject) == []
    assert str(identity_id) not in await operator.audit_text()


async def test_cancel_finishes_after_an_interrupted_orphan_deletion(operator: Operator) -> None:
    subject_id, identity_id = await _orphaned_invitation(operator)
    await gateway_operator._delete_orphan(operator.logins.operator_a, subject_id, identity_id)

    other = await operator.refused("cancel", subject_id, "--delete-orphan", uuid4())
    result = await operator.run("cancel", subject_id, "--delete-orphan", identity_id)

    assert "no earlier deletion" in other
    assert result["status"] == "cancelled"
    assert await operator.rows(GatewaySubject) == []


@pytest.mark.parametrize(
    ("case", "message"),
    [
        pytest.param("enrolled", "adopt it instead", id="enrolled"),
        pytest.param("other-address", "does not match this invitation", id="other-address"),
        pytest.param("mapped", "linked to an account", id="mapped"),
    ],
)
async def test_cancel_never_deletes_an_identity_in_use(operator: Operator, case: str, message: str) -> None:
    subject_id, identity_id = await _orphaned_invitation(operator)
    if case == "enrolled":
        operator.kratos.complete_enrollment(identity_id)
    elif case == "other-address":
        await operator.change(GatewaySubject, subject_id, invited_email="someone-else@example.com")
    else:
        await operator.add(User(email=EMAIL, name="Mapped", kratos_identity_id=identity_id))

    error = await operator.refused("cancel", subject_id, "--delete-orphan", identity_id)

    assert message in error
    assert str(identity_id) in operator.kratos.identities
    assert (await operator.subject()).id == subject_id


async def test_adopt_enrolls_a_named_identity_once(operator: Operator) -> None:
    identity_id = uuid4()
    operator.kratos.add_identity(identity_id, EMAIL, email_verified=True)

    result = await operator.run("adopt", identity_id, "--role", "editor")
    error = await operator.refused("adopt", identity_id)

    subject = await operator.subject()
    assert result["subject_id"] == str(subject.id)
    assert (subject.state, subject.roles) == (GatewaySubjectState.ACTIVE, ["editor", "member"])
    assert "already exists" in error


async def test_adopt_refuses_an_unverified_identity(operator: Operator) -> None:
    identity_id = uuid4()
    operator.kratos.add_identity(identity_id, EMAIL, "unverified")

    assert "active, verified and password-enabled" in await operator.refused("adopt", identity_id)
    assert await operator.rows(GatewaySubject) == []


async def test_service_enrollment_never_changes_policy_silently(operator: Operator) -> None:
    assert (await operator.run("enroll", "api"))["status"] == "enrolled"
    await operator.run("enroll", "api")
    assert "use restrict" in await operator.refused("enroll", "api", "--required-role", "editor")
    await operator.run("restrict", "api", "editor")
    await operator.run("restrict", "api", "editor")

    service = await operator.one(GatewayService)
    assert (service.required_role, service.revision) == ("editor", 2)
    assert len(await operator.rows(ActivityLog)) == 2
    await operator.change(GatewayService, service.id, enabled=False)
    assert "does not re-enable" in await operator.refused("enroll", "api")
    assert "not enrolled" in await operator.refused("restrict", "reports", "editor")


async def test_role_grants_and_removals(operator: Operator) -> None:
    subject_id = await operator.invite()

    await operator.run("grant-role", subject_id, "editor")
    revision = (await operator.subject()).revision
    await operator.run("grant-role", subject_id, "editor")
    assert (await operator.subject()).revision == revision
    await operator.run("remove-role", subject_id, "editor")
    assert (await operator.subject()).roles == ["member"]
    assert "cannot be removed" in await operator.refused("remove-role", subject_id, "member")
    assert "subject not found" in await operator.refused("grant-role", uuid4(), "editor")


async def test_revoke_and_restore_touch_only_that_pair(operator: Operator) -> None:
    subject_id = await operator.invite()
    await operator.run("enroll", "api")
    assert "no deny to restore" in await operator.refused("restore", "api", subject_id)
    assert "not enrolled" in await operator.refused("revoke", "reports", subject_id)

    await operator.run("revoke", "api", subject_id)
    await operator.run("revoke", "api", subject_id)
    assert (await operator.one(GatewayDeny)).revision == 1
    assert (await operator.run("restore", "api", subject_id))["status"] == "restore"

    deny = await operator.one(GatewayDeny)
    assert (deny.denied, deny.revision) == (False, 2)


async def test_late_reactivation_answer_queues_a_correction(operator: Operator) -> None:
    subject_id = await operator.activated()
    await operator.run("deactivate", subject_id)

    async def deactivate_meanwhile() -> None:
        async with operator.logins.operator_b() as session, session.begin():
            await gateway_provisioning.transition_subject(session, subject_id, target=GatewaySubjectState.DISABLED)

    restore = operator.disrupt("PATCH", before_answer=deactivate_meanwhile)
    result = await operator.run("reactivate", subject_id)
    restore()

    assert result["status"] == "uncertain"
    assert (await operator.subject()).state == GatewaySubjectState.DISABLED
    assert (await operator.subject()).remote_sync_status == GatewaySyncStatus.PENDING
    for intent_id in result["corrective_intent_ids"].split(","):
        await operator.run("retry", intent_id)
    assert (await operator.identity())["state"] == "inactive"


async def test_late_creation_answer_reports_the_unbound_identity(operator: Operator) -> None:
    async def lose_the_claim() -> None:
        creation = await operator.intent(GatewayIntentStep.CREATE_IDENTITY, GatewayIntentStatus.IN_FLIGHT)
        await operator.change(GatewayRemoteIntent, creation.id, attempt_id=uuid4())

    operator.disrupt("POST", "/admin/identities", before_answer=lose_the_claim)

    result = await operator.run("invite", EMAIL)

    assert result["status"] == "uncertain"
    assert result["identity_id"] in operator.kratos.identities
    assert (await operator.subject()).kratos_identity_id is None


@pytest.mark.parametrize("case", ["shared-login", "not-a-member", "extra-privilege", "revoked"])
async def test_unauthorized_database_principal_changes_nothing(
    operator: Operator, database_url: str, case: str
) -> None:
    login = operator.logins.logins[0]
    if case == "shared-login":
        operator.monkeypatch.setenv("GATEWAY_OPERATOR_DATABASE_URL", database_url)
    elif case == "not-a-member":
        url = _url(operator.logins.unauthorized)
        operator.monkeypatch.setenv("GATEWAY_OPERATOR_DATABASE_URL", url)
    elif case == "extra-privilege":
        await operator.sql(f'ALTER ROLE "{login}" CREATEDB')
    else:
        await operator.sql(f'REVOKE gateway_policy_operators FROM "{login}"')

    error = await operator.refused("invite", EMAIL)

    assert "identity_not_authorized" in error
    assert await operator.rows(GatewaySubject) == []
    assert await operator.rows(ActivityLog) == []
    assert operator.kratos.requests == []


async def test_failed_identity_query_rejects_the_operator(operator: Operator) -> None:
    url = operator.logins.operator_a.kw["bind"].url.set(password="wrong-password-canary")
    operator.monkeypatch.setenv("GATEWAY_OPERATOR_DATABASE_URL", url.render_as_string(hide_password=False))

    error = await operator.refused("enroll", "api")

    assert "identity_query_failed" in error
    assert "wrong-password-canary" not in error
    assert await operator.rows(GatewayService) == []


async def test_unexpected_failures_do_not_leak_their_detail(operator: Operator) -> None:
    operator.monkeypatch.setenv("GATEWAY_OPERATOR_DATABASE_URL", "connection-detail-canary")

    error = await operator.refused("enroll", "api")

    assert "gateway operator operation failed" in error
    assert "connection-detail-canary" not in error


@pytest.mark.parametrize(
    ("setting", "argv", "message"),
    [
        pytest.param("database", ["enroll", "api"], "GATEWAY_OPERATOR_DATABASE_URL", id="database"),
        pytest.param("kratos", ["invite", EMAIL], "KRATOS_ADMIN_URL", id="kratos"),
    ],
)
async def test_missing_configuration_refuses_before_any_change(
    operator: Operator, setting: str, argv: list[str], message: str
) -> None:
    if setting == "database":
        operator.monkeypatch.delenv("GATEWAY_OPERATOR_DATABASE_URL")
    else:
        operator.monkeypatch.setattr(settings, "kratos_admin_url", None)

    assert message in await operator.refused(*argv)
    assert await operator.rows(GatewaySubject) == []


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(["enroll", "Not/A Slug"], id="service"),
        pytest.param(["restrict", "api", "Bad Role"], id="role"),
        pytest.param(["invite", "not-an-address"], id="email"),
        pytest.param(["invite", EMAIL, "--expires-at", "tomorrow"], id="timestamp"),
        pytest.param(["invite", EMAIL, "--expires-at", "2030-01-01T00:00:00"], id="naive-timestamp"),
    ],
)
def test_parser_rejects_malformed_arguments(argv: list[str]) -> None:
    with pytest.raises(SystemExit):
        gateway_operator._parser().parse_args(argv)
