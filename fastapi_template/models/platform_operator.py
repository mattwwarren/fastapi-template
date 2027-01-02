"""Private storage for platform operators and cross-domain identity claims."""

from __future__ import annotations

import enum
from datetime import datetime
from typing import ClassVar
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlmodel import Field

from fastapi_template.models.base import TimestampedTable


class PlatformRole(enum.StrEnum):
    """Closed set of platform roles, separate from tenant membership roles."""

    PLATFORM_ADMIN = "PLATFORM_ADMIN"
    PLATFORM_SUPERADMIN = "PLATFORM_SUPERADMIN"


class PlatformOperator(TimestampedTable, table=True):
    """Dedicated platform principal bound to one verified external identity."""

    __tablename__ = "platform_operator"

    issuer: str = Field(sa_column=sa.Column(sa.Text(), nullable=False))
    subject: str | None = Field(default=None, sa_column=sa.Column(sa.Text(), nullable=True))
    kratos_identity_id: UUID | None = Field(
        default=None,
        sa_column=sa.Column(PGUUID(as_uuid=True), nullable=True),
    )
    role: PlatformRole = Field(
        sa_column=sa.Column(
            sa.Enum(
                PlatformRole,
                name="platform_role",
                native_enum=False,
                values_callable=lambda enum_type: [item.value for item in enum_type],
            ),
            nullable=False,
        )
    )
    revoked_at: datetime | None = Field(
        default=None,
        sa_column=sa.Column(sa.DateTime(timezone=True), nullable=True),
    )

    __table_args__ = (
        sa.CheckConstraint("length(btrim(issuer)) > 0", name="ck_platform_operator_issuer_nonblank"),
        sa.CheckConstraint(
            "(subject IS NOT NULL AND length(btrim(subject)) > 0 AND kratos_identity_id IS NULL) "
            "OR (subject IS NULL AND kratos_identity_id IS NOT NULL)",
            name="ck_platform_operator_identity_shape",
        ),
        sa.CheckConstraint(
            "role IN ('PLATFORM_ADMIN', 'PLATFORM_SUPERADMIN')",
            name="ck_platform_operator_role",
        ),
        sa.UniqueConstraint("issuer", "subject", name="uq_platform_operator_issuer_subject"),
        sa.UniqueConstraint("kratos_identity_id", name="uq_platform_operator_kratos_identity_id"),
    )

    pii: ClassVar[bool] = True


class IdentityClaim(TimestampedTable, table=True):
    """Transactional ownership record that prevents cross-domain identity reuse."""

    __tablename__ = "identity_claim"

    issuer: str | None = Field(default=None, sa_column=sa.Column(sa.Text(), nullable=True))
    subject: str | None = Field(default=None, sa_column=sa.Column(sa.Text(), nullable=True))
    kratos_identity_id: UUID | None = Field(
        default=None,
        sa_column=sa.Column(PGUUID(as_uuid=True), nullable=True),
    )
    provider_identity_id: UUID | None = Field(
        default=None,
        sa_column=sa.Column(
            PGUUID(as_uuid=True),
            sa.ForeignKey("provider_identity.id", ondelete="CASCADE"),
            nullable=True,
        ),
    )
    app_user_id: UUID | None = Field(
        default=None,
        sa_column=sa.Column(
            PGUUID(as_uuid=True),
            sa.ForeignKey("app_user.id", ondelete="CASCADE"),
            nullable=True,
        ),
    )
    platform_operator_id: UUID | None = Field(
        default=None,
        sa_column=sa.Column(
            PGUUID(as_uuid=True),
            sa.ForeignKey("platform_operator.id", ondelete="CASCADE"),
            nullable=True,
        ),
    )

    __table_args__ = (
        sa.CheckConstraint(
            "(issuer IS NOT NULL AND length(btrim(issuer)) > 0 "
            "AND subject IS NOT NULL AND length(btrim(subject)) > 0 AND kratos_identity_id IS NULL) "
            "OR (issuer IS NULL AND subject IS NULL AND kratos_identity_id IS NOT NULL)",
            name="ck_identity_claim_key_shape",
        ),
        sa.CheckConstraint(
            "num_nonnulls(provider_identity_id, app_user_id, platform_operator_id) = 1 "
            "AND ((provider_identity_id IS NOT NULL AND issuer IS NOT NULL AND subject IS NOT NULL "
            "AND kratos_identity_id IS NULL) "
            "OR (app_user_id IS NOT NULL AND issuer IS NULL AND subject IS NULL "
            "AND kratos_identity_id IS NOT NULL) "
            "OR (platform_operator_id IS NOT NULL))",
            name="ck_identity_claim_owner_shape",
        ),
        sa.UniqueConstraint("issuer", "subject", name="uq_identity_claim_issuer_subject"),
        sa.UniqueConstraint("kratos_identity_id", name="uq_identity_claim_kratos_identity_id"),
        sa.UniqueConstraint("provider_identity_id", name="uq_identity_claim_provider_identity_id"),
        sa.UniqueConstraint("app_user_id", name="uq_identity_claim_app_user_id"),
        sa.UniqueConstraint("platform_operator_id", name="uq_identity_claim_platform_operator_id"),
    )

    pii: ClassVar[bool] = True
