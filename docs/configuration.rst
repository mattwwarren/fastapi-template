Configuration Reference
=======================

All configuration is done via environment variables. The ``Settings`` class in
``fastapi_template/core/config.py`` defines all available options with their
defaults and descriptions.

Quick Start
-----------

1. Copy ``dotenv.example`` to ``.env``
2. Edit values as needed for your environment
3. The application loads settings automatically on startup

.. COPIER:PROFILE-ORY-BEGIN

Generated Ory validation stack
------------------------------

The ``ory`` profile includes a Kratos and Oathkeeper v26.2.0 reference stack.
Its shared profile keeps public registration disabled. Follow the `Generated
Ory validation stack section in README.md
<../README.md#generated-ory-validation-stack>`_ for runtime-only database and
secret inputs, ConfigMap extraction, isolated registration tests, and restart
checks. Run ``uv sync --dev`` before building the generated Compose project.
For deployment inputs, migration rehearsal, backup, and restore guidance, see
the Ory section in ``DEPLOYMENT.md``.

The registration callback needs a separate ``KRATOS_REGISTRATION_TOKEN`` in
FastAPI and the Kratos ``X-Kratos-Registration`` header. Generate at least 32
URL-safe random characters with eight distinct characters. Preparation and app
startup can omit the token when the hook is not running; launching the hook
requires it. The callback rejects bad credentials with 403 and missing app
configuration with 503. Restrict network access to the serving Kratos workload
and deny the callback at public ingress. Disabling self-service registration
does not remove the callback's provisioning authority.

For existing Ory projects, changing ``CORS_ALLOWED_ORIGINS`` updates FastAPI
and the Socket.IO fallback, not the Kratos browser allowlist. Update Kratos
origins and return URLs in ``k8s/kratos-config.yaml`` separately.

The local gateway edge listens on ``ORY_EDGE_PORT`` (default 8443) for the
frontend and API and on ``KRATOS_PORT`` (default 8444) for Kratos. It serves the
frontend build in ``ORY_UI_ROOT``. When you change ``ORY_EDGE_PORT``, set
``CORS_ALLOWED_ORIGINS`` to the matching origin.

.. COPIER:PROFILE-ORY-END

Uvicorn Proxy Trust
-------------------

``FORWARDED_ALLOW_IPS`` is a server startup setting read by Uvicorn, not an
application ``Settings`` field. The ``scripts/start.sh`` entrypoint enables
proxy headers and passes this value to Uvicorn. When unset, the script trusts
the K3s/K3d pod network ``10.42.0.0/16``. Set a comma-separated list of trusted
proxy IP addresses or CIDRs to use a different range. An explicitly empty
value disables trust in forwarded headers.

``scripts/start.sh`` runs ``/app/.venv/bin/uvicorn``, which exists only inside
the container image. Set this variable in the API container environment before
the container starts. To run Uvicorn directly on a host, set it on the command:

.. code-block:: sh

   FORWARDED_ALLOW_IPS="192.0.2.4, 198.51.100.0/24" \
     uv run uvicorn fastapi_template.main:app --proxy-headers

The application reads ``.env`` after the Uvicorn process has started, so a value
in ``.env`` arrives too late to configure Uvicorn's startup option.

Environment Variables
---------------------

The following environment variables are available. All have sensible defaults
for local development.

.. autoclass:: fastapi_template.core.config.Settings
   :no-index:
   :members:
   :undoc-members:
   :show-inheritance:
   :member-order: bysource

   .. rubric:: Application Settings

   - ``APP_NAME`` - Application name (default: ``fastapi_template``)
   - ``ENVIRONMENT`` - Deployment environment (default: ``local``)
   - ``LOG_LEVEL`` - Logging level (default: ``debug``)

   .. rubric:: Database Settings

   - ``DATABASE_URL`` - PostgreSQL connection string
   - ``SQLALCHEMY_ECHO`` - Enable SQL query logging (default: ``false``).
     SQLAlchemy hides bound parameter values in its statement logs and formatted
     exceptions. SQL literals and values added independently by the database
     remain visible.
   - ``DB_POOL_SIZE`` - Connection pool size (default: ``5``)
   - ``DB_MAX_OVERFLOW`` - Max connections beyond pool (default: ``10``)
   - ``DB_POOL_TIMEOUT`` - Connection wait timeout (default: ``30``)
   - ``DB_POOL_RECYCLE`` - Connection recycle time (default: ``3600``)
   - ``DB_POOL_PRE_PING`` - Test connections before use (default: ``true``)

   .. COPIER:PROFILE-DEMO-BEGIN

   .. COPIER:PROFILE-INTEGRATION-BEGIN

   .. rubric:: Authentication Settings

   - ``AUTH_PROVIDER_TYPE`` - Auth provider (``none``, ``ory``, ``auth0``, ``keycloak``, ``cognito``)
   - ``AUTH_PROVIDER_URL`` - Provider base URL or Keycloak realm URL
   - ``AUTH_PROVIDER_ISSUER`` - Expected JWT issuer
   - ``AUTH_PROVIDER_AUDIENCE`` - Optional, case-sensitive expected audience for direct JWTs
   - ``JWT_ALGORITHM`` - JWT signing algorithm (default: ``RS256``)
   - ``JWT_PUBLIC_KEY`` - Optional PEM key for local JWT validation; Cognito can use JWKS instead
   - ``KEYCLOAK_CLIENT_ID`` - Confidential Keycloak client ID for introspection
   - ``KEYCLOAK_CLIENT_SECRET`` - Secret-store value for Keycloak introspection

   ``AUTH_PROVIDER_AUDIENCE`` applies to direct provider JWTs, not Oathkeeper
   gateway tokens. When unset, JWTs without ``aud`` may validate and JWTs that
   carry ``aud`` are rejected by PyJWT. When set, an expected audience requires
   ``JWT_PUBLIC_KEY`` or Cognito JWKS; JWT rejection is final and cannot fall
   through to provider introspection.

   - ``OATHKEEPER_JWKS_URL`` - Public JWKS endpoint for gateway-signed JWTs
   - ``OATHKEEPER_ISSUER`` - Expected issuer for gateway JWTs
   - ``OATHKEEPER_AUDIENCE`` - Expected audience for gateway JWTs

   Configure all three Oathkeeper settings together. They enable gateway JWT
   verification.

   ``OATHKEEPER_AUDIENCE`` is separate from ``AUTH_PROVIDER_AUDIENCE`` and
   applies only to gateway-signed tokens.

   Keycloak can validate tokens locally with ``JWT_PUBLIC_KEY`` and no client
   secret. Remote introspection requires both ``KEYCLOAK_CLIENT_ID`` and
   ``KEYCLOAK_CLIENT_SECRET`` and an HTTPS ``AUTH_PROVIDER_URL``. Keep the
   client secret in the deployment secret store.

   .. COPIER:PROFILE-INTEGRATION-END

   .. COPIER:PROFILE-ORY-BEGIN

   - ``KRATOS_ADMIN_URL`` - Kratos admin origin used for live identity evidence
     by public Socket.IO checks and machine-listener HTTP policy checks
   - ``GATEWAY_POLICY_TOKEN`` - Machine-listener caller secret shared only with
     Oathkeeper's internal remote authorizer
   - ``KRATOS_REGISTRATION_TOKEN`` - Separate machine-listener secret shared
     with the Kratos registration hook

   A supplied URL is always validated. A policy token requires the URL and a
   URL without the token is valid only when all gateway identity verification
   settings are configured for in-process Socket.IO checks. The HTTP machine
   callback still requires its dedicated token. A token without a URL, a blank
   token, or a weak token is invalid. Use a private admin route with no embedded
   credentials and a high-entropy token of at least 32 characters. The reference Compose launcher substitutes
   the token into Oathkeeper's in-memory config and passes it as an
   environment-backed secret; with Compose, keep it out of extracted YAML. For a
   fresh Kubernetes install, follow the "Kubernetes cut-over" section in
   :doc:`DEPLOYMENT`, rendering exactly one ``__GATEWAY_POLICY_TOKEN__``
   placeholder from the shared Secret into a private mounted config and point
   Oathkeeper's ``--config`` there. Verify placeholder removal without printing
   the rendered file, keep the source ConfigMap token-free, and rotate/restart
   the application and Oathkeeper together. The public, operator and machine
   applications have separate process
   environments. The public process receives the Kratos URL for socket policy
   checks, but never the callback tokens. Only the machine process receives both
   callback tokens. The operator process receives neither. The private operator
   CLI separately requires ``GATEWAY_OPERATOR_DATABASE_URL``
   in its protected process environment, not in the API service config. That
   job also needs ``KRATOS_ADMIN_URL`` for every command that reaches Kratos,
   and ``GATEWAY_AUDIT_REFERENCE_KEY`` (at least 32 characters) for ``cancel``,
   which records a keyed hash of the cancelled address.

   .. COPIER:PROFILE-ORY-END

   .. COPIER:PROFILE-INTEGRATION-BEGIN

   ``TRUST_GATEWAY_IDENTITY_HEADERS`` is a separate opt-in and defaults to
   ``false``. Enable it only when a private gateway removes caller-supplied
   ``X-User-ID`` and ``X-Email`` and injects the authenticated session values.
   Leave it false for direct application ingress; the application cannot verify
   network topology. Gateway headers check
   identity and selection only; the API scopes user reads itself.
   ``GET /users`` and ``GET /users/{id}`` expose only the caller, plus the
   members of the selected organization when there is one. A hidden user
   returns 404. This holds even when ``ENFORCE_TENANT_ISOLATION`` is false.
   Deploy the private sanitizing gateway before enabling the flag. For
   rollback, disable
   ``TRUST_GATEWAY_IDENTITY_HEADERS`` before reverting gateway rules.

   .. COPIER:PROFILE-ORY-BEGIN

   The Ory reference Compose app enables it because the public application is
   private to the Compose network. Oathkeeper replaces client identity, role and
   service headers, denies ``/_admin`` and ``/metrics``, and requires a Kratos
   session, a service policy decision and a signed bearer token on the
   protected route groups and the Socket.IO path that the rules list.
   ``X-Selected-Org`` is a caller-selected selector; the application checks
   membership against the mapped user.

   Unlisted paths are closed. A new router must be added to the
   ``authenticated:api`` match in ``k8s/oathkeeper-rules.yaml``; see
   "Adding an API router" in ``docs/DEPLOYMENT.md``.
   ``./scripts/test-kratos.sh`` exercises these
   boundaries against pinned Oathkeeper v26.2.0 using real Kratos sessions and
   upstream header observation.

   .. COPIER:PROFILE-ORY-END

   .. COPIER:PROFILE-INTEGRATION-END

   .. COPIER:PROFILE-INTEGRATION-BEGIN

   Browser Socket.IO clients send the Ory session cookie
   to Oathkeeper; FastAPI verifies the forwarded bearer JWT and requires
   ``auth: { org_id }`` in the Socket.IO handshake. The selected organization
   is checked against application-user membership before the socket joins its
   tenant room. Direct clients can still use ``auth.token`` through the
   configured provider verifier. Both paths resolve identity to application
   ``User.id`` before authorization. Saved sessions use that UUID as
   ``user_id`` and preserve external ``subject`` and ``issuer`` separately.
   Direct provider subjects are resolved by exact issuer/subject pairs; they
   are never inferred from email or UUID equality. See ``ARCHITECTURE.md`` and
   ``docs/copier_auth_configuration.md`` for provisioning and cutover steps.

   .. COPIER:PROFILE-INTEGRATION-END

   .. COPIER:PROFILE-DEMO-END

   .. COPIER:PROFILE-DEMO-BEGIN

   .. rubric:: Storage Settings

   - ``STORAGE_PROVIDER`` - Storage backend (``local``, ``azure``, ``aws_s3``, ``gcs``)
   - ``STORAGE_LOCAL_PATH`` - Local storage path (default: ``./uploads``)
   - ``STORAGE_AZURE_CONTAINER`` - Azure blob container name
   - ``STORAGE_AZURE_CONNECTION_STRING`` - Azure connection string
   - ``STORAGE_AWS_BUCKET`` - S3 bucket name
   - ``STORAGE_AWS_REGION`` - AWS region
   - ``STORAGE_GCS_BUCKET`` - GCS bucket name
   - ``STORAGE_GCS_PROJECT_ID`` - Google Cloud project ID

   .. COPIER:PROFILE-DEMO-END

   .. rubric:: Security Settings

   .. COPIER:PROFILE-DEMO-BEGIN

   - ``ENFORCE_TENANT_ISOLATION`` - Enforce tenant isolation (default: ``true``; standalone: ``false``)

   .. COPIER:PROFILE-DEMO-END

   .. COPIER:PROFILE-STANDALONE-BEGIN

   - ``PUBLIC_SINGLE_TENANT`` - Enable shared-actor tenant context (default: ``true``)

   .. COPIER:PROFILE-STANDALONE-END

   - ``CORS_ALLOWED_ORIGINS`` - Allowed CORS origins (comma-separated)

.. COPIER:PROFILE-STANDALONE-BEGIN

The standalone profile runs one shared MEMBER workspace after migrations. This
mode is for local or standalone use and is not suitable for multi-user
deployments. Callers can read the workspace and upload documents; organization
creation and document deletion are denied. Set ``PUBLIC_SINGLE_TENANT=false``
to opt out. Configured Oathkeeper trust also disables it. The shared actor does
not satisfy dependencies that require an authenticated principal. See
``README.md`` for the credential-free upload and download example.

Public mode is active wherever the rendered ``.env`` file is loaded, such as a
local ``uv run`` or pytest from the project root. Container, DevSpace and
Kubernetes deployments do not read ``.env``; set ``PUBLIC_SINGLE_TENANT=true``
and ``ENFORCE_TENANT_ISOLATION=false`` as environment variables there.

.. COPIER:PROFILE-STANDALONE-END

Copier records the Git template source, selected revision, and remembered
answers in the generated ``.copier-answers.yml``. The profile cannot be changed
by an update; a project generated before profiles existed must pass one
explicitly with ``--data profile=...``: ``ory`` if its provider was Ory,
``external`` or ``ory`` if it otherwise used authentication or tenant isolation,
otherwise ``standalone``.

Warning: Selecting standalone for a legacy public demo project can delete
template-managed files and directories such as ``core/auth.py``,
``api/users.py`` and ``realtime/`` if present. Commit or back up your work first.
The published ``copier`` ref is a replaceable snapshot; its old revision can be
unavailable and Copier can reject a downgrade before displaying this warning.
Follow the isolated preview and selective adoption steps in the
`Updating from Template section of GETTING-STARTED.md
<../GETTING-STARTED.md#updating-from-template>`_.

Review template code before using ``--trust``. Use ``copier update`` only for a
trusted, versioned source with reachable history and an ordered target, and use
the same pinned tag or commit for preview and application. A published moving
ref is not an in-place update target. Projects without
``.copier-answers.yml`` must be regenerated before they can be updated.

   .. rubric:: Feature Flags

   - ``ENABLE_METRICS`` - Enable Prometheus metrics (default: ``true``)

   .. COPIER:PROFILE-DEMO-BEGIN

   - ``ACTIVITY_LOGGING_ENABLED`` - Enable audit logging (default: ``true``)
   - ``ACTIVITY_LOG_RETENTION_DAYS`` - Log retention period (default: ``90``)

   .. COPIER:PROFILE-DEMO-END

GitHub Actions for Nested Projects
----------------------------------

GitHub loads workflows only from repository-root ``.github/workflows/``.
Nested ``api/`` generation keeps ``api/.github/workflows/ci.yml`` as a
reference, but GitHub does not run it. Setup reports this and prints root
workflow filters without changing the parent; if tasks did not run, use:

.. code-block:: yaml

   "on":
     push:
       branches: [main]
       paths: ["api/**"]
     pull_request:
       branches: [main]
       paths: ["api/**"]

Use a dedicated root workflow to keep unrelated checks running; path filters
skip the whole workflow. Keep/add jobs, set job-level
``defaults.run.working-directory: api`` for commands, and adjust cache and
artifact paths separately. See GitHub's `path filters <https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#filter-pattern-cheat-sheet>`_
and `job working-directory <https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#jobsjob_iddefaultsrun>`_ docs.

Configuration Errors
--------------------

.. autoclass:: fastapi_template.core.config.ConfigurationError
   :no-index:
   :members:
   :show-inheritance:

Validation
----------

The ``Settings.validate_config()`` method checks configuration for production
readiness. Call this during application startup to fail fast on misconfiguration.

.. code-block:: python

   from fastapi_template.core.config import settings, ConfigurationError

   try:
       warnings = settings.validate_config()
       for warning in warnings:
           logger.warning("Configuration warning: %s", warning)
   except ConfigurationError as e:
       logger.error("Configuration error: %s", e)
       raise SystemExit(1)
