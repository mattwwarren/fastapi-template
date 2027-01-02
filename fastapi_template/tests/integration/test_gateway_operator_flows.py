"""Operator command behaviour in the default test selection.

The command runs as the CLI does, against the suite's Postgres with a real
operator login. Only Kratos is replaced, at its HTTP boundary.
"""

from __future__ import annotations

import asyncio
import io
import json
import multiprocessing
import sys
from collections.abc import Awaitable, Callable
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from multiprocessing.connection import Connection
from multiprocessing.process import BaseProcess
from typing import cast
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import SQLModel, col

from fastapi_template import gateway_operator
from fastapi_template.core.auth import IdentityNamespace, _VerifiedIdentity
from fastapi_template.core.config import Settings, settings
from fastapi_template.models.activity_log import ActivityLog
from fastapi_template.models.base import TimestampedTable
from fastapi_template.models.gateway_policy import (
    GatewayAuditPhase,
    GatewayDeny,
    GatewayIntentStatus,
    GatewayIntentStep,
    GatewayOutcome,
    GatewayRemoteIntent,
    GatewayService,
    GatewaySubject,
    GatewaySubjectState,
    GatewaySyncStatus,
)
from fastapi_template.models.membership import Membership
from fastapi_template.models.platform_operator import IdentityClaim, PlatformRole
from fastapi_template.models.user import User
from fastapi_template.services import gateway_provisioning, kratos_admin
from fastapi_template.services.kratos_admin import KratosIdentityEvidence
from fastapi_template.services.platform_operator import bind_platform_operator, is_external_identity_claim_conflict
from fastapi_template.tests.conftest import GatewayOperatorSessions, KratosIdentityTransport, wait_for_session_blocker
from fastapi_template.tests.integration.test_gateway_lifecycle import _operator_ids
from fastapi_template.tests.integration.test_gateway_operator import _change_policy_behind_intent, _set_audit_insert

EMAIL = "invitee@example.com"
# The user the suite seeds into every test database.
SEEDED_USER_EMAIL = "testuser@example.com"
REFERENCE_KEY = "audit-reference-key-for-flow-tests-0123456789"
PAST = datetime(2020, 1, 1, tzinfo=UTC)
IDENTITY_LOOKUP_FAILURE = "identity lookup failed"


def _url(maker: async_sessionmaker[AsyncSession]) -> str:
    return str(maker.kw["bind"].url.render_as_string(hide_password=False))


async def _wait_for_tagged_backend(
    sessions: async_sessionmaker[AsyncSession],
    tag: str,
    holder_pid: int,
) -> int:
    """Match one tagged CLI transaction to its actual blocking backend."""
    async with asyncio.timeout(5):
        waiter_pid: int | None = None
        while waiter_pid is None:
            async with sessions() as observer:
                pids = list(
                    (
                        await observer.scalars(
                            text(
                                "SELECT pid FROM pg_stat_activity "
                                "WHERE datname = current_database() AND application_name = :tag"
                            ),
                            {"tag": tag},
                        )
                    ).all()
                )
            if pids:
                assert len(pids) == 1, f"expected one backend for tag {tag}, found {pids}"
                waiter_pid = pids[0]
            else:
                await asyncio.sleep(0.01)
        assert waiter_pid != holder_pid
        await wait_for_session_blocker(sessions, waiter_pid, holder_pid)
        async with sessions() as observer:
            current_pids = list(
                (
                    await observer.scalars(
                        text(
                            "SELECT pid FROM pg_stat_activity "
                            "WHERE datname = current_database() AND application_name = :tag"
                        ),
                        {"tag": tag},
                    )
                ).all()
            )
        assert current_pids == [waiter_pid]
        return waiter_pid


async def _finish_gateway_cli_task(task: asyncio.Task[tuple[int, str, str]]) -> tuple[int, str, str]:
    """Fail at the first deadline; cancellation terminates and joins the CLI process."""
    return await asyncio.wait_for(task, timeout=10)


async def _wait_for_gateway_cli_process(process: BaseProcess, timeout: float) -> bool:
    """Wait for this child process without leaving an executor thread behind."""
    loop = asyncio.get_running_loop()
    exited: asyncio.Future[None] = loop.create_future()

    def mark_exited() -> None:
        if not exited.done():
            exited.set_result(None)

    loop.add_reader(process.sentinel, mark_exited)
    try:
        await asyncio.wait_for(exited, timeout=timeout)
    except TimeoutError:
        return False
    finally:
        loop.remove_reader(process.sentinel)
    process.join(timeout=0)
    return True


async def _stop_gateway_cli_process(process: BaseProcess) -> None:
    """Terminate a cancelled CLI child and require bounded process shutdown."""
    if not process.is_alive():
        process.join(timeout=0)
        return
    process.terminate()
    if not await _wait_for_gateway_cli_process(process, timeout=1):
        process.kill()
        if not await _wait_for_gateway_cli_process(process, timeout=1):
            message = "gateway CLI child did not stop after termination"
            raise TimeoutError(message)


def _run_gateway_cli(argv: tuple[str, ...]) -> tuple[int, str, str]:
    """Run the real CLI and return its captured streams."""
    stdout = io.StringIO()
    stderr = io.StringIO()
    previous_argv = sys.argv
    sys.argv = ["gateway_operator", *argv]
    try:
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = gateway_operator.main()
        return code, stdout.getvalue(), stderr.getvalue()
    finally:
        sys.argv = previous_argv


def _run_gateway_cli_process(argv: tuple[str, ...], output: Connection) -> None:
    """Run the real CLI in a killable child and return its captured streams."""
    try:
        output.send(_run_gateway_cli(argv))
    finally:
        output.close()


@dataclass
class Operator:
    """The CLI under one operator login, plus the arrangements its tests repeat."""

    database: async_sessionmaker[AsyncSession]
    logins: GatewayOperatorSessions
    kratos: KratosIdentityTransport
    monkeypatch: pytest.MonkeyPatch

    async def invoke(self, *argv: object, isolated: bool = False) -> tuple[int, str, str]:
        command = tuple(map(str, argv))
        if not isolated:
            return await asyncio.to_thread(_run_gateway_cli, command)

        context = multiprocessing.get_context("fork")
        receiver, sender = context.Pipe(duplex=False)
        process = context.Process(target=_run_gateway_cli_process, args=(command, sender), daemon=True)
        try:
            process.start()
            sender.close()
            try:
                if not await _wait_for_gateway_cli_process(process, timeout=10):
                    await _stop_gateway_cli_process(process)
                    message = "gateway CLI child exceeded its ten-second deadline"
                    raise TimeoutError(message)
            except asyncio.CancelledError:
                await _stop_gateway_cli_process(process)
                raise
            try:
                payload = receiver.recv()
            except EOFError as error:
                message = "gateway CLI child exited without a result"
                raise RuntimeError(message) from error
            if (
                not isinstance(payload, tuple)
                or len(payload) != 3
                or not isinstance(payload[0], int)
                or not isinstance(payload[1], str)
                or not isinstance(payload[2], str)
            ):
                message = "gateway CLI child returned an invalid result"
                raise RuntimeError(message)
            return cast(tuple[int, str, str], payload)
        finally:
            receiver.close()
            sender.close()
            if process.pid is not None:
                if process.is_alive():
                    await _stop_gateway_cli_process(process)
                if not process.is_alive():
                    process.join(timeout=0)
                    process.close()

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


@dataclass
class _RecoveryRetryState:
    identity_id: UUID
    code_id: UUID
    first_attempt_id: UUID | None
    first_bound: str
    identity_lookups: list[UUID]
    second_attempt_id: UUID | None = None


async def _start_pre_request_recovery_retry(operator: Operator) -> _RecoveryRetryState:
    subject_id = await operator.activated()
    identity_id = (await operator.subject()).kratos_identity_id
    assert identity_id is not None
    await operator.expire_codes()
    previous_code = await operator.intent(GatewayIntentStep.ISSUE_RECOVERY_CODE, GatewayIntentStatus.COMPLETED)
    previous_metadata = dict(previous_code.reconciliation_metadata)
    cast(dict[str, str], operator.kratos.identities[str(identity_id)]["traits"])["email"] = "moved@example.com"
    identity_lookup = kratos_admin.get_identity_evidence
    identity_lookups: list[UUID] = []

    async def count_identity_lookup(
        configuration: Settings, selected_identity_id: UUID, expected_email: str | None
    ) -> kratos_admin.KratosIdentityEvidence:
        identity_lookups.append(selected_identity_id)
        return await identity_lookup(configuration, selected_identity_id, expected_email)

    operator.monkeypatch.setattr(kratos_admin, "get_identity_evidence", count_identity_lookup)
    record_code_bound = gateway_provisioning._record_code_bound

    def record_bound_with_unrelated_metadata(intent: GatewayRemoteIntent) -> None:
        record_code_bound(intent)
        intent.reconciliation_metadata = {**intent.reconciliation_metadata, "retained_marker": "keep"}

    operator.monkeypatch.setattr(gateway_provisioning, "_record_code_bound", record_bound_with_unrelated_metadata)
    operator.kratos.requests.clear()
    first_error = await operator.refused("recover", subject_id)
    code = await operator.intent(GatewayIntentStep.ISSUE_RECOVERY_CODE, GatewayIntentStatus.PENDING)
    code_id = code.id
    assert code_id is not None
    first_attempt_id = code.attempt_id
    first_bound = str(code.reconciliation_metadata[gateway_provisioning.CODE_REDEEMABLE_UNTIL])

    assert "issue_recovery_code failed" in first_error
    assert f"run retry {code.id} now" in first_error
    assert code.attempt_number == 1
    assert code.claim_expires_at is None
    assert code.safe_outcome == GatewayOutcome.RECOVERY_CODE_NOT_REQUESTED
    assert datetime.fromisoformat(first_bound) <= datetime.now(UTC)
    assert code.reconciliation_metadata["retained_marker"] == "keep"
    assert (await operator.one(GatewayRemoteIntent, id=previous_code.id)).reconciliation_metadata == previous_metadata
    assert (await operator.subject()).state == GatewaySubjectState.DISABLED
    assert ("DELETE", f"/admin/identities/{identity_id}/sessions") in operator.kratos.requests
    assert ("POST", "/admin/recovery/code") not in operator.kratos.requests
    return _RecoveryRetryState(identity_id, code_id, first_attempt_id, first_bound, identity_lookups)


async def _retry_pre_request_failure_as_second_operator(operator: Operator, state: _RecoveryRetryState) -> None:
    operator.monkeypatch.setenv(
        "GATEWAY_OPERATOR_DATABASE_URL",
        operator.logins.operator_b.kw["bind"].url.render_as_string(hide_password=False),
    )
    second_error = await operator.refused("retry", state.code_id)
    current_code = await operator.one(GatewayRemoteIntent, id=state.code_id)
    state.second_attempt_id = current_code.attempt_id
    second_bound = str(current_code.reconciliation_metadata[gateway_provisioning.CODE_REDEEMABLE_UNTIL])
    assert f"run retry {state.code_id} now" in second_error
    assert state.second_attempt_id != state.first_attempt_id
    assert current_code.attempt_number == 2
    assert current_code.claim_expires_at is None
    assert second_bound != state.first_bound
    assert datetime.fromisoformat(second_bound) <= datetime.now(UTC)
    assert ("POST", "/admin/recovery/code") not in operator.kratos.requests


async def _complete_pre_request_recovery_retry(
    operator: Operator, state: _RecoveryRetryState, caplog: pytest.LogCaptureFixture
) -> None:
    cast(dict[str, str], operator.kratos.identities[str(state.identity_id)]["traits"])["email"] = EMAIL
    retried = await operator.run("retry", state.code_id)
    current = await operator.one(GatewayRemoteIntent, id=state.code_id)

    assert retried["status"] == GatewayIntentStatus.COMPLETED
    assert current.attempt_number == 3
    assert current.attempt_id not in {state.first_attempt_id, state.second_attempt_id}
    assert current.claim_expires_at is None
    final_bound = current.reconciliation_metadata[gateway_provisioning.CODE_REDEEMABLE_UNTIL]
    assert isinstance(final_bound, str)
    assert datetime.fromisoformat(final_bound) > datetime.now(UTC)
    operator_a, operator_b = _operator_ids(operator.logins)
    failures = [
        row.details
        for row in await operator.rows(ActivityLog)
        if row.resource_id == state.code_id and row.details["phase"] == GatewayAuditPhase.PRE_REQUEST_FAILED
    ]
    assert [event["operator_id"] for event in failures] == [operator_a, operator_b]
    assert [event["initiated_by"] for event in failures] == [operator_a, operator_a]
    assert [event["attempt_number"] for event in failures] == [1, 2]
    assert [event["attempt_id"] for event in failures] == [str(state.first_attempt_id), str(state.second_attempt_id)]
    assert [event["outcome"] for event in failures] == [GatewayOutcome.RECOVERY_CODE_NOT_REQUESTED] * 2
    unresolved = [
        record
        for record in caplog.records
        if record.msg == "gateway_remote_intent_unresolved"
        and getattr(record, "intent_id", None) == str(state.code_id)
    ]
    assert [getattr(record, "reason", None) for record in unresolved] == [
        GatewayOutcome.RECOVERY_CODE_NOT_REQUESTED,
        GatewayOutcome.RECOVERY_CODE_NOT_REQUESTED,
    ]
    # Session revocation reads the identity once; each code attempt reads it again.
    assert state.identity_lookups == [state.identity_id] * 4
    assert ("POST", "/admin/recovery/code") in operator.kratos.requests


@pytest.fixture
def operator(
    monkeypatch: pytest.MonkeyPatch,
    session_maker: async_sessionmaker[AsyncSession],
    gateway_operator_sessions: GatewayOperatorSessions,
    kratos_identity_transport: KratosIdentityTransport,
) -> Operator:
    monkeypatch.setenv("GATEWAY_OPERATOR_DATABASE_URL", _url(gateway_operator_sessions.operator_a))
    monkeypatch.setattr(settings, "kratos_admin_url", "http://kratos.test")
    monkeypatch.setattr(settings, "gateway_audit_reference_key", REFERENCE_KEY)
    return Operator(session_maker, gateway_operator_sessions, kratos_identity_transport, monkeypatch)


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


async def test_map_user_propagates_unrelated_integrity_failure(operator: Operator) -> None:
    """The mapping flush preserves unrelated owner uniqueness failures."""
    subject_id = await operator.activated()
    target = User(id=uuid4(), email=f"mapping-target-{uuid4()}@example.test", name="Mapping target")
    await operator.add(target)
    assert target.id is not None

    # Reserve this customer's owner slot under another key to exercise its unrelated constraint at mapping flush.
    unrelated_identity_id = uuid4()
    async with operator.database() as setup_session:
        setup_session.add(IdentityClaim(kratos_identity_id=unrelated_identity_id, app_user_id=target.id))
        await setup_session.commit()

    evidence = await gateway_operator._subject_evidence(operator.logins.operator_a, subject_id)
    before_audits = [audit.id for audit in await operator.rows(ActivityLog)]
    async with operator.logins.operator_a() as session:
        with pytest.raises(IntegrityError) as failure:
            async with session.begin():
                await gateway_provisioning.bind_user(session, subject_id, target.id, evidence)

    constraint_name = getattr(getattr(failure.value.orig, "diag", None), "constraint_name", None)
    assert constraint_name == "uq_identity_claim_app_user_id"
    assert not is_external_identity_claim_conflict(failure.value)
    persisted = await operator.one(User, id=target.id)
    assert persisted.kratos_identity_id is None
    claims = await operator.rows(IdentityClaim)
    assert len(claims) == 1
    assert claims[0].app_user_id == target.id
    assert claims[0].kratos_identity_id == unrelated_identity_id
    assert [audit.id for audit in await operator.rows(ActivityLog)] == before_audits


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


async def _run_tagged_map_user(
    operator: Operator,
    subject_id: UUID,
    identity_id: UUID,
    target: User | None,
    operator_commits: bool,
) -> tuple[int, str, str]:
    holder = operator.database()
    transaction = await holder.begin()
    tag = f"gateway-map-{uuid4().hex}"
    cli_task: asyncio.Task[tuple[int, str, str]] | None = None
    original_bind_user = gateway_provisioning.bind_user

    async def tagged_bind_user(
        session: AsyncSession,
        mapped_subject_id: UUID,
        user_id: UUID | None,
        evidence: KratosIdentityEvidence,
    ) -> User:
        if mapped_subject_id == subject_id and (target is None or user_id == target.id):
            await session.execute(text("SELECT set_config('application_name', :tag, true)"), {"tag": tag})
            await session.execute(
                text("SELECT set_config('statement_timeout', :timeout, true)"), {"timeout": "8000ms"}
            )
        return await original_bind_user(session, mapped_subject_id, user_id, evidence)

    operator.monkeypatch.setattr(gateway_provisioning, "bind_user", tagged_bind_user)
    try:
        await bind_platform_operator(
            holder,
            _VerifiedIdentity(
                subject=str(identity_id),
                issuer="https://ory.example/",
                email=None,
                organization_id=None,
                namespace=IdentityNamespace.KRATOS,
                auth_source="gateway-map-race-test",
            ),
            PlatformRole.PLATFORM_ADMIN,
        )
        holder_pid = await holder.scalar(text("SELECT pg_backend_pid()"))
        assert holder_pid is not None
        map_args: tuple[object, ...] = ("--user-id", target.id) if target is not None and target.id is not None else ()
        cli_task = asyncio.create_task(operator.invoke("map-user", subject_id, *map_args, isolated=True))
        waiter_pid = await _wait_for_tagged_backend(operator.database, tag, holder_pid)
        assert waiter_pid != holder_pid
        assert not cli_task.done()
        if operator_commits:
            await transaction.commit()
        else:
            await transaction.rollback()
        return await _finish_gateway_cli_task(cli_task)
    finally:
        try:
            if transaction.is_active:
                await transaction.rollback()
        finally:
            try:
                if cli_task is not None and not cli_task.done():
                    await _finish_gateway_cli_task(cli_task)
                elif cli_task is not None and not cli_task.cancelled():
                    cli_task.result()
            finally:
                try:
                    await holder.close()
                finally:
                    operator.monkeypatch.setattr(gateway_provisioning, "bind_user", original_bind_user)


async def _assert_map_user_refused(
    operator: Operator,
    target: User | None,
    before_snapshot: tuple[list[UUID | None], list[UUID | None]],
    identity_id: UUID,
    result: tuple[int, str, str],
) -> None:
    code, output, error = result
    assert code == 1
    assert output == ""
    assert error == "External identity is unavailable.\n"
    assert EMAIL not in error
    assert str(identity_id) not in error
    current_users = [user for user in await operator.rows(User) if user.email != SEEDED_USER_EMAIL]
    assert [user.id for user in current_users] == ([target.id] if target is not None else [])
    if target is not None:
        assert target.id is not None
        persisted = await operator.one(User, id=target.id)
        assert persisted.kratos_identity_id is None
    assert [membership.id for membership in await operator.rows(Membership)] == before_snapshot[0]
    assert [audit.id for audit in await operator.rows(ActivityLog)] == before_snapshot[1]


async def _assert_map_user_succeeded(
    operator: Operator,
    subject_id: UUID,
    identity_id: UUID,
    target: User | None,
    result: tuple[int, str, str],
) -> None:
    code, output, error = result
    assert code == 0, error
    first: dict[str, str] = json.loads(output)
    map_args: tuple[object, ...] = ("--user-id", target.id) if target is not None and target.id is not None else ()
    retry = await operator.run("map-user", subject_id, *map_args)
    assert first["user_id"] == retry["user_id"]
    mapped_user = await operator.one(User, id=UUID(first["user_id"]))
    assert str(mapped_user.kratos_identity_id) == str(identity_id)
    async with operator.database() as session:
        with pytest.raises(IntegrityError) as rejected_operator:
            async with session.begin_nested():
                await bind_platform_operator(
                    session,
                    _VerifiedIdentity(
                        subject=str(identity_id),
                        issuer="https://ory.example/",
                        email=None,
                        organization_id=None,
                        namespace=IdentityNamespace.KRATOS,
                        auth_source="gateway-map-commit-test",
                    ),
                    PlatformRole.PLATFORM_ADMIN,
                )
        assert is_external_identity_claim_conflict(rejected_operator.value)


@pytest.mark.parametrize("explicit_user", [False, True], ids=["new-user", "existing-user"])
@pytest.mark.parametrize("operator_commits", [True, False], ids=["operator-commit", "operator-rollback"])
async def test_map_user_waits_on_the_exact_operator_claim(
    operator: Operator,
    explicit_user: bool,
    operator_commits: bool,
) -> None:
    """The real map-user transaction waits on the operator holder before release."""
    subject_id = await operator.activated()
    subject = await operator.subject()
    identity_id = subject.kratos_identity_id
    assert identity_id is not None
    target: User | None = None
    if explicit_user:
        target = User(id=uuid4(), email=f"explicit-{uuid4()}@example.test", name="Explicit target")
        await operator.add(target)
    before_snapshot = (
        [membership.id for membership in await operator.rows(Membership)],
        [audit.id for audit in await operator.rows(ActivityLog)],
    )
    result = await _run_tagged_map_user(operator, subject_id, identity_id, target, operator_commits)
    if operator_commits:
        await _assert_map_user_refused(
            operator,
            target,
            before_snapshot,
            identity_id,
            result,
        )
    else:
        await _assert_map_user_succeeded(operator, subject_id, identity_id, target, result)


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
    listed = await operator.run("reconcile")
    assert listed["status"] == "listed"
    assert f"step={GatewayIntentStep.REVOKE_SESSIONS} status=pending" in listed[str(pending.id)]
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


@pytest.mark.parametrize("changed_field", ["identity_binding", "invitation_generation"])
async def test_retry_supersedes_code_intent_after_binding_or_generation_changes(
    operator: Operator, changed_field: str
) -> None:
    await operator.invite()
    code = await operator.intent(GatewayIntentStep.ISSUE_RECOVERY_CODE, GatewayIntentStatus.COMPLETED)
    await operator.change(
        GatewayRemoteIntent,
        code.id,
        status=GatewayIntentStatus.PENDING,
        reconciliation_metadata={gateway_provisioning.CODE_REDEEMABLE_UNTIL: PAST.isoformat()},
    )
    subject = await operator.subject()
    assert subject.id is not None
    changed = (
        {"kratos_identity_id": uuid4()}
        if changed_field == "identity_binding"
        else {"invitation_generation": subject.invitation_generation + 1}
    )
    await operator.change(GatewaySubject, subject.id, **changed)
    operator.kratos.requests.clear()

    result = await operator.run("retry", code.id)

    assert result["status"] == GatewayIntentStatus.SUPERSEDED
    assert operator.kratos.requests == []
    assert (await operator.one(GatewayRemoteIntent, id=code.id)).safe_outcome == GatewayOutcome.CURRENT_POLICY_MISMATCH


async def test_recovery_code_retry_waits_for_pending_session_revocation(operator: Operator) -> None:
    subject_id = await operator.activated()
    await operator.expire_codes()
    operator.kratos.fail_session_revocation = True

    await operator.refused("recover", subject_id)
    revocation = await operator.intent(GatewayIntentStep.REVOKE_SESSIONS, GatewayIntentStatus.UNCERTAIN)
    code = await operator.intent(GatewayIntentStep.ISSUE_RECOVERY_CODE, GatewayIntentStatus.PENDING)
    operator.kratos.requests.clear()

    assert "session revocation must complete" in await operator.refused("retry", code.id)
    assert (await operator.one(GatewayRemoteIntent, id=code.id)).attempt_number == 0
    assert operator.kratos.requests == []
    assert (await operator.one(GatewayRemoteIntent, id=revocation.id)).status == GatewayIntentStatus.UNCERTAIN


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


async def test_invite_identity_lookup_failure_allows_immediate_reinvite(
    operator: Operator, caplog: pytest.LogCaptureFixture
) -> None:
    operator.kratos.requests.clear()
    restore_lookup = operator.disrupt("GET")
    error = await operator.refused("invite", EMAIL)
    subject = await operator.subject()
    assert subject.id is not None
    assert subject.kratos_identity_id is not None
    failed_code = await operator.intent(GatewayIntentStep.ISSUE_RECOVERY_CODE, GatewayIntentStatus.PENDING)
    failed_bound = str(failed_code.reconciliation_metadata[gateway_provisioning.CODE_REDEEMABLE_UNTIL])

    assert "issue_recovery_code failed" in error
    assert f"run retry {failed_code.id} now" in error
    assert subject.state == GatewaySubjectState.PENDING
    assert failed_code.claim_expires_at is None
    assert datetime.fromisoformat(failed_bound) <= datetime.now(UTC)
    assert ("POST", "/admin/recovery/code") not in operator.kratos.requests

    restore_lookup()
    reinvited = await operator.run("reinvite", subject.id)
    superseded = await operator.one(GatewayRemoteIntent, id=failed_code.id)
    assert reinvited["recovery_code"]
    assert superseded.status == GatewayIntentStatus.SUPERSEDED
    assert ("GET", f"/admin/identities/{subject.kratos_identity_id}") in operator.kratos.requests
    assert ("POST", "/admin/recovery/code") in operator.kratos.requests
    unresolved = [
        record
        for record in caplog.records
        if record.msg == "gateway_remote_intent_unresolved"
        and getattr(record, "intent_id", None) == str(failed_code.id)
    ]
    assert [getattr(record, "reason", None) for record in unresolved] == [GatewayOutcome.RECOVERY_CODE_NOT_REQUESTED]


async def test_pre_request_recovery_failure_releases_only_its_bound_and_keeps_retry_attribution(
    operator: Operator, caplog: pytest.LogCaptureFixture
) -> None:
    state = await _start_pre_request_recovery_retry(operator)
    await _retry_pre_request_failure_as_second_operator(operator, state)
    await _complete_pre_request_recovery_retry(operator, state, caplog)


async def test_recover_succeeds_immediately_after_restoring_the_address(operator: Operator) -> None:
    subject_id = await operator.activated()
    identity_id = (await operator.subject()).kratos_identity_id
    assert identity_id is not None
    await operator.expire_codes()
    traits = cast(dict[str, str], operator.kratos.identities[str(identity_id)]["traits"])
    traits["email"] = "moved@example.com"
    operator.kratos.requests.clear()

    assert "issue_recovery_code failed" in await operator.refused("recover", subject_id)
    unsent = await operator.intent(GatewayIntentStep.ISSUE_RECOVERY_CODE, GatewayIntentStatus.PENDING)
    assert ("POST", "/admin/recovery/code") not in operator.kratos.requests

    traits["email"] = EMAIL
    recovered = await operator.run("recover", subject_id)

    assert recovered["recovery_code"] == "synthetic-recovery-code-canary"
    assert ("POST", "/admin/recovery/code") in operator.kratos.requests
    superseded = await operator.one(GatewayRemoteIntent, id=unsent.id)
    assert superseded.status == GatewayIntentStatus.SUPERSEDED


@pytest.mark.parametrize("stale_case", ["replaced_attempt", "expired_claim", "changed_revision"])
async def test_pre_request_failure_preserves_bound_when_claim_is_stale_or_expired(
    operator: Operator, stale_case: str
) -> None:
    await operator.invite()
    code = await operator.intent(GatewayIntentStep.ISSUE_RECOVERY_CODE, GatewayIntentStatus.COMPLETED)
    code_id = code.id
    assert code_id is not None
    await operator.change(
        GatewayRemoteIntent,
        code_id,
        status=GatewayIntentStatus.PENDING,
        reconciliation_metadata={gateway_provisioning.CODE_REDEEMABLE_UNTIL: PAST.isoformat()},
    )
    operator.kratos.requests.clear()
    captured_bound: list[str] = []
    replaced_attempt_id = uuid4()

    async def fail_evidence(*_args: object) -> kratos_admin.KratosIdentityEvidence:
        current = await operator.one(GatewayRemoteIntent, id=code.id)
        captured_bound.append(str(current.reconciliation_metadata[gateway_provisioning.CODE_REDEEMABLE_UNTIL]))
        if stale_case == "replaced_attempt":
            await operator.change(GatewayRemoteIntent, code.id, attempt_id=replaced_attempt_id)
        elif stale_case == "expired_claim":
            await operator.change(GatewayRemoteIntent, code.id, claim_expires_at=PAST)
        else:
            await _change_policy_behind_intent(operator.logins, code_id)
        raise kratos_admin.KratosAuthorityUnavailableError(IDENTITY_LOOKUP_FAILURE)

    operator.monkeypatch.setattr(kratos_admin, "get_identity_evidence", fail_evidence)
    error = await operator.refused("retry", code.id)
    current = await operator.one(GatewayRemoteIntent, id=code.id)

    assert "after the code lifetime" in error
    assert "run retry" not in error
    assert current.reconciliation_metadata[gateway_provisioning.CODE_REDEEMABLE_UNTIL] == captured_bound[0]
    assert current.reconciliation_metadata[gateway_provisioning.CODE_REDEEMABLE_UNTIL] != PAST.isoformat()
    assert ("POST", "/admin/recovery/code") not in operator.kratos.requests
    assert not any(
        row.details["phase"] == GatewayAuditPhase.PRE_REQUEST_FAILED
        for row in await operator.rows(ActivityLog)
        if row.resource_id == code.id
    )
    if stale_case == "replaced_attempt":
        assert current.status == GatewayIntentStatus.IN_FLIGHT
        assert current.attempt_id == replaced_attempt_id
    else:
        assert current.status == GatewayIntentStatus.UNCERTAIN
    if stale_case == "changed_revision":
        assert (await operator.subject()).revision == code.expected_subject_revision + 1


async def test_pre_request_failure_audit_rollback_preserves_committed_claim(
    operator: Operator, database_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    await operator.invite()
    code = await operator.intent(GatewayIntentStep.ISSUE_RECOVERY_CODE, GatewayIntentStatus.COMPLETED)
    code_id = code.id
    assert code_id is not None
    await operator.change(
        GatewayRemoteIntent,
        code_id,
        status=GatewayIntentStatus.PENDING,
        reconciliation_metadata={gateway_provisioning.CODE_REDEEMABLE_UNTIL: PAST.isoformat()},
    )
    operator.kratos.requests.clear()
    snapshots: list[tuple[UUID | None, int, datetime | None, str]] = []
    login = operator.logins.logins[0]

    async def fail_after_claim(*_args: object) -> kratos_admin.KratosIdentityEvidence:
        current = await operator.one(GatewayRemoteIntent, id=code.id)
        assert current.status == GatewayIntentStatus.IN_FLIGHT
        claim_expires_at = current.claim_expires_at
        assert claim_expires_at is not None
        assert claim_expires_at > datetime.now(UTC)
        bound = str(current.reconciliation_metadata[gateway_provisioning.CODE_REDEEMABLE_UNTIL])
        snapshots.append((current.attempt_id, current.attempt_number, claim_expires_at, bound))
        _set_audit_insert(database_url, login, allowed=False)
        raise kratos_admin.KratosAuthorityUnavailableError(IDENTITY_LOOKUP_FAILURE)

    operator.monkeypatch.setattr(kratos_admin, "get_identity_evidence", fail_after_claim)
    try:
        with pytest.raises(ProgrammingError, match="activity_log"):
            await gateway_provisioning.dispatch_intent(operator.logins.operator_a, settings, code_id)
    finally:
        _set_audit_insert(database_url, login, allowed=True)

    current = await operator.one(GatewayRemoteIntent, id=code.id)
    assert len(snapshots) == 1
    assert (current.attempt_id, current.attempt_number, current.claim_expires_at) == snapshots[0][:3]
    assert current.status == GatewayIntentStatus.IN_FLIGHT
    assert current.reconciliation_metadata[gateway_provisioning.CODE_REDEEMABLE_UNTIL] == snapshots[0][3]
    claim_audits = [
        row.details
        for row in await operator.rows(ActivityLog)
        if row.resource_id == code.id and row.details["phase"] == GatewayAuditPhase.ATTEMPT_CLAIMED
    ]
    assert any(event["attempt_id"] == str(current.attempt_id) for event in claim_audits)
    assert not any(
        row.details["phase"] == GatewayAuditPhase.PRE_REQUEST_FAILED
        for row in await operator.rows(ActivityLog)
        if row.resource_id == code.id
    )
    assert ("POST", "/admin/recovery/code") not in operator.kratos.requests
    assert not any(
        record.msg == "gateway_remote_intent_unresolved" and getattr(record, "intent_id", None) == str(code.id)
        for record in caplog.records
    )


async def test_reinvite_is_only_for_pending_invitations(operator: Operator) -> None:
    subject_id = await operator.activated()

    assert "pending invitation with a bound identity" in await operator.refused("reinvite", subject_id)


async def test_unanswered_code_request_is_retired_only_after_the_code_expires(operator: Operator) -> None:
    restore = operator.disrupt("POST", "/recovery/code", applied=True)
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

    assert error.splitlines()[-1] == "authenticated operator identity rejected: identity_not_authorized"
    assert await operator.rows(GatewaySubject) == []
    assert await operator.rows(ActivityLog) == []
    assert operator.kratos.requests == []


async def test_failed_identity_query_rejects_the_operator(operator: Operator) -> None:
    url = operator.logins.operator_a.kw["bind"].url.set(password="wrong-password-canary")
    operator.monkeypatch.setenv("GATEWAY_OPERATOR_DATABASE_URL", url.render_as_string(hide_password=False))

    error = await operator.refused("enroll", "api")

    assert error.splitlines()[-1] == "authenticated operator identity rejected: identity_query_failed"
    assert "wrong-password-canary" not in error
    assert await operator.rows(GatewayService) == []


async def test_unexpected_failures_do_not_leak_their_detail(operator: Operator) -> None:
    operator.monkeypatch.setenv("GATEWAY_OPERATOR_DATABASE_URL", "connection-detail-canary")

    error = await operator.refused("enroll", "api")

    assert error.splitlines()[-1] == "gateway operator operation failed"
    assert "connection-detail-canary" not in error


@pytest.mark.parametrize("table", ["platform_operator", "identity_claim"])
async def test_gateway_login_cannot_read_or_write_private_operator_tables(operator: Operator, table: str) -> None:
    relation = f"public.{table}"
    async with operator.logins.operator_a() as session:
        privileges = (
            await session.execute(
                text(
                    "SELECT "
                    "has_table_privilege(current_user, :relation, 'SELECT'), "
                    "has_table_privilege(current_user, :relation, 'INSERT'), "
                    "has_table_privilege(current_user, :relation, 'UPDATE'), "
                    "has_table_privilege(current_user, :relation, 'DELETE'), "
                    "COALESCE((SELECT bool_or(has_column_privilege(current_user, :relation, "
                    "column_info.attname, 'SELECT')) "
                    "FROM pg_catalog.pg_attribute AS column_info "
                    "WHERE column_info.attrelid = pg_catalog.to_regclass(:relation) "
                    "AND column_info.attnum > 0 AND NOT column_info.attisdropped), false), "
                    "COALESCE((SELECT bool_or(has_column_privilege(current_user, :relation, "
                    "column_info.attname, 'INSERT')) "
                    "FROM pg_catalog.pg_attribute AS column_info "
                    "WHERE column_info.attrelid = pg_catalog.to_regclass(:relation) "
                    "AND column_info.attnum > 0 AND NOT column_info.attisdropped), false), "
                    "COALESCE((SELECT bool_or(has_column_privilege(current_user, :relation, "
                    "column_info.attname, 'UPDATE')) "
                    "FROM pg_catalog.pg_attribute AS column_info "
                    "WHERE column_info.attrelid = pg_catalog.to_regclass(:relation) "
                    "AND column_info.attnum > 0 AND NOT column_info.attisdropped), false)"
                ),
                {"relation": relation},
            )
        ).one()
    assert tuple(privileges) == (False, False, False, False, False, False, False)

    statements = (
        f"SELECT * FROM {table}",
        f"INSERT INTO {table} DEFAULT VALUES",
        f"UPDATE {table} SET updated_at = CURRENT_TIMESTAMP",
        f"DELETE FROM {table}",
    )
    for statement in statements:
        async with operator.logins.operator_a() as session:
            with pytest.raises(ProgrammingError) as denied:
                await session.execute(text(statement))
        assert getattr(denied.value.orig, "sqlstate", None) == "42501"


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
