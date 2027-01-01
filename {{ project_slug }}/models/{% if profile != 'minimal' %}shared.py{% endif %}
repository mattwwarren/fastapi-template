"""Shared response schemas used across multiple resources."""

from datetime import datetime
from typing import ClassVar
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlmodel import SQLModel


class CurrentUser(BaseModel):
    """Authenticated user context extracted from a trusted request identity."""

    id: UUID = Field(..., description="Application user ID")
    subject: str = Field(..., description="External identity subject")
    issuer: str | None = Field(default=None, description="External identity issuer")
    email: str = Field(..., description="User email from token claims")
    organization_id: UUID | None = Field(default=None, description="Organization/tenant ID from token claims")

    # Contains PII (email) -- see ARCHITECTURE.md Invariant 10; enforced in cache_set
    pii: ClassVar[bool] = True


class OrganizationInfo(SQLModel):
    id: UUID
    name: str
    created_at: datetime
    updated_at: datetime

    # SQLModel expects SQLModelConfig but accepts ConfigDict at runtime
    model_config: ClassVar[ConfigDict] = ConfigDict(from_attributes=True)  # type: ignore[assignment]


class UserInfo(SQLModel):
    id: UUID
    email: str
    name: str
    created_at: datetime
    updated_at: datetime

    # SQLModel expects SQLModelConfig but accepts ConfigDict at runtime
    model_config: ClassVar[ConfigDict] = ConfigDict(from_attributes=True)  # type: ignore[assignment]
    # Contains PII (email) -- see ARCHITECTURE.md Invariant 10; enforced in cache_set
    pii: ClassVar[bool] = True
