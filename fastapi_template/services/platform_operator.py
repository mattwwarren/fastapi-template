"""Binding and lookup for separately provisioned platform operators."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from fastapi_template.core.auth import IdentityNamespace, _VerifiedIdentity
from fastapi_template.models.platform_operator import PlatformOperator, PlatformRole

IDENTITY_UNAVAILABLE_MESSAGE = "External identity is unavailable."
EXTERNAL_IDENTITY_CLAIM_CONSTRAINT = "uq_external_identity_claim"


def is_external_identity_claim_conflict(error: IntegrityError) -> bool:
    """Return true only for the sanitized cross-domain claim conflict."""
    original = error.orig
    sqlstate = getattr(original, "sqlstate", getattr(original, "pgcode", None))
    diagnostic = getattr(original, "diag", None)
    constraint_name = getattr(diagnostic, "constraint_name", None)
    return sqlstate == "23505" and constraint_name == EXTERNAL_IDENTITY_CLAIM_CONSTRAINT


def _verified_identity_key(identity: _VerifiedIdentity) -> tuple[str, str | None, UUID | None]:
    """Validate an internal verified identity and return its normalized storage key."""
    if not isinstance(identity, _VerifiedIdentity):
        msg = "A verified identity is required"
        raise TypeError(msg)
    issuer = identity.issuer
    subject = identity.subject
    if not isinstance(issuer, str) or not issuer.strip():
        msg = "A nonblank verified issuer is required"
        raise ValueError(msg)
    if not isinstance(subject, str) or not subject.strip():
        msg = "A nonblank verified subject is required"
        raise ValueError(msg)
    if not isinstance(identity.namespace, IdentityNamespace):
        msg = "A supported verified identity namespace is required"
        raise TypeError(msg)

    if identity.namespace == IdentityNamespace.DIRECT:
        return issuer, subject, None
    if identity.namespace == IdentityNamespace.KRATOS:
        try:
            identity_id = UUID(subject)
        except ValueError as error:
            msg = "A valid Kratos UUID is required"
            raise ValueError(msg) from error
        return issuer, None, identity_id
    msg = "A supported verified identity namespace is required"
    raise ValueError(msg)


async def bind_platform_operator(
    session: AsyncSession,
    identity: _VerifiedIdentity,
    role: PlatformRole,
) -> PlatformOperator:
    """Stage one explicit operator binding and flush without committing."""
    if not isinstance(role, PlatformRole):
        msg = "A platform role enum value is required"
        raise TypeError(msg)
    issuer, subject, kratos_identity_id = _verified_identity_key(identity)
    operator = PlatformOperator(
        issuer=issuer,
        subject=subject,
        kratos_identity_id=kratos_identity_id,
        role=role,
    )
    session.add(operator)
    await session.flush()
    return operator


async def get_active_platform_operator(
    session: AsyncSession,
    identity: _VerifiedIdentity,
) -> PlatformOperator | None:
    """Read fresh active authority for the exact verified issuer and subject."""
    issuer, subject, kratos_identity_id = _verified_identity_key(identity)
    statement = select(PlatformOperator).where(
        col(PlatformOperator.issuer) == issuer,
        col(PlatformOperator.revoked_at).is_(None),
    )
    if kratos_identity_id is not None:
        statement = statement.where(col(PlatformOperator.kratos_identity_id) == kratos_identity_id)
    else:
        statement = statement.where(col(PlatformOperator.subject) == subject)
    result = await session.execute(statement.execution_options(populate_existing=True))
    return result.scalar_one_or_none()


def can_manage_customer_access(operator: PlatformOperator | None) -> bool:
    """Whether a fresh, active platform principal may manage customer access."""
    return (
        isinstance(operator, PlatformOperator)
        and operator.revoked_at is None
        and isinstance(operator.role, PlatformRole)
        and operator.role in {PlatformRole.PLATFORM_ADMIN, PlatformRole.PLATFORM_SUPERADMIN}
    )


def can_manage_platform_operators(operator: PlatformOperator | None) -> bool:
    """Whether a fresh, active superadmin may manage platform operators."""
    return (
        isinstance(operator, PlatformOperator)
        and operator.revoked_at is None
        and isinstance(operator.role, PlatformRole)
        and operator.role is PlatformRole.PLATFORM_SUPERADMIN
    )
