"""Contract for the minimal profile: an empty Alembic scaffold."""

import importlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import Engine, inspect
from sqlmodel import SQLModel

PROJECT_ROOT = Path(__file__).parents[3]

# These describe freshly generated output and stop holding once a project adds
# its first model, so only the template maintainers' workflow enables them.
pytestmark = pytest.mark.skipif(
    os.getenv("GENERATED_TEMPLATE_EXPECTED") != "1",
    reason="checks freshly generated template output",
)


def test_no_revisions_and_no_application_tables(alembic_engine: Engine) -> None:
    assert not list((PROJECT_ROOT / "alembic" / "versions").glob("*.py"))
    assert set(inspect(alembic_engine).get_table_names()) - {"alembic_version"} == set()


def test_model_registry_is_empty() -> None:
    importlib.import_module("fastapi_template.db.base")
    assert not SQLModel.metadata.tables


def test_first_revision_autogenerates(database_url: str, tmp_path: Path) -> None:
    """Autogenerate the first revision in a disposable copy of the scaffold."""
    shutil.copy2(PROJECT_ROOT / "alembic.ini", tmp_path / "alembic.ini")
    shutil.copytree(PROJECT_ROOT / "alembic", tmp_path / "alembic")

    subprocess.run(
        [sys.executable, "-m", "alembic", "revision", "--autogenerate", "-m", "first"],
        cwd=tmp_path,
        env={**os.environ, "DATABASE_URL": database_url},
        check=True,
    )

    assert len(list((tmp_path / "alembic" / "versions").glob("*.py"))) == 1
