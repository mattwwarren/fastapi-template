"""Bounded schemas for privileged mutation and security audit events."""

from __future__ import annotations

import json
import re
from enum import StrEnum
from typing import ClassVar, Self
from uuid import UUID

from pydantic import Field, field_validator, model_validator
from sqlmodel import SQLModel
from sqlmodel._compat import SQLModelConfig

from fastapi_template.models.activity_log import ActivityAction

MAX_DETAILS_BYTES = 1024
EXECUTOR_LOGIN_PATTERN = re.compile(r"^audit_cli_[0-9a-f]{32}$")


class PrivilegedActorKind(StrEnum):
    """Authenticated source that performed a protected mutation."""

    OPERATOR = "operator"
    EXECUTOR = "executor"


class PrivilegedTargetKind(StrEnum):
    """Internal target types supported by the bounded mutation record."""

    OPERATOR = "operator"
    USER = "user"
    ORGANIZATION = "organization"
    MEMBERSHIP = "membership"


class PrivilegedOperation(StrEnum):
    """Closed mutation vocabulary shared by writers and downstream readers."""

    OPERATOR_BOOTSTRAP = "operator_bootstrap"
    OPERATOR_RECOVERY = "operator_recovery"
    OPERATOR_ROLE_CHANGE = "operator_role_change"
    USER_SUSPENSION = "user_suspension"
    USER_RESTORATION = "user_restoration"
    ORGANIZATION_SUSPENSION = "organization_suspension"
    ORGANIZATION_RESTORATION = "organization_restoration"
    MEMBERSHIP_OWNERSHIP_REPAIR = "membership_ownership_repair"


OPERATION_TARGET_KIND: dict[PrivilegedOperation, PrivilegedTargetKind] = {
    PrivilegedOperation.OPERATOR_BOOTSTRAP: PrivilegedTargetKind.OPERATOR,
    PrivilegedOperation.OPERATOR_RECOVERY: PrivilegedTargetKind.OPERATOR,
    PrivilegedOperation.OPERATOR_ROLE_CHANGE: PrivilegedTargetKind.OPERATOR,
    PrivilegedOperation.USER_SUSPENSION: PrivilegedTargetKind.USER,
    PrivilegedOperation.USER_RESTORATION: PrivilegedTargetKind.USER,
    PrivilegedOperation.ORGANIZATION_SUSPENSION: PrivilegedTargetKind.ORGANIZATION,
    PrivilegedOperation.ORGANIZATION_RESTORATION: PrivilegedTargetKind.ORGANIZATION,
    PrivilegedOperation.MEMBERSHIP_OWNERSHIP_REPAIR: PrivilegedTargetKind.MEMBERSHIP,
}


class PrivilegedReasonCode(StrEnum):
    """Closed, short reason vocabulary for mutation and security events."""

    OPERATOR_BOOTSTRAP = "operator_bootstrap"
    OPERATOR_RECOVERY = "operator_recovery"
    OPERATOR_ROLE_CHANGE = "operator_role_change"
    USER_SUSPENSION = "user_suspension"
    USER_RESTORATION = "user_restoration"
    ORGANIZATION_SUSPENSION = "organization_suspension"
    ORGANIZATION_RESTORATION = "organization_restoration"
    OWNERSHIP_REPAIR = "ownership_repair"
    AUTHENTICATION_FAILED = "authentication_failed"
    AUTHORIZATION_DENIED = "authorization_denied"
    TARGET_NOT_FOUND = "target_not_found"
    EMERGENCY_ACTION = "emergency_action"


class PrivilegedRole(StrEnum):
    """Role values allowed in the compact role-change projection."""

    PLATFORM_ADMIN = "platform_admin"
    PLATFORM_SUPERADMIN = "platform_superadmin"
    OWNER = "owner"
    ADMIN = "admin"
    MEMBER = "member"


class SecurityEventKind(StrEnum):
    """Security outcomes emitted independently of database activity logging."""

    INSPECTED = "privileged_inspected"
    SEARCHED = "privileged_searched"
    REFUSED = "privileged_refused"
    AUTHENTICATION_FAILED = "privileged_authentication_failed"
    EMERGENCY_ACTION = "privileged_emergency_action"


class SecurityEventSource(StrEnum):
    """Trusted runtime that observed the security outcome."""

    CLI = "cli"
    PRIVATE_SERVICE = "private_service"


class SecurityEventOutcome(StrEnum):
    """Small result vocabulary safe to include in security logs."""

    FOUND = "found"
    NOT_FOUND = "not_found"
    ALLOWED = "allowed"
    DENIED = "denied"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class SecurityEventOperation(StrEnum):
    """Read or authentication actions that are not protected mutations."""

    OPERATOR_LOOKUP = "operator_lookup"
    HISTORY_READ = "history_read"
    OPERATOR_SEARCH = "operator_search"


class PrivilegedSecurityEvent(SQLModel):
    """Validated, per-kind fields for one redacted security event.

    Read and search actions use ``SecurityEventOperation``. Mutation operations
    appear only for an identified refusal or emergency action. Unknown targets
    and reasons stay absent instead of being inferred from the event kind.
    """

    model_config: ClassVar[SQLModelConfig] = {
        "extra": "forbid",
        "frozen": True,
        "hide_input_in_errors": True,
        "strict": True,
    }

    kind: SecurityEventKind
    source: SecurityEventSource
    operation: PrivilegedOperation | SecurityEventOperation | None = None
    target_kind: PrivilegedTargetKind | None = None
    reason_code: PrivilegedReasonCode | None = None
    outcome: SecurityEventOutcome

    @model_validator(mode="after")
    def validate_kind_contract(self) -> Self:
        """Keep each security kind to its exact bounded fields and outcomes."""
        if self.kind == SecurityEventKind.INSPECTED:
            self._validate_inspection()
        elif self.kind == SecurityEventKind.SEARCHED:
            self._validate_search()
        elif self.kind == SecurityEventKind.REFUSED:
            self._validate_refusal()
        elif self.kind == SecurityEventKind.AUTHENTICATION_FAILED:
            self._validate_authentication_failure()
        else:
            self._validate_emergency_action()
        return self

    def _validate_inspection(self) -> None:
        valid_operation = self.operation in {
            SecurityEventOperation.OPERATOR_LOOKUP,
            SecurityEventOperation.HISTORY_READ,
        }
        valid_target = (
            self.target_kind is None
            if self.operation == SecurityEventOperation.HISTORY_READ
            else self.target_kind in {None, PrivilegedTargetKind.OPERATOR}
        )
        if (
            not valid_operation
            or not valid_target
            or self.reason_code is not None
            or self.outcome not in {SecurityEventOutcome.FOUND, SecurityEventOutcome.NOT_FOUND}
        ):
            msg = "inspection events require a read operation and found outcome"
            raise ValueError(msg)

    def _validate_search(self) -> None:
        if (
            self.operation != SecurityEventOperation.OPERATOR_SEARCH
            or self.target_kind is not None
            or self.reason_code is not None
            or self.outcome not in {SecurityEventOutcome.FOUND, SecurityEventOutcome.NOT_FOUND}
        ):
            msg = "search events require only the search operation and result"
            raise ValueError(msg)

    def _validate_refusal(self) -> None:
        if self.reason_code is None:
            msg = "refusal events require a closed reason"
            raise ValueError(msg)
        expected_outcome = {
            PrivilegedReasonCode.AUTHORIZATION_DENIED: SecurityEventOutcome.DENIED,
            PrivilegedReasonCode.TARGET_NOT_FOUND: SecurityEventOutcome.NOT_FOUND,
        }.get(self.reason_code)
        if expected_outcome is None or self.outcome != expected_outcome:
            msg = "refusal events require a matching closed reason and outcome"
            raise ValueError(msg)
        self._validate_operation_target_pair()

    def _validate_authentication_failure(self) -> None:
        if (
            self.operation is not None
            or self.target_kind is not None
            or self.reason_code is not None
            or self.outcome != SecurityEventOutcome.FAILED
        ):
            msg = "pre-identification authentication failures cannot name an operation, target, or reason"
            raise ValueError(msg)

    def _validate_emergency_action(self) -> None:
        if (
            not isinstance(self.operation, PrivilegedOperation)
            or self.target_kind is None
            or self.reason_code != PrivilegedReasonCode.EMERGENCY_ACTION
            or self.outcome not in {SecurityEventOutcome.SUCCEEDED, SecurityEventOutcome.FAILED}
        ):
            msg = "emergency events require a mutation, target, emergency reason, and result"
            raise ValueError(msg)
        self._validate_operation_target_pair()

    def _validate_operation_target_pair(self) -> None:
        """Keep identified refusal and emergency targets consistent with mutations."""
        if (
            self.operation is not None
            and self.target_kind is not None
            and (
                not isinstance(self.operation, PrivilegedOperation)
                or OPERATION_TARGET_KIND[self.operation] != self.target_kind
            )
        ):
            msg = "security event operation and target do not match"
            raise ValueError(msg)


class PrivilegedMutation(SQLModel):
    """Validated input for one successful protected mutation.

    The writer maps ``target_id`` to ``ActivityLog.resource_id``. The JSONB
    projection deliberately excludes that duplicate and contains no arbitrary
    caller-provided mapping.
    """

    model_config: ClassVar[SQLModelConfig] = {
        "extra": "forbid",
        "frozen": True,
        "hide_input_in_errors": True,
        "strict": True,
    }

    actor_kind: PrivilegedActorKind
    operator_id: UUID | None = None
    executor_name: str | None = Field(default=None, min_length=42, max_length=42)
    operation: PrivilegedOperation
    target_kind: PrivilegedTargetKind
    target_id: UUID
    user_id: UUID | None = None
    organization_id: UUID | None = None
    membership_id: UUID | None = None
    request_id: UUID
    reason_code: PrivilegedReasonCode
    role_before: PrivilegedRole | None = None
    role_after: PrivilegedRole | None = None
    enabled_before: bool | None = None
    enabled_after: bool | None = None

    @field_validator("operator_id", "target_id", "user_id", "organization_id", "membership_id", "request_id")
    @classmethod
    def reject_nil_ids(cls, value: UUID | None) -> UUID | None:
        """Reject the nil UUID at every identity boundary."""
        if value is not None and value.int == 0:
            msg = "privileged mutation identifiers must be non-nil UUIDs"
            raise ValueError(msg)
        return value

    @field_validator("executor_name")
    @classmethod
    def validate_executor_name(cls, value: str | None) -> str | None:
        """Accept only the opaque login name derived from the CLI database role."""
        if value is not None and EXECUTOR_LOGIN_PATTERN.fullmatch(value) is None:
            msg = "executor_name must be a named audit CLI login"
            raise ValueError(msg)
        return value

    @model_validator(mode="after")
    def validate_operation_contract(self) -> Self:
        """Bind actor, operation, reason, target, identifiers, and typed deltas."""
        self._validate_actor()
        self._validate_delta_pairs()

        reason_code, actor_kinds = {
            PrivilegedOperation.OPERATOR_BOOTSTRAP: (
                PrivilegedReasonCode.OPERATOR_BOOTSTRAP,
                {PrivilegedActorKind.EXECUTOR},
            ),
            PrivilegedOperation.OPERATOR_RECOVERY: (
                PrivilegedReasonCode.OPERATOR_RECOVERY,
                {PrivilegedActorKind.EXECUTOR},
            ),
            PrivilegedOperation.OPERATOR_ROLE_CHANGE: (
                PrivilegedReasonCode.OPERATOR_ROLE_CHANGE,
                {PrivilegedActorKind.OPERATOR},
            ),
            PrivilegedOperation.USER_SUSPENSION: (
                PrivilegedReasonCode.USER_SUSPENSION,
                {PrivilegedActorKind.OPERATOR, PrivilegedActorKind.EXECUTOR},
            ),
            PrivilegedOperation.USER_RESTORATION: (
                PrivilegedReasonCode.USER_RESTORATION,
                {PrivilegedActorKind.OPERATOR, PrivilegedActorKind.EXECUTOR},
            ),
            PrivilegedOperation.ORGANIZATION_SUSPENSION: (
                PrivilegedReasonCode.ORGANIZATION_SUSPENSION,
                {PrivilegedActorKind.OPERATOR, PrivilegedActorKind.EXECUTOR},
            ),
            PrivilegedOperation.ORGANIZATION_RESTORATION: (
                PrivilegedReasonCode.ORGANIZATION_RESTORATION,
                {PrivilegedActorKind.OPERATOR, PrivilegedActorKind.EXECUTOR},
            ),
            PrivilegedOperation.MEMBERSHIP_OWNERSHIP_REPAIR: (
                PrivilegedReasonCode.OWNERSHIP_REPAIR,
                {PrivilegedActorKind.OPERATOR},
            ),
        }[self.operation]
        if (
            self.target_kind != OPERATION_TARGET_KIND[self.operation]
            or self.reason_code != reason_code
            or self.actor_kind not in actor_kinds
        ):
            msg = "privileged operation has an invalid actor, target, or reason"
            raise ValueError(msg)

        if self.operation in {
            PrivilegedOperation.OPERATOR_BOOTSTRAP,
            PrivilegedOperation.OPERATOR_RECOVERY,
            PrivilegedOperation.OPERATOR_ROLE_CHANGE,
        }:
            self._validate_operator_role_operation()
        elif self.operation in {
            PrivilegedOperation.USER_SUSPENSION,
            PrivilegedOperation.USER_RESTORATION,
            PrivilegedOperation.ORGANIZATION_SUSPENSION,
            PrivilegedOperation.ORGANIZATION_RESTORATION,
        }:
            self._validate_enabled_operation()
        else:
            self._validate_ownership_repair()
        return self

    def _validate_actor(self) -> None:
        """Require exactly the identity shape for the authenticated actor kind."""
        if self.actor_kind == PrivilegedActorKind.OPERATOR:
            if self.operator_id is None or self.executor_name is not None:
                msg = "operator events require operator_id only"
                raise ValueError(msg)
        elif self.operator_id is not None or self.executor_name is None:
            msg = "executor events require executor_name only"
            raise ValueError(msg)

    def _validate_delta_pairs(self) -> None:
        """Reject partial or no-op role and enabled deltas."""
        role_pair = self.role_before is not None or self.role_after is not None
        if role_pair and self.role_after is None:
            msg = "role changes require role_after"
            raise ValueError(msg)
        enabled_pair = self.enabled_before is not None or self.enabled_after is not None
        if enabled_pair and (self.enabled_before is None or self.enabled_after is None):
            msg = "enabled changes require both before and after values"
            raise ValueError(msg)
        if enabled_pair and self.enabled_before == self.enabled_after:
            msg = "enabled changes must change the value"
            raise ValueError(msg)

    def _validate_operator_role_operation(self) -> None:
        """Enforce bootstrap, recovery, and role-change transition shapes."""
        related_ids = (self.user_id, self.organization_id, self.membership_id)
        if any(value is not None for value in related_ids) or self.enabled_before is not None:
            msg = "operator role operations do not accept related IDs or enabled changes"
            raise ValueError(msg)
        platform_roles = {PrivilegedRole.PLATFORM_ADMIN, PrivilegedRole.PLATFORM_SUPERADMIN}
        if self.role_after not in platform_roles:
            msg = "operator role operations require a fixed platform role"
            raise ValueError(msg)
        if self.operation == PrivilegedOperation.OPERATOR_BOOTSTRAP and self.role_before is not None:
            msg = "operator bootstrap has no previous role"
            raise ValueError(msg)
        if self.operation == PrivilegedOperation.OPERATOR_RECOVERY and (
            self.role_before not in platform_roles or self.role_before == self.role_after
        ):
            msg = "operator recovery requires distinct fixed previous and new platform roles"
            raise ValueError(msg)
        if self.operation == PrivilegedOperation.OPERATOR_ROLE_CHANGE and (
            self.role_before not in platform_roles or self.role_before == self.role_after
        ):
            msg = "operator role changes require distinct fixed platform roles"
            raise ValueError(msg)

    def _validate_enabled_operation(self) -> None:
        """Enforce user and organization suspension/restoration projections."""
        is_user = self.target_kind == PrivilegedTargetKind.USER
        is_restoration = self.operation in {
            PrivilegedOperation.USER_RESTORATION,
            PrivilegedOperation.ORGANIZATION_RESTORATION,
        }
        expected_before = not is_restoration
        if is_user:
            if self.user_id != self.target_id or self.organization_id is not None or self.membership_id is not None:
                msg = "user suspension and restoration require only the matching user_id"
                raise ValueError(msg)
        elif self.organization_id != self.target_id or self.user_id is not None or self.membership_id is not None:
            msg = "organization suspension and restoration require only the matching organization_id"
            raise ValueError(msg)
        if (
            self.role_before is not None
            or self.role_after is not None
            or self.enabled_before != expected_before
            or self.enabled_after != is_restoration
        ):
            msg = "suspension and restoration require the matching enabled transition"
            raise ValueError(msg)

    def _validate_ownership_repair(self) -> None:
        """Enforce the membership role and related-ID shape for repair."""
        membership_roles = {PrivilegedRole.OWNER, PrivilegedRole.ADMIN, PrivilegedRole.MEMBER}
        if (
            self.membership_id != self.target_id
            or self.user_id is None
            or self.organization_id is None
            or self.enabled_before is not None
            or self.enabled_after is not None
            or self.role_before not in membership_roles
            or self.role_after not in membership_roles
            or self.role_before == self.role_after
        ):
            msg = "ownership repair requires matching membership IDs and a changed membership role"
            raise ValueError(msg)

    @property
    def action(self) -> ActivityAction:
        """Return the existing activity action for this successful mutation."""
        if self.operation == PrivilegedOperation.OPERATOR_BOOTSTRAP:
            return ActivityAction.CREATE
        return ActivityAction.UPDATE

    def details_projection(self) -> dict[str, object]:
        """Build the fresh, allowlisted JSONB projection and enforce its byte cap."""
        details: dict[str, object] = {
            "actor_kind": self.actor_kind.value,
            "operation": self.operation.value,
            "target_kind": self.target_kind.value,
            "request_id": str(self.request_id),
            "reason_code": self.reason_code.value,
        }
        if self.operator_id is not None:
            details["operator_id"] = str(self.operator_id)
        if self.executor_name is not None:
            details["executor_name"] = self.executor_name
        if self.user_id is not None:
            details["user_id"] = str(self.user_id)
        if self.organization_id is not None:
            details["organization_id"] = str(self.organization_id)
        if self.membership_id is not None:
            details["membership_id"] = str(self.membership_id)
        if self.role_before is not None:
            details["role_before"] = self.role_before.value
        if self.role_after is not None:
            details["role_after"] = self.role_after.value
        if self.enabled_before is not None:
            details["enabled_before"] = self.enabled_before
            details["enabled_after"] = self.enabled_after
        serialized = json.dumps(details, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        if len(serialized.encode("utf-8")) > MAX_DETAILS_BYTES:
            msg = "privileged mutation details exceed the byte limit"
            raise ValueError(msg)
        return details
