"""Private command-line entry point for authenticated gateway policy changes."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from uuid import UUID

import ecs_logging
from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from sqlmodel import col

from fastapi_template.core.config import settings
from fastapi_template.models.gateway_policy import (
    ROLE_PATTERN,
    SERVICE_SLUG_PATTERN,
    GatewayIntentStatus,
    GatewayIntentStep,
    GatewayRemoteIntent,
    GatewaySubject,
    GatewaySubjectState,
)
from fastapi_template.services import gateway_provisioning
from fastapi_template.services.gateway_provisioning import GatewayOperationRejected
from fastapi_template.services.kratos_admin import (
    KratosAuthorityUnavailableError,
    KratosIdentityEvidence,
    KratosIdentityNotFoundError,
    delete_identity,
    get_identity_evidence,
)

# Run as a module this file is __main__, so name the logger after the package.
PACKAGE_NAME = __package__ or "fastapi_template"
LOGGER = logging.getLogger(f"{PACKAGE_NAME}.gateway_operator")
# Commands that finish with their database commit. Remote steps log their own completion.
LOCAL_COMMANDS = frozenset(
    {
        "enroll",
        "restrict",
        "grant-role",
        "remove-role",
        "revoke",
        "restore",
        "map-user",
        "activate",
        "adopt",
        "cancel",
    }
)


@contextmanager
def _operator_logging() -> Iterator[None]:
    """Send this application's events to stderr as ECS; stdout carries only the result.

    Only the application logger gets the handler, so dependency request lines that
    name identity URLs are not printed.
    """
    logger = logging.getLogger(PACKAGE_NAME)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(ecs_logging.StdlibFormatter())
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        yield
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)


def _service(value: str) -> str:
    if not SERVICE_SLUG_PATTERN.fullmatch(value):
        msg = "service must be a lowercase literal slug"
        raise argparse.ArgumentTypeError(msg)
    return value


def _role(value: str) -> str:
    if not ROLE_PATTERN.fullmatch(value):
        msg = "role must be a lowercase literal slug"
        raise argparse.ArgumentTypeError(msg)
    return value


def _email(value: str) -> str:
    try:
        validated = TypeAdapter(EmailStr).validate_python(value)
    except ValidationError as error:
        msg = "email address is invalid"
        raise argparse.ArgumentTypeError(msg) from error
    return str(validated)


def _timestamp(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        msg = "expiry must be an ISO-8601 timestamp"
        raise argparse.ArgumentTypeError(msg) from error
    if parsed.tzinfo is None:
        msg = "expiry must include a timezone"
        raise argparse.ArgumentTypeError(msg)
    return parsed


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m fastapi_template.gateway_operator")
    commands = parser.add_subparsers(dest="command", required=True)
    enroll = commands.add_parser("enroll", help="enroll service with its intended required role")
    enroll.add_argument("service", type=_service)
    enroll.add_argument("--required-role", type=_role)
    restrict = commands.add_parser("restrict", help="restrict an enrolled service to a role")
    restrict.add_argument("service", type=_service)
    restrict.add_argument("required_role", type=_role)
    for name in ("grant-role", "remove-role"):
        command = commands.add_parser(name)
        command.add_argument("subject_id", type=UUID)
        command.add_argument("role", type=_role)
    for name in ("revoke", "restore"):
        command = commands.add_parser(name)
        command.add_argument("service", type=_service)
        command.add_argument("subject_id", type=UUID)
    invite = commands.add_parser("invite")
    invite.add_argument("email", type=_email)
    invite.add_argument("--role", type=_role, action="append", default=[])
    invite.add_argument("--expires-at", type=_timestamp)
    for name in ("activate", "deactivate", "reactivate", "recover", "reinvite"):
        command = commands.add_parser(name)
        command.add_argument("subject_id", type=UUID)
    adopt = commands.add_parser("adopt", help="enroll an existing verified identity")
    adopt.add_argument("identity_id", type=UUID)
    adopt.add_argument("--role", type=_role, action="append", default=[])
    cancel = commands.add_parser("cancel", help="remove an invitation that never obtained an identity")
    cancel.add_argument("subject_id", type=UUID)
    cancel.add_argument("--delete-orphan", type=UUID, metavar="IDENTITY_ID")
    mapping = commands.add_parser("map-user")
    mapping.add_argument("subject_id", type=UUID)
    mapping.add_argument("--user-id", type=UUID)
    retry = commands.add_parser("retry")
    retry.add_argument("intent_id", type=UUID)
    reconcile = commands.add_parser("reconcile", help="resolve one intent, or list unfinished ones")
    reconcile.add_argument("intent_id", type=UUID, nargs="?")
    return parser


async def _subject_evidence(
    maker: async_sessionmaker[AsyncSession],
    subject_id: UUID,
) -> KratosIdentityEvidence:
    async with maker() as session, session.begin():
        await gateway_provisioning.resolve_operator_id(session)
        subject = await session.scalar(select(GatewaySubject).where(col(GatewaySubject.id) == subject_id))
        if subject is None or subject.kratos_identity_id is None:
            msg = "gateway identity is not bound"
            raise GatewayOperationRejected(msg)
        identity_id = subject.kratos_identity_id
        email = subject.invited_email
    return await get_identity_evidence(settings, identity_id, email)


async def _session_mutation(args: argparse.Namespace, maker: async_sessionmaker[AsyncSession]) -> dict[str, str]:
    evidence = await _subject_evidence(maker, args.subject_id) if args.command == "map-user" else None
    async with maker() as session, session.begin():
        if args.command == "enroll":
            service = await gateway_provisioning.enroll_service(session, args.service, args.required_role)
            return {"status": "enrolled", "service_id": service.service_id}
        if args.command == "restrict":
            service = await gateway_provisioning.restrict_service(session, args.service, args.required_role)
            return {"status": "restricted", "service_id": service.service_id}
        if args.command in {"grant-role", "remove-role"}:
            subject = await gateway_provisioning.update_subject_role(
                session, args.subject_id, args.role, grant=args.command == "grant-role"
            )
            return {"status": "updated", "subject_id": str(subject.id)}
        if args.command in {"revoke", "restore"}:
            await gateway_provisioning.set_subject_service_deny(
                session, args.subject_id, args.service, denied=args.command == "revoke"
            )
            return {"status": args.command, "subject_id": str(args.subject_id), "service_id": args.service}
        if args.command == "map-user":
            if evidence is None:
                msg = "verified identity evidence is unavailable"
                raise GatewayOperationRejected(msg)
            user = await gateway_provisioning.bind_user(session, args.subject_id, args.user_id, evidence)
            return {"status": "mapped", "subject_id": str(args.subject_id), "user_id": str(user.id)}
        msg = "unsupported database mutation"
        raise GatewayOperationRejected(msg)


async def _pending_intents(maker: async_sessionmaker[AsyncSession], subject_id: UUID) -> str:
    """List what is still dispatchable; a role change replaces the intents a command queued."""
    pending = await gateway_provisioning.pending_intent_ids(maker, subject_id)
    return ",".join(str(item) for item in pending)


async def _dispatch_all(
    maker: async_sessionmaker[AsyncSession],
    intents: list[GatewayRemoteIntent],
) -> dict[str, str]:
    # A repeated command on a converged subject has no intents and nothing pending.
    result = {"status": "already_converged"}
    intent_ids = [intent.id for intent in intents if intent.id is not None]
    if len(intent_ids) != len(intents):
        msg = "remote intent identifier was not assigned"
        raise GatewayOperationRejected(msg)
    for intent_id in intent_ids:
        try:
            result = await gateway_provisioning.dispatch_intent(maker, settings, intent_id)
        except GatewayOperationRejected as error:
            not_run = await _pending_intents(maker, intents[0].subject_id)
            if not not_run:
                raise
            msg = f"{error}; intents still pending, retry in this order: {not_run}"
            raise type(error)(msg) from error
        if result["status"] != GatewayIntentStatus.COMPLETED:
            # Later steps may already be superseded; report this answer, not their refusal.
            not_run = await _pending_intents(maker, intents[0].subject_id)
            return {**result, "not_run_intent_ids": not_run} if not_run else result
    return result


async def _run_invite(args: argparse.Namespace, maker: async_sessionmaker[AsyncSession]) -> dict[str, str]:
    async with maker() as session, session.begin():
        invited_subject, intent = await gateway_provisioning.invite_subject(
            session, args.email, roles=args.role or None, expires_at=args.expires_at
        )
        subject_id = invited_subject.id
    if subject_id is None or intent.id is None:
        msg = "gateway invitation identifiers were not assigned"
        raise GatewayOperationRejected(msg)
    created = await _dispatch_all(maker, [intent])
    if created["status"] != GatewayIntentStatus.COMPLETED:
        # A late answer can carry an identity that no row names; the operator needs it.
        return {**created, "subject_id": str(subject_id)}
    async with maker() as session, session.begin():
        await gateway_provisioning.resolve_operator_id(session)
        refreshed_subject = await session.scalar(select(GatewaySubject).where(col(GatewaySubject.id) == subject_id))
        followup = await session.scalar(
            select(GatewayRemoteIntent).where(
                col(GatewayRemoteIntent.subject_id) == subject_id,
                col(GatewayRemoteIntent.step) == GatewayIntentStep.ISSUE_RECOVERY_CODE,
                # A role change leaves a superseded copy beside the carried one.
                col(GatewayRemoteIntent.status) != GatewayIntentStatus.SUPERSEDED,
            )
        )
    if refreshed_subject is None or refreshed_subject.kratos_identity_id is None or followup is None:
        msg = f"recovery delivery intent was not created for subject {subject_id}"
        raise GatewayOperationRejected(msg)
    result = await _dispatch_all(maker, [followup])
    result.update({"subject_id": str(subject_id), "identity_id": str(refreshed_subject.kratos_identity_id)})
    return result


async def _run_transition(args: argparse.Namespace, maker: async_sessionmaker[AsyncSession]) -> dict[str, str]:
    evidence = await _subject_evidence(maker, args.subject_id) if args.command in {"activate", "reactivate"} else None
    async with maker() as session, session.begin():
        if args.command == "activate":
            if evidence is None:
                msg = "identity evidence is unavailable"
                raise GatewayOperationRejected(msg)
            subject = await gateway_provisioning.activate_subject(session, args.subject_id, evidence)
            return {"status": "active", "subject_id": str(subject.id)}
        if args.command == "reactivate":
            if evidence is None:
                msg = "identity evidence is unavailable"
                raise GatewayOperationRejected(msg)
            intents = await gateway_provisioning.transition_subject(
                session,
                args.subject_id,
                target=GatewaySubjectState.ACTIVE,
                verified_evidence=evidence,
            )
        elif args.command == "deactivate":
            intents = await gateway_provisioning.transition_subject(
                session,
                args.subject_id,
                target=GatewaySubjectState.DISABLED,
            )
        else:
            msg = "unsupported account transition"
            raise GatewayOperationRejected(msg)
    return await _dispatch_all(maker, intents)


async def _run_recovery(args: argparse.Namespace, maker: async_sessionmaker[AsyncSession]) -> dict[str, str]:
    async with maker() as session, session.begin():
        if args.command == "reinvite":
            intents = [await gateway_provisioning.reinvite_subject(session, args.subject_id)]
        else:
            intents = await gateway_provisioning.recover_subject(session, args.subject_id)
    return await _dispatch_all(maker, intents)


async def _run_adopt(args: argparse.Namespace, maker: async_sessionmaker[AsyncSession]) -> dict[str, str]:
    async with maker() as session, session.begin():
        await gateway_provisioning.resolve_operator_id(session)
    evidence = await get_identity_evidence(settings, args.identity_id, None)
    async with maker() as session, session.begin():
        subject = await gateway_provisioning.adopt_identity(session, evidence, roles=args.role or None)
    return {"status": "active", "subject_id": str(subject.id), "identity_id": str(evidence.identity_id)}


async def _delete_orphan(maker: async_sessionmaker[AsyncSession], subject_id: UUID, identity_id: UUID) -> None:
    """Delete the leftover identity, or confirm an earlier run already did."""
    async with maker() as session, session.begin():
        await gateway_provisioning.resolve_operator_id(session)
    try:
        evidence = await get_identity_evidence(settings, identity_id, None)
    except KratosIdentityNotFoundError:
        async with maker() as session, session.begin():
            await gateway_provisioning.require_recorded_orphan_deletion(
                session, subject_id, identity_id, reference_key=settings.gateway_audit_reference_key
            )
        return
    async with maker() as session, session.begin():
        await gateway_provisioning.authorize_orphan_deletion(
            session, subject_id, evidence, reference_key=settings.gateway_audit_reference_key
        )
    await delete_identity(settings, identity_id)


async def _run_cancel(args: argparse.Namespace, maker: async_sessionmaker[AsyncSession]) -> dict[str, str]:
    result = {"status": "cancelled", "subject_id": str(args.subject_id)}
    if args.delete_orphan is not None:
        await _delete_orphan(maker, args.subject_id, args.delete_orphan)
        result["deleted_identity_id"] = str(args.delete_orphan)
    async with maker() as session, session.begin():
        await gateway_provisioning.cancel_invitation(
            session,
            args.subject_id,
            reference_key=settings.gateway_audit_reference_key,
            deleted_identity_id=args.delete_orphan,
        )
    return result


async def _run_remote(args: argparse.Namespace, maker: async_sessionmaker[AsyncSession]) -> dict[str, str]:
    if args.command == "retry":
        return await gateway_provisioning.dispatch_intent(maker, settings, args.intent_id)
    if args.command == "reconcile":
        if args.intent_id is None:
            return {"status": "listed", **await gateway_provisioning.outstanding_work(maker)}
        return await gateway_provisioning.reconcile_intent(maker, settings, args.intent_id)
    msg = "unsupported remote command"
    raise GatewayOperationRejected(msg)


async def _execute(args: argparse.Namespace, maker: async_sessionmaker[AsyncSession]) -> dict[str, str]:
    if args.command in {"enroll", "restrict", "grant-role", "remove-role", "revoke", "restore", "map-user"}:
        return await _session_mutation(args, maker)
    lifecycle = {"invite": _run_invite, "adopt": _run_adopt, "cancel": _run_cancel}
    if args.command in lifecycle:
        return await lifecycle[args.command](args, maker)
    if args.command in {"activate", "deactivate", "reactivate"}:
        return await _run_transition(args, maker)
    if args.command in {"recover", "reinvite"}:
        return await _run_recovery(args, maker)
    if args.command in {"retry", "reconcile"}:
        return await _run_remote(args, maker)
    msg = "unsupported operator command"
    raise GatewayOperationRejected(msg)


# Every command that calls the private Kratos admin API, directly or by dispatch.
KRATOS_COMMANDS = frozenset(
    {
        "invite",
        "adopt",
        "activate",
        "deactivate",
        "reactivate",
        "recover",
        "reinvite",
        "map-user",
        "retry",
        "reconcile",
    }
)


def _require_configuration(args: argparse.Namespace) -> None:
    """Refuse a command this job cannot finish, before it changes anything."""
    needs_kratos = args.command in KRATOS_COMMANDS or (args.command == "cancel" and args.delete_orphan is not None)
    if args.command == "reconcile" and args.intent_id is None:
        needs_kratos = False
    if needs_kratos and not settings.kratos_admin_url:
        msg = f"KRATOS_ADMIN_URL is required for {args.command}"
        raise GatewayOperationRejected(msg)
    if args.command == "cancel":
        gateway_provisioning.require_reference_key(settings.gateway_audit_reference_key)


async def _run(args: argparse.Namespace) -> dict[str, str]:
    database_url = os.environ.get("GATEWAY_OPERATOR_DATABASE_URL")
    if not database_url:
        msg = "GATEWAY_OPERATOR_DATABASE_URL is required"
        raise GatewayOperationRejected(msg)
    _require_configuration(args)
    engine = create_async_engine(database_url, hide_parameters=True, poolclass=NullPool, pool_pre_ping=True)
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    try:
        result = await _execute(args, maker)
    finally:
        await engine.dispose()
    if args.command in LOCAL_COMMANDS:
        subject_id = result.get("subject_id")
        LOGGER.info(
            "gateway_operator_operation_completed",
            extra={"operation": args.command, **({"subject_id": subject_id} if subject_id else {})},
        )
    return result


def main() -> int:
    """Run a command using only the authenticated database identity as actor."""
    args = _parser().parse_args()
    with _operator_logging():
        try:
            result = asyncio.run(_run(args))
        except (GatewayOperationRejected, KratosAuthorityUnavailableError) as error:
            print(str(error), file=sys.stderr)
            return 1
        except Exception:
            print("gateway operator operation failed", file=sys.stderr)
            return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
