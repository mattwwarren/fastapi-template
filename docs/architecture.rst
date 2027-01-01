Architecture
============

.. note::

   The authoritative architecture document is ``ARCHITECTURE.md`` at the
   repository root. This page is a quick orientation summary.

High-level flow:

- Requests enter FastAPI routes under ``{{ project_slug }}/api/``.
{% if profile != 'minimal' %}
- Route handlers call service helpers in ``{{ project_slug }}/services/``.
- Services use the async SQLAlchemy session provided by ``{{ project_slug }}/db/session.py``.
{% endif %}{% if profile == 'minimal' %}
- Route handlers use the async SQLAlchemy session provided by ``{{ project_slug }}/db/session.py``.
{% endif %}
- SQLModel defines tables and schemas in ``{{ project_slug }}/models/``.
- Alembic reads ``SQLModel.metadata`` for migrations.

Runtime components:

- Postgres 18 for persistence
- Prometheus metrics via ``/metrics``
- ECS JSON logs for structured logging

The `Stack contract <https://github.com/mattwwarren/fastapi-template/blob/main/ARCHITECTURE.md#stack-contract>`_ records shared API,
React, and worker ports, CORS defaults, OpenAPI generation order, gateway auth,
and realtime event schemas. CI generates all three templates together and
checks this contract against the current React and worker ``main`` branches.
