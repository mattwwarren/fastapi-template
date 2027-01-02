"""Live service-admission decisions for HTTP and Socket.IO gateway callers."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from enum import StrEnum, auto
from typing import cast
from uuid import UUID

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from fastapi_template.core.config import Settings, gateway_trust_configured
from fastapi_template.models.gateway_policy import (
    DEFAULT_GATEWAY_ROLE,
    ROLE_PATTERN,
    SERVICE_SLUG_PATTERN,
    GatewayDeny,
    GatewayField,
    GatewayService,
    GatewaySubject,
    GatewaySubjectState,
    GatewaySyncStatus,
)
from fastapi_template.services.kratos_admin import (
    KratosIdentityEmailMismatchError,
    KratosIdentityEvidence,
    KratosIdentityNotFoundError,
    get_identity_evidence,
)

LOGGER = logging.getLogger(__name__)
# The service this application itself is enrolled as.
API_SERVICE_ID = "api"
POLICY_DECISION_TIMEOUT_SECONDS = 5.0


class GatewayDecisionReason(StrEnum):
    """Why one admission check allowed or refused a caller."""

    ALLOWED = auto()
    SERVICE_DISABLED = auto()
    SUBJECT_INACTIVE = auto()
    REMOTE_STATE_UNRESOLVED = auto()
    EXPLICIT_DENY = auto()
    INVALID_POLICY = auto()
    ROLE_REQUIRED = auto()
    IDENTITY_UNBOUND = auto()
    IDENTITY_EMAIL_MISMATCH = auto()
    IDENTITY_NOT_FOUND = auto()
    IDENTITY_INACTIVE = auto()
    IDENTITY_UNVERIFIED = auto()
    PASSWORD_NOT_ENROLLED = auto()
    INVALID_SERVICE = auto()
    POLICY_NOT_CONFIGURED = auto()
    MISSING_POLICY = auto()
    AUTHORITY_UNAVAILABLE = auto()


@dataclass(frozen=True)
class GatewayPolicyDecision:
    """Admission result and scoped revisions used by local socket renewals."""

    allowed: bool
    reason: GatewayDecisionReason
    subject_revision: int
    service_revision: int
    pair_revision: int


PolicyRow = tuple[GatewaySubject, GatewayService, GatewayDeny | None]


def _refused(
    reason: GatewayDecisionReason,
    subject_revision: int = 0,
    service_revision: int = 0,
    pair_revision: int = 0,
) -> GatewayPolicyDecision:
    return GatewayPolicyDecision(False, reason, subject_revision, service_revision, pair_revision)


async def _load_policy_row(session: AsyncSession, subject_id: UUID, service_id: str) -> PolicyRow | None:
    statement = (
        select(GatewaySubject, GatewayService, GatewayDeny)
        .select_from(GatewaySubject)
        .join(GatewayService, col(GatewayService.service_id) == service_id)
        .outerjoin(
            GatewayDeny,
            and_(
                col(GatewayDeny.subject_id) == col(GatewaySubject.id),
                col(GatewayDeny.service_id) == col(GatewayService.id),
            ),
        )
        .where(col(GatewaySubject.kratos_identity_id) == subject_id)
    )
    result = await session.execute(statement)
    return cast(PolicyRow | None, result.one_or_none())


def _policy_refusal(row: PolicyRow) -> GatewayPolicyDecision | None:
    subject, service, deny = row
    subject_revision = subject.revision
    service_revision = service.revision
    pair_revision = deny.revision if deny is not None else 0
    reason: GatewayDecisionReason | None = None
    if not service.enabled:
        reason = GatewayDecisionReason.SERVICE_DISABLED
    elif subject.state != GatewaySubjectState.ACTIVE:
        reason = GatewayDecisionReason.SUBJECT_INACTIVE
    elif subject.remote_sync_status != GatewaySyncStatus.RESOLVED:
        reason = GatewayDecisionReason.REMOTE_STATE_UNRESOLVED
    elif deny is not None and deny.denied:
        reason = GatewayDecisionReason.EXPLICIT_DENY
    elif (
        not isinstance(subject.roles, list)
        or not all(isinstance(role, str) and ROLE_PATTERN.fullmatch(role) for role in subject.roles)
        or DEFAULT_GATEWAY_ROLE not in subject.roles
        or len(set(subject.roles)) != len(subject.roles)
    ):
        reason = GatewayDecisionReason.INVALID_POLICY
    elif service.required_role not in subject.roles:
        reason = GatewayDecisionReason.ROLE_REQUIRED
    elif subject.kratos_identity_id is None:
        reason = GatewayDecisionReason.IDENTITY_UNBOUND
    return _refused(reason, subject_revision, service_revision, pair_revision) if reason else None


def _evidence_refusal(evidence: KratosIdentityEvidence) -> GatewayDecisionReason | None:
    """Why the live account may not be admitted, or None when it may."""
    if not evidence.active:
        return GatewayDecisionReason.IDENTITY_INACTIVE
    if not evidence.email_verified:
        return GatewayDecisionReason.IDENTITY_UNVERIFIED
    if not evidence.password_enrolled:
        return GatewayDecisionReason.PASSWORD_NOT_ENROLLED
    return None


async def _decide_from_row(
    configuration: Settings,
    subject_id: UUID,
    row: PolicyRow,
) -> GatewayPolicyDecision:
    subject, service, deny = row
    refusal = _policy_refusal(row)
    subject_revision = subject.revision
    service_revision = service.revision
    pair_revision = deny.revision if deny is not None else 0
    if refusal is not None:
        return refusal
    try:
        evidence = await get_identity_evidence(configuration, subject_id, subject.invited_email)
    except KratosIdentityEmailMismatchError:
        # A definitive answer about the account, not an outage of the authority.
        return _refused(
            GatewayDecisionReason.IDENTITY_EMAIL_MISMATCH, subject_revision, service_revision, pair_revision
        )
    except KratosIdentityNotFoundError:
        return _refused(GatewayDecisionReason.IDENTITY_NOT_FOUND, subject_revision, service_revision, pair_revision)
    if reason := _evidence_refusal(evidence):
        return _refused(reason, subject_revision, service_revision, pair_revision)
    return GatewayPolicyDecision(
        True, GatewayDecisionReason.ALLOWED, subject_revision, service_revision, pair_revision
    )


async def _decide(
    session: AsyncSession,
    configuration: Settings,
    subject_id: UUID,
    service_id: str,
) -> GatewayPolicyDecision:
    if not SERVICE_SLUG_PATTERN.fullmatch(service_id):
        return _refused(GatewayDecisionReason.INVALID_SERVICE)
    policy_token = configuration.gateway_policy_token
    if (
        not configuration.kratos_admin_url
        or (policy_token is not None and not policy_token.strip())
        or (policy_token is None and not gateway_trust_configured(configuration))
    ):
        return _refused(GatewayDecisionReason.POLICY_NOT_CONFIGURED)
    row = await _load_policy_row(session, subject_id, service_id)
    # Give the pooled connection back before the Kratos call. The loaded rows stay
    # readable after close, and the session reconnects if the caller queries again.
    await session.close()
    if row is None:
        return _refused(GatewayDecisionReason.MISSING_POLICY)
    return await _decide_from_row(configuration, subject_id, row)


async def check_service_access(
    session: AsyncSession,
    configuration: Settings,
    subject_id: UUID,
    service_id: str,
) -> GatewayPolicyDecision:
    """Decide from current DB policy and live Kratos evidence; errors deny."""
    started = time.monotonic()
    try:
        async with asyncio.timeout(POLICY_DECISION_TIMEOUT_SECONDS):
            decision = await _decide(session, configuration, subject_id, service_id)
    except Exception:
        decision = _refused(GatewayDecisionReason.AUTHORITY_UNAVAILABLE)
    if not decision.allowed:
        service_label = service_id if SERVICE_SLUG_PATTERN.fullmatch(service_id) else "invalid"
        LOGGER.warning(
            "gateway_policy_refused",
            extra={
                GatewayField.REASON: decision.reason,
                GatewayField.SERVICE_ID: service_label,
                GatewayField.ELAPSED_MS: round((time.monotonic() - started) * 1000),
            },
        )
    return decision
