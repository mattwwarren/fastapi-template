Conventions
===========

High-level rules we stick to in this template:

- Async-only API and database access.
- Alembic is the source of truth for schema changes.
- SQLModel table discovery happens via ``{{ project_slug }}/db/base.py``.
- Avoid putting code in ``__init__.py`` modules.
- Logging is configured via ``{{ project_slug }}/core/logging.yaml``.
- Health checks must fail fast and return 503 on DB issues.
- List endpoints use ``fastapi-pagination`` and stable ordering.

File and package layout:

- ``{{ project_slug }}/main.py``: FastAPI app wiring.
- ``{{ project_slug }}/api/``: API endpoints.
- ``{{ project_slug }}/models/``: SQLModel tables + read/write schemas.
{% if profile != 'minimal' %}
- ``{{ project_slug }}/services/``: DB-facing CRUD helpers.
{% endif %}
- ``{{ project_slug }}/db/``: async engine/session and Alembic model registry.
- ``{{ project_slug }}/tests/``: package test suites; the repo-root
  ``tests/docker-compose.yml`` provides Postgres and Redis on dynamic host
  ports. The shared fixture retries ``up`` up to three times for an
  ``address already in use`` collision; other setup errors propagate
  immediately.
- ``alembic/``: migration environment and revisions.
