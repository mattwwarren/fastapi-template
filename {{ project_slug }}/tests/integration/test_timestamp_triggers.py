"""Integration coverage for database-managed update timestamps.

The autouse ``reset_db`` fixture clears rows, then ``default_auth_user_in_org``
seeds a user, organization, and membership. ``tenant_factory`` also adds a user
and membership, and ``test_tenant_isolation.py`` shows direct document
construction. This test creates its own organization and document because
trigger behavior needs only that foreign-key relationship, not auth,
membership, API, or storage setup.
"""

from __future__ import annotations

import re

import pytest
import sqlalchemy as sa
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import SQLModel

from {{ project_slug }}.models.document import Document
from {{ project_slug }}.models.organization import Organization

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_document_update_refreshes_updated_at(session: AsyncSession) -> None:
    """A direct SQL update advances document.updated_at and preserves created_at."""
    organization = Organization(name="Timestamp trigger test organization")
    session.add(organization)
    await session.flush()

    organization_id = organization.id
    assert organization_id is not None

    document = Document(
        filename="before.txt",
        content_type="text/plain",
        file_size=12,
        organization_id=organization_id,
        storage_path="timestamp-tests/before.txt",
        storage_url="/timestamp-tests/before.txt",
    )
    session.add(document)
    await session.commit()
    await session.refresh(document)

    document_id = document.id
    created_at = document.created_at
    updated_at = document.updated_at
    assert document_id is not None
    assert created_at is not None
    assert updated_at is not None
    assert created_at.tzinfo is not None
    assert updated_at.tzinfo is not None

    document_table = sa.table(
        "document",
        sa.column("id", sa.UUID(as_uuid=True)),
        sa.column("organization_id", sa.UUID(as_uuid=True)),
        sa.column("filename", sa.String()),
    )
    await session.execute(
        sa.update(document_table)
        .where(
            document_table.c.id == document_id,
            document_table.c.organization_id == organization_id,
        )
        .values(filename="after.txt")
    )
    await session.commit()
    await session.refresh(document)

    assert document.filename == "after.txt"
    assert document.created_at == created_at
    assert document.updated_at is not None
    assert document.updated_at > updated_at


@pytest.mark.asyncio
async def test_timestamped_tables_have_enabled_update_triggers(session: AsyncSession) -> None:
    """Every timestamped model table has exactly one correctly configured trigger."""
    schema = str((await session.execute(text("SELECT current_schema()"))).scalar_one())
    expected_tables = {
        (table.schema or schema, table.name) for table in SQLModel.metadata.sorted_tables if "updated_at" in table.c
    }
    assert any(table_name == "document" for _, table_name in expected_tables)

    result = await session.execute(
        text(
            """
            SELECT table_ns.nspname AS table_schema,
                   relation.relname AS table_name,
                   tg.tgname AS trigger_name,
                   tg.tgenabled AS trigger_enabled,
                   fn.proname AS function_name,
                   pg_get_triggerdef(tg.oid, true) AS trigger_definition
            FROM pg_trigger AS tg
            JOIN pg_class AS relation ON relation.oid = tg.tgrelid
            JOIN pg_namespace AS table_ns ON table_ns.oid = relation.relnamespace
            JOIN pg_proc AS fn ON fn.oid = tg.tgfoid
            WHERE NOT tg.tgisinternal
            """
        )
    )
    trigger_rows = result.mappings().all()
    mismatches: list[str] = []

    for table_schema, table_name in sorted(expected_tables):
        trigger_name = f"{table_name}_set_updated_at"
        matches = [
            row
            for row in trigger_rows
            if row["table_schema"] == table_schema
            and row["table_name"] == table_name
            and row["trigger_name"] == trigger_name
        ]
        if len(matches) != 1:
            mismatches.append(f"{table_schema}.{table_name}: expected one {trigger_name}, found {len(matches)}")
            continue

        trigger = matches[0]
        definition = " ".join(str(trigger["trigger_definition"]).upper().split())
        raw_trigger_enabled = trigger["trigger_enabled"]
        trigger_enabled = (
            raw_trigger_enabled.decode("ascii") if isinstance(raw_trigger_enabled, bytes) else raw_trigger_enabled
        )
        if trigger_enabled not in {"O", "A"}:
            mismatches.append(
                f"{table_schema}.{table_name}: trigger is not enabled for ordinary writes "
                f"(tgenabled={raw_trigger_enabled!r}, type={type(raw_trigger_enabled).__name__})"
            )
        if trigger["function_name"] != "set_updated_at":
            mismatches.append(f"{table_schema}.{table_name}: trigger does not call set_updated_at()")
        if re.search(r"\bBEFORE UPDATE ON\b", definition) is None:
            mismatches.append(f"{table_schema}.{table_name}: trigger is not BEFORE UPDATE")
        if re.search(r"\bFOR EACH ROW\b", definition) is None:
            mismatches.append(f"{table_schema}.{table_name}: trigger is not FOR EACH ROW")

    assert not mismatches, "Invalid updated_at trigger coverage:\n" + "\n".join(mismatches)
