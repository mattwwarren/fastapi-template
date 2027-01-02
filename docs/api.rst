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

Public user creation and identity links
---------------------------------------

``POST /users`` and ``PATCH /users/{user_id}`` authenticate with gateway
identity headers. With gateway identity trust disabled, both reject those
headers with HTTP 401. With it enabled, a mapped caller receives HTTP 403 for
valid creation when ``kratos_identity_id`` is omitted or null, and a non-null
value returns HTTP 422 with ``VALIDATION_ERROR``. The routes as shipped
therefore create no users. Creation succeeds only if the application replaces
the header authentication with its own and leaves gateway identity trust
disabled. On self-update, supplying ``email`` (even null or unchanged) returns
HTTP 403 and rejects the whole update. Omitting ``email`` permits a name-only
update. User responses expose the identity link as read-only data.

The user API has no route for changing an identity link. Every credentialed
request from an identity with no link is rejected with HTTP 401, with or
without a selected organization. Which link is needed depends on how the
identity is verified.

Kratos identities (the ``X-User-ID`` header and gateway tokens) use
``app_user.kratos_identity_id``. Where the registration webhook is not deployed,
link an existing user:

.. code-block:: sql

   UPDATE app_user
   SET kratos_identity_id = '<verified-identity-uuid>'
   WHERE id = '<user-uuid>' AND kratos_identity_id IS NULL;

The statement must report one updated row. The column is unique, so linking an
identity that already belongs to another user fails.

Direct provider tokens do not use that column. Insert one
``provider_identity`` row for each issuer and subject:

.. code-block:: sql

   INSERT INTO provider_identity (issuer, subject, user_id)
   VALUES ('<issuer>', '<verified-subject>', '<user-uuid>');

``<issuer>`` must equal ``AUTH_PROVIDER_ISSUER`` exactly, including any trailing
slash, and ``<verified-subject>`` is the token's ``sub`` claim unchanged. The
pair is unique, so a subject that is already linked cannot be linked again.

Neither statement creates a user. Bootstrap the first application user in the
database because gateway callers cannot use ``POST /users``, then link the
verified identity with the appropriate method above:

.. code-block:: sql

   INSERT INTO app_user (email, name)
   VALUES ('<email>', '<name>')
   RETURNING id;

Scoped user reads
-----------------

``GET /users`` and ``GET /users/{id}`` require a mapped caller. Without a
selected organization, each endpoint exposes only that caller and the detail
route returns 404 for every other user. With ``X-Selected-Org``, endpoints
expose the caller and members of that organization, after the caller's
membership in the selected organization is validated. A hidden user and an
unknown user both return 404. An unmapped identity returns 401, and a caller
who selects an organization they do not belong to receives 403.

Nested organization data follows the same scope. Without a selected
organization, the caller sees their own organization memberships. With one
selected, every returned user shows only that organization. Pagination totals
count only users visible under the same rule. Authorization, page counts,
users, and organization expansion use one PostgreSQL ``REPEATABLE READ``
snapshot, so a membership change during a request is visible on the next
request.

.. COPIER:PROFILE-INTEGRATION-END

.. COPIER:PROFILE-ORY-BEGIN

Private applications
--------------------

The public factory does not mount any ``/_admin`` route. It rejects the
reserved ``/_admin`` namespace with HTTP 404 before CORS handles preflight
requests. The ``operator`` factory serves the private console contract, and
the ``machine`` factory serves only the Ory callbacks. Both private listeners
disable docs, served OpenAPI, metrics, customer routes and customer middleware.

The operator application exposes only ``GET /_admin/platform/v1/me`` with
operation ID ``checkOperatorAccess`` and tag ``operator-access``. Its operation
description is: "This endpoint is reserved for operator identity and
capabilities. Operator sign-in is unavailable. Every request is denied." Every
request returns HTTP 403 with ``{"detail":"Operator access denied"}``; the
response description is: "Operator access denied. This endpoint always
returns HTTP 403 until operator authentication is available." F4 owns sign-in,
identity and capabilities. There are no aliases or credentials that permit
access in this release.

The private operator schema is exported separately with
``scripts/export-operator-openapi.sh`` to ``../private-specs/openapi.json``.
The public exporter continues to write only ``../specs/openapi.json``.

Kratos registration callback
----------------------------

The Ory Kratos registration workflow provisions linked users through
``POST /_admin/webhooks/kratos/registration`` on the machine listener.
Deployment network rules must restrict access to the serving Kratos workload
and deny the route at public ingress. The route requires exactly one ``X-Kratos-Registration`` header
matching the separately configured ``KRATOS_REGISTRATION_TOKEN`` before it
looks up or provisions a user. Missing or invalid credentials return 403;
missing machine configuration returns 503. The public application has no route
at this path. Disabling self-service registration does not
remove the callback's provisioning authority. After verifying and activating
an invited subject, run
``uv run python -m fastapi_template.gateway_operator map-user <subject-uuid>``.
Without ``--user-id``, this creates a linked user from the verified email.
Occupied addresses require ownership verification before linking an existing
user with ``--user-id``.

Private service admission
-------------------------

``POST /_admin/internal/check-service`` is an Oathkeeper-only policy call on
the machine listener and is excluded from OpenAPI. It replaces the removed ``GET`` and ``POST
/_admin/internal/check-org-membership`` routes: the gateway now asks for a
service decision, and organization membership is checked by the application on
each tenant request. The default per-address rate limit does not apply to
it: Oathkeeper is its only caller. It requires exactly one ``X-Gateway-Policy`` header
matching the configured runtime secret and accepts only a canonical ``subject``
UUID plus a literal ``service_id`` slug. Duplicate JSON keys, extra fields,
client identity headers, roles, and service selectors do not grant access.

The policy host checks current Postgres policy and live Kratos identity
evidence. It returns ``{"allowed": true}`` only for a verified, password-set,
active invited identity enrolled in the requested service with the required
role and no explicit deny. Denials return 403, malformed input returns 422, and
missing or unavailable policy authority returns a sanitized 503. A policy
allow does not resolve an application user or grant tenant membership; upstream
FastAPI routes retain their normal mapping and tenant checks.

Oathkeeper sends ``.Subject`` from its verified Kratos cookie session and a
fixed service ID for the matched rule. It overwrites trusted identity headers,
forwards no policy response headers, and does not include an organization in
the minted claims. The private policy token is an environment-backed secret
in the reference Compose launcher. Only the machine process receives the
callback credentials. Keep the machine service on its private network and keep
it and the Kratos admin API off public ingress.

.. COPIER:PROFILE-ORY-END

.. COPIER:PROFILE-DEMO-BEGIN

Tenant-scoped collection endpoints
----------------------------------

In authenticated profiles, ``GET /organizations`` and ``GET /memberships``
require tenant context with an authenticated user ID. They return HTTP 401 when
that context is absent. Organization discovery includes enabled organizations
the user belongs to and disabled organizations the user owns. The membership
list covers memberships in the user's enabled organizations, including other
members of the same organization. Disabled organizations are excluded from it,
even for their owners. Pagination totals count only visible rows.

Organization list and detail responses include ``caller_role`` with the
requesting user's ``owner``, ``admin``, or ``member`` role for that organization.
The value is based on the caller's membership, even before gateway organization
selection. A disabled organization remains available to its enabled owners as
metadata, with an empty ``users`` list and ``caller_role`` set to ``owner``.
Anonymous standalone organization reads return ``caller_role: null``. Create
and update responses return the caller's role when known and ``null`` otherwise.
This field is informational; the server still enforces every authorization check.

With gateway identity trust enabled, ``GET /organizations`` also works before an
organization is selected. Each ``users`` list is empty except for the selected
organization. ``GET /memberships`` requires ``X-Selected-Org`` and counts only
that organization.

``POST /memberships`` with role ``OWNER`` is refused unless the caller owns the
selected organization and the membership is for it. The refusal returns 403,
except that with gateway identity trust enabled a mismatched target returns 404.

The selected organization also scopes privileged writes. ``PATCH`` and
``DELETE /organizations/{organization_id}``, ``POST /memberships``, and
``PATCH`` and ``DELETE /memberships/{membership_id}`` require the caller's
selected organization to match the target. A mismatched path target returns
404. A mismatched membership-creation target returns 403 without gateway
identity trust and 404 with it enabled. A role held in one
organization does not authorize writes to another, even when the caller is an
owner there. After ``POST /organizations`` creates the creator's OWNER
membership, explicitly select the new organization before making these writes.
Organization detail reads retain their discovery rules, so a non-gateway caller
can still read another organization where they are a member.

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
   :no-index:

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
