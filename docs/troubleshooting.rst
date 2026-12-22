Troubleshooting
===============

Common issues and fixes:

Migrations not detecting tables
  Ensure the new model is imported in ``app/db/base.py``. Alembic uses
  ``SQLModel.metadata`` and will not see models that are not imported.

Alembic cannot import the project package in the image
  If ``alembic upgrade head`` fails with ``ModuleNotFoundError`` from
  ``alembic/env.py``, run migrations from the generated project root. The
  image uses ``/app`` as its working directory and copies the source package
  there. ``alembic.ini`` sets ``prepend_sys_path = .`` so Alembic can import
  the copied package without installing the project into the venv again.

  A reachable Postgres database is required. Set ``DATABASE_URL`` to its
  async connection URL; this example assumes service ``postgres`` is on the
  Compose network ``test_default``:

  .. code-block:: bash

     docker run --rm --network test_default \
       -e DATABASE_URL=postgresql+asyncpg://app:app@postgres:5432/app_test \
       test:latest /app/.venv/bin/alembic upgrade head

"relation does not exist" in tests
  The test harness uses Alembic migrations. Confirm the migration exists and
  pytest-alembic runs without errors. Check the containerized Postgres logs.

DevSpace cannot find pods
  Confirm the image selector matches the Helm chart label and that the build
  step ran. The default selector uses ``app.kubernetes.io/name=devspace-app``.

Health endpoint hangs
  The health endpoint enforces a short DB timeout. If it hangs, ensure the
  DB connection is healthy and the timeout setting is applied.

Logging level mismatch
  Set ``LOG_LEVEL`` in the service environment and restart the app. Uvicorn
  reads it when loading the shipped ``<project_package>/core/logging.yaml``.
