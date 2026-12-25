"""Private, service-scoped gateway admission policy tables."""

from __future__ import annotations

import re
from datetime import datetime
from enum import StrEnum
from typing import ClassVar
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Mapper
from sqlalchemy.orm.attributes import get_history
from sqlmodel import Field

from fastapi_template.models.base import TimestampedTable

DEFAULT_GATEWAY_ROLE = "member"
# Service IDs and role names share one literal slug shape, here and in the database.
SERVICE_SLUG_PATTERN = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
ROLE_PATTERN = SERVICE_SLUG_PATTERN


class GatewaySubjectState(StrEnum):
    """Lifecycle state of an invited gateway identity."""

    PENDING = "pending"
    ACTIVE = "active"
    DISABLED = "disabled"


class GatewaySyncStatus(StrEnum):
    """Whether policy and remote Kratos account state have converged."""

    RESOLVED = "resolved"
    PENDING = "pending"
    UNCERTAIN = "uncertain"
    FAILED = "failed"


class GatewayIntentStatus(StrEnum):
    """Durable state of a remote operation attempt."""

    PENDING = "pending"
    IN_FLIGHT = "in_flight"
    UNCERTAIN = "uncertain"
    COMPLETED = "completed"
    FAILED = "failed"
    SUPERSEDED = "superseded"


class GatewayIntentOperation(StrEnum):
    """Operator action that owns a remote intent."""

    INVITE = "invite"
    REINVITE = "reinvite"
    RECOVER = "recover"
    DEACTIVATE = "deactivate"
    REACTIVATE = "reactivate"
    CORRECT = "correct"


class GatewayIntentStep(StrEnum):
    """One bounded Kratos call."""

    CREATE_IDENTITY = "create_identity"
    SET_IDENTITY_STATE = "set_identity_state"
    REVOKE_SESSIONS = "revoke_sessions"
    ISSUE_RECOVERY_CODE = "issue_recovery_code"


class GatewayRemoteState(StrEnum):
    """Effect one remote intent is meant to have in Kratos."""

    ACTIVE = "active"
    ACTIVE_UNVERIFIED = "active_unverified"
    INACTIVE = "inactive"
    SESSIONS_REVOKED = "sessions_revoked"
    RECOVERY_ISSUED = "recovery_issued"


class GatewaySubject(TimestampedTable, table=True):
    """Operator-managed identity and service-role policy, independent of tenants."""

    __tablename__ = "gateway_subject"

    kratos_identity_id: UUID | None = Field(
        default=None,
        sa_type=PGUUID(as_uuid=True),
        sa_column_kwargs={"unique": True, "nullable": True},
        index=True,
    )
    invited_email: str = Field(sa_type=sa.Text(), nullable=False)
    state: GatewaySubjectState = Field(
        default=GatewaySubjectState.PENDING,
        sa_column=sa.Column(sa.String(length=16), nullable=False, server_default=GatewaySubjectState.PENDING.value),
    )
    invitation_expires_at: datetime = Field(sa_type=sa.DateTime(timezone=True), nullable=False)
    roles: list[str] = Field(
        default_factory=lambda: [DEFAULT_GATEWAY_ROLE],
        sa_type=JSONB,
        sa_column_kwargs={"nullable": False, "server_default": sa.text("'[\"member\"]'::jsonb")},
    )
    revision: int = Field(default=1, nullable=False, ge=1)
    remote_sync_status: GatewaySyncStatus = Field(
        default=GatewaySyncStatus.PENDING,
        sa_column=sa.Column(sa.String(length=16), nullable=False, server_default=GatewaySyncStatus.PENDING.value),
    )
    invitation_generation: int = Field(default=1, nullable=False, ge=1)

    __table_args__ = (
        sa.CheckConstraint("state IN ('pending', 'active', 'disabled')", name="ck_gateway_subject_state"),
        sa.CheckConstraint(
            "remote_sync_status IN ('resolved', 'pending', 'uncertain', 'failed')",
            name="ck_gateway_subject_sync_status",
        ),
        sa.CheckConstraint("revision > 0", name="ck_gateway_subject_revision_positive"),
        sa.CheckConstraint("invitation_generation > 0", name="ck_gateway_subject_generation_positive"),
        sa.CheckConstraint("jsonb_typeof(roles) = 'array'", name="ck_gateway_subject_roles_array"),
        sa.CheckConstraint(f"roles @> '[\"{DEFAULT_GATEWAY_ROLE}\"]'::jsonb", name="ck_gateway_subject_roles_member"),
        # Only an invitation that is still being created may lack an identity.
        sa.CheckConstraint("state = 'pending' OR kratos_identity_id IS NOT NULL", name="ck_gateway_subject_bound"),
    )

    pii: ClassVar[bool] = True


class GatewayService(TimestampedTable, table=True):
    """Explicit service enrollment and minimum gateway role."""

    __tablename__ = "gateway_service"

    service_id: str = Field(sa_type=sa.String(length=63), nullable=False, unique=True, index=True)
    required_role: str = Field(default=DEFAULT_GATEWAY_ROLE, sa_type=sa.String(length=63), nullable=False)
    enabled: bool = Field(
        default=True,
        sa_column=sa.Column(sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    revision: int = Field(default=1, nullable=False, ge=1)

    __table_args__ = (
        sa.CheckConstraint(f"service_id ~ '{SERVICE_SLUG_PATTERN.pattern}'", name="ck_gateway_service_slug"),
        sa.CheckConstraint(f"required_role ~ '{ROLE_PATTERN.pattern}'", name="ck_gateway_service_required_role"),
        sa.CheckConstraint("revision > 0", name="ck_gateway_service_revision_positive"),
    )


class GatewayDeny(TimestampedTable, table=True):
    """Retained per-subject, per-service deny state for revision tracking."""

    __tablename__ = "gateway_deny"

    subject_id: UUID = Field(
        sa_column=sa.Column(
            PGUUID(as_uuid=True),
            sa.ForeignKey("gateway_subject.id", ondelete="CASCADE"),
            nullable=False,
        ),
    )
    service_id: UUID = Field(
        sa_column=sa.Column(
            PGUUID(as_uuid=True),
            sa.ForeignKey("gateway_service.id", ondelete="CASCADE"),
            nullable=False,
        ),
    )
    denied: bool = Field(
        default=True,
        sa_column=sa.Column(sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    revision: int = Field(default=1, nullable=False, ge=1)

    __table_args__ = (
        sa.UniqueConstraint("subject_id", "service_id", name="uq_gateway_deny_subject_service"),
        sa.Index("ix_gateway_deny_service_subject", "service_id", "subject_id"),
        sa.CheckConstraint("revision > 0", name="ck_gateway_deny_revision_positive"),
    )


class GatewayRemoteIntent(TimestampedTable, table=True):
    """Revision-bound remote work; secrets and raw Kratos payloads are never stored."""

    __tablename__ = "gateway_remote_intent"

    subject_id: UUID = Field(
        sa_column=sa.Column(
            PGUUID(as_uuid=True),
            sa.ForeignKey("gateway_subject.id", ondelete="CASCADE"),
            nullable=False,
        ),
    )
    operation: str = Field(sa_type=sa.String(length=32), nullable=False)
    step: str = Field(sa_type=sa.String(length=32), nullable=False)
    expected_subject_revision: int = Field(nullable=False, ge=1)
    expected_local_state: GatewaySubjectState = Field(sa_column=sa.Column(sa.String(length=16), nullable=False))
    intended_remote_state: str = Field(sa_type=sa.String(length=32), nullable=False)
    identity_binding: UUID | None = Field(default=None, sa_type=PGUUID(as_uuid=True), nullable=True)
    invitation_generation: int = Field(nullable=False, ge=1)
    # Set only for work on a pending invitation, whose window bounds it.
    invitation_expires_at: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True), nullable=True)
    initiated_by: str = Field(sa_type=sa.String(length=41), nullable=False)
    status: GatewayIntentStatus = Field(
        default=GatewayIntentStatus.PENDING,
        sa_column=sa.Column(sa.String(length=16), nullable=False, server_default=GatewayIntentStatus.PENDING.value),
    )
    attempt_number: int = Field(default=0, nullable=False, ge=0)
    attempt_id: UUID | None = Field(default=None, sa_type=PGUUID(as_uuid=True), nullable=True)
    claim_expires_at: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True), nullable=True)
    safe_outcome: str | None = Field(default=None, sa_type=sa.String(length=64), nullable=True)
    reconciliation_metadata: dict[str, object] = Field(
        default_factory=dict,
        sa_type=JSONB,
        sa_column_kwargs={"nullable": False, "server_default": sa.text("'{}'::jsonb")},
    )

    __table_args__ = (
        sa.UniqueConstraint(
            "subject_id",
            "expected_subject_revision",
            "operation",
            "step",
            name="uq_gateway_intent_subject_revision_operation_step",
        ),
        sa.Index("ix_gateway_remote_intent_unresolved", "status", "created_at"),
        sa.CheckConstraint(
            "status IN ('pending', 'in_flight', 'uncertain', 'completed', 'failed', 'superseded')",
            name="ck_gateway_remote_intent_status",
        ),
        sa.CheckConstraint(
            "expected_local_state IN ('pending', 'active', 'disabled')",
            name="ck_gateway_remote_intent_local_state",
        ),
        sa.CheckConstraint("attempt_number >= 0", name="ck_gateway_remote_intent_attempt_nonnegative"),
        sa.CheckConstraint("expected_subject_revision > 0", name="ck_gateway_remote_intent_revision_positive"),
    )


# Completed, failed and superseded work is final. An answer that arrives for it is
# audited, never allowed to reopen it.
INTENT_TRANSITIONS: dict[str, frozenset[str]] = {
    GatewayIntentStatus.PENDING: frozenset({GatewayIntentStatus.IN_FLIGHT, GatewayIntentStatus.SUPERSEDED}),
    GatewayIntentStatus.IN_FLIGHT: frozenset(
        {
            GatewayIntentStatus.PENDING,
            GatewayIntentStatus.UNCERTAIN,
            GatewayIntentStatus.COMPLETED,
            GatewayIntentStatus.FAILED,
            GatewayIntentStatus.SUPERSEDED,
        }
    ),
    GatewayIntentStatus.UNCERTAIN: frozenset(
        {
            GatewayIntentStatus.PENDING,
            GatewayIntentStatus.COMPLETED,
            GatewayIntentStatus.FAILED,
            GatewayIntentStatus.SUPERSEDED,
        }
    ),
}


@event.listens_for(GatewayRemoteIntent, "before_update")
def _require_valid_transition(
    _mapper: Mapper[GatewayRemoteIntent], _connection: Connection, target: GatewayRemoteIntent
) -> None:
    history = get_history(target, "status")
    for old in history.deleted or ():
        for new in history.added or ():
            if new != old and new not in INTENT_TRANSITIONS.get(old, frozenset()):
                msg = f"gateway intent cannot move from {old} to {new}"
                raise ValueError(msg)
