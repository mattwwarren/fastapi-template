"""Closed privileged mutation contracts and redacted security log tests."""

from __future__ import annotations

import json
import logging
from typing import cast
from uuid import UUID, uuid4

import ecs_logging
import pytest
from pydantic import ValidationError

import fastapi_template.core.logging as app_logging
from fastapi_template.models.activity_log import ActivityAction
from fastapi_template.models.privileged_audit import (
    MAX_DETAILS_BYTES,
    PrivilegedActorKind,
    PrivilegedMutation,
    PrivilegedOperation,
    PrivilegedReasonCode,
    PrivilegedRole,
    PrivilegedSecurityEvent,
    PrivilegedTargetKind,
    SecurityEventKind,
    SecurityEventOutcome,
    SecurityEventSource,
)
from fastapi_template.services.privileged_audit import log_privileged_security_event


def _executor_name() -> str:
    return f"audit_cli_{uuid4().hex}"


def _operator_event_data() -> dict[str, object]:
    operator_id = uuid4()
    target_id = uuid4()
    return {
        "actor_kind": PrivilegedActorKind.OPERATOR,
        "operator_id": operator_id,
        "operation": PrivilegedOperation.OPERATOR_ROLE_CHANGE,
        "target_kind": PrivilegedTargetKind.OPERATOR,
        "target_id": target_id,
        "request_id": uuid4(),
        "reason_code": PrivilegedReasonCode.OPERATOR_ROLE_CHANGE,
        "role_before": PrivilegedRole.PLATFORM_ADMIN,
        "role_after": PrivilegedRole.PLATFORM_SUPERADMIN,
    }


def test_mutation_projection_is_bounded_and_omits_unrelated_fields() -> None:
    """Mutation projection contains only actor, operation, target IDs, request and delta."""
    user_id = uuid4()
    event = PrivilegedMutation(
        actor_kind=PrivilegedActorKind.OPERATOR,
        operator_id=uuid4(),
        operation=PrivilegedOperation.USER_SUSPENSION,
        target_kind=PrivilegedTargetKind.USER,
        target_id=user_id,
        user_id=user_id,
        request_id=uuid4(),
        reason_code=PrivilegedReasonCode.USER_SUSPENSION,
        enabled_before=True,
        enabled_after=False,
    )

    details = event.details_projection()

    assert set(details) == {
        "actor_kind",
        "operator_id",
        "operation",
        "target_kind",
        "user_id",
        "request_id",
        "reason_code",
        "enabled_before",
        "enabled_after",
    }
    assert "target_id" not in details
    assert details["user_id"] == str(user_id)
    assert details["enabled_before"] is True
    assert details["enabled_after"] is False
    assert len(json.dumps(details, separators=(",", ":")).encode()) <= MAX_DETAILS_BYTES


def test_operation_contracts_have_closed_role_and_flag_shapes() -> None:
    """Every supported operation maps to one action, target and typed delta."""
    operator_id = uuid4()
    user_id = uuid4()
    organization_id = uuid4()
    membership_id = uuid4()
    events = (
        PrivilegedMutation(
            actor_kind=PrivilegedActorKind.EXECUTOR,
            executor_name=_executor_name(),
            operation=PrivilegedOperation.OPERATOR_BOOTSTRAP,
            target_kind=PrivilegedTargetKind.OPERATOR,
            target_id=uuid4(),
            request_id=uuid4(),
            reason_code=PrivilegedReasonCode.OPERATOR_BOOTSTRAP,
            role_after=PrivilegedRole.PLATFORM_ADMIN,
        ),
        PrivilegedMutation(
            actor_kind=PrivilegedActorKind.EXECUTOR,
            executor_name=_executor_name(),
            operation=PrivilegedOperation.OPERATOR_RECOVERY,
            target_kind=PrivilegedTargetKind.OPERATOR,
            target_id=uuid4(),
            request_id=uuid4(),
            reason_code=PrivilegedReasonCode.OPERATOR_RECOVERY,
            role_before=PrivilegedRole.PLATFORM_ADMIN,
            role_after=PrivilegedRole.PLATFORM_SUPERADMIN,
        ),
        PrivilegedMutation.model_validate(_operator_event_data()),
        PrivilegedMutation(
            actor_kind=PrivilegedActorKind.OPERATOR,
            operator_id=operator_id,
            operation=PrivilegedOperation.USER_SUSPENSION,
            target_kind=PrivilegedTargetKind.USER,
            target_id=user_id,
            user_id=user_id,
            request_id=uuid4(),
            reason_code=PrivilegedReasonCode.USER_SUSPENSION,
            enabled_before=True,
            enabled_after=False,
        ),
        PrivilegedMutation(
            actor_kind=PrivilegedActorKind.EXECUTOR,
            executor_name=_executor_name(),
            operation=PrivilegedOperation.USER_RESTORATION,
            target_kind=PrivilegedTargetKind.USER,
            target_id=user_id,
            user_id=user_id,
            request_id=uuid4(),
            reason_code=PrivilegedReasonCode.USER_RESTORATION,
            enabled_before=False,
            enabled_after=True,
        ),
        PrivilegedMutation(
            actor_kind=PrivilegedActorKind.OPERATOR,
            operator_id=operator_id,
            operation=PrivilegedOperation.ORGANIZATION_SUSPENSION,
            target_kind=PrivilegedTargetKind.ORGANIZATION,
            target_id=organization_id,
            organization_id=organization_id,
            request_id=uuid4(),
            reason_code=PrivilegedReasonCode.ORGANIZATION_SUSPENSION,
            enabled_before=True,
            enabled_after=False,
        ),
        PrivilegedMutation(
            actor_kind=PrivilegedActorKind.EXECUTOR,
            executor_name=_executor_name(),
            operation=PrivilegedOperation.ORGANIZATION_RESTORATION,
            target_kind=PrivilegedTargetKind.ORGANIZATION,
            target_id=organization_id,
            organization_id=organization_id,
            request_id=uuid4(),
            reason_code=PrivilegedReasonCode.ORGANIZATION_RESTORATION,
            enabled_before=False,
            enabled_after=True,
        ),
        PrivilegedMutation(
            actor_kind=PrivilegedActorKind.OPERATOR,
            operator_id=operator_id,
            operation=PrivilegedOperation.MEMBERSHIP_OWNERSHIP_REPAIR,
            target_kind=PrivilegedTargetKind.MEMBERSHIP,
            target_id=membership_id,
            user_id=user_id,
            organization_id=organization_id,
            membership_id=membership_id,
            request_id=uuid4(),
            reason_code=PrivilegedReasonCode.OWNERSHIP_REPAIR,
            role_before=PrivilegedRole.ADMIN,
            role_after=PrivilegedRole.OWNER,
        ),
    )

    assert [event.action for event in events] == [
        ActivityAction.CREATE,
        ActivityAction.UPDATE,
        ActivityAction.UPDATE,
        ActivityAction.UPDATE,
        ActivityAction.UPDATE,
        ActivityAction.UPDATE,
        ActivityAction.UPDATE,
        ActivityAction.UPDATE,
    ]
    assert all(len(json.dumps(event.details_projection()).encode()) <= MAX_DETAILS_BYTES for event in events)


@pytest.mark.parametrize(
    "changes",
    [
        {"operator_id": None, "executor_name": None},
        {"executor_name": _executor_name()},
        {"target_id": UUID(int=0)},
        {"request_id": UUID(int=0)},
        {"operation": "free_text_operation"},
        {"reason_code": "free_text_reason"},
        {"target_kind": PrivilegedTargetKind.USER},
        {"role_after": PrivilegedRole.MEMBER},
        {"role_before": PrivilegedRole.PLATFORM_ADMIN, "role_after": PrivilegedRole.PLATFORM_ADMIN},
        {"enabled_before": True, "enabled_after": True},
        {"unapproved_payload": "must not be accepted"},
    ],
)
def test_mutation_rejects_malformed_or_extra_input(changes: dict[str, object]) -> None:
    """Dynamic invalid inputs fail through Pydantic without widening the projection."""
    data = _operator_event_data()
    data.update(changes)

    with pytest.raises(ValidationError):
        PrivilegedMutation.model_validate(data)


def test_event_schemas_reject_implicit_python_coercion() -> None:
    """Strict event inputs require UUID and enum instances, not string coercion."""
    mutation_data = _operator_event_data()
    mutation_data["operation"] = PrivilegedOperation.OPERATOR_ROLE_CHANGE.value
    with pytest.raises(ValidationError):
        PrivilegedMutation.model_validate(mutation_data)

    with pytest.raises(ValidationError):
        PrivilegedSecurityEvent.model_validate(
            {
                "kind": SecurityEventKind.REFUSED.value,
                "source": SecurityEventSource.CLI,
                "operation": PrivilegedOperation.OPERATOR_RECOVERY,
                "target_kind": PrivilegedTargetKind.OPERATOR,
                "reason_code": PrivilegedReasonCode.AUTHORIZATION_DENIED,
                "outcome": SecurityEventOutcome.DENIED,
            }
        )


def test_largest_valid_projection_stays_below_one_kibibyte() -> None:
    """The complete ownership-repair shape fits the documented JSON budget."""
    target_id = uuid4()
    event = PrivilegedMutation(
        actor_kind=PrivilegedActorKind.OPERATOR,
        operator_id=uuid4(),
        operation=PrivilegedOperation.MEMBERSHIP_OWNERSHIP_REPAIR,
        target_kind=PrivilegedTargetKind.MEMBERSHIP,
        target_id=target_id,
        user_id=uuid4(),
        organization_id=uuid4(),
        membership_id=target_id,
        request_id=uuid4(),
        reason_code=PrivilegedReasonCode.OWNERSHIP_REPAIR,
        role_before=PrivilegedRole.MEMBER,
        role_after=PrivilegedRole.OWNER,
    )

    encoded = json.dumps(event.details_projection(), sort_keys=True, separators=(",", ":")).encode()

    assert len(encoded) <= MAX_DETAILS_BYTES


@pytest.mark.parametrize(
    ("kind", "level", "message"),
    [
        (SecurityEventKind.INSPECTED, logging.INFO, "privileged history inspected"),
        (SecurityEventKind.SEARCHED, logging.INFO, "privileged history searched"),
        (SecurityEventKind.REFUSED, logging.WARNING, "privileged operation refused"),
        (SecurityEventKind.AUTHENTICATION_FAILED, logging.WARNING, "privileged authentication failed"),
        (SecurityEventKind.EMERGENCY_ACTION, logging.WARNING, "privileged emergency action reported"),
    ],
)
def test_security_event_has_fixed_message_level_and_exact_redacted_fields(
    kind: SecurityEventKind,
    level: int,
    message: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Each outcome logs only its enum projection, despite hostile ambient context."""
    canaries = (
        str(uuid4()),
        _executor_name(),
        "operator@example.invalid",
        "search-term-canary",
        "x-hostile-header: raw-canary",
        "Bearer token-canary",
        "invitation-secret-canary",
        "payload-canary",
        "exception-canary",
    )
    request_token = app_logging._request_id_var.set(canaries[0])
    user_token = app_logging._user_id_var.set(canaries[1])
    org_token = app_logging._org_id_var.set(canaries[2])
    event = PrivilegedSecurityEvent(
        kind=kind,
        source=SecurityEventSource.PRIVATE_SERVICE,
        operation=PrivilegedOperation.OPERATOR_RECOVERY,
        target_kind=PrivilegedTargetKind.OPERATOR,
        reason_code=PrivilegedReasonCode.AUTHENTICATION_FAILED,
        outcome=SecurityEventOutcome.FAILED,
    )
    try:
        with caplog.at_level(logging.INFO, logger="fastapi_template.services.privileged_audit"):
            log_privileged_security_event(event)
        records = [record for record in caplog.records if record.name == "fastapi_template.services.privileged_audit"]
        assert len(records) == 1
        record = records[0]
        assert record.levelno == level
        assert record.getMessage() == message
        assert record.args == ()
        assert record.exc_info is None
        assert record.stack_info is None
        expected = {
            "security_event_kind": kind.value,
            "security_source": SecurityEventSource.PRIVATE_SERVICE.value,
            "operation": PrivilegedOperation.OPERATOR_RECOVERY.value,
            "target_kind": PrivilegedTargetKind.OPERATOR.value,
            "reason_code": PrivilegedReasonCode.AUTHENTICATION_FAILED.value,
            "outcome": SecurityEventOutcome.FAILED.value,
        }
        actual = {key: record.__dict__[key] for key in expected}
        assert actual == expected
        serialized = ecs_logging.StdlibFormatter().format(record)
        serialized_record = json.loads(serialized)
        assert serialized_record["message"] == message
        assert {key: serialized_record[key] for key in expected} == expected
        assert all(canary not in serialized for canary in canaries)
        assert all(canary not in repr(record.args) for canary in canaries)
        assert all(canary not in repr(record.__dict__) for canary in canaries)
    finally:
        app_logging._request_id_var.reset(request_token)
        app_logging._user_id_var.reset(user_token)
        app_logging._org_id_var.reset(org_token)


def test_invalid_security_event_fails_without_logging_input(caplog: pytest.LogCaptureFixture) -> None:
    """Invalid fields and non-event objects cannot emit or echo caller data."""
    canary = "private-payload-canary"
    with pytest.raises(ValidationError) as error:
        PrivilegedSecurityEvent.model_validate(
            {
                "kind": SecurityEventKind.REFUSED,
                "source": SecurityEventSource.CLI,
                "operation": canary,
                "target_kind": PrivilegedTargetKind.OPERATOR,
                "reason_code": PrivilegedReasonCode.AUTHORIZATION_DENIED,
                "outcome": SecurityEventOutcome.DENIED,
            }
        )
    with pytest.raises(TypeError, match="event must be a PrivilegedSecurityEvent"):
        log_privileged_security_event(cast(PrivilegedSecurityEvent, object()))

    assert not [record for record in caplog.records if record.name == "fastapi_template.services.privileged_audit"]
    assert canary not in str(error.value)
