"""Tests for shared TimestampedTable defaults without database fixtures.

The unit conftest overrides the parent reset fixture as a no-op and makes its
engine and session fixtures fail; these model validation checks need neither.
"""

from datetime import UTC, datetime
from uuid import uuid4

from {{ project_slug }}.models.base import TimestampedTable


def test_timestamped_table_defaults_database_managed_fields_to_none() -> None:
    model = TimestampedTable()

    assert model.id is None
    assert model.created_at is None
    assert model.updated_at is None


def test_timestamped_table_preserves_explicit_uuid_and_aware_timestamps() -> None:
    identifier = uuid4()
    created_at = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    updated_at = datetime(2026, 12, 25, 12, 30, tzinfo=UTC)

    model = TimestampedTable.model_validate({"id": identifier, "created_at": created_at, "updated_at": updated_at})

    assert model.id == identifier
    assert model.created_at == created_at
    assert model.updated_at == updated_at
