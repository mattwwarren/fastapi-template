"""Organization table and related API schemas."""

from __future__ import annotations

from datetime import datetime
from typing import ClassVar
from uuid import UUID

import sqlalchemy as sa
from pydantic import ValidationInfo, field_validator
from sqlmodel import Field, SQLModel
from sqlmodel._compat import SQLModelConfig

from fastapi_template.models.base import TimestampedTable
from fastapi_template.models.membership import MembershipRole
from fastapi_template.models.shared import UserInfo

# Constants for validation
MAX_ORG_NAME_LENGTH = 255


class OrganizationBase(SQLModel):
    name: str


class Organization(TimestampedTable, OrganizationBase, table=True):
    enabled: bool = Field(
        default=True,
        sa_column=sa.Column(sa.Boolean(), nullable=False, server_default=sa.true()),
    )


class OrganizationCreate(OrganizationBase):
    """Schema for creating a new organization.

    Note: Uniqueness of organization name must be enforced at the service/database
    layer, as validators cannot perform database queries.
    """

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str, info: ValidationInfo) -> str:  # noqa: ARG003
        """Validate organization name field.

        Args:
            value: The name value to validate
            info: Pydantic validation context

        Returns:
            The validated and trimmed name

        Raises:
            ValueError: If name is empty/whitespace or exceeds max length
        """
        value = value.strip()
        if not value:
            msg = "Organization name cannot be empty or whitespace"
            raise ValueError(msg)
        if len(value) > MAX_ORG_NAME_LENGTH:
            msg = f"Organization name must be {MAX_ORG_NAME_LENGTH} characters or less"
            raise ValueError(msg)
        return value


class OrganizationRead(OrganizationBase):
    id: UUID
    created_at: datetime
    updated_at: datetime
    enabled: bool = Field(
        description="Whether organization access is enabled",
        schema_extra={"json_schema_extra": {"readOnly": True}},
    )
    users: list[UserInfo] = Field(default_factory=list)
    caller_role: MembershipRole | None = Field(
        default=None,
        description=(
            "The signed-in caller's membership role in this organization, regardless of which tenant is selected. "
            "Create and update responses include the role when known; otherwise this field is null, including for "
            "anonymous standalone access."
        ),
        schema_extra={"json_schema_extra": {"readOnly": True}},
    )

    model_config: ClassVar[SQLModelConfig] = {"from_attributes": True}


class OrganizationUpdate(SQLModel):
    name: str | None = None

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str | None, info: ValidationInfo) -> str | None:  # noqa: ARG003
        """Validate organization name field.

        Args:
            value: The name value to validate
            info: Pydantic validation context

        Returns:
            The validated and trimmed name, or None if not provided

        Raises:
            ValueError: If name is empty/whitespace or exceeds max length
        """
        if value is not None:
            value = value.strip()
            if not value:
                msg = "Organization name cannot be empty or whitespace"
                raise ValueError(msg)
            if len(value) > MAX_ORG_NAME_LENGTH:
                msg = f"Organization name must be {MAX_ORG_NAME_LENGTH} characters or less"
                raise ValueError(msg)
        return value
