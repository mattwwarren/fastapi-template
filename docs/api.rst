API Reference
=============

Application factory
-------------------

``fastapi_template.main:create_app(settings=None)`` builds a fresh FastAPI
application. An explicit ``Settings`` instance controls app construction,
middleware, startup services, and request-scoped database sessions. Omitting
the argument selects the existing module default. ``fastapi_template.main:app``
remains the Uvicorn and OpenAPI entry point, so the launch command does not
change. Tests can create an app with test settings and attach their worker
engine and session maker to that app's state.

.. COPIER:PROFILE-INTEGRATION-BEGIN
Public user creation and Kratos identity links
---------------------------------------------

``POST /users`` creates an unlinked user. Omit ``kratos_identity_id`` or send
it as ``null``; both return a user with a null link. The field is available in
user responses as read-only data. Sending any non-null value returns HTTP 422
with ``VALIDATION_ERROR`` before a user is created.

No HTTP route changes an identity link. Where the registration webhook is not
deployed, an operator with database access links an existing user after
verifying that the identity belongs to that person:

.. code-block:: sql

   UPDATE app_user
   SET kratos_identity_id = '<verified-identity-uuid>'
   WHERE id = '<user-uuid>' AND kratos_identity_id IS NULL;

The statement must report one updated row. The column is unique, so linking an
identity that already belongs to another user fails. Until a user is linked,
requests from that identity that select an organization are rejected with 401.

.. COPIER:PROFILE-INTEGRATION-END

.. COPIER:PROFILE-ORY-BEGIN
Kratos registration webhook
---------------------------

The Ory Kratos registration workflow provisions linked users through
``POST /_admin/webhooks/kratos/registration``. Deployment edge rules must
restrict access to this internal callback; the FastAPI route does not authorize
the webhook itself.

.. COPIER:PROFILE-ORY-END

.. COPIER:PROFILE-DEMO-BEGIN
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
revocation. Tenant context comes from tenant middleware or, in the standalone profile, the
shared actor.

.. COPIER:PROFILE-DEMO-END

Validation error responses
--------------------------

Request validation errors return HTTP 422 with ``Request validation failed``.
Internal Pydantic validation errors return HTTP 422 with ``Data validation failed``.
Both use the validation envelope with ``status_code`` 422,
``error_code`` ``VALIDATION_ERROR``, a ``message``, and a ``details`` array.
Each detail contains only ``loc``, ``msg``, and ``type``. Rejected input and
exception context are omitted.

Core modules (auto-documented):

.. automodule:: fastapi_template.main
   :members:

.. automodule:: fastapi_template.db.session
   :members:

.. automodule:: fastapi_template.db.base
   :members:

.. automodule:: fastapi_template.core.config
   :members:

.. automodule:: fastapi_template.core.pagination
   :members:

.. automodule:: fastapi_template.api.routes
   :members:

.. COPIER:PROFILE-DEMO-BEGIN
.. automodule:: fastapi_template.models.user
   :members:

.. automodule:: fastapi_template.models.organization
   :members:

.. automodule:: fastapi_template.models.membership
   :members:

.. automodule:: fastapi_template.services.user_service
   :members:

.. automodule:: fastapi_template.services.organization_service
   :members:

.. automodule:: fastapi_template.services.membership_service
   :members:
.. COPIER:PROFILE-DEMO-END
