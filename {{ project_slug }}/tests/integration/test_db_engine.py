"""Integration tests for async database engine configuration."""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from {{ project_slug }}.db.session import create_db_engine

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("echo", [False, True])
async def test_db_errors_hide_bound_parameters(database_url: str, echo: bool) -> None:
    """Keep bound values out of rendered database errors in both echo modes."""
    engine = create_db_engine(database_url, echo=echo)
    probe = "bound-value-94-regression"

    try:
        with pytest.raises(DBAPIError, match="division by zero") as exc_info:
            async with engine.connect() as connection:
                await connection.execute(text("SELECT length(CAST(:probe AS text)) / 0"), {"probe": probe})

        assert probe not in str(exc_info.value)
    finally:
        await engine.dispose()
