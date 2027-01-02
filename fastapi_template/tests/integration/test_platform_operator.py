"""Database and service contract for private platform operator identities."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import cast
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, insert, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import SQLModel, col

from fastapi_template.core.auth import IdentityNamespace, _VerifiedIdentity
from fastapi_template.models.membership import Membership, MembershipRole
from fastapi_template.models.organization import Organization
from fastapi_template.models.platform_operator import IdentityClaim, PlatformOperator, PlatformRole
from fastapi_template.models.user import ProviderIdentity, User
from fastapi_template.services.identity_service import IdentityResolver
from fastapi_template.services.platform_operator import (
    bind_platform_operator,
    can_manage_customer_access,
    can_manage_platform_operators,
    get_active_platform_operator,
    is_external_identity_claim_conflict,
)
from fastapi_template.tests.conftest import wait_for_session_blocker


def _identity(
    namespace: IdentityNamespace,
    subject: str,
    issuer: str | None = "https://issuer.example/",
) -> _VerifiedIdentity:
    return _VerifiedIdentity(
        subject=subject,
        issuer=issuer,
        email=None,
        organization_id=None,
        namespace=namespace,
        auth_source="platform-operator-test",
    )


async def _expect_claim_conflict(session: AsyncSession, identity: _VerifiedIdentity) -> None:
    with pytest.raises(IntegrityError) as raised:
        async with session.begin_nested():
            await bind_platform_operator(session, identity, PlatformRole.PLATFORM_ADMIN)
    assert is_external_identity_claim_conflict(raised.value)
    diagnostic = getattr(getattr(raised.value.orig, "diag", None), "message_primary", None)
    assert diagnostic == "External identity is unavailable."


async def _wait_for_tagged_claim_blocker(
    sessions: async_sessionmaker[AsyncSession],
    tag: str,
    holder_pid: int,
) -> int:
    """Match one tagged customer backend to the operator lock holder."""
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
                assert len(pids) == 1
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


async def _insert_invalid_membership(session: AsyncSession, membership: Membership) -> None:
    async with session.begin_nested():
        session.add(membership)
        await session.flush()


async def _insert_conflicting_provider_identity(
    session: AsyncSession,
    user: User,
    issuer: str,
    subject: str,
) -> None:
    assert user.id is not None
    async with session.begin_nested():
        session.add(ProviderIdentity(user_id=user.id, issuer=issuer, subject=subject))
        await session.flush()


@dataclass(frozen=True)
class _CustomerClaimCase:
    """Prepared customer rows for one direct or Kratos claim mutation."""

    mutation: str
    identity: _VerifiedIdentity
    user_id: UUID
    provider_identity_id: UUID | None
    inserted_user_email: str


async def _prepare_customer_claim_case(
    sessions: async_sessionmaker[AsyncSession], mutation: str
) -> _CustomerClaimCase:
    issuer = "https://race.example/"
    namespace = IdentityNamespace.DIRECT if mutation.startswith("direct-") else IdentityNamespace.KRATOS
    subject = f"race-{uuid4()}" if namespace == IdentityNamespace.DIRECT else str(uuid4())
    identity = _identity(
        namespace, subject, issuer if namespace == IdentityNamespace.DIRECT else "https://ory.example/"
    )
    async with sessions() as setup:
        user = User(email=f"race-customer-{uuid4()}@example.test", name="Race customer")
        setup.add(user)
        await setup.flush()
        assert user.id is not None
        provider_identity_id: UUID | None = None
        if mutation == "direct-update":
            provider = ProviderIdentity(
                user_id=user.id,
                issuer=issuer,
                subject=f"old-{uuid4()}",
            )
            setup.add(provider)
            await setup.flush()
            assert provider.id is not None
            provider_identity_id = provider.id
        await setup.commit()
        return _CustomerClaimCase(
            mutation=mutation,
            identity=identity,
            user_id=user.id,
            provider_identity_id=provider_identity_id,
            inserted_user_email=f"race-inserted-{uuid4()}@example.test",
        )


async def _apply_customer_claim_mutation(session: AsyncSession, case: _CustomerClaimCase) -> None:
    """Flush one real customer insert or identity-key update."""
    identity = case.identity
    if case.mutation == "direct-insert":
        assert identity.issuer is not None
        session.add(ProviderIdentity(user_id=case.user_id, issuer=identity.issuer, subject=identity.subject))
    elif case.mutation == "direct-update":
        assert identity.issuer is not None
        assert case.provider_identity_id is not None
        provider = await session.get(ProviderIdentity, case.provider_identity_id)
        assert provider is not None
        provider.issuer = identity.issuer
        provider.subject = identity.subject
    elif case.mutation == "kratos-insert":
        session.add(
            User(
                email=case.inserted_user_email,
                name="Inserted Kratos customer",
                kratos_identity_id=UUID(identity.subject),
            )
        )
    elif case.mutation == "kratos-update":
        user = await session.get(User, case.user_id)
        assert user is not None
        user.kratos_identity_id = UUID(identity.subject)
    else:
        msg = f"Unknown identity claim mutation: {case.mutation}"
        raise AssertionError(msg)
    await session.flush()


async def _perform_customer_claim_mutation(
    sessions: async_sessionmaker[AsyncSession],
    case: _CustomerClaimCase,
    tag: str | None,
) -> IntegrityError | None:
    async with sessions() as writer:
        try:
            async with writer.begin():
                if tag is not None:
                    await writer.execute(text("SELECT set_config('application_name', :tag, true)"), {"tag": tag})
                await _apply_customer_claim_mutation(writer, case)
        except IntegrityError as error:
            return error
    return None


async def _perform_operator_claim(
    sessions: async_sessionmaker[AsyncSession], identity: _VerifiedIdentity, tag: str
) -> IntegrityError | None:
    async with sessions() as writer:
        try:
            async with writer.begin():
                await writer.execute(text("SELECT set_config('application_name', :tag, true)"), {"tag": tag})
                await bind_platform_operator(writer, identity, PlatformRole.PLATFORM_ADMIN)
        except IntegrityError as error:
            return error
    return None


async def _assert_claim_winner(
    sessions: async_sessionmaker[AsyncSession], case: _CustomerClaimCase, expected_operator: bool
) -> None:
    async with sessions() as outcome:
        operator = await get_active_platform_operator(outcome, case.identity)
        claims = list(
            (
                await outcome.scalars(
                    select(IdentityClaim).where(
                        col(IdentityClaim.issuer) == case.identity.issuer,
                        col(IdentityClaim.subject) == case.identity.subject,
                    )
                    if case.identity.namespace == IdentityNamespace.DIRECT
                    else select(IdentityClaim).where(
                        col(IdentityClaim.kratos_identity_id) == UUID(case.identity.subject)
                    )
                )
            ).all()
        )
    assert (operator is not None) is expected_operator
    assert len(claims) == 1
    claim = claims[0]
    assert (claim.platform_operator_id is not None) is expected_operator
    if expected_operator:
        assert operator is not None
        assert claim.platform_operator_id == operator.id
    elif case.identity.namespace == IdentityNamespace.DIRECT:
        assert claim.provider_identity_id is not None
    else:
        assert claim.app_user_id is not None


async def test_operator_roles_and_active_lookup_are_separate_from_tenant_roles(
    session: AsyncSession,
) -> None:
    admin_identity = _identity(IdentityNamespace.DIRECT, "admin-subject")
    superadmin_identity = _identity(IdentityNamespace.DIRECT, "superadmin-subject")
    admin = await bind_platform_operator(session, admin_identity, PlatformRole.PLATFORM_ADMIN)
    superadmin = await bind_platform_operator(session, superadmin_identity, PlatformRole.PLATFORM_SUPERADMIN)

    assert admin.pii is True
    assert can_manage_customer_access(admin) is True
    assert can_manage_platform_operators(admin) is False
    assert can_manage_customer_access(superadmin) is True
    assert can_manage_platform_operators(superadmin) is True
    assert can_manage_customer_access(cast(PlatformOperator, "PLATFORM_ADMIN")) is False
    assert can_manage_platform_operators(None) is False

    await session.commit()
    active = await get_active_platform_operator(session, admin_identity)
    assert active is not None
    assert active.id == admin.id
    assert (
        await get_active_platform_operator(session, _identity(IdentityNamespace.DIRECT, "admin-subject", "other"))
        is None
    )

    admin.role = PlatformRole.PLATFORM_SUPERADMIN
    await session.commit()
    assert can_manage_platform_operators(admin) is True
    role_change_customer = User(email=f"role-change-{uuid4()}@example.test", name="Role change customer")
    session.add(role_change_customer)
    await session.flush()
    with pytest.raises(IntegrityError) as role_change_conflict:
        await _insert_conflicting_provider_identity(
            session, role_change_customer, "https://issuer.example/", "admin-subject"
        )
    assert is_external_identity_claim_conflict(role_change_conflict.value)

    admin.revoked_at = datetime.now(UTC)
    await session.commit()
    assert await get_active_platform_operator(session, admin_identity) is None
    assert (
        await session.scalar(select(IdentityClaim).where(col(IdentityClaim.platform_operator_id) == admin.id))
        is not None
    )
    revoked_customer = User(email=f"revoked-{uuid4()}@example.test", name="Revoked identity customer")
    session.add(revoked_customer)
    await session.flush()
    with pytest.raises(IntegrityError) as revoked_conflict:
        await _insert_conflicting_provider_identity(
            session, revoked_customer, "https://issuer.example/", "admin-subject"
        )
    assert is_external_identity_claim_conflict(revoked_conflict.value)


async def test_binding_rejects_unverified_or_invalid_identity_inputs(session: AsyncSession) -> None:
    valid_direct = _identity(IdentityNamespace.DIRECT, "valid-subject")
    invalid_identities = (
        _identity(IdentityNamespace.DIRECT, "subject", None),
        _identity(IdentityNamespace.DIRECT, "subject", "  "),
        _identity(IdentityNamespace.DIRECT, "  "),
        _identity(IdentityNamespace.KRATOS, "not-a-uuid"),
        _identity(cast(IdentityNamespace, "other"), "subject"),
    )
    for identity in invalid_identities[:-1]:
        with pytest.raises(ValueError, match="required"):
            await bind_platform_operator(session, identity, PlatformRole.PLATFORM_ADMIN)
    with pytest.raises(TypeError, match="namespace"):
        await bind_platform_operator(session, invalid_identities[-1], PlatformRole.PLATFORM_ADMIN)

    for role in ("PLATFORM_ADMIN", "admin", MembershipRole.OWNER):
        with pytest.raises(TypeError, match="platform role"):
            await bind_platform_operator(session, valid_direct, cast(PlatformRole, role))

    with pytest.raises(TypeError):
        await bind_platform_operator(session, cast(_VerifiedIdentity, object()), PlatformRole.PLATFORM_ADMIN)
    assert await session.scalar(select(col(PlatformOperator.id))) is None

    rolled_back_identity = _identity(IdentityNamespace.DIRECT, f"rolled-back-{uuid4()}")
    async with session.begin_nested() as savepoint:
        staged = await bind_platform_operator(session, rolled_back_identity, PlatformRole.PLATFORM_ADMIN)
        assert staged.id is not None
        await savepoint.rollback()
    assert await get_active_platform_operator(session, rolled_back_identity) is None
    assert (
        await session.scalar(
            select(col(IdentityClaim.id)).where(
                col(IdentityClaim.issuer) == rolled_back_identity.issuer,
                col(IdentityClaim.subject) == rolled_back_identity.subject,
            )
        )
        is None
    )


@pytest.mark.parametrize(
    ("issuer", "subject", "constraint"),
    [
        (" \t\n\r\f\v", "valid-subject", "ck_platform_operator_issuer_nonblank"),
        ("https://issuer.example/", "\t\n\r\f\v", "ck_platform_operator_identity_shape"),
    ],
    ids=["whitespace-issuer", "whitespace-subject"],
)
async def test_operator_database_rejects_whitespace_only_keys(
    session: AsyncSession,
    issuer: str,
    subject: str,
    constraint: str,
) -> None:
    operator_table = SQLModel.metadata.tables["platform_operator"]
    with pytest.raises(IntegrityError) as rejected:
        async with session.begin_nested():
            await session.execute(
                insert(operator_table).values(
                    id=uuid4(),
                    issuer=issuer,
                    subject=subject,
                    role=PlatformRole.PLATFORM_ADMIN.value,
                )
            )

    diagnostic = getattr(getattr(rejected.value.orig, "diag", None), "constraint_name", None)
    assert diagnostic == constraint


@pytest.mark.parametrize(
    ("issuer", "subject"),
    [
        (" \t\n\r\f\v", "valid-subject"),
        ("https://issuer.example/", "\t\n\r\f\v"),
    ],
    ids=["whitespace-issuer", "whitespace-subject"],
)
async def test_identity_claim_database_rejects_whitespace_only_keys(
    session: AsyncSession,
    issuer: str,
    subject: str,
) -> None:
    operator = await bind_platform_operator(
        session,
        _identity(IdentityNamespace.DIRECT, f"claim-owner-{uuid4()}"),
        PlatformRole.PLATFORM_ADMIN,
    )
    assert operator.id is not None
    claim_table = SQLModel.metadata.tables["identity_claim"]
    await session.execute(delete(claim_table).where(claim_table.c.platform_operator_id == operator.id))

    with pytest.raises(IntegrityError) as rejected:
        async with session.begin_nested():
            await session.execute(
                insert(claim_table).values(
                    issuer=issuer,
                    subject=subject,
                    platform_operator_id=operator.id,
                )
            )

    diagnostic = getattr(getattr(rejected.value.orig, "diag", None), "constraint_name", None)
    assert diagnostic == "ck_identity_claim_key_shape"


async def test_operator_database_preserves_nonblank_opaque_key_whitespace(session: AsyncSession) -> None:
    issuer = " \tissuer.example/\n"
    subject = "\nopaque/Case\t"
    operator_id = uuid4()
    operator_table = SQLModel.metadata.tables["platform_operator"]
    await session.execute(
        insert(operator_table).values(
            id=operator_id,
            issuer=issuer,
            subject=subject,
            role=PlatformRole.PLATFORM_ADMIN.value,
        )
    )

    operator = await session.get(PlatformOperator, operator_id)
    assert operator is not None
    assert (operator.issuer, operator.subject) == (issuer, subject)
    claim = await session.scalar(
        select(IdentityClaim).where(
            col(IdentityClaim.platform_operator_id) == operator_id,
        )
    )
    assert claim is not None
    assert (claim.issuer, claim.subject) == (issuer, subject)


async def test_identity_namespaces_preserve_exact_direct_keys_and_canonicalize_kratos_uuid(
    session: AsyncSession,
) -> None:
    uuid_subject = str(uuid4())
    direct_identities = (
        _identity(IdentityNamespace.DIRECT, "opaque/Case", "https://issuer.example"),
        _identity(IdentityNamespace.DIRECT, "opaque/Case", "https://issuer.example/"),
        _identity(IdentityNamespace.DIRECT, "opaque/case", "https://issuer.example/"),
        _identity(IdentityNamespace.DIRECT, uuid_subject, "https://issuer.example/"),
    )
    operators = [
        await bind_platform_operator(session, identity, PlatformRole.PLATFORM_ADMIN) for identity in direct_identities
    ]
    assert len({operator.id for operator in operators}) == 4

    kratos = _identity(IdentityNamespace.KRATOS, uuid_subject.upper())
    kratos_operator = await bind_platform_operator(session, kratos, PlatformRole.PLATFORM_SUPERADMIN)
    assert kratos_operator.kratos_identity_id == UUID(uuid_subject)
    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            await bind_platform_operator(
                session,
                _identity(IdentityNamespace.KRATOS, uuid_subject, "https://another-issuer.example/"),
                PlatformRole.PLATFORM_ADMIN,
            )

    invalid_role = await session.scalar(select(PlatformOperator).where(col(PlatformOperator.id) == kratos_operator.id))
    assert invalid_role is not None
    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            await session.execute(
                update(PlatformOperator).where(col(PlatformOperator.id) == kratos_operator.id).values(role="owner")
            )


async def test_unrelated_claim_owner_uniqueness_violation_propagates(session: AsyncSession) -> None:
    customer = User(email=f"unrelated-claim-{uuid4()}@example.test", name="Unlinked customer")
    session.add(customer)
    await session.flush()
    assert customer.id is not None

    session.add(IdentityClaim(kratos_identity_id=uuid4(), app_user_id=customer.id))
    await session.flush()
    customer.kratos_identity_id = uuid4()

    with pytest.raises(IntegrityError) as duplicate_owner:
        await session.flush()

    diagnostic = getattr(getattr(duplicate_owner.value.orig, "diag", None), "constraint_name", None)
    assert diagnostic == "uq_identity_claim_app_user_id"
    assert not is_external_identity_claim_conflict(duplicate_owner.value)
    await session.rollback()


async def test_claims_reject_customers_and_operators_in_either_order(
    session: AsyncSession,
    tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
    provider_identity_factory: Callable[[UUID, str, str], Awaitable[ProviderIdentity]],
) -> None:
    organization, kratos_user = await tenant_factory(
        "Operator reservation tenant",
        "Enabled customer",
        f"enabled-{uuid4()}@example.test",
        kratos_identity_id=uuid4(),
    )
    assert organization.id is not None
    assert kratos_user.id is not None
    assert kratos_user.kratos_identity_id is not None
    direct_subject = f"direct-{uuid4()}"
    direct_issuer = "https://direct.example/"
    await provider_identity_factory(kratos_user.id, direct_issuer, direct_subject)
    assert await IdentityResolver().resolve_provider(session, direct_issuer, direct_subject) == kratos_user.id
    assert (
        await IdentityResolver().resolve_kratos(session, str(kratos_user.kratos_identity_id), "https://ory.example/")
        == kratos_user.id
    )

    await _expect_claim_conflict(session, _identity(IdentityNamespace.DIRECT, direct_subject, direct_issuer))
    await _expect_claim_conflict(
        session,
        _identity(IdentityNamespace.KRATOS, str(kratos_user.kratos_identity_id), "https://ory.example/"),
    )

    disabled = User(email=f"disabled-{uuid4()}@example.test", name="Disabled", enabled=False)
    session.add(disabled)
    await session.commit()
    assert disabled.id is not None
    disabled_subject = f"disabled-{uuid4()}"
    await provider_identity_factory(disabled.id, direct_issuer, disabled_subject)
    assert await IdentityResolver().resolve_provider(session, direct_issuer, disabled_subject) is None
    await _expect_claim_conflict(session, _identity(IdentityNamespace.DIRECT, disabled_subject, direct_issuer))

    operator_identity = _identity(IdentityNamespace.KRATOS, str(uuid4()), "https://ory.example/")
    operator = await bind_platform_operator(session, operator_identity, PlatformRole.PLATFORM_ADMIN)
    await session.commit()
    assert operator.id is not None
    assert (
        await IdentityResolver().resolve_kratos(session, operator_identity.subject, operator_identity.issuer) is None
    )

    invalid_membership = Membership(
        user_id=operator.id,
        organization_id=organization.id,
        role=MembershipRole.OWNER,
    )
    with pytest.raises(IntegrityError):
        await _insert_invalid_membership(session, invalid_membership)

    reverse_direct = _identity(IdentityNamespace.DIRECT, f"reverse-{uuid4()}", direct_issuer)
    await bind_platform_operator(session, reverse_direct, PlatformRole.PLATFORM_SUPERADMIN)
    await session.commit()
    new_customer = User(email=f"new-customer-{uuid4()}@example.test", name="New customer")
    session.add(new_customer)
    await session.flush()
    assert new_customer.id is not None
    with pytest.raises(IntegrityError) as rejected_customer:
        await _insert_conflicting_provider_identity(session, new_customer, direct_issuer, reverse_direct.subject)
    assert is_external_identity_claim_conflict(rejected_customer.value)


async def test_tenant_membership_roles_never_grant_platform_authority(
    session: AsyncSession,
    tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
    provider_identity_factory: Callable[[UUID, str, str], Awaitable[ProviderIdentity]],
) -> None:
    organization, owner = await tenant_factory(
        "Tenant role separation",
        "Owner customer",
        f"owner-{uuid4()}@example.test",
    )
    assert organization.id is not None
    assert owner.id is not None
    admin = User(email=f"admin-{uuid4()}@example.test", name="Admin customer")
    member = User(email=f"member-{uuid4()}@example.test", name="Member customer")
    session.add_all([admin, member])
    await session.flush()
    assert admin.id is not None
    assert member.id is not None
    session.add_all(
        [
            Membership(user_id=admin.id, organization_id=organization.id, role=MembershipRole.ADMIN),
            Membership(user_id=member.id, organization_id=organization.id, role=MembershipRole.MEMBER),
        ]
    )
    await session.commit()

    issuer = "https://tenant-provider.example/"
    for user in (owner, admin, member):
        assert user.id is not None
        subject = f"customer-{uuid4()}"
        await provider_identity_factory(user.id, issuer, subject)
        assert (
            await get_active_platform_operator(session, _identity(IdentityNamespace.DIRECT, subject, issuer)) is None
        )


async def test_customer_relink_releases_only_its_previous_claim(session: AsyncSession) -> None:
    user = User(email=f"relink-{uuid4()}@example.test", name="Relink target")
    session.add(user)
    await session.flush()
    assert user.id is not None
    old_subject = f"old-{uuid4()}"
    new_subject = f"new-{uuid4()}"
    provider = ProviderIdentity(user_id=user.id, issuer="https://provider.example/", subject=old_subject)
    session.add(provider)
    await session.commit()

    provider.subject = new_subject
    await session.commit()
    assert (
        await session.scalar(
            select(col(IdentityClaim.id)).where(
                col(IdentityClaim.issuer) == "https://provider.example/",
                col(IdentityClaim.subject) == old_subject,
            )
        )
        is None
    )
    assert (
        await session.scalar(
            select(col(IdentityClaim.id)).where(
                col(IdentityClaim.issuer) == "https://provider.example/",
                col(IdentityClaim.subject) == new_subject,
            )
        )
        is not None
    )
    await bind_platform_operator(
        session,
        _identity(IdentityNamespace.DIRECT, old_subject, "https://provider.example/"),
        PlatformRole.PLATFORM_ADMIN,
    )
    await session.commit()

    kratos_id = uuid4()
    kratos_user = User(
        email=f"kratos-relink-{uuid4()}@example.test",
        name="Kratos relink",
        kratos_identity_id=kratos_id,
    )
    session.add(kratos_user)
    await session.commit()
    assert kratos_user.id is not None

    next_kratos_id = uuid4()
    kratos_user.kratos_identity_id = next_kratos_id
    await session.commit()
    assert (
        await session.scalar(select(col(IdentityClaim.id)).where(col(IdentityClaim.kratos_identity_id) == kratos_id))
        is None
    )
    assert (
        await session.scalar(
            select(col(IdentityClaim.id)).where(col(IdentityClaim.kratos_identity_id) == next_kratos_id)
        )
        is not None
    )
    kratos_user.name = "Name-only edit"
    kratos_user.enabled = False
    await session.commit()
    assert (
        await session.scalar(
            select(col(IdentityClaim.id)).where(col(IdentityClaim.kratos_identity_id) == next_kratos_id)
        )
        is not None
    )
    await bind_platform_operator(
        session,
        _identity(IdentityNamespace.KRATOS, str(kratos_id)),
        PlatformRole.PLATFORM_ADMIN,
    )
    await session.commit()


async def test_deleting_or_unlinking_customer_owners_releases_the_claim(session: AsyncSession) -> None:
    direct_user = User(email=f"provider-cascade-{uuid4()}@example.test", name="Provider cascade")
    session.add(direct_user)
    await session.flush()
    assert direct_user.id is not None
    direct_subject = f"provider-cascade-{uuid4()}"
    provider = ProviderIdentity(
        user_id=direct_user.id,
        issuer="https://provider.example/",
        subject=direct_subject,
    )
    session.add(provider)
    await session.commit()
    await session.delete(provider)
    await session.commit()
    await bind_platform_operator(
        session,
        _identity(IdentityNamespace.DIRECT, direct_subject, "https://provider.example/"),
        PlatformRole.PLATFORM_ADMIN,
    )

    unlinked_id = uuid4()
    unlinked_user = User(email=f"unlink-{uuid4()}@example.test", name="Unlinked", kratos_identity_id=unlinked_id)
    session.add(unlinked_user)
    await session.commit()
    unlinked_user.kratos_identity_id = None
    await session.commit()
    await bind_platform_operator(
        session,
        _identity(IdentityNamespace.KRATOS, str(unlinked_id)),
        PlatformRole.PLATFORM_ADMIN,
    )

    cascaded_id = uuid4()
    cascaded_user = User(
        email=f"user-cascade-{uuid4()}@example.test",
        name="User cascade",
        kratos_identity_id=cascaded_id,
    )
    session.add(cascaded_user)
    await session.commit()
    await session.delete(cascaded_user)
    await session.commit()
    await bind_platform_operator(
        session,
        _identity(IdentityNamespace.KRATOS, str(cascaded_id)),
        PlatformRole.PLATFORM_ADMIN,
    )
    await session.commit()


@pytest.mark.parametrize("mutation", ["direct-insert", "direct-update", "kratos-insert", "kratos-update"])
@pytest.mark.parametrize("holder_kind", ["operator", "customer"])
@pytest.mark.parametrize("holder_outcome", ["commit", "rollback"])
async def test_claim_races_block_on_the_exact_backend_in_both_writer_orders(
    session_maker: async_sessionmaker[AsyncSession],
    mutation: str,
    holder_kind: str,
    holder_outcome: str,
) -> None:
    """Direct and Kratos inserts and updates serialize against operator creation."""
    case = await _prepare_customer_claim_case(session_maker, mutation)
    holder = session_maker()
    transaction = await holder.begin()
    writer_task: asyncio.Task[IntegrityError | None] | None = None
    tag = f"platform-claim-{uuid4().hex}"
    try:
        if holder_kind == "operator":
            await bind_platform_operator(holder, case.identity, PlatformRole.PLATFORM_ADMIN)
        else:
            await _apply_customer_claim_mutation(holder, case)
        holder_pid = await holder.scalar(text("SELECT pg_backend_pid()"))
        assert holder_pid is not None

        if holder_kind == "operator":
            writer_task = asyncio.create_task(_perform_customer_claim_mutation(session_maker, case, tag))
        else:
            writer_task = asyncio.create_task(_perform_operator_claim(session_maker, case.identity, tag))

        await _wait_for_tagged_claim_blocker(session_maker, tag, holder_pid)
        assert not writer_task.done()

        if holder_outcome == "commit":
            await transaction.commit()
        else:
            await transaction.rollback()
        error = await asyncio.wait_for(writer_task, timeout=10)
        holder_won = holder_outcome == "commit"
        expected_operator = (holder_kind == "operator" and holder_won) or (
            holder_kind == "customer" and not holder_won
        )
        if holder_won:
            assert error is not None
            assert is_external_identity_claim_conflict(error)
        else:
            assert error is None
        await _assert_claim_winner(session_maker, case, expected_operator)
    finally:
        if transaction.is_active:
            await transaction.rollback()
        if writer_task is not None and not writer_task.done():
            try:
                await asyncio.wait_for(writer_task, timeout=10)
            except TimeoutError:
                writer_task.cancel()
                await asyncio.gather(writer_task, return_exceptions=True)
        await holder.close()


async def test_repeatable_read_snapshot_still_observes_unique_claim_conflict(
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    """A fixed snapshot cannot bypass the immediate unique claim constraint."""
    identity_id = uuid4()
    operator_session = session_maker()
    transaction = await operator_session.begin()
    await operator_session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    await operator_session.scalar(text("SELECT count(*) FROM app_user"))
    customer = User(
        email=f"snapshot-customer-{uuid4()}@example.test",
        name="Snapshot customer",
        kratos_identity_id=identity_id,
    )
    async with session_maker() as customer_session:
        customer_session.add(customer)
        await customer_session.commit()

    try:
        with pytest.raises(IntegrityError) as rejected:
            await bind_platform_operator(
                operator_session,
                _identity(IdentityNamespace.KRATOS, str(identity_id), "https://ory.example/"),
                PlatformRole.PLATFORM_ADMIN,
            )
        assert is_external_identity_claim_conflict(rejected.value)
    finally:
        if transaction.is_active:
            await transaction.rollback()
        await operator_session.close()


async def test_unrelated_identity_claims_proceed_independently(
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    holder = session_maker()
    transaction = await holder.begin()
    try:
        await bind_platform_operator(
            holder,
            _identity(IdentityNamespace.DIRECT, f"held-{uuid4()}", "https://issuer.example/"),
            PlatformRole.PLATFORM_ADMIN,
        )
        unrelated = User(email=f"unrelated-{uuid4()}@example.test", name="Unrelated")
        async with session_maker() as other, other.begin():
            other.add(unrelated)
            await other.flush()
            assert unrelated.id is not None
            other.add(
                ProviderIdentity(
                    user_id=unrelated.id,
                    issuer="https://issuer.example/",
                    subject=f"unrelated-{uuid4()}",
                )
            )
            await other.flush()
        await transaction.rollback()
    finally:
        if transaction.is_active:
            await transaction.rollback()
        await holder.close()
