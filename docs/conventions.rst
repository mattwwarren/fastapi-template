Conventions
===========

High-level rules we stick to in this template:

- Async-only API and database access.
- Alembic is the source of truth for schema changes.
- SQLModel table discovery happens via ``fastapi_template/db/base.py``.
- Avoid putting code in ``__init__.py`` modules.
- Logging is configured via ``fastapi_template/core/logging.yaml``.
- Health checks must fail fast and return 503 on DB issues.
- List endpoints use ``fastapi-pagination`` and stable ordering.

File and package layout:

- ``fastapi_template/main.py``: FastAPI app wiring.
- ``fastapi_template/api/``: API endpoints.
- ``fastapi_template/models/``: SQLModel tables + read/write schemas.

.. COPIER:PROFILE-DEMO-BEGIN

- ``fastapi_template/services/``: DB-facing CRUD helpers.

.. COPIER:PROFILE-DEMO-END

- ``fastapi_template/db/``: async engine/session and Alembic model registry.
- ``fastapi_template/tests/``: package test suites; the repo-root
  ``tests/docker-compose.yml`` provides Postgres and Redis on dynamic host
  ports. The shared fixture retries ``up`` up to three times for an
  ``address already in use`` collision; other setup errors propagate
  immediately.
- ``alembic/``: migration environment and revisions.
