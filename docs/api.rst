API Reference
=============

Tenant-scoped collection endpoints
----------------------------------

``GET /organizations`` and ``GET /memberships`` require tenant context with an
authenticated user ID. They return HTTP 401 when that context is absent. The
organization list includes every organization the user belongs to. The
membership list includes memberships in those organizations, including other
members of the same organization. Pagination totals count only visible rows.

Each request reads its page and, for organizations, expanded users from one
PostgreSQL ``REPEATABLE READ`` snapshot. A membership change committed before
the first snapshot-taking query is reflected in that request. A revocation
committed after the snapshot begins may remain visible to the in-flight
request, which finishes with a consistent view; the next request observes the
revocation. The runnable template does not enable tenant middleware by default,
so deployments must provide tenant context for these endpoints.

Validation error responses
--------------------------

Request validation errors return HTTP 422 with ``Request validation failed``.
Internal Pydantic validation errors return HTTP 422 with ``Data validation failed``.
Both use the validation envelope with ``status_code`` 422,
``error_code`` ``VALIDATION_ERROR``, a ``message``, and a ``details`` array.
Each detail contains only ``loc``, ``msg``, and ``type``. Rejected input and
exception context are omitted.

Core modules (auto-documented):

.. automodule:: {{ project_slug }}.main
   :members:

.. automodule:: {{ project_slug }}.db.session
   :members:

.. automodule:: {{ project_slug }}.db.base
   :members:

.. automodule:: {{ project_slug }}.core.config
   :members:

.. automodule:: {{ project_slug }}.core.pagination
   :members:

.. automodule:: {{ project_slug }}.api.routes
   :members:

.. automodule:: {{ project_slug }}.models.user
   :members:

.. automodule:: {{ project_slug }}.models.organization
   :members:

.. automodule:: {{ project_slug }}.models.membership
   :members:

.. automodule:: {{ project_slug }}.services.user_service
   :members:

.. automodule:: {{ project_slug }}.services.organization_service
   :members:

.. automodule:: {{ project_slug }}.services.membership_service
   :members:
