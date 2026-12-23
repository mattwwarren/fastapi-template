How To Add A Model + Endpoint
=============================

Checklist for adding a new resource:

1. Create SQLModel table + schemas
   - Add a new model in ``fastapi_template/models/``.
   - Use UUID primary keys and DB-managed timestamps.
   - Add any indexes and constraints you need.

2. Register the model for Alembic
   - Import the model in ``fastapi_template/db/base.py`` so Alembic sees it.

3. Generate a migration
   - Locally: ``uv run alembic revision --autogenerate -m "add <model>"``.
   - In DevSpace: ``devspace run alembic:revision -- "add <model>"`` (or
     ``devspace run alembic-revision -- "add <model>"``).
   - See `GETTING-STARTED.md` for the optional Ruff post-write hook and direct
     revision-format check.
   - Review the migration and ensure constraints/indexes are included.

4. Add services
   - Create CRUD helpers in ``fastapi_template/services/``.

5. Add API endpoints
   - Define routes in ``fastapi_template/api/``.
   - Use ``fastapi-pagination`` for list endpoints.
   - Prefer bulk queries to avoid N+1 patterns.

6. Add tests
   - Add CRUD tests under ``fastapi_template/tests/``. The repo-root
     ``tests/docker-compose.yml`` provides Postgres.
   - Ensure pytest-alembic drift checks still pass.

7. Update docs
   - Add endpoints to ``README.md`` and docs if needed.
