"""Authenticated, audited operator mutations for gateway policy."""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy import and_, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import col

from fastapi_template.core.config import Settings
from fastapi_template.models.activity_log import ActivityAction, ActivityLog
from fastapi_template.models.gateway_policy import (
    DEFAULT_GATEWAY_ROLE,
    ID_LIST_SEPARATOR,
    ROLE_PATTERN,
    SERVICE_SLUG_PATTERN,
    GatewayAuditOperation,
    GatewayAuditPhase,
    GatewayDeny,
    GatewayField,
    GatewayIntentOperation,
    GatewayIntentStatus,
    GatewayIntentStep,
    GatewayOutcome,
    GatewayRemoteIntent,
    GatewayRemoteState,
    GatewayResourceType,
    GatewayService,
    GatewaySubject,
    GatewaySubjectState,
    GatewaySyncStatus,
)
from fastapi_template.models.user import User
from fastapi_template.services import kratos_admin
from fastapi_template.services.kratos_admin import (
    CODE_CREDENTIAL,
    LOGIN_CREDENTIAL,
    RECOVERY_CODE_LIFETIME,
    KratosIdentityEvidence,
)
from fastapi_template.services.platform_operator import (
    IDENTITY_UNAVAILABLE_MESSAGE,
    is_external_identity_claim_conflict,
)

LOGGER = logging.getLogger(__name__)
OPERATOR_LOGIN_PATTERN = re.compile(r"^gateway_op_([0-9a-f]{32})$")
OPERATOR_GROUP = "gateway_policy_operators"
REMOTE_CLAIM_SECONDS = 60
INVITATION_LIFETIME = timedelta(hours=24)


async def _flush_identity_mapping(session: AsyncSession) -> None:
    """Translate only the named cross-domain identity claim conflict."""
    try:
        await session.flush()
    except IntegrityError as error:
        if is_external_identity_claim_conflict(error):
            raise GatewayOperationRejected(IDENTITY_UNAVAILABLE_MESSAGE) from None
        raise


# Added to a code's lifetime for the claim window and clock skew between hosts.
RECOVERY_CODE_MARGIN = timedelta(seconds=REMOTE_CLAIM_SECONDS)
CODE_REDEEMABLE_UNTIL = "code_redeemable_until"
MIN_REFERENCE_KEY_LENGTH = 32
IDENTITY_REJECTED_EVENT = "gateway_operator_identity_rejected"
OPERATION_COMPLETED_EVENT = "gateway_operator_operation_completed"
IDENTITY_REJECTED_MESSAGE = "authenticated operator identity rejected"
IDENTITY_NOT_BOUND_MESSAGE = "gateway identity is not bound"
SERVICE_NOT_ENROLLED_MESSAGE = "gateway service is not enrolled"
INCOMPLETE_IDENTITY_MESSAGE = "identity must be active, verified and password-enabled"
INTENT_NOT_FOUND_MESSAGE = "gateway intent not found"
INTENT_DISAPPEARED_MESSAGE = "gateway intent or subject disappeared"
INTENT_CHANGED_MESSAGE = "gateway intent changed during reconciliation"
REQUIRED_ROLE_LABEL = "required role"
UNRESOLVED_STATUSES = (GatewayIntentStatus.PENDING, GatewayIntentStatus.IN_FLIGHT, GatewayIntentStatus.UNCERTAIN)


class OperatorIdentityRejectedError(RuntimeError):
    """The current authenticated database principal cannot mutate policy."""

    def __init__(self, reason: GatewayOutcome) -> None:
        self.reason = reason.value
        super().__init__(IDENTITY_REJECTED_MESSAGE)


class GatewayOperationRejectedError(RuntimeError):
    """An operator operation conflicts with current policy state."""


class GatewayIntentBusyError(GatewayOperationRejectedError):
    """Another remote attempt still owns an unexpired claim."""


class _RecoveryCodeNotRequestedError(Exception):
    """Recovery identity evidence failed before any code request was sent."""


OperatorIdentityRejected = OperatorIdentityRejectedError
GatewayOperationRejected = GatewayOperationRejectedError
GatewayIntentBusy = GatewayIntentBusyError


@dataclass(frozen=True)
class AuditEvent:
    """One mandatory audit event mapped to the shared activity vocabulary."""

    action: ActivityAction
    resource_type: GatewayResourceType
    record_id: UUID
    operator_id: str
    operation: str
    phase: str
    outcome: str
    initiated_by: str | None = None
    service_id: str | None = None
    # The gateway subject's internal ID. Deny and intent rows are cascade-deleted by
    # cancel, so their audit rows must name the subject themselves.
    subject_id: UUID | None = None
    attempt_id: UUID | None = None
    attempt_number: int | None = None
    expected_revision: int | None = None
    intended_state: str | None = None
    # Keyed hash of an external identity that no row will name after this operation.
    identity_reference: str | None = None
    # What changed: roles, required roles, user IDs. Never an email address.
    changes: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class RemoteIntentSpec:
    """Durable remote operation parameters for one locked subject revision."""

    operator_id: str
    operation: str
    step: str
    intended_remote_state: str
    identity_binding: UUID | None = None
    initiated_by: str | None = None


@dataclass(frozen=True)
class RemoteAttempt:
    """Committed claim data needed after the transaction releases its locks."""

    intent_id: UUID
    subject_id: UUID
    attempt_id: UUID
    attempt_number: int
    initiated_by: str
    step: str
    intended_remote_state: str
    identity_binding: UUID | None
    email: str


@dataclass(frozen=True)
class LateResult:
    """What is known about an answer that arrived after its claim or policy moved on."""

    current_claim: bool
    created_identity: UUID | None


async def resolve_operator_id(session: AsyncSession) -> str:
    """Derive and validate the actor from PostgreSQL's authenticated session."""
    try:
        result = await session.execute(
            text(
                """
                SELECT session_user::text, current_user::text, system_user,
                       role.rolcanlogin, role.rolsuper, role.rolcreatedb,
                       role.rolcreaterole, role.rolreplication, role.rolbypassrls,
                       EXISTS (
                           SELECT 1
                           FROM pg_catalog.pg_auth_members membership
                           JOIN pg_catalog.pg_roles operator_group ON operator_group.oid = membership.roleid
                           WHERE membership.member = role.oid
                             AND operator_group.rolname = :operator_group
                             AND membership.admin_option = false
                       ) AS direct_member
                FROM pg_catalog.pg_roles role
                WHERE role.rolname = session_user
                """
            ),
            {"operator_group": OPERATOR_GROUP},
        )
        row = result.one_or_none()
    except Exception as error:
        LOGGER.warning(IDENTITY_REJECTED_EVENT, extra={GatewayField.REASON: GatewayOutcome.IDENTITY_QUERY_FAILED})
        raise OperatorIdentityRejected(GatewayOutcome.IDENTITY_QUERY_FAILED) from error

    if row is None:
        LOGGER.warning(IDENTITY_REJECTED_EVENT, extra={GatewayField.REASON: GatewayOutcome.IDENTITY_MISSING})
        raise OperatorIdentityRejected(GatewayOutcome.IDENTITY_MISSING)
    (
        login,
        current_user,
        system_user,
        can_login,
        superuser,
        create_db,
        create_role,
        replication,
        bypass_rls,
        member,
    ) = row
    match = OPERATOR_LOGIN_PATTERN.fullmatch(login)
    expected_evidence = f"scram-sha-256:{login}"
    if (
        match is None
        or current_user != login
        or system_user != expected_evidence
        or not can_login
        or superuser
        or create_db
        or create_role
        or replication
        or bypass_rls
        or not member
    ):
        LOGGER.warning(IDENTITY_REJECTED_EVENT, extra={GatewayField.REASON: GatewayOutcome.IDENTITY_NOT_AUTHORIZED})
        raise OperatorIdentityRejected(GatewayOutcome.IDENTITY_NOT_AUTHORIZED)
    if UUID(match.group(1)).int == 0:
        LOGGER.warning(IDENTITY_REJECTED_EVENT, extra={GatewayField.REASON: GatewayOutcome.IDENTITY_NOT_AUTHORIZED})
        raise OperatorIdentityRejected(GatewayOutcome.IDENTITY_NOT_AUTHORIZED)
    return match.group(1)


def _validated_slug(value: str, label: str, pattern: re.Pattern[str]) -> str:
    if not pattern.fullmatch(value):
        msg = f"{label} must be a lowercase literal slug"
        raise GatewayOperationRejected(msg)
    return value


def _audit(session: AsyncSession, event: AuditEvent) -> None:
    details: dict[str, object] = {
        GatewayField.OPERATOR_ID: event.operator_id,
        GatewayField.INITIATED_BY: event.initiated_by if event.initiated_by is not None else event.operator_id,
        GatewayField.OPERATION: event.operation,
        GatewayField.PHASE: event.phase,
        GatewayField.RECORD_ID: str(event.record_id),
        GatewayField.OUTCOME: event.outcome,
    }
    if event.resource_type == GatewayResourceType.REMOTE_INTENT:
        details[GatewayField.INTENT_ID] = str(event.record_id)
    if event.subject_id is not None:
        details[GatewayField.SUBJECT_ID] = str(event.subject_id)
    if event.identity_reference is not None:
        details[GatewayField.IDENTITY_REFERENCE] = event.identity_reference
    if event.service_id is not None:
        details[GatewayField.SERVICE_ID] = event.service_id
    if event.attempt_id is not None:
        details[GatewayField.ATTEMPT_ID] = str(event.attempt_id)
    if event.attempt_number is not None:
        details[GatewayField.ATTEMPT_NUMBER] = event.attempt_number
    if event.expected_revision is not None:
        details[GatewayField.EXPECTED_REVISION] = event.expected_revision
    if event.intended_state is not None:
        details[GatewayField.INTENDED_STATE] = event.intended_state
    details.update(event.changes)
    session.add(
        ActivityLog(
            action=event.action,
            resource_type=event.resource_type,
            resource_id=event.record_id,
            details=details,
        )
    )


async def _locked_subject(session: AsyncSession, subject_id: UUID) -> GatewaySubject:
    subject = await session.scalar(
        select(GatewaySubject).where(col(GatewaySubject.id) == subject_id).with_for_update()
    )
    if subject is None:
        msg = "gateway subject not found"
        raise GatewayOperationRejected(msg)
    return subject


async def _locked_intent_and_subject(
    session: AsyncSession,
    intent_id: UUID,
) -> tuple[GatewayRemoteIntent, GatewaySubject] | None:
    """Lock a subject before its intent, matching every mutation lock order."""
    subject_id = await session.scalar(
        select(col(GatewayRemoteIntent.subject_id)).where(col(GatewayRemoteIntent.id) == intent_id)
    )
    if subject_id is None:
        return None
    subject = await _locked_subject(session, subject_id)
    intent = await session.scalar(
        select(GatewayRemoteIntent).where(col(GatewayRemoteIntent.id) == intent_id).with_for_update()
    )
    if intent is None or intent.subject_id != subject.id:
        return None
    return intent, subject


def _record_id(record: GatewaySubject | GatewayService | GatewayDeny | GatewayRemoteIntent) -> UUID:
    if record.id is None:
        msg = "record id missing after flush"
        raise RuntimeError(msg)
    return record.id


def _step_rank(step: str, intended_remote_state: str) -> int:
    """Dispatch order: disable, then revoke sessions, and only then restore access."""
    if step == GatewayIntentStep.SET_IDENTITY_STATE:
        return 2 if intended_remote_state == GatewayRemoteState.ACTIVE else 0
    ranks: dict[str, int] = {GatewayIntentStep.CREATE_IDENTITY: 0, GatewayIntentStep.REVOKE_SESSIONS: 1}
    return ranks.get(step, 3)


def _intent_rank(intent: GatewayRemoteIntent) -> int:
    return _step_rank(intent.step, intent.intended_remote_state)


def _log_unresolved(intent_id: UUID, reason: str) -> None:
    LOGGER.warning(
        "gateway_remote_intent_unresolved", extra={GatewayField.REASON: reason, GatewayField.INTENT_ID: str(intent_id)}
    )


def _log_completed(intent_id: UUID, step: str) -> None:
    """Call only after the completion has committed."""
    LOGGER.info(
        OPERATION_COMPLETED_EVENT, extra={GatewayField.INTENT_ID: str(intent_id), GatewayField.OPERATION: step}
    )


def _log_superseded(intent_id: UUID, reason: str) -> None:
    LOGGER.warning(
        "gateway_remote_intent_superseded", extra={GatewayField.REASON: reason, GatewayField.INTENT_ID: str(intent_id)}
    )


async def _supersede_pending_intents(session: AsyncSession, subject: GatewaySubject, operator_id: str) -> None:
    intents = (
        await session.scalars(
            select(GatewayRemoteIntent)
            .where(
                col(GatewayRemoteIntent.subject_id) == subject.id,
                col(GatewayRemoteIntent.expected_subject_revision) != subject.revision,
                col(GatewayRemoteIntent.status) == GatewayIntentStatus.PENDING,
            )
            .with_for_update()
        )
    ).all()
    for intent in intents:
        intent.status = GatewayIntentStatus.SUPERSEDED
        intent.safe_outcome = GatewayOutcome.SUBJECT_REVISION_CHANGED
        await session.flush()
        _audit(
            session,
            AuditEvent(
                action=ActivityAction.UPDATE,
                resource_type=GatewayResourceType.REMOTE_INTENT,
                record_id=_record_id(intent),
                subject_id=intent.subject_id,
                operator_id=operator_id,
                initiated_by=intent.initiated_by,
                operation=intent.operation,
                phase=GatewayAuditPhase.SUPERSEDED,
                outcome=GatewayOutcome.SUBJECT_REVISION_CHANGED,
                attempt_id=intent.attempt_id,
                attempt_number=intent.attempt_number,
                expected_revision=intent.expected_subject_revision,
                intended_state=intent.intended_remote_state,
            ),
        )
        _log_superseded(_record_id(intent), GatewayOutcome.SUBJECT_REVISION_CHANGED)


async def _advance_subject_revision_preserving_work(
    session: AsyncSession,
    subject: GatewaySubject,
    operator_id: str,
) -> None:
    """Advance policy and carry forward safe remote work at its new revision."""
    active_intents = list(
        (
            await session.scalars(
                select(GatewayRemoteIntent)
                .where(
                    col(GatewayRemoteIntent.subject_id) == subject.id,
                    col(GatewayRemoteIntent.expected_subject_revision) == subject.revision,
                    col(GatewayRemoteIntent.status).in_(
                        [
                            GatewayIntentStatus.PENDING,
                            GatewayIntentStatus.IN_FLIGHT,
                            GatewayIntentStatus.UNCERTAIN,
                        ]
                    ),
                )
                .with_for_update()
            )
        ).all()
    )
    # Choose before superseding, which rewrites the status of these same objects.
    carried = [
        intent
        for intent in active_intents
        if intent.status == GatewayIntentStatus.PENDING
        or intent.step in {GatewayIntentStep.SET_IDENTITY_STATE, GatewayIntentStep.REVOKE_SESSIONS}
    ]
    subject.revision += 1
    await _supersede_pending_intents(session, subject, operator_id)
    for intent in carried:
        await _new_intent(
            session,
            subject,
            RemoteIntentSpec(
                operator_id=operator_id,
                operation=intent.operation,
                step=intent.step,
                intended_remote_state=intent.intended_remote_state,
                identity_binding=intent.identity_binding,
                initiated_by=intent.initiated_by,
            ),
        )


async def _new_intent(
    session: AsyncSession,
    subject: GatewaySubject,
    spec: RemoteIntentSpec,
) -> GatewayRemoteIntent:
    intent = GatewayRemoteIntent(
        subject_id=_record_id(subject),
        operation=spec.operation,
        step=spec.step,
        expected_subject_revision=subject.revision,
        expected_local_state=subject.state,
        intended_remote_state=spec.intended_remote_state,
        identity_binding=spec.identity_binding,
        invitation_generation=subject.invitation_generation,
        invitation_expires_at=subject.invitation_expires_at if subject.state == GatewaySubjectState.PENDING else None,
        initiated_by=spec.initiated_by if spec.initiated_by is not None else spec.operator_id,
    )
    session.add(intent)
    await session.flush()
    _audit(
        session,
        AuditEvent(
            action=ActivityAction.CREATE,
            resource_type=GatewayResourceType.REMOTE_INTENT,
            record_id=_record_id(intent),
            subject_id=intent.subject_id,
            operator_id=spec.operator_id,
            initiated_by=intent.initiated_by,
            operation=spec.operation,
            phase=GatewayAuditPhase.INTENT_CREATED,
            outcome=GatewayOutcome.PENDING,
            expected_revision=subject.revision,
            intended_state=spec.intended_remote_state,
        ),
    )
    return intent


async def enroll_service(session: AsyncSession, service_id: str, required_role: str | None = None) -> GatewayService:
    """Create a service with its intended role. Never change an enrolled one.

    Running it again is a no-op unless it would change policy, which is refused:
    only ``restrict`` changes a required role.
    """
    service_id = _validated_slug(service_id, GatewayField.SERVICE, SERVICE_SLUG_PATTERN)
    if required_role is not None:
        required_role = _validated_slug(required_role, REQUIRED_ROLE_LABEL, ROLE_PATTERN)
    operator_id = await resolve_operator_id(session)
    service = await session.scalar(
        select(GatewayService).where(col(GatewayService.service_id) == service_id).with_for_update()
    )
    if service is not None:
        if not service.enabled:
            msg = "gateway service is disabled; enroll does not re-enable it"
            raise GatewayOperationRejected(msg)
        if required_role not in {None, service.required_role}:
            msg = f"gateway service is already enrolled with role {service.required_role}; use restrict to change it"
            raise GatewayOperationRejected(msg)
        return service
    service = GatewayService(service_id=service_id, required_role=required_role or DEFAULT_GATEWAY_ROLE, enabled=True)
    session.add(service)
    await session.flush()
    _audit(
        session,
        AuditEvent(
            action=ActivityAction.CREATE,
            resource_type=GatewayResourceType.SERVICE,
            record_id=_record_id(service),
            operator_id=operator_id,
            operation=GatewayAuditOperation.ENROLL_SERVICE,
            phase=GatewayAuditPhase.MUTATION,
            outcome=GatewayOutcome.ENROLLED,
            service_id=service_id,
            changes={GatewayField.PREVIOUS_REQUIRED_ROLE: None, GatewayField.REQUIRED_ROLE: service.required_role},
        ),
    )
    return service


async def restrict_service(session: AsyncSession, service_id: str, required_role: str) -> GatewayService:
    """Set required role without creating an interval of default access."""
    service_id = _validated_slug(service_id, GatewayField.SERVICE, SERVICE_SLUG_PATTERN)
    required_role = _validated_slug(required_role, REQUIRED_ROLE_LABEL, ROLE_PATTERN)
    operator_id = await resolve_operator_id(session)
    service = await session.scalar(
        select(GatewayService).where(col(GatewayService.service_id) == service_id).with_for_update()
    )
    if service is None:
        msg = SERVICE_NOT_ENROLLED_MESSAGE
        raise GatewayOperationRejected(msg)
    previous_role = service.required_role
    if previous_role != required_role:
        service.required_role = required_role
        service.revision += 1
        await session.flush()
        _audit(
            session,
            AuditEvent(
                action=ActivityAction.UPDATE,
                resource_type=GatewayResourceType.SERVICE,
                record_id=_record_id(service),
                operator_id=operator_id,
                operation=GatewayAuditOperation.RESTRICT_SERVICE,
                phase=GatewayAuditPhase.MUTATION,
                outcome=GatewayOutcome.RESTRICTED,
                service_id=service_id,
                changes={
                    GatewayField.PREVIOUS_REQUIRED_ROLE: previous_role,
                    GatewayField.REQUIRED_ROLE: required_role,
                },
            ),
        )
    return service


async def _refuse_during_one_time_step(session: AsyncSession, subject: GatewaySubject) -> None:
    """Refuse a policy revision while Kratos is answering a step that cannot be replayed.

    Advancing the revision would discard the new identity ID or recovery code.
    The caller holds the subject lock, which every claim takes too.
    """
    live_claim = await session.scalar(
        select(col(GatewayRemoteIntent.id))
        .where(
            col(GatewayRemoteIntent.subject_id) == subject.id,
            col(GatewayRemoteIntent.step).in_(
                [GatewayIntentStep.CREATE_IDENTITY, GatewayIntentStep.ISSUE_RECOVERY_CODE]
            ),
            col(GatewayRemoteIntent.status) == GatewayIntentStatus.IN_FLIGHT,
            col(GatewayRemoteIntent.claim_expires_at) > datetime.now(UTC),
        )
        .limit(1)
    )
    if live_claim is not None:
        msg = "an identity or recovery code request is still in flight; change roles after it answers"
        raise GatewayIntentBusy(msg)


async def update_subject_role(session: AsyncSession, subject_id: UUID, role: str, *, grant: bool) -> GatewaySubject:
    """Grant or remove one private gateway role without touching tenant roles."""
    role = _validated_slug(role, GatewayField.ROLE, ROLE_PATTERN)
    operator_id = await resolve_operator_id(session)
    subject = await _locked_subject(session, subject_id)
    roles = set(subject.roles)
    updated = roles | {role} if grant else roles - {role}
    if DEFAULT_GATEWAY_ROLE in roles and role == DEFAULT_GATEWAY_ROLE and not grant:
        msg = "default member role cannot be removed"
        raise GatewayOperationRejected(msg)
    if updated != roles:
        await _refuse_during_one_time_step(session, subject)
        subject.roles = sorted(updated)
        await _advance_subject_revision_preserving_work(session, subject, operator_id)
        _audit(
            session,
            AuditEvent(
                action=ActivityAction.UPDATE,
                resource_type=GatewayResourceType.SUBJECT,
                record_id=_record_id(subject),
                operator_id=operator_id,
                operation=GatewayAuditOperation.GRANT_ROLE if grant else GatewayAuditOperation.REMOVE_ROLE,
                phase=GatewayAuditPhase.MUTATION,
                outcome=GatewayOutcome.ROLE_UPDATED,
                changes={GatewayField.ROLE: role},
            ),
        )
    return subject


async def set_subject_service_deny(
    session: AsyncSession,
    subject_id: UUID,
    service_slug: str,
    *,
    denied: bool,
) -> GatewayDeny:
    """Set a retained service deny. Restore clears only this pair's deny.

    The pair revision records the change, so sockets of other services stay up.
    """
    service_slug = _validated_slug(service_slug, GatewayField.SERVICE, SERVICE_SLUG_PATTERN)
    operator_id = await resolve_operator_id(session)
    subject = await _locked_subject(session, subject_id)
    service = await session.scalar(select(GatewayService).where(col(GatewayService.service_id) == service_slug))
    if service is None:
        msg = SERVICE_NOT_ENROLLED_MESSAGE
        raise GatewayOperationRejected(msg)
    deny = await session.scalar(
        select(GatewayDeny)
        .where(col(GatewayDeny.subject_id) == subject.id, col(GatewayDeny.service_id) == service.id)
        .with_for_update()
    )
    action = ActivityAction.UPDATE
    if deny is None:
        if not denied:
            msg = "gateway service has no deny to restore"
            raise GatewayOperationRejected(msg)
        deny = GatewayDeny(subject_id=_record_id(subject), service_id=_record_id(service), denied=True)
        session.add(deny)
        action = ActivityAction.CREATE
        await session.flush()
    elif deny.denied != denied:
        deny.denied = denied
        deny.revision += 1
        await session.flush()
    else:
        return deny
    _audit(
        session,
        AuditEvent(
            action=action,
            resource_type=GatewayResourceType.DENY,
            record_id=_record_id(deny),
            subject_id=_record_id(subject),
            operator_id=operator_id,
            operation=GatewayAuditOperation.REVOKE if denied else GatewayAuditOperation.RESTORE,
            phase=GatewayAuditPhase.MUTATION,
            outcome=GatewayOutcome.DENIED if denied else GatewayOutcome.RESTORED,
            service_id=service_slug,
        ),
    )
    return deny


async def _lock_email(session: AsyncSession, email: str) -> None:
    """Serialize subject creation for one address until the transaction ends."""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:email, 0))"),
        {"email": email.casefold()},
    )


async def invite_subject(
    session: AsyncSession,
    email: str,
    *,
    roles: list[str] | None = None,
    expires_at: datetime | None = None,
) -> tuple[GatewaySubject, GatewayRemoteIntent]:
    """Persist a denied invitation and durable identity-creation intent."""
    operator_id = await resolve_operator_id(session)
    try:
        normalized_email = str(TypeAdapter(EmailStr).validate_python(email.strip()))
    except ValidationError as error:
        msg = "invitation email is invalid"
        raise GatewayOperationRejected(msg) from error
    if expires_at is not None and (expires_at.tzinfo is None or expires_at.utcoffset() is None):
        msg = "invitation expiry must be timezone-aware"
        raise GatewayOperationRejected(msg)
    expiration = expires_at.astimezone(UTC) if expires_at is not None else datetime.now(UTC) + INVITATION_LIFETIME
    if expiration <= datetime.now(UTC):
        msg = "invitation expiry must be a future UTC timestamp"
        raise GatewayOperationRejected(msg)
    normalized_roles = {DEFAULT_GATEWAY_ROLE}
    for role in roles or []:
        normalized_roles.add(_validated_slug(role, GatewayField.ROLE, ROLE_PATTERN))
    await _lock_email(session, normalized_email)
    existing = await session.scalar(
        select(col(GatewaySubject.id)).where(
            text("lower(invited_email) = lower(:email)").bindparams(email=normalized_email)
        )
    )
    if existing is not None:
        msg = f"an invitation or gateway subject already exists for this email: subject {existing}"
        raise GatewayOperationRejected(msg)
    subject = GatewaySubject(
        invited_email=normalized_email,
        state=GatewaySubjectState.PENDING,
        invitation_expires_at=expiration,
        roles=sorted(normalized_roles),
        remote_sync_status=GatewaySyncStatus.PENDING,
    )
    session.add(subject)
    await session.flush()
    _audit(
        session,
        AuditEvent(
            action=ActivityAction.CREATE,
            resource_type=GatewayResourceType.SUBJECT,
            record_id=_record_id(subject),
            operator_id=operator_id,
            operation=GatewayIntentOperation.INVITE,
            phase=GatewayAuditPhase.MUTATION,
            outcome=GatewayOutcome.PENDING,
            changes={GatewayField.ROLES: subject.roles},
        ),
    )
    intent = await _new_intent(
        session,
        subject,
        RemoteIntentSpec(
            operator_id=operator_id,
            operation=GatewayIntentOperation.INVITE,
            step=GatewayIntentStep.CREATE_IDENTITY,
            intended_remote_state=GatewayRemoteState.ACTIVE_UNVERIFIED,
        ),
    )
    return subject, intent


async def adopt_identity(
    session: AsyncSession,
    evidence: KratosIdentityEvidence,
    *,
    roles: list[str] | None = None,
) -> GatewaySubject:
    """Enroll one existing, operator-named identity as an active subject.

    ``evidence`` must come from a lookup by identity ID. Nothing is matched by
    email, and an identity or address that already has a subject is refused.
    """
    operator_id = await resolve_operator_id(session)
    if not evidence.active or not evidence.email_verified or not evidence.password_enrolled:
        msg = INCOMPLETE_IDENTITY_MESSAGE
        raise GatewayOperationRejected(msg)
    email = evidence.email.strip()
    normalized_roles = {DEFAULT_GATEWAY_ROLE}
    for role in roles or []:
        normalized_roles.add(_validated_slug(role, GatewayField.ROLE, ROLE_PATTERN))
    await _lock_email(session, email)
    existing = await session.scalar(
        select(col(GatewaySubject.id)).where(
            (col(GatewaySubject.kratos_identity_id) == evidence.identity_id)
            | (func.lower(col(GatewaySubject.invited_email)) == func.lower(email))
        )
    )
    if existing is not None:
        msg = "a gateway subject already exists for this identity or email"
        raise GatewayOperationRejected(msg)
    subject = GatewaySubject(
        kratos_identity_id=evidence.identity_id,
        invited_email=email,
        state=GatewaySubjectState.ACTIVE,
        invitation_expires_at=datetime.now(UTC),
        roles=sorted(normalized_roles),
        remote_sync_status=GatewaySyncStatus.RESOLVED,
    )
    session.add(subject)
    await session.flush()
    _audit(
        session,
        AuditEvent(
            action=ActivityAction.CREATE,
            resource_type=GatewayResourceType.SUBJECT,
            record_id=_record_id(subject),
            operator_id=operator_id,
            operation=GatewayAuditOperation.ADOPT,
            phase=GatewayAuditPhase.MUTATION,
            outcome=GatewayOutcome.ACTIVE,
            changes={GatewayField.ROLES: subject.roles},
        ),
    )
    return subject


async def _unresolved_creation(session: AsyncSession, subject_id: UUID) -> GatewaySubject:
    """Lock a pending invitation that never obtained an identity."""
    subject = await _locked_subject(session, subject_id)
    if subject.state != GatewaySubjectState.PENDING or subject.kratos_identity_id is not None:
        msg = "only a pending invitation without a bound identity can be cancelled"
        raise GatewayOperationRejected(msg)
    live_claim = await session.scalar(
        select(col(GatewayRemoteIntent.id)).where(
            col(GatewayRemoteIntent.subject_id) == subject.id,
            col(GatewayRemoteIntent.status) == GatewayIntentStatus.IN_FLIGHT,
            col(GatewayRemoteIntent.claim_expires_at) > datetime.now(UTC),
        )
    )
    if live_claim is not None:
        msg = "identity creation is still in flight; retry after its claim expires"
        raise GatewayIntentBusy(msg)
    return subject


async def authorize_orphan_deletion(
    session: AsyncSession,
    subject_id: UUID,
    evidence: KratosIdentityEvidence,
    *,
    reference_key: str | None,
) -> None:
    """Allow deleting only the never-enrolled leftover of this failed invitation."""
    operator_id = await resolve_operator_id(session)
    subject = await _unresolved_creation(session, subject_id)
    if evidence.email.strip().casefold() != subject.invited_email.strip().casefold():
        msg = "identity email does not match this invitation"
        raise GatewayOperationRejected(msg)
    if (
        evidence.password_enrolled
        or evidence.email_verified
        or evidence.credential_types - {LOGIN_CREDENTIAL, CODE_CREDENTIAL}
    ):
        msg = "identity has been enrolled and will not be deleted; adopt it instead"
        raise GatewayOperationRejected(msg)
    linked = await session.scalar(
        select(col(GatewaySubject.id)).where(col(GatewaySubject.kratos_identity_id) == evidence.identity_id)
    )
    mapped = await session.scalar(select(col(User.id)).where(col(User.kratos_identity_id) == evidence.identity_id))
    if linked is not None or mapped is not None:
        msg = "identity is linked to an account and will not be deleted"
        raise GatewayOperationRejected(msg)
    _audit(
        session,
        AuditEvent(
            action=ActivityAction.DELETE,
            resource_type=GatewayResourceType.SUBJECT,
            record_id=_record_id(subject),
            operator_id=operator_id,
            operation=GatewayAuditOperation.DELETE_ORPHAN_IDENTITY,
            phase=GatewayAuditPhase.REQUESTED,
            outcome=GatewayOutcome.PENDING,
            identity_reference=_keyed_reference(reference_key, str(evidence.identity_id)),
        ),
    )


async def require_recorded_orphan_deletion(
    session: AsyncSession,
    subject_id: UUID,
    identity_id: UUID,
    *,
    reference_key: str | None,
) -> None:
    """Allow finishing a cancel whose identity deletion already reached Kratos.

    The identity is gone, so only the audit row that authorized deleting exactly
    this identity for this invitation can vouch for it.
    """
    await resolve_operator_id(session)
    await _unresolved_creation(session, subject_id)
    recorded = await session.scalar(
        select(col(ActivityLog.id))
        .where(
            col(ActivityLog.resource_type) == GatewayResourceType.SUBJECT,
            col(ActivityLog.resource_id) == subject_id,
            col(ActivityLog.details)[GatewayField.OPERATION].as_string()
            == GatewayAuditOperation.DELETE_ORPHAN_IDENTITY,
            col(ActivityLog.details)[GatewayField.IDENTITY_REFERENCE].as_string()
            == _keyed_reference(reference_key, str(identity_id)),
        )
        .limit(1)
    )
    if recorded is None:
        msg = "identity was not found and no earlier deletion of it is recorded for this invitation"
        raise GatewayOperationRejected(msg)


def require_reference_key(reference_key: str | None) -> str:
    """Return a usable audit reference key or refuse."""
    if reference_key is None or len(reference_key) < MIN_REFERENCE_KEY_LENGTH:
        msg = f"cancel requires GATEWAY_AUDIT_REFERENCE_KEY of at least {MIN_REFERENCE_KEY_LENGTH} characters"
        raise GatewayOperationRejected(msg)
    return reference_key


def _keyed_reference(reference_key: str | None, value: str) -> str:
    """Keyed hash that lets a holder of the key match an address or identity to an audit row."""
    reference_key = require_reference_key(reference_key)
    return hmac.new(reference_key.encode(), value.strip().casefold().encode(), hashlib.sha256).hexdigest()


async def cancel_invitation(
    session: AsyncSession,
    subject_id: UUID,
    *,
    reference_key: str | None,
    deleted_identity_id: UUID | None = None,
) -> None:
    """Remove an unresolved invitation so its email can be used again."""
    operator_id = await resolve_operator_id(session)
    subject = await _unresolved_creation(session, subject_id)
    denied_services = await session.scalars(
        select(col(GatewayService.service_id))
        .join(GatewayDeny, col(GatewayDeny.service_id) == col(GatewayService.id))
        .where(col(GatewayDeny.subject_id) == subject.id, col(GatewayDeny.denied).is_(True))
        .order_by(col(GatewayService.service_id))
    )
    _audit(
        session,
        AuditEvent(
            action=ActivityAction.DELETE,
            resource_type=GatewayResourceType.SUBJECT,
            record_id=_record_id(subject),
            operator_id=operator_id,
            operation=GatewayAuditOperation.CANCEL,
            phase=GatewayAuditPhase.MUTATION,
            outcome=GatewayOutcome.CANCELLED,
            identity_reference=None
            if deleted_identity_id is None
            else _keyed_reference(reference_key, str(deleted_identity_id)),
            changes={
                GatewayField.REMOVED_ROLES: subject.roles,
                GatewayField.DENIED_SERVICES: list(denied_services),
                GatewayField.INVITATION_REFERENCE: _keyed_reference(reference_key, subject.invited_email),
            },
        ),
    )
    await session.delete(subject)


async def _current_state_work(
    session: AsyncSession, subject: GatewaySubject, target: GatewaySubjectState
) -> list[GatewayRemoteIntent]:
    """Remote work already recorded for this target at the current revision."""
    operation = (
        GatewayIntentOperation.DEACTIVATE
        if target == GatewaySubjectState.DISABLED
        else GatewayIntentOperation.REACTIVATE
    )
    intents = await session.scalars(
        select(GatewayRemoteIntent).where(
            col(GatewayRemoteIntent.subject_id) == subject.id,
            col(GatewayRemoteIntent.expected_subject_revision) == subject.revision,
            col(GatewayRemoteIntent.expected_local_state) == target,
            col(GatewayRemoteIntent.status) != GatewayIntentStatus.SUPERSEDED,
            col(GatewayRemoteIntent.operation).in_([operation, GatewayIntentOperation.CORRECT]),
        )
    )
    return sorted(intents, key=_intent_rank)


def _outstanding(intents: list[GatewayRemoteIntent]) -> list[GatewayRemoteIntent]:
    """Return undispatched work, or name every unfinished intent that needs reconcile."""
    unfinished = [intent for intent in intents if intent.status != GatewayIntentStatus.COMPLETED]
    if any(intent.status != GatewayIntentStatus.PENDING for intent in unfinished):
        listed = ", ".join(f"{intent.step}={intent.id}" for intent in unfinished)
        msg = f"earlier remote work is unresolved; reconcile or retry these intents in order: {listed}"
        raise GatewayOperationRejected(msg)
    return unfinished


async def _revocation_outstanding(session: AsyncSession, subject_id: UUID) -> bool:
    """Whether a required session revocation has not completed.

    Every command that disables or recovers an account records a revocation, so
    the newest one recorded is required, whatever became of its intent. Only a
    completed revocation at that revision or a later one satisfies it. Access is
    never restored while this is true.
    """
    revocations = (
        col(GatewayRemoteIntent.subject_id) == subject_id,
        col(GatewayRemoteIntent.step) == GatewayIntentStep.REVOKE_SESSIONS,
    )
    required = await session.scalar(
        select(func.max(col(GatewayRemoteIntent.expected_subject_revision))).where(*revocations)
    )
    if required is None:
        return False
    completed = await session.scalar(
        select(col(GatewayRemoteIntent.id))
        .where(
            *revocations,
            col(GatewayRemoteIntent.status) == GatewayIntentStatus.COMPLETED,
            col(GatewayRemoteIntent.expected_subject_revision) >= required,
        )
        .limit(1)
    )
    return completed is None


async def _queue_state_change(
    session: AsyncSession, subject: GatewaySubject, spec: RemoteIntentSpec, *, reenabling: bool = False
) -> list[GatewayRemoteIntent]:
    """Queue the identity state step with any session revocation it needs, in dispatch order.

    A disable always revokes, and so does re-enabling a disabled subject:
    recovery leaves the identity active, so someone may have signed in since
    its revocation completed. Any other restore revokes first when an earlier
    revocation has not completed, which this new step then satisfies.
    """
    steps = [spec]
    if (
        reenabling
        or spec.intended_remote_state == GatewayRemoteState.INACTIVE
        or await _revocation_outstanding(session, _record_id(subject))
    ):
        steps.append(
            replace(
                spec,
                step=GatewayIntentStep.REVOKE_SESSIONS,
                intended_remote_state=GatewayRemoteState.SESSIONS_REVOKED,
            )
        )
    steps.sort(key=lambda item: _step_rank(item.step, item.intended_remote_state))
    return [await _new_intent(session, subject, item) for item in steps]


async def _correct_divergence(
    session: AsyncSession,
    subject: GatewaySubject,
    stale: RemoteIntentSpec,
    observed: str,
) -> list[GatewayRemoteIntent]:
    """Queue a new attributed intent when a stale change left Kratos wrong.

    The authorized state is ACTIVE for an active subject and otherwise the
    newest recorded state decision. Pending subjects are never promoted.
    """
    if subject.state == GatewaySubjectState.ACTIVE:
        target: str | None = GatewayRemoteState.ACTIVE
    elif subject.state == GatewaySubjectState.DISABLED:
        target = await session.scalar(
            select(col(GatewayRemoteIntent.intended_remote_state))
            .where(
                col(GatewayRemoteIntent.subject_id) == subject.id,
                col(GatewayRemoteIntent.step) == GatewayIntentStep.SET_IDENTITY_STATE,
            )
            .order_by(col(GatewayRemoteIntent.expected_subject_revision).desc())
            .limit(1)
        )
    else:
        target = None
    if target is None or target == observed:
        return []
    subject.revision += 1
    subject.remote_sync_status = GatewaySyncStatus.PENDING
    await session.flush()
    await _supersede_pending_intents(session, subject, stale.operator_id)
    return await _queue_state_change(
        session,
        subject,
        replace(stale, operation=GatewayIntentOperation.CORRECT, intended_remote_state=target),
    )


async def transition_subject(
    session: AsyncSession,
    subject_id: UUID,
    *,
    target: GatewaySubjectState,
    verified_evidence: KratosIdentityEvidence | None = None,
) -> list[GatewayRemoteIntent]:
    """Set local lifecycle state first and queue revision-bound Kratos steps."""
    if target not in {GatewaySubjectState.ACTIVE, GatewaySubjectState.DISABLED}:
        msg = "gateway subject can only be activated or disabled"
        raise GatewayOperationRejected(msg)
    operator_id = await resolve_operator_id(session)
    subject = await _locked_subject(session, subject_id)
    if subject.kratos_identity_id is None:
        msg = IDENTITY_NOT_BOUND_MESSAGE
        raise GatewayOperationRejected(msg)
    # A disabled subject can be reactivated, so a never-activated one must not
    # become disabled: that would skip the pending guard and invitation expiry.
    if subject.state == GatewaySubjectState.PENDING:
        msg = "a pending invitation is already denied; it can only be activated, not deactivated or reactivated"
        raise GatewayOperationRejected(msg)
    if target == GatewaySubjectState.ACTIVE and (
        verified_evidence is None
        or not verified_evidence.email_verified
        or not verified_evidence.password_enrolled
        or verified_evidence.identity_id != subject.kratos_identity_id
    ):
        msg = "reactivation requires current verified Kratos evidence"
        raise GatewayOperationRejected(msg)
    if subject.state == target:
        # Recovery also disables a subject, without touching Kratos. A deactivation
        # must still reach Kratos then, so only recorded work is resumed.
        recorded = await _current_state_work(session, subject, target)
        outstanding = _outstanding(recorded)
        if outstanding:
            return outstanding
        converged = (
            target == GatewaySubjectState.ACTIVE
            and verified_evidence is not None
            and verified_evidence.active
            and subject.remote_sync_status == GatewaySyncStatus.RESOLVED
        )
        disabled = target == GatewaySubjectState.DISABLED and bool(recorded)
        if converged or (disabled and not await _revocation_outstanding(session, subject_id)):
            return []
    reenabling = subject.state == GatewaySubjectState.DISABLED and target == GatewaySubjectState.ACTIVE
    subject.state = target
    subject.revision += 1
    subject.remote_sync_status = GatewaySyncStatus.PENDING
    await session.flush()
    await _supersede_pending_intents(session, subject, operator_id)
    _audit(
        session,
        AuditEvent(
            action=ActivityAction.UPDATE,
            resource_type=GatewayResourceType.SUBJECT,
            record_id=_record_id(subject),
            operator_id=operator_id,
            operation=GatewayIntentOperation.DEACTIVATE
            if target == GatewaySubjectState.DISABLED
            else GatewayIntentOperation.REACTIVATE,
            phase=GatewayAuditPhase.MUTATION,
            outcome=GatewayOutcome.REMOTE_SYNC_PENDING,
        ),
    )
    operation = (
        GatewayIntentOperation.DEACTIVATE
        if target == GatewaySubjectState.DISABLED
        else GatewayIntentOperation.REACTIVATE
    )
    remote_state = GatewayRemoteState.INACTIVE if target == GatewaySubjectState.DISABLED else GatewayRemoteState.ACTIVE
    return await _queue_state_change(
        session,
        subject,
        RemoteIntentSpec(
            operator_id=operator_id,
            operation=operation,
            step=GatewayIntentStep.SET_IDENTITY_STATE,
            intended_remote_state=remote_state,
            identity_binding=subject.kratos_identity_id,
        ),
        reenabling=reenabling,
    )


async def activate_subject(
    session: AsyncSession,
    subject_id: UUID,
    evidence: KratosIdentityEvidence,
) -> GatewaySubject:
    """Activate one unexpired invitation after live password and email evidence."""
    if not evidence.active or not evidence.email_verified or not evidence.password_enrolled:
        msg = INCOMPLETE_IDENTITY_MESSAGE
        raise GatewayOperationRejected(msg)
    operator_id = await resolve_operator_id(session)
    locked = await _locked_subject(session, subject_id)
    if locked.state != GatewaySubjectState.PENDING or locked.invitation_expires_at <= datetime.now(UTC):
        msg = "invitation is expired or no longer pending"
        raise GatewayOperationRejected(msg)
    if (
        locked.kratos_identity_id != evidence.identity_id
        or evidence.email.strip().casefold() != locked.invited_email.strip().casefold()
    ):
        msg = "gateway identity evidence changed during activation"
        raise GatewayOperationRejected(msg)
    locked.state = GatewaySubjectState.ACTIVE
    locked.remote_sync_status = GatewaySyncStatus.RESOLVED
    locked.revision += 1
    await _supersede_pending_intents(session, locked, operator_id)
    _audit(
        session,
        AuditEvent(
            action=ActivityAction.UPDATE,
            resource_type=GatewayResourceType.SUBJECT,
            record_id=_record_id(locked),
            operator_id=operator_id,
            operation=GatewayAuditOperation.ACTIVATE,
            phase=GatewayAuditPhase.MUTATION,
            outcome=GatewayOutcome.ACTIVE,
        ),
    )
    return locked


async def _refuse_early_reissue(session: AsyncSession, subject_id: UUID) -> None:
    """Refuse a new recovery code while an earlier one may still be redeemable.

    Kratos does not revoke earlier codes, so only their expiry ends them.
    """
    attempts = await session.scalars(
        select(col(GatewayRemoteIntent.reconciliation_metadata)).where(
            col(GatewayRemoteIntent.subject_id) == subject_id,
            col(GatewayRemoteIntent.step) == GatewayIntentStep.ISSUE_RECOVERY_CODE,
            col(GatewayRemoteIntent.attempt_number) > 0,
        )
    )
    now = datetime.now(UTC)
    until = max((_code_redeemable_until(metadata, now) for metadata in attempts), default=now)
    if until > now:
        retry_at = (until + timedelta(seconds=1)).isoformat(timespec="seconds")
        msg = (
            f"an earlier recovery code may still be redeemable; retry after {retry_at}. "
            "To cut off access before then, use deactivate"
        )
        raise GatewayOperationRejected(msg)


def _code_redeemable_until(metadata: Mapping[str, object], now: datetime) -> datetime:
    """An attempt without a recorded bound is treated as issued just now."""
    recorded = metadata.get(CODE_REDEEMABLE_UNTIL)
    if isinstance(recorded, str):
        return datetime.fromisoformat(recorded)
    return now + RECOVERY_CODE_LIFETIME + RECOVERY_CODE_MARGIN


def _record_code_bound(intent: GatewayRemoteIntent) -> None:
    """Record the latest time a code from the request made or answered now can live."""
    until = datetime.now(UTC) + RECOVERY_CODE_LIFETIME + RECOVERY_CODE_MARGIN
    intent.reconciliation_metadata = {**intent.reconciliation_metadata, CODE_REDEEMABLE_UNTIL: until.isoformat()}


async def recover_subject(session: AsyncSession, subject_id: UUID) -> list[GatewayRemoteIntent]:
    """Deny access, revoke sessions, then issue a fresh, expiring recovery code."""
    operator_id = await resolve_operator_id(session)
    subject = await _locked_subject(session, subject_id)
    if subject.kratos_identity_id is None or subject.state == GatewaySubjectState.PENDING:
        msg = "recovery requires a previously bound identity"
        raise GatewayOperationRejected(msg)
    await _refuse_early_reissue(session, subject_id)
    subject.state = GatewaySubjectState.DISABLED
    subject.revision += 1
    subject.remote_sync_status = GatewaySyncStatus.PENDING
    await session.flush()
    await _supersede_pending_intents(session, subject, operator_id)
    _audit(
        session,
        AuditEvent(
            action=ActivityAction.UPDATE,
            resource_type=GatewayResourceType.SUBJECT,
            record_id=_record_id(subject),
            operator_id=operator_id,
            operation=GatewayIntentOperation.RECOVER,
            phase=GatewayAuditPhase.MUTATION,
            outcome=GatewayOutcome.ACCESS_DENIED,
        ),
    )
    revoke = RemoteIntentSpec(
        operator_id=operator_id,
        operation=GatewayIntentOperation.RECOVER,
        step=GatewayIntentStep.REVOKE_SESSIONS,
        intended_remote_state=GatewayRemoteState.SESSIONS_REVOKED,
        identity_binding=subject.kratos_identity_id,
    )
    issue = replace(
        revoke, step=GatewayIntentStep.ISSUE_RECOVERY_CODE, intended_remote_state=GatewayRemoteState.RECOVERY_ISSUED
    )
    return [await _new_intent(session, subject, revoke), await _new_intent(session, subject, issue)]


async def reinvite_subject(session: AsyncSession, subject_id: UUID) -> GatewayRemoteIntent:
    """Renew an expired or undelivered invitation for an already bound identity."""
    operator_id = await resolve_operator_id(session)
    subject = await _locked_subject(session, subject_id)
    if subject.kratos_identity_id is None or subject.state != GatewaySubjectState.PENDING:
        msg = "reinvitation requires a pending invitation with a bound identity"
        raise GatewayOperationRejected(msg)
    await _refuse_early_reissue(session, subject_id)
    subject.invitation_generation += 1
    subject.invitation_expires_at = datetime.now(UTC) + INVITATION_LIFETIME
    subject.revision += 1
    subject.remote_sync_status = GatewaySyncStatus.PENDING
    await session.flush()
    await _supersede_pending_intents(session, subject, operator_id)
    _audit(
        session,
        AuditEvent(
            action=ActivityAction.UPDATE,
            resource_type=GatewayResourceType.SUBJECT,
            record_id=_record_id(subject),
            operator_id=operator_id,
            operation=GatewayIntentOperation.REINVITE,
            phase=GatewayAuditPhase.MUTATION,
            outcome=GatewayOutcome.PENDING,
        ),
    )
    return await _new_intent(
        session,
        subject,
        RemoteIntentSpec(
            operator_id=operator_id,
            operation=GatewayIntentOperation.REINVITE,
            step=GatewayIntentStep.ISSUE_RECOVERY_CODE,
            intended_remote_state=GatewayRemoteState.RECOVERY_ISSUED,
            identity_binding=subject.kratos_identity_id,
        ),
    )


async def bind_user(
    session: AsyncSession,
    subject_id: UUID,
    user_id: UUID | None,
    evidence: KratosIdentityEvidence,
) -> User:
    """Provision an explicit application mapping without creating tenant membership."""
    operator_id = await resolve_operator_id(session)
    subject = await _locked_subject(session, subject_id)
    if (
        subject.kratos_identity_id is None
        or subject.invited_email is None
        or evidence.identity_id != subject.kratos_identity_id
        or not evidence.email_verified
        or evidence.email.strip().casefold() != subject.invited_email.strip().casefold()
    ):
        msg = "application mapping requires matching verified identity evidence"
        raise GatewayOperationRejected(msg)
    existing_link = await session.scalar(
        select(User).where(col(User.kratos_identity_id) == subject.kratos_identity_id).with_for_update()
    )
    if existing_link is not None:
        if user_id is not None and existing_link.id != user_id:
            msg = "identity is linked to another application user"
            raise GatewayOperationRejected(msg)
        return existing_link
    user = await session.scalar(select(User).where(col(User.id) == user_id).with_for_update()) if user_id else None
    if user_id is not None and user is None:
        msg = "explicit application user does not exist"
        raise GatewayOperationRejected(msg)
    if user is None:
        collision = await session.scalar(
            select(col(User.id))
            .where(func.lower(col(User.email)) == func.lower(subject.invited_email))
            .with_for_update()
        )
        if collision is not None:
            msg = "application user email already exists"
            raise GatewayOperationRejected(msg)
        user = User(email=subject.invited_email, name=subject.invited_email.split("@", 1)[0])
        session.add(user)
        await session.flush()
    if user.kratos_identity_id not in {None, subject.kratos_identity_id}:
        msg = "application user is linked to another identity"
        raise GatewayOperationRejected(msg)
    if user.kratos_identity_id is None:
        user.kratos_identity_id = subject.kratos_identity_id
        await _flush_identity_mapping(session)
        _audit(
            session,
            AuditEvent(
                action=ActivityAction.UPDATE,
                resource_type=GatewayResourceType.SUBJECT,
                record_id=_record_id(subject),
                operator_id=operator_id,
                operation=GatewayAuditOperation.MAP_USER,
                phase=GatewayAuditPhase.MUTATION,
                outcome=GatewayOutcome.MAPPED,
                changes={GatewayField.USER_ID: str(user.id)},
            ),
        )
    return user


def _failed_step_advice(attempt: RemoteAttempt) -> str:
    """The next operator command that can act on this failed step."""
    if attempt.step == GatewayIntentStep.CREATE_IDENTITY:
        return (
            f"run cancel {attempt.subject_id}, "
            "with --delete-orphan <identity-uuid> if Kratos created an empty identity"
        )
    if attempt.step == GatewayIntentStep.ISSUE_RECOVERY_CODE:
        return (
            f"after the code lifetime, run reinvite {attempt.subject_id} for a pending invitation "
            f"or recover {attempt.subject_id} for an activated account"
        )
    return f"reconcile the durable intent {attempt.intent_id}"


async def pending_intent_ids(session_maker: async_sessionmaker[AsyncSession], subject_id: UUID) -> list[UUID]:
    """Undispatched work at the subject's current revision, in the order to retry it."""
    async with session_maker() as session, session.begin():
        await resolve_operator_id(session)
        intents = await session.scalars(
            select(GatewayRemoteIntent)
            .join(
                GatewaySubject,
                and_(
                    col(GatewaySubject.id) == col(GatewayRemoteIntent.subject_id),
                    col(GatewaySubject.revision) == col(GatewayRemoteIntent.expected_subject_revision),
                ),
            )
            .where(
                col(GatewayRemoteIntent.subject_id) == subject_id,
                col(GatewayRemoteIntent.status) == GatewayIntentStatus.PENDING,
            )
        )
        return [_record_id(intent) for intent in sorted(intents, key=_intent_rank)]


async def dispatch_intent(
    session_maker: async_sessionmaker[AsyncSession],
    configuration: Settings,
    intent_id: UUID,
) -> dict[str, str]:
    """Claim a current intent, call one bounded remote step, and audit completion."""
    intent, subject = await _read_intent_and_subject(session_maker, intent_id)
    # A retry of an obsolete attempt must still find out what that attempt did.
    if (
        intent.step in {GatewayIntentStep.SET_IDENTITY_STATE, GatewayIntentStep.REVOKE_SESSIONS}
        and _needs_reconciliation(intent)
        and (subject.revision != intent.expected_subject_revision or subject.state != intent.expected_local_state)
    ):
        return await reconcile_intent(session_maker, configuration, intent_id)
    claim = await _claim_remote_intent(session_maker, intent_id)
    if isinstance(claim, dict):
        return claim
    try:
        result = await _perform_remote_step(configuration, claim)
    except Exception as error:
        recovery_code_not_requested = isinstance(error, _RecoveryCodeNotRequestedError)
        # A proven unsent code is named only once its release has committed.
        if not recovery_code_not_requested:
            _log_unresolved(claim.intent_id, GatewayOutcome.REMOTE_ERROR)
        released = await _record_remote_failure(
            session_maker,
            claim,
            recovery_code_not_requested=recovery_code_not_requested,
        )
        if released:
            _log_unresolved(claim.intent_id, GatewayOutcome.RECOVERY_CODE_NOT_REQUESTED)
            advice = f"run retry {claim.intent_id} now"
        else:
            if recovery_code_not_requested:
                _log_unresolved(claim.intent_id, GatewayOutcome.REMOTE_ERROR)
            advice = _failed_step_advice(claim)
        msg = f"remote step {claim.step} failed for subject {claim.subject_id}; {advice}"
        raise GatewayOperationRejected(msg) from error
    try:
        return await _record_remote_success(session_maker, claim, result)
    except Exception:
        # The committed claim stays behind for reconciliation.
        _log_unresolved(claim.intent_id, GatewayOutcome.COMPLETION_NOT_RECORDED)
        raise


async def _require_prerequisites(session: AsyncSession, intent: GatewayRemoteIntent) -> None:
    """Refuse a step whose earlier steps have not completed."""
    restores_access = (
        intent.step == GatewayIntentStep.ISSUE_RECOVERY_CODE
        or intent.intended_remote_state == GatewayRemoteState.ACTIVE
    )
    if restores_access and await _revocation_outstanding(session, intent.subject_id):
        msg = "session revocation must complete before access is restored"
        raise GatewayOperationRejected(msg)
    # Recovery revokes sessions on an identity that stays active in Kratos.
    if intent.operation == GatewayIntentOperation.RECOVER or intent.step != GatewayIntentStep.REVOKE_SESSIONS:
        return
    # Only the newest state change counts: an earlier deactivation that
    # was since reversed says nothing about the identity today.
    latest_state = await session.scalar(
        select(GatewayRemoteIntent)
        .where(
            col(GatewayRemoteIntent.subject_id) == intent.subject_id,
            col(GatewayRemoteIntent.step) == GatewayIntentStep.SET_IDENTITY_STATE,
            col(GatewayRemoteIntent.identity_binding) == intent.identity_binding,
            col(GatewayRemoteIntent.status) != GatewayIntentStatus.SUPERSEDED,
        )
        .order_by(col(GatewayRemoteIntent.expected_subject_revision).desc())
        .limit(1)
    )
    # A re-enable revokes before it activates; a disable revokes after it deactivates.
    if latest_state is None or (
        latest_state.intended_remote_state == GatewayRemoteState.INACTIVE
        and latest_state.status != GatewayIntentStatus.COMPLETED
    ):
        msg = "identity state update must complete before session revocation"
        raise GatewayOperationRejected(msg)


def _policy_matches(intent: GatewayRemoteIntent, subject: GatewaySubject) -> bool:
    """Whether the policy an intent was recorded for is still the current one."""
    pending = subject.state == GatewaySubjectState.PENDING
    return (
        subject.revision == intent.expected_subject_revision
        and subject.state == intent.expected_local_state
        and subject.invitation_generation == intent.invitation_generation
        and subject.kratos_identity_id == intent.identity_binding
        and intent.invitation_expires_at == (subject.invitation_expires_at if pending else None)
        and (not pending or subject.invitation_expires_at > datetime.now(UTC))
    )


async def _claim_remote_intent(
    session_maker: async_sessionmaker[AsyncSession], intent_id: UUID
) -> RemoteAttempt | dict[str, str]:
    """Commit a current attempt claim before the network request starts."""
    now = datetime.now(UTC)
    async with session_maker() as session, session.begin():
        operator_id = await resolve_operator_id(session)
        locked = await _locked_intent_and_subject(session, intent_id)
        if locked is None:
            msg = INTENT_NOT_FOUND_MESSAGE
            raise GatewayOperationRejected(msg)
        intent, subject = locked
        if intent.status == GatewayIntentStatus.COMPLETED:
            return {GatewayField.STATUS: GatewayIntentStatus.COMPLETED, GatewayField.INTENT_ID: str(intent_id)}
        if intent.status in {GatewayIntentStatus.FAILED, GatewayIntentStatus.SUPERSEDED}:
            msg = "gateway intent is not dispatchable"
            raise GatewayOperationRejected(msg)
        if intent.status == GatewayIntentStatus.IN_FLIGHT:
            if intent.claim_expires_at is not None and intent.claim_expires_at > now:
                msg = "gateway intent is already in flight"
                raise GatewayIntentBusy(msg)
            intent.status = GatewayIntentStatus.UNCERTAIN
            subject.remote_sync_status = GatewaySyncStatus.UNCERTAIN
            intent.safe_outcome = GatewayOutcome.CLAIM_EXPIRED_REQUIRES_RECONCILE
            _audit(
                session,
                AuditEvent(
                    action=ActivityAction.UPDATE,
                    resource_type=GatewayResourceType.REMOTE_INTENT,
                    record_id=intent_id,
                    subject_id=intent.subject_id,
                    operator_id=operator_id,
                    initiated_by=intent.initiated_by,
                    operation=intent.operation,
                    phase=GatewayAuditPhase.UNCERTAIN,
                    outcome=GatewayOutcome.CLAIM_EXPIRED_REQUIRES_RECONCILE,
                    attempt_id=intent.attempt_id,
                    attempt_number=intent.attempt_number,
                    expected_revision=intent.expected_subject_revision,
                    intended_state=intent.intended_remote_state,
                ),
            )
            _log_unresolved(intent_id, GatewayOutcome.CLAIM_EXPIRED_REQUIRES_RECONCILE)
            return {GatewayField.STATUS: GatewayIntentStatus.UNCERTAIN, GatewayField.INTENT_ID: str(intent_id)}
        if intent.status == GatewayIntentStatus.UNCERTAIN:
            msg = "uncertain remote attempt requires reconciliation"
            raise GatewayOperationRejected(msg)
        if not _policy_matches(intent, subject):
            intent.status = GatewayIntentStatus.SUPERSEDED
            intent.safe_outcome = GatewayOutcome.CURRENT_POLICY_MISMATCH
            _audit(
                session,
                AuditEvent(
                    action=ActivityAction.UPDATE,
                    resource_type=GatewayResourceType.REMOTE_INTENT,
                    record_id=intent_id,
                    subject_id=intent.subject_id,
                    operator_id=operator_id,
                    initiated_by=intent.initiated_by,
                    operation=intent.operation,
                    phase=GatewayAuditPhase.SUPERSEDED,
                    outcome=GatewayOutcome.CURRENT_POLICY_MISMATCH,
                    attempt_id=intent.attempt_id,
                    attempt_number=intent.attempt_number,
                    expected_revision=intent.expected_subject_revision,
                    intended_state=intent.intended_remote_state,
                ),
            )
            _log_superseded(intent_id, GatewayOutcome.CURRENT_POLICY_MISMATCH)
            return {GatewayField.STATUS: GatewayIntentStatus.SUPERSEDED, GatewayField.INTENT_ID: str(intent_id)}
        await _require_prerequisites(session, intent)
        attempt_id = uuid4()
        intent.status = GatewayIntentStatus.IN_FLIGHT
        intent.attempt_number += 1
        intent.attempt_id = attempt_id
        intent.claim_expires_at = now + timedelta(seconds=REMOTE_CLAIM_SECONDS)
        if intent.step == GatewayIntentStep.ISSUE_RECOVERY_CODE:
            _record_code_bound(intent)
        _audit(
            session,
            AuditEvent(
                action=ActivityAction.UPDATE,
                resource_type=GatewayResourceType.REMOTE_INTENT,
                record_id=intent_id,
                subject_id=intent.subject_id,
                operator_id=operator_id,
                initiated_by=intent.initiated_by,
                operation=intent.operation,
                phase=GatewayAuditPhase.ATTEMPT_CLAIMED,
                outcome=GatewayOutcome.IN_FLIGHT,
                attempt_id=attempt_id,
                attempt_number=intent.attempt_number,
                expected_revision=intent.expected_subject_revision,
                intended_state=intent.intended_remote_state,
            ),
        )
        return RemoteAttempt(
            intent_id=intent_id,
            subject_id=intent.subject_id,
            attempt_id=attempt_id,
            attempt_number=intent.attempt_number,
            initiated_by=intent.initiated_by,
            step=intent.step,
            intended_remote_state=intent.intended_remote_state,
            identity_binding=intent.identity_binding,
            email=subject.invited_email,
        )


def _bound_email(intended_remote_state: str, invited_email: str) -> str | None:
    """The address this step must still find, or None when it only restricts access.

    The account holder can change their Kratos email, which must not stop an
    operator from disabling the identity or ending its sessions.
    """
    restricting = {GatewayRemoteState.INACTIVE, GatewayRemoteState.SESSIONS_REVOKED}
    return None if intended_remote_state in restricting else invited_email


async def _validated_identity_evidence(
    configuration: Settings, attempt: RemoteAttempt
) -> tuple[UUID, kratos_admin.KratosIdentityEvidence]:
    identity_binding = attempt.identity_binding
    if identity_binding is None:
        msg = "remote intent identity binding is missing"
        raise GatewayOperationRejected(msg)
    expected_email = _bound_email(attempt.intended_remote_state, attempt.email)
    evidence = await kratos_admin.get_identity_evidence(configuration, identity_binding, expected_email)
    if evidence.identity_id != identity_binding or (
        expected_email is not None and evidence.email.strip().casefold() != expected_email.strip().casefold()
    ):
        msg = "current Kratos identity evidence does not match the remote intent"
        raise GatewayOperationRejected(msg)
    return identity_binding, evidence


async def _perform_remote_step(configuration: Settings, attempt: RemoteAttempt) -> dict[str, str]:
    """Perform one bounded Kratos operation outside every database transaction."""
    if attempt.step == GatewayIntentStep.CREATE_IDENTITY:
        identity_id = await kratos_admin.create_identity(configuration, attempt.email)
        return {GatewayField.IDENTITY_ID: str(identity_id)}
    if attempt.step == GatewayIntentStep.ISSUE_RECOVERY_CODE:
        try:
            identity_binding, _evidence = await _validated_identity_evidence(configuration, attempt)
        except Exception as error:
            raise _RecoveryCodeNotRequestedError from error
        return await kratos_admin.issue_recovery_code(configuration, identity_binding)
    identity_binding, evidence = await _validated_identity_evidence(configuration, attempt)
    if attempt.step == GatewayIntentStep.SET_IDENTITY_STATE:
        if attempt.intended_remote_state == GatewayRemoteState.ACTIVE and (
            not evidence.email_verified or not evidence.password_enrolled
        ):
            msg = "reactivation requires current verified password evidence"
            raise GatewayOperationRejected(msg)
        await kratos_admin.set_identity_state(configuration, identity_binding, attempt.intended_remote_state)
    elif attempt.step == GatewayIntentStep.REVOKE_SESSIONS:
        await kratos_admin.revoke_identity_sessions(configuration, identity_binding)
    else:
        msg = "remote intent step is unsupported"
        raise GatewayOperationRejected(msg)
    return {}


async def _record_remote_failure(
    session_maker: async_sessionmaker[AsyncSession],
    attempt: RemoteAttempt,
    *,
    recovery_code_not_requested: bool = False,
) -> bool:
    """Record a failed claim and report whether a proven unsent code was released."""
    released = False
    async with session_maker() as session, session.begin():
        actor = await resolve_operator_id(session)
        locked = await _locked_intent_and_subject(session, attempt.intent_id)
        if locked is None:
            return False
        intent, subject = locked
        now = datetime.now(UTC)
        open_statuses = {GatewayIntentStatus.IN_FLIGHT, GatewayIntentStatus.UNCERTAIN}
        if (
            intent.attempt_id != attempt.attempt_id
            or intent.attempt_number != attempt.attempt_number
            or intent.status not in open_statuses
        ):
            _audit(
                session,
                AuditEvent(
                    action=ActivityAction.UPDATE,
                    resource_type=GatewayResourceType.REMOTE_INTENT,
                    record_id=attempt.intent_id,
                    subject_id=intent.subject_id,
                    operator_id=actor,
                    initiated_by=attempt.initiated_by,
                    operation=intent.operation,
                    phase=GatewayAuditPhase.LATE_RESULT,
                    outcome=GatewayOutcome.LATE_REMOTE_ERROR,
                    attempt_id=attempt.attempt_id,
                    attempt_number=attempt.attempt_number,
                    expected_revision=intent.expected_subject_revision,
                    intended_state=intent.intended_remote_state,
                ),
            )
        elif (
            recovery_code_not_requested
            and intent.status == GatewayIntentStatus.IN_FLIGHT
            and intent.claim_expires_at is not None
            and intent.claim_expires_at > now
            and intent.step == GatewayIntentStep.ISSUE_RECOVERY_CODE
            and attempt.step == GatewayIntentStep.ISSUE_RECOVERY_CODE
            and _policy_matches(intent, subject)
        ):
            intent.status = GatewayIntentStatus.PENDING
            intent.claim_expires_at = None
            intent.safe_outcome = GatewayOutcome.RECOVERY_CODE_NOT_REQUESTED
            intent.reconciliation_metadata = {
                **intent.reconciliation_metadata,
                CODE_REDEEMABLE_UNTIL: now.isoformat(),
            }
            _audit(
                session,
                AuditEvent(
                    action=ActivityAction.UPDATE,
                    resource_type=GatewayResourceType.REMOTE_INTENT,
                    record_id=attempt.intent_id,
                    subject_id=intent.subject_id,
                    operator_id=actor,
                    initiated_by=attempt.initiated_by,
                    operation=intent.operation,
                    phase=GatewayAuditPhase.PRE_REQUEST_FAILED,
                    outcome=GatewayOutcome.RECOVERY_CODE_NOT_REQUESTED,
                    attempt_id=attempt.attempt_id,
                    attempt_number=attempt.attempt_number,
                    expected_revision=intent.expected_subject_revision,
                    intended_state=intent.intended_remote_state,
                ),
            )
            released = True
        else:
            intent.status = GatewayIntentStatus.UNCERTAIN
            intent.safe_outcome = GatewayOutcome.REMOTE_ERROR
            subject.remote_sync_status = GatewaySyncStatus.UNCERTAIN
            _audit(
                session,
                AuditEvent(
                    action=ActivityAction.UPDATE,
                    resource_type=GatewayResourceType.REMOTE_INTENT,
                    record_id=attempt.intent_id,
                    subject_id=intent.subject_id,
                    operator_id=actor,
                    initiated_by=attempt.initiated_by,
                    operation=intent.operation,
                    phase=GatewayAuditPhase.UNCERTAIN,
                    outcome=GatewayOutcome.REMOTE_ERROR,
                    attempt_id=attempt.attempt_id,
                    attempt_number=attempt.attempt_number,
                    expected_revision=intent.expected_subject_revision,
                    intended_state=intent.intended_remote_state,
                ),
            )
    return released


async def _stale_state_attempts(session: AsyncSession, subject: GatewaySubject) -> list[UUID]:
    """Identity state changes of an older revision that Kratos may still apply."""
    attempts = await session.scalars(
        select(col(GatewayRemoteIntent.id)).where(
            col(GatewayRemoteIntent.subject_id) == subject.id,
            col(GatewayRemoteIntent.expected_subject_revision) != subject.revision,
            col(GatewayRemoteIntent.step) == GatewayIntentStep.SET_IDENTITY_STATE,
            col(GatewayRemoteIntent.status).in_([GatewayIntentStatus.IN_FLIGHT, GatewayIntentStatus.UNCERTAIN]),
        )
    )
    return [item for item in attempts if item is not None]


async def _has_unresolved_work(session: AsyncSession, subject: GatewaySubject) -> bool:
    """Whether admission must stay closed for remote work that has not finished."""
    unresolved = await session.scalar(
        select(col(GatewayRemoteIntent.id))
        .where(
            col(GatewayRemoteIntent.subject_id) == subject.id,
            col(GatewayRemoteIntent.expected_subject_revision) == subject.revision,
            col(GatewayRemoteIntent.status).in_(UNRESOLVED_STATUSES),
        )
        .limit(1)
    )
    return (
        unresolved is not None
        or bool(await _stale_state_attempts(session, subject))
        or await _revocation_outstanding(session, _record_id(subject))
    )


async def _record_late_result(
    session: AsyncSession,
    locked: tuple[GatewayRemoteIntent, GatewaySubject],
    attempt: RemoteAttempt,
    actor: str,
    late: LateResult,
) -> dict[str, str]:
    """Audit a stale answer, keep access closed and correct what it may have undone."""
    intent, subject = locked
    if late.current_claim:
        intent.status = GatewayIntentStatus.SUPERSEDED
        intent.safe_outcome = GatewayOutcome.LATE_REMOTE_RESULT
        _log_superseded(attempt.intent_id, GatewayOutcome.LATE_REMOTE_RESULT)
    if await _has_unresolved_work(session, subject):
        subject.remote_sync_status = GatewaySyncStatus.PENDING
    elif late.current_claim:
        subject.remote_sync_status = GatewaySyncStatus.UNCERTAIN
    _audit(
        session,
        AuditEvent(
            action=ActivityAction.UPDATE,
            resource_type=GatewayResourceType.REMOTE_INTENT,
            record_id=attempt.intent_id,
            subject_id=intent.subject_id,
            operator_id=actor,
            initiated_by=attempt.initiated_by,
            operation=intent.operation,
            phase=GatewayAuditPhase.LATE_RESULT,
            outcome=GatewayOutcome.LATE_REMOTE_RESULT,
            attempt_id=attempt.attempt_id,
            attempt_number=attempt.attempt_number,
            expected_revision=intent.expected_subject_revision,
            intended_state=intent.intended_remote_state,
        ),
    )
    outcome: dict[str, str] = {
        GatewayField.STATUS: GatewayIntentStatus.UNCERTAIN,
        GatewayField.INTENT_ID: str(attempt.intent_id),
    }
    if late.created_identity is not None:
        # Bound nowhere else: the operator needs it to clean up.
        outcome[GatewayField.IDENTITY_ID] = str(late.created_identity)
    if attempt.step == GatewayIntentStep.SET_IDENTITY_STATE:
        corrections = await _correct_divergence(
            session, subject, _stale_spec(intent, actor), attempt.intended_remote_state
        )
        if corrections:
            outcome[GatewayField.CORRECTIVE_INTENT_IDS] = ID_LIST_SEPARATOR.join(str(item.id) for item in corrections)
    _log_unresolved(attempt.intent_id, GatewayOutcome.LATE_REMOTE_RESULT)
    return outcome


async def _record_remote_success(
    session_maker: async_sessionmaker[AsyncSession], attempt: RemoteAttempt, result: dict[str, str]
) -> dict[str, str]:
    """Finalize only the still-current claim and preserve late results as uncertain."""

    async with session_maker() as session, session.begin():
        actor = await resolve_operator_id(session)
        locked = await _locked_intent_and_subject(session, attempt.intent_id)
        if locked is None:
            msg_0 = "gateway intent disappeared after remote operation"
            raise GatewayOperationRejected(msg_0)
        intent, subject = locked
        if attempt.step == GatewayIntentStep.ISSUE_RECOVERY_CODE:
            _record_code_bound(intent)
        created_identity = (
            UUID(result[GatewayField.IDENTITY_ID]) if attempt.step == GatewayIntentStep.CREATE_IDENTITY else None
        )
        current_claim = intent.attempt_id == attempt.attempt_id and intent.status == GatewayIntentStatus.IN_FLIGHT
        if not current_claim or not _policy_matches(intent, subject):
            return await _record_late_result(
                session,
                (intent, subject),
                attempt,
                actor,
                LateResult(current_claim, created_identity),
            )
        intent.status = GatewayIntentStatus.COMPLETED
        intent.safe_outcome = GatewayOutcome.COMPLETED
        intent.claim_expires_at = None
        followup: dict[str, str] = {}
        if created_identity is not None:
            if subject.kratos_identity_id is not None and subject.kratos_identity_id != created_identity:
                msg_0 = "identity binding conflict requires reconciliation"
                raise GatewayOperationRejected(msg_0)
            subject.kratos_identity_id = created_identity
            queued = await _new_intent(
                session,
                subject,
                RemoteIntentSpec(
                    operator_id=actor,
                    operation=GatewayIntentOperation.INVITE,
                    step=GatewayIntentStep.ISSUE_RECOVERY_CODE,
                    intended_remote_state=GatewayRemoteState.RECOVERY_ISSUED,
                    identity_binding=created_identity,
                    initiated_by=attempt.initiated_by,
                ),
            )
            followup[GatewayField.QUEUED_INTENT_ID] = str(_record_id(queued))
        if not await _has_unresolved_work(session, subject):
            subject.remote_sync_status = GatewaySyncStatus.RESOLVED
        elif blocking := await _stale_state_attempts(session, subject):
            followup[GatewayField.BLOCKING_INTENT_IDS] = ID_LIST_SEPARATOR.join(str(item) for item in blocking)
        _audit(
            session,
            AuditEvent(
                action=ActivityAction.UPDATE,
                resource_type=GatewayResourceType.REMOTE_INTENT,
                record_id=attempt.intent_id,
                subject_id=intent.subject_id,
                operator_id=actor,
                initiated_by=attempt.initiated_by,
                operation=intent.operation,
                phase=GatewayAuditPhase.COMPLETION,
                outcome=GatewayOutcome.COMPLETED,
                attempt_id=attempt.attempt_id,
                attempt_number=attempt.attempt_number,
                expected_revision=intent.expected_subject_revision,
                intended_state=intent.intended_remote_state,
            ),
        )
    _log_completed(attempt.intent_id, attempt.step)
    return {
        GatewayField.STATUS: GatewayIntentStatus.COMPLETED,
        GatewayField.INTENT_ID: str(attempt.intent_id),
        **result,
        **followup,
    }


def _stale_spec(intent: GatewayRemoteIntent, operator_id: str) -> RemoteIntentSpec:
    """Attribute a correction to its executor while keeping the original initiator."""
    return RemoteIntentSpec(
        operator_id=operator_id,
        operation=intent.operation,
        step=intent.step,
        intended_remote_state=intent.intended_remote_state,
        identity_binding=intent.identity_binding,
        initiated_by=intent.initiated_by,
    )


def _needs_reconciliation(intent: GatewayRemoteIntent) -> bool:
    """Superseded, pending and actively claimed intents must never be replayed here."""
    if intent.status == GatewayIntentStatus.UNCERTAIN:
        return True
    return intent.status == GatewayIntentStatus.IN_FLIGHT and (
        intent.claim_expires_at is None or intent.claim_expires_at <= datetime.now(UTC)
    )


async def _read_intent_and_subject(
    session_maker: async_sessionmaker[AsyncSession], intent_id: UUID
) -> tuple[GatewayRemoteIntent, GatewaySubject]:
    """Read one intent and its subject as an authenticated operator."""
    async with session_maker() as session, session.begin():
        await resolve_operator_id(session)
        locked = await _locked_intent_and_subject(session, intent_id)
    if locked is None:
        msg = INTENT_NOT_FOUND_MESSAGE
        raise GatewayOperationRejected(msg)
    return locked


async def _supersede_reconciled(
    session: AsyncSession,
    locked: tuple[GatewayRemoteIntent, GatewaySubject],
    operator_id: str,
    *,
    observed_active: bool,
) -> dict[str, str]:
    """Retire an obsolete attempt and converge Kratos on the newer decision."""
    intent, subject = locked
    intent_id = _record_id(intent)
    intent.status = GatewayIntentStatus.SUPERSEDED
    intent.safe_outcome = GatewayOutcome.CURRENT_POLICY_MISMATCH
    unresolved = await _has_unresolved_work(session, subject)
    if unresolved:
        subject.remote_sync_status = GatewaySyncStatus.PENDING
    _audit(
        session,
        AuditEvent(
            action=ActivityAction.UPDATE,
            resource_type=GatewayResourceType.REMOTE_INTENT,
            record_id=intent_id,
            subject_id=intent.subject_id,
            operator_id=operator_id,
            initiated_by=intent.initiated_by,
            operation=intent.operation,
            phase=GatewayAuditPhase.SUPERSEDED,
            outcome=GatewayOutcome.CURRENT_POLICY_MISMATCH,
            attempt_id=intent.attempt_id,
            attempt_number=intent.attempt_number,
            expected_revision=intent.expected_subject_revision,
            intended_state=intent.intended_remote_state,
        ),
    )
    _log_superseded(intent_id, GatewayOutcome.CURRENT_POLICY_MISMATCH)
    outcome: dict[str, str] = {
        GatewayField.STATUS: GatewayIntentStatus.SUPERSEDED,
        GatewayField.INTENT_ID: str(intent_id),
    }
    if intent.step != GatewayIntentStep.SET_IDENTITY_STATE:
        return outcome
    observed = GatewayRemoteState.ACTIVE if observed_active else GatewayRemoteState.INACTIVE
    corrections = await _correct_divergence(session, subject, _stale_spec(intent, operator_id), observed)
    if corrections:
        outcome[GatewayField.CORRECTIVE_INTENT_IDS] = ID_LIST_SEPARATOR.join(str(item.id) for item in corrections)
    elif not unresolved:
        # Kratos already agrees with the newer decision and nothing else is queued.
        subject.remote_sync_status = GatewaySyncStatus.RESOLVED
    return outcome


async def _apply_reconciliation(
    session_maker: async_sessionmaker[AsyncSession],
    intent_id: UUID,
    *,
    observed_active: bool,
    state_matches: bool,
) -> dict[str, str] | None:
    """Commit what fresh evidence says about an attempt; None means retry it now."""
    async with session_maker() as session, session.begin():
        operator_id = await resolve_operator_id(session)
        current_pair = await _locked_intent_and_subject(session, intent_id)
        if current_pair is None:
            msg_0 = INTENT_DISAPPEARED_MESSAGE
            raise GatewayOperationRejected(msg_0)
        current, current_subject = current_pair
        if not _needs_reconciliation(current):
            msg_0 = INTENT_CHANGED_MESSAGE
            raise GatewayOperationRejected(msg_0)
        if (
            current_subject.revision != current.expected_subject_revision
            or current_subject.state != current.expected_local_state
        ):
            return await _supersede_reconciled(
                session, (current, current_subject), operator_id, observed_active=observed_active
            )
        if state_matches:
            current.status = GatewayIntentStatus.COMPLETED
            current.safe_outcome = GatewayOutcome.RECONCILED_REMOTE_STATE
            current.claim_expires_at = None
            _audit(
                session,
                AuditEvent(
                    action=ActivityAction.UPDATE,
                    resource_type=GatewayResourceType.REMOTE_INTENT,
                    record_id=intent_id,
                    subject_id=current.subject_id,
                    operator_id=operator_id,
                    initiated_by=current.initiated_by,
                    operation=current.operation,
                    phase=GatewayAuditPhase.RECONCILED,
                    outcome=GatewayOutcome.REMOTE_STATE_MATCHES,
                    attempt_id=current.attempt_id,
                    attempt_number=current.attempt_number,
                    expected_revision=current.expected_subject_revision,
                    intended_state=current.intended_remote_state,
                ),
            )
            if not await _has_unresolved_work(session, current_subject):
                current_subject.remote_sync_status = GatewaySyncStatus.RESOLVED
            return {GatewayField.STATUS: GatewayIntentStatus.COMPLETED, GatewayField.INTENT_ID: str(intent_id)}
        current.status = GatewayIntentStatus.PENDING
        current.safe_outcome = GatewayOutcome.REMOTE_STATE_REQUIRES_CURRENT_RETRY
        current_subject.remote_sync_status = GatewaySyncStatus.PENDING
        _audit(
            session,
            AuditEvent(
                action=ActivityAction.UPDATE,
                resource_type=GatewayResourceType.REMOTE_INTENT,
                record_id=intent_id,
                subject_id=current.subject_id,
                operator_id=operator_id,
                initiated_by=current.initiated_by,
                operation=current.operation,
                phase=GatewayAuditPhase.RECONCILED,
                outcome=GatewayOutcome.REMOTE_STATE_REQUIRES_CURRENT_RETRY,
                attempt_id=current.attempt_id,
                attempt_number=current.attempt_number,
                expected_revision=current.expected_subject_revision,
                intended_state=current.intended_remote_state,
            ),
        )
    return None


async def _retire_code_request(session_maker: async_sessionmaker[AsyncSession], intent_id: UUID) -> dict[str, str]:
    """Close an unanswered code request once no code it made can still be redeemed.

    Nothing is replayed and no secret is released.
    """
    async with session_maker() as session, session.begin():
        operator_id = await resolve_operator_id(session)
        locked = await _locked_intent_and_subject(session, intent_id)
        if locked is None:
            msg = INTENT_DISAPPEARED_MESSAGE
            raise GatewayOperationRejected(msg)
        intent, _subject = locked
        if not _needs_reconciliation(intent):
            msg = INTENT_CHANGED_MESSAGE
            raise GatewayOperationRejected(msg)
        now = datetime.now(UTC)
        until = _code_redeemable_until(intent.reconciliation_metadata, now)
        if until > now:
            _log_unresolved(intent_id, GatewayOutcome.MANUAL_EVIDENCE_REQUIRED)
            retry_at = (until + timedelta(seconds=1)).isoformat(timespec="seconds")
            msg = (
                "this uncertain step needs manual Kratos evidence and cannot be replayed; "
                f"reconcile it again after {retry_at} to retire it"
            )
            raise GatewayOperationRejected(msg)
        intent.status = GatewayIntentStatus.SUPERSEDED
        intent.safe_outcome = GatewayOutcome.UNANSWERED_CODE_EXPIRED
        _audit(
            session,
            AuditEvent(
                action=ActivityAction.UPDATE,
                resource_type=GatewayResourceType.REMOTE_INTENT,
                record_id=intent_id,
                subject_id=intent.subject_id,
                operator_id=operator_id,
                initiated_by=intent.initiated_by,
                operation=intent.operation,
                phase=GatewayAuditPhase.SUPERSEDED,
                outcome=GatewayOutcome.UNANSWERED_CODE_EXPIRED,
                attempt_id=intent.attempt_id,
                attempt_number=intent.attempt_number,
                expected_revision=intent.expected_subject_revision,
                intended_state=intent.intended_remote_state,
            ),
        )
    _log_superseded(intent_id, GatewayOutcome.UNANSWERED_CODE_EXPIRED)
    return {GatewayField.STATUS: GatewayIntentStatus.SUPERSEDED, GatewayField.INTENT_ID: str(intent_id)}


async def reconcile_intent(
    session_maker: async_sessionmaker[AsyncSession],
    configuration: Settings,
    intent_id: UUID,
) -> dict[str, str]:
    """Resolve a remote state attempt from fresh Kratos evidence before retry."""
    intent, subject = await _read_intent_and_subject(session_maker, intent_id)
    if intent.status == GatewayIntentStatus.COMPLETED:
        return {GatewayField.STATUS: GatewayIntentStatus.COMPLETED, GatewayField.INTENT_ID: str(intent_id)}
    if not _needs_reconciliation(intent):
        msg = "only an uncertain or abandoned remote attempt can be reconciled"
        raise GatewayOperationRejected(msg)
    if intent.step == GatewayIntentStep.ISSUE_RECOVERY_CODE:
        return await _retire_code_request(session_maker, intent_id)
    if intent.step == GatewayIntentStep.CREATE_IDENTITY or intent.identity_binding is None:
        _log_unresolved(intent_id, GatewayOutcome.MANUAL_EVIDENCE_REQUIRED)
        msg = "this uncertain step needs manual Kratos evidence and cannot be replayed"
        raise GatewayOperationRejected(msg)
    # An obsolete attempt is only retired, so a changed address must not block that.
    current = subject.revision == intent.expected_subject_revision
    expected_email = _bound_email(intent.intended_remote_state, subject.invited_email) if current else None
    try:
        evidence = await kratos_admin.get_identity_evidence(configuration, intent.identity_binding, expected_email)
    except Exception:
        _log_unresolved(intent_id, GatewayOutcome.RECONCILE_EVIDENCE_UNAVAILABLE)
        raise
    state_matches = (intent.intended_remote_state == GatewayRemoteState.ACTIVE and evidence.active) or (
        intent.intended_remote_state == GatewayRemoteState.INACTIVE and not evidence.active
    )
    outcome = await _apply_reconciliation(
        session_maker, intent_id, observed_active=evidence.active, state_matches=state_matches
    )
    if outcome is None:
        return await dispatch_intent(session_maker, configuration, intent_id)
    _log_completed(intent_id, "reconcile")
    return outcome


async def outstanding_work(session_maker: async_sessionmaker[AsyncSession]) -> dict[str, str]:
    """Every unfinished intent, keyed by its ID, with what an operator needs to act on it."""
    async with session_maker() as session, session.begin():
        await resolve_operator_id(session)
        rows = await session.execute(
            select(GatewayRemoteIntent, col(GatewaySubject.revision))
            .join(GatewaySubject, col(GatewaySubject.id) == col(GatewayRemoteIntent.subject_id))
            .where(col(GatewayRemoteIntent.status).in_([*UNRESOLVED_STATUSES, GatewayIntentStatus.FAILED]))
            .order_by(col(GatewayRemoteIntent.created_at))
        )
        return {
            str(intent.id): (
                f"subject={intent.subject_id} operation={intent.operation} step={intent.step} "
                f"status={intent.status} revision={intent.expected_subject_revision} "
                f"current_revision={revision} initiated_by={intent.initiated_by}"
            )
            for intent, revision in rows
        }
