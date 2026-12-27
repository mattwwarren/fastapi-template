"""Operator commands against every subject state and remote step outcome.

The invariant: the gateway never admits an account while a session revocation
or an identity disable that a command required is still outstanding, and every
account can be brought back by operator commands alone.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from itertools import product
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlmodel import col

from fastapi_template.core.config import Settings
from fastapi_template.models.gateway_policy import (
    GatewayIntentStatus,
    GatewayIntentStep,
    GatewayRemoteIntent,
    GatewaySubjectState,
)
from fastapi_template.services import kratos_admin
from fastapi_template.services.gateway_provisioning import GatewayOperationRejectedError
from fastapi_template.services.kratos_admin import KratosAuthorityUnavailableError
from fastapi_template.tests.integration.test_gateway_lifecycle import Operator, configuration, operator

__all__ = ["configuration", "operator"]

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

REFUSALS = (GatewayOperationRejectedError, KratosAuthorityUnavailableError)
STEP_CALLS = {
    GatewayIntentStep.SET_IDENTITY_STATE: "set_identity_state",
    GatewayIntentStep.REVOKE_SESSIONS: "revoke_identity_sessions",
    GatewayIntentStep.ISSUE_RECOVERY_CODE: "issue_recovery_code",
}


class ProcessDiedError(BaseException):
    """The operator job stopped before it could record the answer."""


@dataclass(frozen=True)
class Fault:
    """What happens to the one remote call under test."""

    applied: bool  # Kratos performs the change
    ending: str  # "answer", "error" or "death"
    delayed: bool = False  # the next command runs before the answer arrives


OUTCOMES = {
    "succeeded": Fault(applied=True, ending="answer"),
    "failed": Fault(applied=False, ending="error"),
    "uncertain": Fault(applied=True, ending="error"),
    "claim_expired_unsent": Fault(applied=False, ending="death"),
    "claim_expired_sent": Fault(applied=True, ending="death"),
    "late_success": Fault(applied=True, ending="answer", delayed=True),
    "late_failure": Fault(applied=False, ending="error", delayed=True),
}

# (command, the step the outcome applies to, whether an earlier revocation is already outstanding)
DISRUPTIONS = {
    "deactivate-state": ("deactivate", GatewayIntentStep.SET_IDENTITY_STATE, False),
    "deactivate-revoke": ("deactivate", GatewayIntentStep.REVOKE_SESSIONS, False),
    "recover-revoke": ("recover", GatewayIntentStep.REVOKE_SESSIONS, False),
    "recover-code": ("recover", GatewayIntentStep.ISSUE_RECOVERY_CODE, False),
    "reactivate-revoke": ("reactivate", GatewayIntentStep.REVOKE_SESSIONS, True),
    "reactivate-state": ("reactivate", GatewayIntentStep.SET_IDENTITY_STATE, True),
}

NEXT_COMMANDS = ("reactivate", "deactivate", "recover", "grant-role", "revoke-restore")


@dataclass(frozen=True)
class Case:
    """One row of the table: a disrupted command, its outcome and what runs next."""

    disruption: str
    outcome: str
    next_command: str
    # Someone holding the old password signs in while recovery keeps access denied.
    signs_in: bool = False


CASES = [Case(*row) for row in product(DISRUPTIONS, OUTCOMES, NEXT_COMMANDS)]
CASES += [replace(case, signs_in=True) for case in CASES if case.disruption.startswith("recover-")]


def _case_id(case: Case) -> str:
    suffix = "-signs-in" if case.signs_in else ""
    return f"{case.disruption}-{case.outcome}-{case.next_command}{suffix}"


async def _attempt(operator: Operator, *argv: object) -> bool:
    """Run one command; a refusal is a legitimate answer."""
    try:
        await operator.run(*argv)
    except REFUSALS:
        return False
    return True


async def _next_command(operator: Operator, command: str, subject_id: str) -> None:
    if command == "grant-role":
        await _attempt(operator, "grant-role", subject_id, "auditor")
    elif command == "revoke-restore":
        await _attempt(operator, "revoke", "api", subject_id)
        await _attempt(operator, "restore", "api", subject_id)
    else:
        await _attempt(operator, command, subject_id)


async def _assert_invariant(operator: Operator, configuration: Settings, subject_id: str) -> None:
    """Admission implies the old session is gone and no state change can still land."""
    if await operator.admitted(subject_id, configuration) != "allowed":
        return
    identity_id = str((await operator.subject(subject_id)).kratos_identity_id)
    assert identity_id not in operator.transport.live_sessions, "admitted with a session that had to be revoked"
    open_statuses = {GatewayIntentStatus.IN_FLIGHT, GatewayIntentStatus.UNCERTAIN}
    landing = [
        intent.id
        for intent in await operator.intents(subject_id)
        if intent.step == GatewayIntentStep.SET_IDENTITY_STATE and intent.status in open_statuses
    ]
    assert not landing, "admitted while an identity state change is unresolved"


async def _expire_claims(operator: Operator, subject_id: str) -> None:
    async with operator.maker() as session, session.begin():
        intents = await session.scalars(
            select(GatewayRemoteIntent).where(
                col(GatewayRemoteIntent.subject_id) == UUID(subject_id),
                col(GatewayRemoteIntent.status) == GatewayIntentStatus.IN_FLIGHT,
            )
        )
        for intent in intents:
            intent.claim_expires_at = datetime.now(UTC) - timedelta(seconds=1)


async def _settle(operator: Operator, configuration: Settings, subject_id: str) -> None:
    """Do what the runbook says until nothing is listed and the account is admitted."""
    operator.transport.fail_session_revocation = False
    for _round in range(6):
        await _expire_claims(operator, subject_id)
        await operator.expire_codes(subject_id)
        listed = await operator.run("reconcile")
        for intent_id in [key for key in listed if key != "status"]:
            if not await _attempt(operator, "reconcile", intent_id):
                await _attempt(operator, "retry", intent_id)
            await _assert_invariant(operator, configuration, subject_id)
        if await operator.admitted(subject_id, configuration) != "allowed":
            await _attempt(operator, "reactivate", subject_id)
            await _assert_invariant(operator, configuration, subject_id)
    assert await operator.admitted(subject_id, configuration) == "allowed", "the account cannot be recovered"
    assert await operator.run("reconcile") == {"status": "listed"}, "an intent can never be retired"


def _inject(
    monkeypatch: pytest.MonkeyPatch,
    step: GatewayIntentStep,
    fault: Fault,
    meanwhile: Callable[[], Awaitable[None]],
) -> None:
    """Apply one outcome to the next call of this step only."""
    name = STEP_CALLS[step]
    real = getattr(kratos_admin, name)

    async def faulty(*args: object) -> object:
        monkeypatch.setattr(kratos_admin, name, real)
        if fault.delayed:
            await meanwhile()
        result = await real(*args) if fault.applied else None
        if fault.ending == "death":
            raise ProcessDiedError
        if fault.ending == "error":
            message = "synthetic lost or failed answer"
            raise KratosAuthorityUnavailableError(message)
        return result

    monkeypatch.setattr(kratos_admin, name, faulty)


@pytest.mark.parametrize("case", CASES, ids=_case_id)
async def test_access_stays_closed_and_recoverable(
    operator: Operator,
    configuration: Settings,
    monkeypatch: pytest.MonkeyPatch,
    case: Case,
) -> None:
    command, step, outstanding = DISRUPTIONS[case.disruption]
    fault = OUTCOMES[case.outcome]
    subject_id = await operator.active_subject()
    identity_id = str((await operator.subject(subject_id)).kratos_identity_id)
    await operator.expire_codes(subject_id)
    # A session opened before anything was disabled, for example by an attacker.
    operator.transport.live_sessions.add(identity_id)
    if outstanding:
        operator.transport.fail_session_revocation = True
        await _attempt(operator, "deactivate", subject_id)
        operator.transport.fail_session_revocation = False

    async def meanwhile() -> None:
        await _next_command(operator, case.next_command, subject_id)
        await _assert_invariant(operator, configuration, subject_id)

    _inject(monkeypatch, step, fault, meanwhile)
    try:
        await _attempt(operator, command, subject_id)
    except ProcessDiedError:
        await _expire_claims(operator, subject_id)
    await _assert_invariant(operator, configuration, subject_id)

    # Once reactivated the account accepts sign-ins again, so only these must die.
    if case.signs_in and (await operator.subject(subject_id)).state == GatewaySubjectState.DISABLED:
        operator.transport.live_sessions.add(identity_id)

    if not fault.delayed:
        await meanwhile()

    await _settle(operator, configuration, subject_id)


ACCEPTED = "accepted"
REFUSED = "refused"
STATES = ("pending-unbound", "pending-bound", "active", "deactivated", "recovering")
# Every subject command against every subject state, in the order of STATES.
COMMANDS: dict[str, tuple[str, str, str, str, str]] = {
    "activate": (REFUSED, ACCEPTED, REFUSED, REFUSED, REFUSED),
    "cancel": (ACCEPTED, REFUSED, REFUSED, REFUSED, REFUSED),
    "deactivate": (REFUSED, REFUSED, ACCEPTED, ACCEPTED, ACCEPTED),
    "reactivate": (REFUSED, REFUSED, ACCEPTED, ACCEPTED, ACCEPTED),
    "recover": (REFUSED, REFUSED, ACCEPTED, ACCEPTED, ACCEPTED),
    "reinvite": (REFUSED, ACCEPTED, REFUSED, REFUSED, REFUSED),
    "grant-role": (ACCEPTED, ACCEPTED, ACCEPTED, ACCEPTED, ACCEPTED),
    "remove-role": (ACCEPTED, ACCEPTED, ACCEPTED, ACCEPTED, ACCEPTED),
    "revoke": (ACCEPTED, ACCEPTED, ACCEPTED, ACCEPTED, ACCEPTED),
    "restore": (REFUSED, REFUSED, REFUSED, REFUSED, REFUSED),
    "map-user": (REFUSED, ACCEPTED, ACCEPTED, ACCEPTED, ACCEPTED),
}


async def _subject_in(operator: Operator, state: str) -> str:
    await operator.run("enroll", "api")
    email = f"{uuid4().hex}@example.com"
    if state == "pending-unbound":
        # Kratos already holds the address, so creation stays unresolved.
        operator.transport.add_identity(uuid4(), email)
        await _attempt(operator, "invite", email)
        async with operator.maker() as session:
            intent = await session.scalar(select(GatewayRemoteIntent))
        assert intent is not None
        return str(intent.subject_id)
    invited = await operator.run("invite", email)
    subject_id = invited["subject_id"]
    await operator.expire_codes(subject_id)
    operator.transport.complete_enrollment(UUID(invited["identity_id"]))
    if state != "pending-bound":
        await operator.run("activate", subject_id)
    if state == "deactivated":
        await operator.run("deactivate", subject_id)
    if state == "recovering":
        await operator.run("recover", subject_id)
        await operator.expire_codes(subject_id)
    return subject_id


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("command", list(COMMANDS))
async def test_each_command_in_each_state(
    operator: Operator, configuration: Settings, command: str, state: str
) -> None:
    subject_id = await _subject_in(operator, state)
    before = (await operator.subject(subject_id)).state
    argv: tuple[object, ...] = (command, subject_id)
    if command in {"grant-role", "remove-role"}:
        argv = (command, subject_id, "auditor")
    if command in {"revoke", "restore"}:
        argv = (command, "api", subject_id)

    accepted = await _attempt(operator, *argv)

    assert (ACCEPTED if accepted else REFUSED) == COMMANDS[command][STATES.index(state)]
    if command == "cancel" and accepted:
        return
    admitted = await operator.admitted(subject_id, configuration) if state != "pending-unbound" else "unbound"
    if before != GatewaySubjectState.ACTIVE and command not in {"activate", "reactivate"}:
        assert admitted != "allowed"
