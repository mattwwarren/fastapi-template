"""Closed privileged mutation contracts and redacted security log tests."""

from __future__ import annotations

import json
import logging
import warnings
from typing import cast
from unittest.mock import Mock
from uuid import UUID, uuid4

import ecs_logging
import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

import fastapi_template.core.logging as app_logging
from fastapi_template.core.config import settings as app_settings
from fastapi_template.models.activity_log import ActivityAction
from fastapi_template.models.privileged_audit import (
    MAX_DETAILS_BYTES,
    OPERATION_TARGET_KIND,
    PrivilegedActorKind,
    PrivilegedMutation,
    PrivilegedOperation,
    PrivilegedReasonCode,
    PrivilegedRole,
    PrivilegedSecurityEvent,
    PrivilegedTargetKind,
    SecurityEventKind,
    SecurityEventOperation,
    SecurityEventOutcome,
    SecurityEventSource,
)
from fastapi_template.services.privileged_audit import (
    PrivilegedAuditError,
    log_privileged_security_event,
    record_privileged_mutation,
)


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


def test_operator_recovery_requires_previous_and_new_platform_roles() -> None:
    """Recovery is an update, so it records both sides of the role transition."""
    event_data: dict[str, object] = {
        "actor_kind": PrivilegedActorKind.EXECUTOR,
        "executor_name": _executor_name(),
        "operation": PrivilegedOperation.OPERATOR_RECOVERY,
        "target_kind": PrivilegedTargetKind.OPERATOR,
        "target_id": uuid4(),
        "request_id": uuid4(),
        "reason_code": PrivilegedReasonCode.OPERATOR_RECOVERY,
        "role_after": PrivilegedRole.PLATFORM_SUPERADMIN,
    }

    with pytest.raises(ValidationError):
        PrivilegedMutation.model_validate(event_data)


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


def _security_event(kind: SecurityEventKind) -> PrivilegedSecurityEvent:
    """Build the smallest valid closed event for each reported outcome."""
    common: dict[str, object] = {
        "kind": kind,
        "source": SecurityEventSource.PRIVATE_SERVICE,
    }
    if kind == SecurityEventKind.INSPECTED:
        common.update(operation=SecurityEventOperation.HISTORY_READ, outcome=SecurityEventOutcome.FOUND)
    elif kind == SecurityEventKind.SEARCHED:
        common.update(operation=SecurityEventOperation.OPERATOR_SEARCH, outcome=SecurityEventOutcome.NOT_FOUND)
    elif kind == SecurityEventKind.REFUSED:
        common.update(
            operation=PrivilegedOperation.USER_SUSPENSION,
            target_kind=PrivilegedTargetKind.USER,
            reason_code=PrivilegedReasonCode.AUTHORIZATION_DENIED,
            outcome=SecurityEventOutcome.DENIED,
        )
    elif kind == SecurityEventKind.AUTHENTICATION_FAILED:
        common["outcome"] = SecurityEventOutcome.FAILED
    else:
        common.update(
            operation=PrivilegedOperation.ORGANIZATION_SUSPENSION,
            target_kind=PrivilegedTargetKind.ORGANIZATION,
            reason_code=PrivilegedReasonCode.EMERGENCY_ACTION,
            outcome=SecurityEventOutcome.SUCCEEDED,
        )
    return PrivilegedSecurityEvent.model_validate(common)


@pytest.mark.parametrize(
    "kind",
    [
        SecurityEventKind.INSPECTED,
        SecurityEventKind.SEARCHED,
        SecurityEventKind.REFUSED,
        SecurityEventKind.AUTHENTICATION_FAILED,
        SecurityEventKind.EMERGENCY_ACTION,
    ],
)
@pytest.mark.parametrize("activity_logging_enabled", [False, True])
def test_security_event_has_fixed_message_level_and_exact_redacted_fields(
    kind: SecurityEventKind,
    activity_logging_enabled: bool,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each outcome logs only its exact fields, despite hostile ambient context."""
    level, message = {
        SecurityEventKind.INSPECTED: (logging.INFO, "privileged history inspected"),
        SecurityEventKind.SEARCHED: (logging.INFO, "privileged history searched"),
        SecurityEventKind.REFUSED: (logging.WARNING, "privileged operation refused"),
        SecurityEventKind.AUTHENTICATION_FAILED: (logging.WARNING, "privileged authentication failed"),
        SecurityEventKind.EMERGENCY_ACTION: (logging.WARNING, "privileged emergency action reported"),
    }[kind]
    monkeypatch.setattr(app_settings, "activity_logging_enabled", activity_logging_enabled)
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
    ambient_canaries = "|".join(canaries)
    request_token = app_logging._request_id_var.set(ambient_canaries)
    user_token = app_logging._user_id_var.set(ambient_canaries)
    org_token = app_logging._org_id_var.set(ambient_canaries)
    event = _security_event(kind)
    try:
        ambient_context = app_logging.get_logging_context()
        assert set(ambient_context.values()) == {ambient_canaries}
        assert all(canary in ambient_canaries for canary in canaries)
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
        expected: dict[str, str] = {
            "security_event_kind": kind.value,
            "security_source": SecurityEventSource.PRIVATE_SERVICE.value,
            "outcome": event.outcome.value,
        }
        if event.operation is not None:
            expected["operation"] = event.operation.value
        if event.target_kind is not None:
            expected["target_kind"] = event.target_kind.value
        if event.reason_code is not None:
            expected["reason_code"] = event.reason_code.value
        standard_record_fields = set(logging.makeLogRecord({}).__dict__) | {"message"}
        actual_application_fields = {
            key: value for key, value in record.__dict__.items() if key not in standard_record_fields
        }
        assert actual_application_fields == expected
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


@pytest.mark.parametrize("operation", list(PrivilegedOperation))
def test_refusal_and_emergency_events_log_only_matching_operation_targets(
    operation: PrivilegedOperation,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Identified security records share the mutation operation-to-target contract."""
    target_kind = OPERATION_TARGET_KIND[operation]
    wrong_target = (
        PrivilegedTargetKind.USER if target_kind != PrivilegedTargetKind.USER else PrivilegedTargetKind.ORGANIZATION
    )
    for kind, reason_code, outcome in (
        (SecurityEventKind.REFUSED, PrivilegedReasonCode.AUTHORIZATION_DENIED, SecurityEventOutcome.DENIED),
        (SecurityEventKind.EMERGENCY_ACTION, PrivilegedReasonCode.EMERGENCY_ACTION, SecurityEventOutcome.SUCCEEDED),
    ):
        event = PrivilegedSecurityEvent.model_validate(
            {
                "kind": kind,
                "source": SecurityEventSource.CLI,
                "operation": operation,
                "target_kind": target_kind,
                "reason_code": reason_code,
                "outcome": outcome,
            }
        )
        with caplog.at_level(logging.INFO, logger="fastapi_template.services.privileged_audit"):
            log_privileged_security_event(event)
        records = [record for record in caplog.records if record.name == "fastapi_template.services.privileged_audit"]
        assert records[-1].__dict__["operation"] == operation.value
        assert records[-1].__dict__["target_kind"] == target_kind.value

        invalid_data = event.__dict__ | {"target_kind": wrong_target}
        with pytest.raises(ValidationError, match="security event operation and target do not match"):
            PrivilegedSecurityEvent.model_validate(invalid_data)

        malformed_copy = event.model_copy(update={"target_kind": wrong_target})
        with pytest.raises(ValueError, match="event must be a valid PrivilegedSecurityEvent"):
            log_privileged_security_event(malformed_copy)
        current_records = [
            record for record in caplog.records if record.name == "fastapi_template.services.privileged_audit"
        ]
        assert len(current_records) == len(records)


@pytest.mark.parametrize("activity_logging_enabled", [False, True])
def test_security_emitter_revalidates_model_copy_and_constructed_events(
    activity_logging_enabled: bool,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bypass APIs cannot put untrusted enum values into application logs."""
    monkeypatch.setattr(app_settings, "activity_logging_enabled", activity_logging_enabled)
    event = _security_event(SecurityEventKind.AUTHENTICATION_FAILED)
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

    def assert_rejected_without_echo(candidate: PrivilegedSecurityEvent) -> None:
        with warnings.catch_warnings(record=True) as observed_warnings:
            warnings.simplefilter("always")
            with pytest.raises(ValueError, match="event must be a valid PrivilegedSecurityEvent") as error:
                log_privileged_security_event(candidate)

        assert str(error.value) == "event must be a valid PrivilegedSecurityEvent"
        assert error.value.__cause__ is None
        assert error.value.__suppress_context__
        assert not observed_warnings

    for canary in canaries:
        copied = event.model_copy(update={"reason_code": canary})
        assert_rejected_without_echo(copied)

        constructed = PrivilegedSecurityEvent.model_construct(
            kind=SecurityEventKind.AUTHENTICATION_FAILED,
            source=SecurityEventSource.CLI,
            reason_code=canary,
            outcome=SecurityEventOutcome.FAILED,
        )
        assert_rejected_without_echo(constructed)

    unknown_key = "untrusted-extra-field-name-canary"
    unknown_value = "untrusted-extra-field-value-canary"
    copied_with_extra = event.model_copy(update={unknown_key: unknown_value})
    assert copied_with_extra.__dict__[unknown_key] == unknown_value
    assert_rejected_without_echo(copied_with_extra)

    invalid_source = "untrusted-invalid-source-canary"
    constructed_with_invalid_field = PrivilegedSecurityEvent.model_construct(
        kind=SecurityEventKind.AUTHENTICATION_FAILED,
        source=cast(SecurityEventSource, invalid_source),
        outcome=SecurityEventOutcome.FAILED,
    )
    assert constructed_with_invalid_field.__dict__["source"] == invalid_source
    assert_rejected_without_echo(constructed_with_invalid_field)

    assert not [record for record in caplog.records if record.name == "fastapi_template.services.privileged_audit"]


def test_invalid_security_event_fails_without_logging_input(caplog: pytest.LogCaptureFixture) -> None:
    """Invalid fields and non-event objects cannot emit or echo caller data."""
    canary = "private-payload-canary"
    with pytest.raises(ValidationError) as error:
        PrivilegedSecurityEvent.model_validate(
            {
                "kind": SecurityEventKind.SEARCHED,
                "source": SecurityEventSource.CLI,
                "operation": canary,
                "target_kind": PrivilegedTargetKind.OPERATOR,
                "outcome": SecurityEventOutcome.FOUND,
            }
        )
    with pytest.raises(TypeError, match="event must be a PrivilegedSecurityEvent"):
        log_privileged_security_event(cast(PrivilegedSecurityEvent, object()))

    assert not [record for record in caplog.records if record.name == "fastapi_template.services.privileged_audit"]
    assert canary not in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field_name", "invalid_value", "canary"),
    [
        ("reason_code", "operator@example.invalid", "operator@example.invalid"),
        ("target_id", "malformed-uuid-canary", "malformed-uuid-canary"),
        ("executor_name", f"audit_cli_{'x' * 2048}", "audit_cli_"),
    ],
)
async def test_mutation_writer_rejects_malicious_copies_without_serializing_input(
    field_name: str,
    invalid_value: str,
    canary: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The writer rejects malformed copies without serializer warnings or data leaks."""
    copied = PrivilegedMutation.model_validate(_operator_event_data()).model_copy(update={field_name: invalid_value})
    mock_session = Mock()
    mock_session.in_transaction.return_value = True

    with warnings.catch_warnings(record=True) as observed_warnings:
        warnings.simplefilter("always")
        with pytest.raises(PrivilegedAuditError) as error:
            await record_privileged_mutation(cast(AsyncSession, mock_session), copied)

    assert not observed_warnings
    assert canary not in str(error.value)
    assert canary not in caplog.text
    mock_session.execute.assert_not_called()
    mock_session.add.assert_not_called()


@pytest.mark.asyncio
async def test_mutation_writer_rejects_untrusted_extra_key_without_echoing_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Unknown copied keys stay out of mutation errors and serializer warnings."""
    unknown_key = "untrusted-extra-field-name-canary"
    unknown_value = "untrusted-extra-field-value-canary"
    event = PrivilegedMutation.model_validate(_operator_event_data()).model_copy(update={unknown_key: unknown_value})
    assert event.__dict__[unknown_key] == unknown_value
    mock_session = Mock()
    mock_session.in_transaction.return_value = True

    with warnings.catch_warnings(record=True) as observed_warnings:
        warnings.simplefilter("always")
        with pytest.raises(PrivilegedAuditError, match="event must be a valid PrivilegedMutation") as error:
            await record_privileged_mutation(cast(AsyncSession, mock_session), event)

    assert not observed_warnings
    assert str(error.value) == "event must be a valid PrivilegedMutation"
    assert error.value.__cause__ is None
    assert error.value.__suppress_context__
    assert unknown_key not in str(error.value)
    assert unknown_value not in str(error.value)
    assert unknown_key not in caplog.text
    assert unknown_value not in caplog.text
    mock_session.execute.assert_not_called()
    mock_session.add.assert_not_called()
