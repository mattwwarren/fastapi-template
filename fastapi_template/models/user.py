"""User table and related API schemas."""

from __future__ import annotations

from datetime import datetime
from typing import ClassVar
from uuid import UUID

import sqlalchemy as sa
from pydantic import ConfigDict, EmailStr, ValidationInfo, field_validator, model_validator
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlmodel import Field, SQLModel

from fastapi_template.models.base import TimestampedTable
from fastapi_template.models.shared import OrganizationInfo

# Constants for validation
MAX_NAME_LENGTH = 100


class UserBase(SQLModel):
    email: EmailStr = Field(description="User email address")
    name: str = Field(min_length=1, description="User full name")


class User(TimestampedTable, UserBase, table=True):
    enabled: bool = Field(
        default=True,
        sa_column=sa.Column(sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    kratos_identity_id: UUID | None = Field(
        default=None,
        unique=True,
        index=True,
        description="Ory Kratos identity UUID (one-to-one mapping)",
    )

    __tablename__ = "app_user"

    __table_args__ = (
        sa.UniqueConstraint(
            "email",
            name="uq_app_user_email",
        ),
    )

    # Contains PII (email) -- see ARCHITECTURE.md Invariant 10; enforced in cache_set
    pii: ClassVar[bool] = True


class ProviderIdentity(TimestampedTable, table=True):
    """Private link from an exact provider identity to an application user."""

    __tablename__ = "provider_identity"

    issuer: str = Field(sa_column=sa.Column(sa.Text(), nullable=False))
    subject: str = Field(sa_column=sa.Column(sa.Text(), nullable=False))
    user_id: UUID = Field(
        sa_column=sa.Column(
            PGUUID(as_uuid=True),
            sa.ForeignKey("app_user.id", ondelete="CASCADE"),
            nullable=False,
        )
    )

    __table_args__ = (
        sa.UniqueConstraint("issuer", "subject", name="uq_provider_identity_issuer_subject"),
        sa.Index("ix_provider_identity_user_id", "user_id"),
    )

    # Provider subjects are sensitive identity data, like the linked account email.
    pii: ClassVar[bool] = True


class UserCreate(UserBase):
    @model_validator(mode="before")
    @classmethod
    def reject_kratos_identity_id(cls, values: object) -> object:
        if isinstance(values, dict) and values.get("kratos_identity_id") is not None:
            msg = "kratos_identity_id is reserved for trusted provisioning"
            raise ValueError(msg)
        return values

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str, info: ValidationInfo) -> str:  # noqa: ARG003
        """Validate user name field.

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
            msg = "Name cannot be empty or whitespace"
            raise ValueError(msg)
        if len(value) > MAX_NAME_LENGTH:
            msg = f"Name must be {MAX_NAME_LENGTH} characters or less"
            raise ValueError(msg)
        return value


class UserRead(UserBase):
    id: UUID
    created_at: datetime
    updated_at: datetime
    kratos_identity_id: UUID | None = Field(
        default=None,
        description="Ory Kratos identity UUID (one-to-one mapping)",
    )
    organizations: list[OrganizationInfo] = Field(default_factory=list)

    # SQLModel expects SQLModelConfig but accepts ConfigDict at runtime
    model_config: ClassVar[ConfigDict] = ConfigDict(from_attributes=True)  # type: ignore[assignment]
    # Contains PII (email) -- see ARCHITECTURE.md Invariant 10; enforced in cache_set
    pii: ClassVar[bool] = True


class UserUpdate(SQLModel):
    email: EmailStr | None = None
    name: str | None = None

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str | None, info: ValidationInfo) -> str | None:  # noqa: ARG003
        """Validate user name field.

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
                msg = "Name cannot be empty or whitespace"
                raise ValueError(msg)
            if len(value) > MAX_NAME_LENGTH:
                msg = f"Name must be {MAX_NAME_LENGTH} characters or less"
                raise ValueError(msg)
        return value
