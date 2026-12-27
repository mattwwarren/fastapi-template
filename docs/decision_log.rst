Decision Log
============

Why the template looks the way it does:

- Async-only FastAPI and SQLAlchemy to match modern Python concurrency.
- SQLModel for schema + ORM models, Alembic for migrations.
- UUID primary keys to avoid ID collisions and simplify distributed systems.
- ECS JSON logging for structured log ingestion.
- Prometheus metrics via ``/metrics`` for observability.
- k3d + DevSpace for local Kubernetes workflows.

.. COPIER:PROFILE-DEMO-BEGIN

- Tests use Postgres with Alembic drift detection.

.. COPIER:PROFILE-DEMO-END

.. COPIER:PROFILE-MINIMAL-BEGIN

- Tests use real Postgres with Alembic migrations.

.. COPIER:PROFILE-MINIMAL-END

.. COPIER:PROFILE-DEMO-BEGIN

- ``updated_at`` handled by Postgres triggers to prevent ORM bypass.

.. COPIER:PROFILE-DEMO-END
