Troubleshooting
===============

Common issues and fixes:

Database startup connection fails
  The startup error's ``DATABASE_URL`` hint omits URL user information. Check
  the configured database username and password in your deployment settings
  directly; do not add credentials to logs or shared diagnostics.

Migrations not detecting tables
  Ensure the new model is imported in ``fastapi_template/db/base.py``. Alembic
  uses ``SQLModel.metadata`` and will not see models that are not imported.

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
       -e DATABASE_URL=postgresql+psycopg://app:app@postgres:5432/app_test \
       test:latest /app/.venv/bin/alembic upgrade head

.. COPIER:PROFILE-DEMO-BEGIN

"relation does not exist" in tests
  The test harness uses Alembic migrations. Confirm the migration exists and
  pytest-alembic runs without errors. Check the containerized Postgres logs.

.. COPIER:PROFILE-DEMO-END

.. COPIER:PROFILE-MINIMAL-BEGIN

"relation does not exist" in tests
  The test harness uses Alembic migrations. Confirm the migration exists and
  ``alembic upgrade head`` succeeds. Check the containerized Postgres logs.

.. COPIER:PROFILE-MINIMAL-END

DevSpace cannot find pods
  Confirm the image selector matches the Helm chart label and that the build
  step ran. The default selector uses ``app.kubernetes.io/name=devspace-app``.

DevSpace targets the wrong cluster or namespace
  The project slug supplies default cluster, namespace and image names:
  lowercase, underscores changed to hyphens, and edge separators removed. Set
  DNS-safe overrides to target existing resources; verify ``CLUSTER_NAME``
  before teardown because ``devspace run k3d-down`` deletes that cluster.

  .. code-block:: bash

     export CLUSTER_NAME=my-existing-cluster
     export NAMESPACE=my-existing-namespace
     export IMAGE_NAME=my-api

Health endpoint hangs
  Pytest has a 120-second per-test timeout that includes fixture setup and
  teardown. For a slow test, rerun its node with ``--timeout=240`` to collect
  more diagnostics. This suite timeout is separate from the health endpoint's
  two-second database deadline. Check the database connection and the
  ``health_check_timeout`` log when readiness fails.

Warnings fail pytest
  The test suite treats warnings as errors so leaked coroutines, sockets and
  Redis resources fail near their source. Rerun the affected test with
  ``uv run pytest <test-path>::<test-name> -vv -o addopts=``; the project
  warning policy remains active when ``addopts`` is cleared. For a delayed
  unawaited-coroutine warning, use ``PYTHONTRACEMALLOC=10`` to capture its
  allocation site. Close resources in fixture teardown; do not add a broad
  warning ignore.

Logging level mismatch
  Set ``LOG_LEVEL`` in the service environment and restart the app. Uvicorn
  reads it when loading the shipped ``<project_package>/core/logging.yaml``.

.. COPIER:PROFILE-DEMO-BEGIN

Membership role enum errors in existing projects
------------------------------------------------
Projects generated before this fix may have stored ``OWNER``, ``ADMIN`` or
``MEMBER`` in ``membership.role``. The corrected model reads lowercase role
values, so those uppercase rows can fail to load. Back up the database and
stop old application writers before running this one-off repair outside
Alembic, then start the fixed application:

.. code-block:: sql

   UPDATE membership SET role = lower(role) WHERE role IN ('OWNER','ADMIN','MEMBER');

Freshly generated projects do not need this repair.

.. COPIER:PROFILE-DEMO-END
