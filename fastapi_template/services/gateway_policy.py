"""Live service-admission decisions for HTTP and Socket.IO gateway callers."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import cast
from uuid import UUID

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from fastapi_template.core.config import Settings
from fastapi_template.models.gateway_policy import (
    DEFAULT_GATEWAY_ROLE,
    ROLE_PATTERN,
    SERVICE_SLUG_PATTERN,
    GatewayDeny,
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


@dataclass(frozen=True)
class GatewayPolicyDecision:
    """Admission result and scoped revisions used by local socket renewals."""

    allowed: bool
    reason: str
    subject_revision: int
    service_revision: int
    pair_revision: int


PolicyRow = tuple[GatewaySubject, GatewayService, GatewayDeny | None]


def _refused(
    reason: str,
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
    reason: str | None = None
    if not service.enabled:
        reason = "service_disabled"
    elif subject.state != GatewaySubjectState.ACTIVE:
        reason = "subject_inactive"
    elif subject.remote_sync_status != GatewaySyncStatus.RESOLVED:
        reason = "remote_state_unresolved"
    elif deny is not None and deny.denied:
        reason = "explicit_deny"
    elif (
        not isinstance(subject.roles, list)
        or not all(isinstance(role, str) and ROLE_PATTERN.fullmatch(role) for role in subject.roles)
        or DEFAULT_GATEWAY_ROLE not in subject.roles
        or len(set(subject.roles)) != len(subject.roles)
    ):
        reason = "invalid_policy"
    elif service.required_role not in subject.roles:
        reason = "role_required"
    elif subject.kratos_identity_id is None:
        reason = "identity_unbound"
    return _refused(reason, subject_revision, service_revision, pair_revision) if reason else None


def _evidence_refusal(evidence: KratosIdentityEvidence) -> str | None:
    """Why the live account may not be admitted, or None when it may."""
    if not evidence.active:
        return "identity_inactive"
    if not evidence.email_verified:
        return "identity_unverified"
    if not evidence.password_enrolled:
        return "password_not_enrolled"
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
        return _refused("identity_email_mismatch", subject_revision, service_revision, pair_revision)
    except KratosIdentityNotFoundError:
        return _refused("identity_not_found", subject_revision, service_revision, pair_revision)
    if reason := _evidence_refusal(evidence):
        return _refused(reason, subject_revision, service_revision, pair_revision)
    return GatewayPolicyDecision(True, "allowed", subject_revision, service_revision, pair_revision)


async def _decide(
    session: AsyncSession,
    configuration: Settings,
    subject_id: UUID,
    service_id: str,
) -> GatewayPolicyDecision:
    if not SERVICE_SLUG_PATTERN.fullmatch(service_id):
        return _refused("invalid_service")
    if not configuration.kratos_admin_url or not configuration.gateway_policy_token:
        return _refused("policy_not_configured")
    row = await _load_policy_row(session, subject_id, service_id)
    # Give the pooled connection back before the Kratos call. The loaded rows stay
    # readable after close, and the session reconnects if the caller queries again.
    await session.close()
    if row is None:
        return _refused("missing_policy")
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
        decision = _refused("authority_unavailable")
    if not decision.allowed:
        service_label = service_id if SERVICE_SLUG_PATTERN.fullmatch(service_id) else "invalid"
        LOGGER.warning(
            "gateway_policy_refused",
            extra={
                "reason": decision.reason,
                "service_id": service_label,
                "elapsed_ms": round((time.monotonic() - started) * 1000),
            },
        )
    return decision
