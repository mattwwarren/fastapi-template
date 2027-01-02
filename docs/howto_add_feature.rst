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
   - In DevSpace: ``devspace run alembic-revision -- "add <model>"``.
   - See ``GETTING-STARTED.md`` for the optional Ruff post-write hook and direct
     revision-format check.
   - Review the migration and ensure constraints/indexes are included.

.. COPIER:PROFILE-DEMO-BEGIN

4. Add services
   - Create CRUD helpers in ``fastapi_template/services/``.

.. COPIER:PROFILE-DEMO-END

.. COPIER:PROFILE-MINIMAL-BEGIN

4. Keep business logic in its own modules

.. COPIER:PROFILE-MINIMAL-END

5. Add API endpoints

   - Define routes in ``fastapi_template/api/``.
   - Use ``fastapi-pagination`` for list endpoints.
   - Prefer bulk queries to avoid N+1 patterns.

6. Add tests

   - Add CRUD tests under ``fastapi_template/tests/``. The repo-root
     ``tests/docker-compose.yml`` provides Postgres.

   .. COPIER:PROFILE-DEMO-BEGIN

   - Ensure pytest-alembic drift checks still pass.

   .. COPIER:PROFILE-DEMO-END

7. Update docs
   - Add endpoints to ``README.md`` and docs if needed.

.. COPIER:PROFILE-INTEGRATION-BEGIN

Optional Oathkeeper identity for a public endpoint
--------------------------------------------------

Use ``OptionalUserFromHeaders`` when a public response can be personalized for
an authenticated caller:

.. code-block:: python

   from fastapi_template.core.auth import OptionalUserFromHeaders

   @router.get("/public-summary")
   async def public_summary(current_user: OptionalUserFromHeaders) -> dict[str, str]:
       if current_user is None:
           return {"greeting": "Hello, visitor"}
       return {"greeting": f"Hello, {current_user.email}"}

The dependency returns ``None`` only when ``X-User-ID``, ``X-Email`` and
``X-Selected-Org`` are all absent. Partial or malformed supplied headers and
failed organization membership checks remain errors. Optional identity does
not provide tenant authority; use ``TenantDep`` for tenant data. Required and
optional header dependencies reject supplied identity unless
``TRUST_GATEWAY_IDENTITY_HEADERS=true`` is explicitly configured. Provider or
JWT settings alone do not turn this on. Before enabling it, keep the backend
reachable only through a secured gateway, strip every caller-supplied
``X-User-ID`` and ``X-Email``, and inject both from authenticated identity. The
flag cannot verify network topology.
``X-Selected-Org`` is still checked against database membership.

.. COPIER:PROFILE-INTEGRATION-END

.. COPIER:PROFILE-DEMO-BEGIN

Middleware exemptions
---------------------

Middleware exemptions are defined once in
``fastapi_template/core/exemptions.py``. Add one narrow, case-sensitive full-path
pattern there, allow a trailing slash only when intended, and explicitly assign
the ``auth`` layer, the ``tenant`` layer, or both. For example,
``(re.compile(r"/public-summary/?"), _BOTH_LAYERS)`` exempts that exact route
from both layers. ``/redoc`` remains tenant-exempt but token-protected when
authentication is enabled. Keep the metrics mount protected at the network
edge.

.. COPIER:PROFILE-DEMO-END
