Architecture
============

.. note::

   The authoritative architecture document is ``ARCHITECTURE.md`` at the
   repository root. This page is a quick orientation summary.

High-level flow:

- Requests enter FastAPI routes under ``fastapi_template/api/``.

.. COPIER:PROFILE-DEMO-BEGIN

- Route handlers call service helpers in ``fastapi_template/services/``.
- Services use the async SQLAlchemy session provided by ``fastapi_template/db/session.py``.

.. COPIER:PROFILE-DEMO-END

.. COPIER:PROFILE-MINIMAL-BEGIN

- Route handlers use the async SQLAlchemy session provided by ``fastapi_template/db/session.py``.

.. COPIER:PROFILE-MINIMAL-END

- SQLModel defines tables and schemas in ``fastapi_template/models/``.
- Alembic reads ``SQLModel.metadata`` for migrations.

Runtime components:

- Postgres 18 for persistence
- Prometheus metrics via ``/metrics``
- ECS JSON logs for structured logging

The `Stack contract <https://github.com/mattwwarren/fastapi-template/blob/main/ARCHITECTURE.md#stack-contract>`_ records shared API,
React, and worker ports, CORS defaults, OpenAPI generation order, gateway auth,
and realtime event schemas. CI generates all three templates together and
checks this contract against the current React and worker ``main`` branches.
