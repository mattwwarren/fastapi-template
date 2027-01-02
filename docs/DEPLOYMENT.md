# Deployment Guide

Step-by-step guide for deploying fastapi_template to production environments.

## Access control by profile

<!-- COPIER:PROFILE-MINIMAL-BEGIN -->
This project has no authentication or tenant isolation. Place exposed
endpoints behind an access-controlled network edge. It ships no application
migrations until you add models.
<!-- COPIER:PROFILE-MINIMAL-END -->
<!-- COPIER:PROFILE-STANDALONE-BEGIN -->
This project has no sign-in and shares one MEMBER identity. Callers can read
shared data and upload documents. Restrict access at the network edge.
<!-- COPIER:PROFILE-STANDALONE-END -->
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
Tenant isolation is enabled with no anonymous fallback. Configure the
authentication middleware, provider settings and trusted gateway boundary
before deployment; generation does not secure a deployment.

### Separate operator console origin

Deploy the operator console on its own origin, with a dedicated client and a
host-only session cookie. Keep its browser session separate from customer
sessions, and require application authorization for every operator action.
Place the operator API behind a private network or an identity-aware proxy.
In F2, `GET /_admin/platform/v1/me` always returns HTTP 403; F4 owns operator
sign-in, identity and capabilities.
<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-ORY-BEGIN -->
Block public access to `/_admin` and keep Ory, Oathkeeper and the machine
listener on private networks.

### Separate public, operator and machine listeners

The Ory profile runs three FastAPI processes from one image. The public
`fastapi-template` process serves customer routes only and returns 404 for the
entire reserved `/_admin` namespace, including preflight requests. The
`machine-api` process owns only `POST /_admin/internal/check-service` and
`POST /_admin/webhooks/kratos/registration`; it has no published host port and
must be reachable only by Oathkeeper and Kratos. The optional `operator-api`
process uses a separate private network and Compose `console` profile. In F2
its only operation is `GET /_admin/platform/v1/me`, which always returns 403;
F4 owns sign-in, identity and capabilities.

Keep environment values scoped to the process that uses them. The public
process receives the Kratos admin URL only for Socket.IO policy evaluation and
receives no callback token. `machine-api` receives the Kratos URL,
`GATEWAY_POLICY_TOKEN` and `KRATOS_REGISTRATION_TOKEN`. Oathkeeper and Kratos
receive only their respective caller secret. `operator-api` receives neither
callback secret nor Kratos URL. Policy evaluation inside the public process
requires complete gateway trust; the machine HTTP route always independently
checks its policy token.

The reference Compose networks keep public ingress separate from both private
listeners. Kratos and Oathkeeper can reach the machine network; Postgres joins
both private networks. No caller can use the operator listener to reach machine
routes or use the machine listener to reach operator routes. The private health
check requires only Postgres, so Oathkeeper can wait for machine readiness
without a Kratos startup cycle. Preserve these boundaries in Kubernetes
NetworkPolicies, use private TLS between workloads, and pin both upstreams to
`http://machine-api:8000` while keeping customer API rules on the public
service.

For a cutover, start and verify `machine-api` before switching Kratos and
Oathkeeper. Probe callbacks from their intended workload containers; do not
grant the gateway operator job callback credentials. Verify public `/_admin`
denial, machine credential refusal, callback success and policy allow/deny
before reopening traffic. Rotate callback credentials with their caller
configuration and machine process as one change. Roll back callers and
image/configuration as a matched set.

### Ory deployment inputs and migration rehearsal

The generated Compose project is a reference stack, not a production rollout.
It pins Kratos and Oathkeeper to `v26.2.0` and Postgres to `18.1-alpine` for
repeatable local checks. Before deploying Ory, record the actual versions and
immutable digests of the Kratos and Oathkeeper images, the Postgres image, and
the Kubernetes chart or operator version. Record the database engine version,
enabled extensions, applied Kratos migrations, active identity schema IDs,
application migration head, and current identity-to-application-user mappings.

The `version` field in a Kratos config file describes that config format. It
does not prove which image is running. Inspect deployed image metadata directly
and compare each pod's requested image and runtime image ID, for example:

```bash
kubectl get pods -n "$NAMESPACE" -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{range .status.containerStatuses[*]}{.image}{"\t"}{.imageID}{"\n"}{end}{end}'
```

Keep an inventory of the public Kratos URL, private Kratos admin and Oathkeeper
endpoints, browser UI origins and return destinations, TLS termination and
forwarded-proxy boundary, cookie domain and `Secure`/`SameSite` settings,
courier host and sender, Oathkeeper JWKS reference and rotation owner, Postgres
DSN reference, and Kratos cookie and cipher secret references. Store secret
values outside generated manifests and source control. Never expose database,
Kratos admin, or Oathkeeper admin endpoints publicly. The browser SDK URL and
the `/login?flow=…` and `/registration?flow=…` routes belong to the React
client interface; the shared profile keeps public enrollment disabled. React
client acceptance and end-to-end proxy authorization remain separate work.

#### Local-only values you must override

The shipped ConfigMaps and Compose file are for the local reference stack. Do
not deploy them unchanged, and never run Kratos with `serve --dev`: dev mode
drops the `Secure` flag from cookies. Kratos reads these environment variables
over the values in `kratos.yaml`:

- `SERVE_PUBLIC_BASE_URL`: the external HTTPS Kratos URL, replacing
  `http://localhost:4433/`. It must be same-site with the browser UI.
- `SESSION_COOKIE_DOMAIN` (session cookie) and `COOKIES_DOMAIN` (CSRF and other
  cookies): set only if the cookies must be shared across subdomains.
  Otherwise leave them unset for host-only cookies.
- `COURIER_SMTP_CONNECTION_URI`: a real SMTP relay with TLS, replacing the
  Mailpit URI and its `disable_starttls=true`. No Kubernetes manifest provides
  Mailpit.
- `COURIER_SMTP_FROM_ADDRESS`: a sender you control, replacing
  `no-reply@example.invalid`.
- `DSN`, `SECRETS_COOKIE` and `SECRETS_CIPHER`: from your secret manager.

Kratos serves plain HTTP inside the network; terminate browser-facing TLS at
your ingress or reverse proxy. UI URLs and allowed origins come from the
`cors_origins` answer. For a deployment, edit the ConfigMap data before running
`./scripts/prepare-kratos.sh` without `--reference`. `--run` starts the local
stack and always applies `--reference`.

The script stops unless these five variables are set in its environment:

- `POSTGRES_USER` and `POSTGRES_PASSWORD`: only RFC 3986 unreserved characters
  (letters, digits, `.`, `_`, `~`, `-`).
- `SECRETS_COOKIE`: at least 32 characters.
- `SECRETS_CIPHER`: exactly 32 characters.
- `OATHKEEPER_JWKS`: a JSON object whose `keys` list holds at least one private
  signing key with `kty` `RSA`, `alg` `RS256`, `use` `sig`, a `kid` and a `d`
  member. Signing key `kid` values must be unique.

It checks these values and does not write them into the prepared files. Output
goes to `build/kratos/`, or to `KRATOS_CONFIG_DIR` when set (an absolute path,
or one starting with `./` or `../`).

Edit these keys first:

- In `k8s/kratos-config.yaml`, set `data.kratos.yaml.serve.public.base_url` to
  the public Kratos HTTPS origin and `data.kratos.yaml.serve.admin.base_url` to
  the private admin service. For example:
  `https://identity.example.org/` and `https://kratos-admin.auth.svc:9444`.
- In `k8s/oathkeeper-config.yaml`, set both
  `data.config.yaml.authenticators.cookie_session.config.check_session_url` and
  `data.config.yaml.authenticators.bearer_token.config.check_session_url` to the
  private Kratos service, retaining `/sessions/whoami`, such as
  `http://identity.auth.svc:8443/sessions/whoami`. The two values must be equal.
  Set
  `data.config.yaml.authorizers.remote_json.config.remote` to the private
  machine service and retain `/_admin/internal/check-service`, such as
  `http://machine-api.apps.svc:8000/_admin/internal/check-service`.
- In `k8s/oathkeeper-rules.yaml`, set `data.access-rules.yaml[].upstream.url`
  on every public and protected rule to the private app origin, such as
  `http://api.apps.svc:8080`. The administrative deny rule has no upstream.
- In `k8s/kratos-config.yaml`, set the registration hook at
  `data.kratos.yaml.selfservice.flows.registration.after.password.hooks` to
  `POST` `/_admin/webhooks/kratos/registration` on the private machine service,
  such as `https://machine-api.apps.svc:8443/_admin/webhooks/kratos/registration`.
- In `k8s/kratos-config.yaml`, set
  `data.kratos.yaml.courier.smtp.connection_uri`, replacing the Mailpit URI, to
  a credential-free SMTP relay URI that uses
  TLS, for example `smtp://smtp.auth.svc:587` for STARTTLS or
  `smtps://smtp.auth.svc:465` for implicit TLS. Keep relay credentials in the
  runtime secret input; do not disable STARTTLS outside the local Mailpit URI.

#### Registration callback credential and rollout

The registration callback provisions users, organizations, and owner
memberships. It requires a dedicated `KRATOS_REGISTRATION_TOKEN` of at least
32 URL-safe random characters and eight distinct characters. Deliver the same
value to the machine process through its protected environment or secret mount
and to Kratos as the `X-Kratos-Registration` API-key header. Never put the
value in a ConfigMap, checked-in example, command argument, or prepared
inspection file.

Keep `/_admin/webhooks/kratos/registration` private on `machine-api`. Configure
network policy so only the serving Kratos workload can reach the registration
callback, and deny the route at public ingress. Use private TLS for this
connection and validate
the service certificate at Kratos or the service mesh. A dedicated header
alone does not prevent other internal workloads from using owner-provisioning
authority. Disabling self-service registration does not disable this callback.

For initial deployment, generate the token in the secret manager, validate the
Kratos callback destination against the intended private machine service and
verify the exact POST/API-key/header/response structure in one configuration
snapshot. Render the single `__KRATOS_REGISTRATION_TOKEN__` placeholder from
that validated snapshot into a protected Kratos runtime config mount; point
the serving Kratos process at that mounted file. Inject the matching value
only into `machine-api` as `KRATOS_REGISTRATION_TOKEN`. Prepared YAML and JSON remain
placeholder-only. Confirm private callback success and public ingress denial
before enabling any registration flow.

For the local reference stack, `./scripts/prepare-kratos.sh --reference`
validates and writes placeholder-only inspection files without the token.
`./scripts/prepare-kratos.sh --run ...` requires the token and passes Kratos a
rendered config from the same validated in-memory snapshot through the
environment-backed Compose secret; it does not write a secret-bearing file.

FastAPI accepts exactly one token, so no change to it has an overlap window. A
callback gets 503 while the application has no token, and 403 while Kratos
sends no header or a different one. ``response.ignore: false`` fails the signup
in each case, so pause registration around every install, upgrade, rotation and
rollback.

##### Pausing and resuming registration

Editing a file that Kratos does not read pauses nothing, and neither does
restarting a process that keeps its old input.
``SELFSERVICE_FLOWS_REGISTRATION_ENABLED`` overrides the config file, so remove
it from the Kratos workload or set it to ``false``. Then change what the serving
release gives Kratos:

Use the same release selection for pause, resume, probe and rollback. Check the
serving release's own Compose file and environment before running a command:

- A split release has ``machine-api`` plus both callback tokens. Its callbacks
  run on ``machine-api``.
- A credentialed unsplit release has both callback tokens but no
  ``machine-api``. Its callbacks run on ``fastapi-template`` and its previous
  ``--run`` launcher renders runtime secrets.
- A policy-era unsplit release has ``GATEWAY_POLICY_TOKEN`` but no
  ``KRATOS_REGISTRATION_TOKEN`` or ``machine-api``. Keep using its previous
  ``--run`` launcher.
- A pre-policy release with Oathkeeper, including release ``3231758``, has
  ``OATHKEEPER_JWKS`` but neither callback token and has no ``--run`` launcher.
  Use direct Compose from that release's checkout.
- A pre-policy release without Oathkeeper has no callback tokens, Oathkeeper
  or launcher-rendered runtime config. Use direct Compose from that release's
  checkout.

Use the serving release's checkout for pause and resume, and the previous
release's checkout for rollback. Do not select a launcher or probe target from
the candidate release when operating an older topology.

- Kubernetes: if
  ``data.kratos.yaml.selfservice.flows.registration.enabled`` is ``true``, set
  it to ``false``, the shipped value. On a release with the credential, render
  the edited source into the protected Secret or mount again, as in
  "Kubernetes cut-over" below, because Kratos does not read the ConfigMap. On a
  release without it, apply the ConfigMap. Restart Kratos and wait until every
  old pod is gone.
- Reference stack: preparation rejects ``enabled: true`` in the ConfigMap, so
  only a Compose override file can have enabled registration. Leave that file
  out and recreate Kratos. A restart keeps the container environment and the
  runtime secret. Keep the file out of every later command until you resume.

For the reference stack, run the command for the serving release from its
checkout, adding any other ``--file`` overrides that the stack runs with.

The runtime inputs that every ``--run`` command of a release with the
credential needs are ``POSTGRES_USER``, ``POSTGRES_PASSWORD``,
``SECRETS_COOKIE``, ``SECRETS_CIPHER``,
``OATHKEEPER_JWKS``, ``GATEWAY_POLICY_TOKEN`` and
``KRATOS_REGISTRATION_TOKEN``. Also export ``KRATOS_CONFIG_DIR``,
``FASTAPI_IMAGE``, ``ORY_EDGE_PORT``, ``KRATOS_PORT`` and
``CORS_ALLOWED_ORIGINS`` wherever the stack does not use the default. On a
split or credentialed unsplit release, with these exported:

```bash
./scripts/prepare-kratos.sh --run --project-name fastapi-ory \
  up --detach --no-deps --force-recreate kratos
```

A policy-era release without registration credentials still uses its launcher
to render Oathkeeper's runtime secret. Export ``POSTGRES_USER``,
``POSTGRES_PASSWORD``, ``SECRETS_COOKIE``, ``SECRETS_CIPHER``,
``OATHKEEPER_JWKS`` and ``GATEWAY_POLICY_TOKEN``, and set
``KRATOS_CONFIG_DIR`` as the stack uses it. A pre-policy release without
Oathkeeper has no launcher-rendered runtime secret and can use direct Compose.
Set any non-default ``KRATOS_PORT`` as the serving release uses it, and leave it
unset if that release used the default: a release with no ``ory-edge``
publishes Kratos on it, so recreating without it moves Kratos to 4433. The
resume step needs the same values.

```bash
./scripts/prepare-kratos.sh --run --project-name fastapi-ory \
  up --detach --no-deps --force-recreate kratos
```

A pre-policy release with Oathkeeper has no ``--run`` launcher, even though
Compose still needs ``OATHKEEPER_JWKS``. For release ``3231758``, use direct
Compose with its previous inputs and keep both callback tokens unset. Preserve
non-default ``KRATOS_PORT`` and ``ORY_EDGE_PORT`` values too:

```bash
: "${POSTGRES_USER:?Set POSTGRES_USER}"
: "${POSTGRES_PASSWORD:?Set POSTGRES_PASSWORD}"
: "${SECRETS_COOKIE:?Set SECRETS_COOKIE}"
: "${SECRETS_CIPHER:?Set SECRETS_CIPHER}"
: "${OATHKEEPER_JWKS:?Set OATHKEEPER_JWKS}"
: "${FASTAPI_IMAGE:?Set FASTAPI_IMAGE}"
: "${KRATOS_CONFIG_DIR:?Set KRATOS_CONFIG_DIR}"
docker compose --project-name fastapi-ory --file compose.kratos.yaml \
  up --detach --no-deps --force-recreate kratos
```

On a pre-policy release without Oathkeeper, use its direct Compose command:

```bash
docker compose --project-name fastapi-ory --file compose.kratos.yaml \
  up --detach --no-deps --force-recreate kratos
```

Confirm the pause before you touch either service. Request a new flow from the
public Kratos URL with ``Accept: application/json``, at both
``/self-service/registration/api`` and ``/self-service/registration/browser``.
Each must return HTTP 400 with ``error.id`` ``self_service_flow_disabled``,
which is what ``scripts/test-kratos.sh`` requires while registration is
disabled.

A release with no ``ory-edge`` needs no certificate: make these requests at its
Kratos port over plain HTTP, ``http://127.0.0.1:<kratos-port>``, without
``--cacert``.

For the reference stack, take the certificate from the directory that the
running ``ory-edge`` container mounts. That is the ``KRATOS_CONFIG_DIR`` in
effect when the container was last created, which is not always the current one:
the first upgrade and both rollbacks change ``KRATOS_CONFIG_DIR``, and between
releases that both have ``ory-edge`` they leave it running. Print the mounted file, and use its directory as
``<edge-config-dir>``:

```bash
docker inspect fastapi-ory-ory-edge-1 | grep '"Source": .*/ory-edge\.pem"'
```

Then use your ``KRATOS_PORT`` in place of ``8444``. Run this, then run it again
with ``browser`` in place of ``api``:

```bash
curl --cacert <edge-config-dir>/ory-edge-ca.pem \
  --resolve ory-gateway.test:8444:127.0.0.1 \
  --header 'Accept: application/json' \
  https://ory-gateway.test:8444/self-service/registration/api
```

The certificate lasts seven days, and preparation replaces one that is within a
day of expiry without reloading ``ory-edge``. If ``curl`` reports a certificate
error, or the mounted directory is gone, recreate the edge and print the mounted
file again. On a release with the credential:

```bash
./scripts/prepare-kratos.sh --run --project-name fastapi-ory \
  up --detach --no-deps --force-recreate ory-edge
```

On a pre-policy release without Oathkeeper, run ``./scripts/prepare-kratos.sh
--reference`` to renew the certificate, then its direct Compose command with
``ory-edge`` in place of ``kratos``. A policy-era release without registration
credentials uses ``./scripts/prepare-kratos.sh --run`` for that service so the
launcher supplies the Oathkeeper runtime config. Preparation also needs
``OATHKEEPER_JWKS`` exported, and any non-default ``ORY_EDGE_PORT`` and
``KRATOS_PORT``. Test clients must then trust the ``ory-edge-ca.pem`` in that
directory.

For a pre-policy release with Oathkeeper, use its previous Compose file and
export ``OATHKEEPER_JWKS`` with the other runtime inputs. It has no ``--run``
launcher, so recreate ``ory-edge`` with direct Compose from that release's
checkout rather than using the candidate launcher's runtime rendering.

Before you resume registration, use the release selection above. A split
release must pass private success on ``machine-api`` and public denial at
ingress. A credentialed unsplit release must pass the callback probe on
``fastapi-template``; that historical route intentionally shares the public
process. A policy-era or pre-policy release without a registration credential
has no credential-status probe; confirm the registration flow remains disabled
until resume.

For a split release, verify both directions:

- Private success: from the Kratos network boundary, ``POST`` an empty JSON
  object to the callback with the ``X-Kratos-Registration`` header. It returns
  422, which shows the token was accepted and provisions nothing. The same
  request without the header returns 403. Read the header from a protected file,
  for example with ``curl --header @<header-file>``, so that the value is not a
  command argument.
- Public denial: public ingress itself refuses the same path. A refusal from the
  application does not count.

With the reference split stack, this job sends both private requests from
inside ``machine-api``, with the runtime inputs exported. It prints ``422`` and
then ``403``:

```bash
./scripts/prepare-kratos.sh --run --project-name fastapi-ory \
  exec -T machine-api /app/.venv/bin/python - <<'PY'
import os

import httpx

url = "http://127.0.0.1:8000/_admin/webhooks/kratos/registration"
headers = {"X-Kratos-Registration": os.environ["KRATOS_REGISTRATION_TOKEN"]}
print(httpx.post(url, json={}, headers=headers).status_code)
print(httpx.post(url, json={}).status_code)
PY
```

Then check public denial at the edge, with your ``ORY_EDGE_PORT`` in place of
``8443``. It prints the response body and then ``403``:

```bash
curl --cacert <edge-config-dir>/ory-edge-ca.pem \
  --resolve ory-gateway.test:8443:127.0.0.1 \
  --silent --show-error --request POST \
  --write-out '\n%{http_code}\n' \
  https://ory-gateway.test:8443/api/_admin/webhooks/kratos/registration
```

The status alone is not enough, because the application also answers ``403`` to
this request. A body of ``{"detail":"Registration caller rejected"}`` means the
request reached the application: the check failed, so keep registration paused
and fix public ingress. Do not use this ingress-denial check for an unsplit
historical release whose callback route is still served by ``fastapi-template``.
For a credentialed unsplit release, use the rollback credential probe below
with ``service=fastapi-template``. A release without a registration credential
has no credential-status probe.

To resume, reverse the pause. In Kubernetes, restore the ``enabled`` value or
the override, render or apply it the same way and restart Kratos. With the
reference stack, add the override file back and recreate Kratos. On a split or
credentialed unsplit release:

```bash
./scripts/prepare-kratos.sh --run --project-name fastapi-ory --file <override-file> \
  up --detach --no-deps --force-recreate kratos
```

On a policy-era unsplit release without registration credentials, use its
``--run`` launcher with the override file and policy-era runtime inputs. On a
pre-policy release with Oathkeeper, add ``--file <override-file>`` to its
direct Compose command and preserve ``OATHKEEPER_JWKS``. On a pre-policy
release without Oathkeeper, add the override to its direct Compose command.
A deployment that never enabled registration has nothing to resume.

For the pre-policy release with Oathkeeper, keep its historical inputs and
restore the override through direct Compose. Preserve non-default
``KRATOS_PORT`` and ``ORY_EDGE_PORT`` values:

```bash
: "${POSTGRES_USER:?Set POSTGRES_USER}"
: "${POSTGRES_PASSWORD:?Set POSTGRES_PASSWORD}"
: "${SECRETS_COOKIE:?Set SECRETS_COOKIE}"
: "${SECRETS_CIPHER:?Set SECRETS_CIPHER}"
: "${OATHKEEPER_JWKS:?Set OATHKEEPER_JWKS}"
: "${FASTAPI_IMAGE:?Set FASTAPI_IMAGE}"
: "${KRATOS_CONFIG_DIR:?Set KRATOS_CONFIG_DIR}"
docker compose --project-name fastapi-ory --file compose.kratos.yaml --file <override-file> \
  up --detach --no-deps --force-recreate kratos
```

After you resume, complete one test signup to confirm that Kratos sends the
token.

##### First upgrade from an uncredentialed callback

Earlier releases send no credential and check none, so there is no old token to
keep.

First check the serving release's ``compose.kratos.yaml``. If it has no
``GATEWAY_POLICY_TOKEN``, it predates the gateway policy: run no command from
this section. Follow "Compose cut-over" below, which also enrolls existing
accounts and switches every service.

Otherwise, change both services in one window:

1. Pause registration on the release that is still serving, and confirm that it
   is refused.
2. Generate the token in the secret manager.
3. Keep the previous FastAPI image, Kratos config and checkout for rollback.
4. Render the new Kratos config into its protected mount and set
   ``KRATOS_REGISTRATION_TOKEN`` for ``machine-api``, without restarting either service.
5. Build the new image, then apply its migrations.
6. Switch ``machine-api`` and Kratos together.
7. Verify private success and public denial, then resume registration.

In Kubernetes, step 5 includes a one-off Job that runs ``alembic upgrade head``
from the new image, and step 6 is a restart of both workloads; see "Kubernetes
cut-over" below. With the reference stack, run these commands from the new
release's checkout. Export the token with the other runtime inputs, and set a
new ``FASTAPI_IMAGE`` tag and a new absolute ``KRATOS_CONFIG_DIR`` so that the
previous image and config remain. Check each command's exit status before the
next. Build first, because ``app-migrate`` runs that image and cannot build it,
and migrate before the switch, because ``--no-deps`` skips ``app-migrate``:

```bash
./scripts/prepare-kratos.sh --run --project-name fastapi-ory build fastapi-template
./scripts/prepare-kratos.sh --run --project-name fastapi-ory run --rm -T --no-deps app-migrate
```

For the F2 listener split, update Postgres to the current Compose network
definition before starting `machine-api`. This attaches the existing database
to `machine-internal` and `operator-internal`; Compose keeps the named
`kratos-postgres-data` volume. Wait for Postgres health, then wait for the
machine service's DB-only health check before recreating callers and public
gateway services. The bounded `--wait` commands cover startup; do not replace
them with one-shot probes that can race the listener:

```bash
./scripts/prepare-kratos.sh --run --project-name fastapi-ory \
  up --detach --wait --wait-timeout 90 --no-deps postgres
./scripts/prepare-kratos.sh --run --project-name fastapi-ory \
  up --detach --wait --wait-timeout 90 --no-deps --force-recreate machine-api
./scripts/prepare-kratos.sh --run --project-name fastapi-ory \
  up --detach --no-deps --force-recreate fastapi-template oathkeeper kratos ory-ui ory-edge
```

Older releases without the private machine service keep their historical
switch commands in their release-specific runbooks. The service list above is
for the F2 topology and switches the new service before its callers.

From a checkout without ``machine-api``, the historical caller switch is:

```bash
./scripts/prepare-kratos.sh --run --project-name fastapi-ory \
  up --detach --no-deps --force-recreate fastapi-template oathkeeper kratos ory-ui ory-edge
```

This is a historical switch for an unsplit release. Its Compose file has no
``machine-api``, so do not run a private-listener probe against it. For a
credentialed unsplit release, run the registration probe inside
``fastapi-template`` as described below. For the current split, use the
``machine-api`` readiness and callback checks in the current Compose cut-over
sequence. Do not give the gateway operator job either callback secret.

Clients then reach Kratos over TLS at
``https://ory-gateway.test:<kratos-port>``, no longer over plain HTTP, and the
default ``KRATOS_PORT`` changes from 4433 to 8444.

Keep the new ``FASTAPI_IMAGE`` and ``KRATOS_CONFIG_DIR`` in the deployment's
persistent environment, so that later Compose commands use them.

##### Rotating the registration token

Pause registration, store the new token, deliver it to Kratos and ``machine-api``, restart
them together, verify, then resume. In Kubernetes, update the application secret
and the rendered Kratos configuration secret. The reference stack hands Kratos
the token only through an environment-backed secret, so a restart keeps the old
value: export the new token with the other runtime inputs and recreate both
containers.

```bash
./scripts/prepare-kratos.sh --run --project-name fastapi-ory \
  up --detach --wait --wait-timeout 90 --no-deps --force-recreate machine-api kratos
```

``--no-deps`` keeps Compose from recreating Postgres and the migration jobs.

##### Rolling back the registration credential

Pause registration and keep ingress closed. Restore the old image, caller
configuration, Kratos configuration and registration credential as one
release; never restore only one side. Leave database migrations applied. A
previous image cannot run migrations it does not contain, so keep
``--no-build --no-deps`` on Compose restores and omit the previous migration
Job or init container in Kubernetes.

Use the service inventory and restore commands in "Rollback if the candidate
fails" below as the single rollback procedure. It covers split releases,
credentialed and uncredentialed unsplit releases, and both pre-policy Compose
topologies. For every pre-policy target, finish its mapping review and keep-out
steps there before starting the old application or Oathkeeper. That release
does not enforce the newer gateway restrictions.

After restore, verify each credentialed callback on its owning listener. An
empty JSON body with the configured credential must return 422 without writing
rows; no header and a wrong header must return 403. Use ``machine-api`` for a
split release and ``fastapi-template`` for a credentialed unsplit release. Run
this from the matching release checkout; the token stays in the process
environment and is never printed:

```bash
service=machine-api # use fastapi-template for a credentialed unsplit release
./scripts/prepare-kratos.sh --run --project-name fastapi-ory \
  exec -T "$service" /app/.venv/bin/python - <<'PY'
import os

import httpx

url = "http://127.0.0.1:8000/_admin/webhooks/kratos/registration"
token = os.environ["KRATOS_REGISTRATION_TOKEN"]
accepted = httpx.post(url, json={}, headers={"X-Kratos-Registration": token})
missing = httpx.post(url, json={})
wrong = httpx.post(url, json={}, headers={"X-Kratos-Registration": "wrong-credential"})
if (accepted.status_code, missing.status_code, wrong.status_code) != (422, 403, 403):
    raise SystemExit("The registration callback did not enforce its credential")
print("registration credential check passed")
PY
```

Also verify public ingress denies the callback according to that release's
access rules. A pre-policy release without a registration credential has no
credential check; verify its configured caller destination and ingress rule
instead of sending a token probe.

Set ``FASTAPI_IMAGE`` and ``KRATOS_CONFIG_DIR`` in the persistent environment
to the restored release's values, or remove them if it used defaults. Restore
``KRATOS_PORT`` too when the upgrade changed it. If you retagged the candidate
to ``fastapi-kratos-api:local``, removing ``FASTAPI_IMAGE`` still selects the
candidate; the rollback procedure below restores the old tag before traffic
reopens.

The preparation check rejects malformed URLs, unexpected callback paths,
missing route coverage, protected rules that reach public, admin or metrics
paths, and identity-header bypasses. It checks configuration only; it does not prove that private routes, DNS, certificates,
or TLS work in the deployed network. Verify those from the Oathkeeper and
Kratos network boundary. Keep the deployed Oathkeeper issuer and audience
aligned with the FastAPI verifier, and mount the private JWKS from a secret at
`/run/secrets/jwks.json`.

For an existing Ory project, changing `CORS_ALLOWED_ORIGINS` in `.env` updates
FastAPI where that environment is loaded and the Socket.IO fallback. It does
not update the Kratos browser allowlist in `k8s/kratos-config.yaml`: keep
`serve.public.cors.allowed_origins` and `selfservice.allowed_return_urls`
aligned. When the first origin changes, also update
`selfservice.default_browser_return_url`, the `error`, `settings`, `recovery`,
`verification`, `login`, and `registration` `ui_url` values, and the logout
`default_browser_return_url`. Run preparation again. Kratos does not read the
ConfigMap, so applying it changes nothing: render the edited `kratos.yaml` with
the registration token into the protected Secret or mount, as "Kubernetes
cut-over" below describes, and restart Kratos.

To change the browser origins of the local reference stack itself, export the
runtime inputs and recreate its containers through `--run`. A restart keeps the
old runtime secret. The application and the edge read the origins too:

```bash
./scripts/prepare-kratos.sh --run --project-name fastapi-ory \
  up --detach --no-deps --force-recreate fastapi-template kratos ory-edge
```

The isolated Compose reference stack reads the same `k8s/` ConfigMaps as your
deployment. After you edit them in place, `--reference` and
`./scripts/test-kratos.sh` fail by design, and preparing without the flag would
start local Compose against your deployed addresses. Keep deployment edits on a
separate branch or copy, do not start `compose.kratos.yaml` from ConfigMaps
edited for a deployment, and never point `scripts/test-kratos.sh` at deployed
services.

Before an existing deployment migration:

1. Stop or quiesce writes and take a database backup. Protect the backup and
   the matching secret set together, including the values used for cookie and
   cipher keys. Record image digests, config, chart version, and schema and
   migration state with that backup.
2. Restore the backup into an isolated database copy with no network route to
   production or its users. Supply the matching cookie and cipher secrets and
   identity schema, but override every outbound endpoint before starting
   Kratos: point the courier at a mail sink (the restored database can hold
   queued messages), point webhooks at the rehearsal application, and use
   non-production public URLs. Rehearse the pinned Kratos migration there; do
   not point the reference test stack at production data.
3. Verify the default schema, identity IDs, credentials, traits, active state,
   recovery and verification eligibility, and existing `app_user` mappings.
   Authenticate representative synthetic accounts and confirm the app's owner
   memberships and organizations remain linked to the same Kratos identities.
4. After the rehearsal passes, stop all writes to Kratos and the application.
   Take a new backup of both the Kratos and application databases from the same
   point, with the matching secret set. Keep writes stopped through the
   production migration and its verification. The rehearsal backup from step 1
   is stale and must not be used for rollback.
5. Promote. If migration or compatibility checks fail, keep writes stopped and
   restore the step 4 backup of both databases with the matching secret set,
   configuration, chart, and image versions together. Reverting the image alone
   does not roll back the database schema. Restoring discards any write accepted
   after that backup.

Restore verification checklist:

- [ ] Kratos and application database backups and the secret set came from the same backup point.
- [ ] Actual image IDs and chart versions match the recorded set.
- [ ] Kratos and Oathkeeper readiness succeeds.
- [ ] Default schema and loaded rules match the restored configuration.
- [ ] Representative existing identities authenticate and keep their application mappings.
- [ ] Public registration remains disabled and courier traffic targets the intended environment.
- [ ] Verification evidence is redacted; it contains no credentials, tokens, cookies, private keys, or identity data.

### Gateway edge

The reference Compose stack publishes two loopback TLS listeners on
``ory-gateway.test`` and nothing else:

- ``ORY_EDGE_PORT`` serves the built frontend from ``ORY_UI_ROOT`` (unknown
  paths return ``index.html``), sends ``/api`` to Oathkeeper with that prefix
  removed once, and sends ``/ws/socket.io/`` unchanged, including upgrades.
- ``KRATOS_PORT`` serves the Kratos public flows.

The edge refuses a wrong ``Host`` or SNI, untrusted origins, mixed or duplicate
session inputs, a caller-supplied ``X-Session-Token`` and token query
parameters. It removes caller-supplied identity and forwarding headers.
``prepare-kratos.sh`` writes a throwaway certificate authority to
``ory-edge-ca.pem`` in ``KRATOS_CONFIG_DIR``. Trust it in test clients only.
The running edge keeps the certificate from the directory it was created with;
after ``KRATOS_CONFIG_DIR`` changes, find that directory as "Pausing and
resuming registration" describes. Production needs its own certificate and private ingress with the same route
and header rules.

The generated ``.env`` sets ``CORS_ALLOWED_ORIGINS`` for port 8443. When you
change ``ORY_EDGE_PORT``, set ``CORS_ALLOWED_ORIGINS`` to the matching origin,
or the application refuses every browser socket.

Oathkeeper forwards ``/ws/socket.io/`` without its trailing slash. The
application restores it; another Socket.IO upstream behind the same rules must
do the same.

Queries carry logout tokens and recovery codes, so the reference stack keeps
them out of logs. The edge, the static UI server and the application log paths
without a query, and the edge removes the query from ``Referer`` because Kratos
and Oathkeeper log that header whole. Oathkeeper logs at ``error``: its info and
warning lines carry the full request URL, so it records no access decisions
there. Keep these settings in production, and apply the same rule to any
ingress, proxy or upstream you add.

To roll back, set ``TRUST_GATEWAY_IDENTITY_HEADERS=false`` before you restore
the previous ingress.

### Live gateway gates

``tests/stack/test_ory_gateway.py`` runs in the template source repository only;
generated projects do not contain ``tests/stack``. Each run generates a
disposable Ory project, starts it with two application replicas and removes it
afterwards. A missing prerequisite fails the gate; nothing is skipped.

```bash
REACT_TEMPLATE_PATH=/path/to/react-template \
MOBILE_TEMPLATE_PATH=/path/to/mobile-template \
uv run --with pyyaml pytest tests/stack/test_ory_gateway.py -o addopts= -v -s --timeout=3600
```

Add ``-k "not device"`` for the server and browser gates alone, or ``-k device``
for the Android gate. CI runs the two as ``ory-browser-gate`` and
``ory-device-gate``. Set ``ORY_GATE_WORKDIR`` to choose where run directories go.

Prerequisites:

- Every gate: Docker with Compose, ``uv``, ``copier``, ``git``, ``openssl`` and
  ``curl``.
- Browser gates: ``REACT_TEMPLATE_PATH``, Node 24 with ``npm`` and ``npx``. The
  gate installs the Playwright Chromium.
- Device gate: ``MOBILE_TEMPLATE_PATH``, Node 24, ``adb``, ``ANDROID_HOME``,
  ``JAVA_HOME`` (Java 17) and access to ``/dev/kvm``. The SDK needs
  ``cmdline-tools/latest``, ``platform-tools``, ``emulator``,
  ``platforms;android-35``, ``platforms;android-36``, ``build-tools;36.0.0`` and
  ``system-images;android-35;google_apis;x86_64``. The gate creates its own
  virtual device and deletes only that one.

The gates print these evidence lines:

- ``ORY_GATE_SOCKETIO``: the installed ``python-socketio`` version.
- ``ORY_GATE_SIGNING``: algorithm, key ID, issuer, audience and verification
  outcome of the gateway JWT.
- ``ORY_GATE_EVICTION``: how many sockets on both replicas one denial
  disconnected, and the milliseconds it took.
- ``ORY_GATE_BROWSER_PASS`` and ``ORY_GATE_BROWSER_SUMMARY``: each browser
  transport check and their count.
- ``ORY_GATE_DRIVER_PASS``, ``ORY_GATE_PASS`` and ``ORY_GATE_SUMMARY``: each
  device driver step, each companion phase and the overall result.
- ``ORY_GATE_RECEIPTS``: requests the second service received from the denied
  subject and from the allowed control.

Keep run directories private and do not upload them as artifacts. While a run is
live they hold generated secrets, the signing key and the throwaway certificate
authority; teardown removes those, but disposable email addresses and identity
IDs can remain. Raw observation records, which name subjects and sessions, stay
in container memory and go away with the containers. Treat Playwright traces
and screenshots as private too.

### Private gateway policy and operator access

Apply the application migrations before enabling Oathkeeper policy calls. The
policy tables belong only to the Ory application profile. Keep Postgres and the
Kratos admin API reachable only from the policy host and trusted operator
jobs. The reference Compose launcher puts ``GATEWAY_POLICY_TOKEN`` into an
environment-backed Oathkeeper secret at runtime; production should use the
equivalent secret manager and authenticated private transport.

Create the non-login operator group once, then create one direct, non-reassigned
personal login for each person. The opaque suffix is a random UUID without
hyphens and is mapped to a person in deployment-owned access records. Keep
these logins out of the application and migration connection pools:

```sql
CREATE ROLE gateway_policy_operators NOLOGIN;
CREATE ROLE gateway_op_<32_lowercase_uuid_hex>
  LOGIN PASSWORD '<operator-secret>'
  NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
GRANT CONNECT ON DATABASE app TO gateway_op_<32_lowercase_uuid_hex>;
GRANT USAGE ON SCHEMA public TO gateway_op_<32_lowercase_uuid_hex>;
GRANT SELECT, INSERT, UPDATE ON TABLE
  app_user, gateway_subject, gateway_service,
  gateway_deny, gateway_remote_intent
  TO gateway_op_<32_lowercase_uuid_hex>;
-- The audit trail is append-only for operators.
GRANT SELECT, INSERT ON TABLE activity_log TO gateway_op_<32_lowercase_uuid_hex>;
GRANT DELETE ON TABLE gateway_subject TO gateway_op_<32_lowercase_uuid_hex>;
GRANT gateway_policy_operators TO gateway_op_<32_lowercase_uuid_hex>;
```

Use certificate-verified TLS and SCRAM authentication in production. Confirm
the server-side ``system_user`` authentication evidence reports that personal
login; do not connect through a pooler that replaces ``session_user``. The
operator CLI validates the login name, authenticated session, role privileges,
and direct group membership on every transaction. It rejects application,
migration, pooler, superuser, role-admin, unverified, and revoked principals
before changing policy or contacting Kratos.

#### Rotating credentials and removing an operator

``GATEWAY_POLICY_TOKEN`` is one secret held by ``machine-api`` and Oathkeeper,
with no window in which two tokens are accepted. Change both sides together.
While they differ, every protected request is denied, so expect a brief outage
while they restart. With the reference stack, export the new token with the
other runtime inputs and recreate both services:

```bash
./scripts/prepare-kratos.sh --run --project-name fastapi-ory \
  up --detach --wait --wait-timeout 90 --no-deps --force-recreate machine-api oathkeeper
```

In Kubernetes, update the ``machine-api`` Secret and the rendered Oathkeeper
configuration Secret (see "Kubernetes cut-over" below), then restart both
workloads. Keep the public API's JWT trust settings unchanged; it does not
receive ``GATEWAY_POLICY_TOKEN``.

``KRATOS_REGISTRATION_TOKEN`` is a separate secret shared by ``machine-api`` and
Kratos; see "Rotating the registration token" above.

To rotate an operator password, set it with ``\password`` in ``psql``, which
keeps the new value out of statement logs, and replace it in that operator's
protected store:

```text
\password gateway_op_<32_lowercase_uuid_hex>
```

When an operator leaves, or a login may be compromised, revoke its group
membership, disable the login and end its open sessions:

```sql
REVOKE gateway_policy_operators FROM gateway_op_<32_lowercase_uuid_hex>;
ALTER ROLE gateway_op_<32_lowercase_uuid_hex> NOLOGIN;
SELECT pg_terminate_backend(pid) FROM pg_stat_activity
  WHERE usename = 'gateway_op_<32_lowercase_uuid_hex>';
```

The CLI checks membership in every transaction, so its next command from that
login is refused. That check does not limit direct SQL: the login holds its own
table grants, and ``NOLOGIN`` blocks only new connections, so the open sessions
must be ended. If the login may be compromised, also revoke those grants, then
review the ``gateway_subject``, ``gateway_service``, ``gateway_deny``,
``gateway_remote_intent`` and ``app_user`` rows, because changes made with
direct SQL have no audit row:

```sql
REVOKE ALL ON ALL TABLES IN SCHEMA public
  FROM gateway_op_<32_lowercase_uuid_hex>;
```

Do not drop and recreate the name or give it to another person:
audit rows identify the operator by it. Work that operator started keeps them
as ``initiated_by``; another operator can ``retry`` or ``reconcile`` it.

Do not rotate ``GATEWAY_AUDIT_REFERENCE_KEY`` as routine. Earlier ``cancel``
audit rows can be matched to an address only with the key that wrote them. If
it has to change, keep the retired key in the secret manager for those lookups.

#### The operator job

The operator CLI runs in a protected job with private network access to
Postgres and to the Kratos admin API. It prints the command result on stdout and
ECS log events on stderr. It reads its own environment:

- ``GATEWAY_OPERATOR_DATABASE_URL``: the personal login, for every command.
- ``KRATOS_ADMIN_URL``: the private admin origin, for ``invite``, ``adopt``,
  ``activate``, ``deactivate``, ``reactivate``, ``recover``, ``reinvite``,
  ``map-user``, ``retry``, ``reconcile`` and ``cancel --delete-orphan``. The
  CLI refuses these commands before changing anything when it is missing.
- ``GATEWAY_AUDIT_REFERENCE_KEY``: a secret of at least 32 characters, for
  every ``cancel``, with or without ``--delete-orphan``. The audit row stores a
  keyed hash of the cancelled address, and of a deleted orphan identity ID,
  under it. Keep it in the secret manager, the same for every operator and
  apart from the database, or earlier audit rows cannot be matched to an
  address.

For a rejected authenticated login, the CLI's final stderr line reports only
``identity_query_failed``, ``identity_missing`` or
``identity_not_authorized``. It does not print the database credential or raw
query detail.

The reference Compose stack publishes neither Postgres nor the admin API, so
run operator commands as one-off jobs on its private network. The
``gateway-operator`` service uses the application image and is available only
through its opt-in ``operator`` profile. It has no ports, mounts, application
database URL, policy token, or signing material. With the stack's runtime
inputs exported, create the logins above through ``psql`` and pass each
operator's personal DSN only to the one-off job:

```bash
./scripts/prepare-kratos.sh --run --project-name fastapi-ory exec postgres psql -U "$POSTGRES_USER" -d app

export GATEWAY_OPERATOR_DATABASE_URL='postgresql+psycopg://gateway_op_<uuidhex>:<secret>@postgres:5432/app'
./scripts/prepare-kratos.sh --run --project-name fastapi-ory \
  run --rm -T --no-deps -e GATEWAY_OPERATOR_DATABASE_URL gateway-operator enroll api
./scripts/prepare-kratos.sh --run --project-name fastapi-ory \
  run --rm -T --no-deps -e GATEWAY_OPERATOR_DATABASE_URL gateway-operator adopt <kratos-identity-uuid>
```

Pass ``GATEWAY_AUDIT_REFERENCE_KEY`` to the same job, with
``-e GATEWAY_AUDIT_REFERENCE_KEY``, only for ``cancel``; every ``cancel``
requires it. Check each command's exit status and returned
resource IDs before continuing. The personal database login is authenticated
and audited by the service; the job does not inherit the app's database
credentials.

#### Migrating an existing deployment

The new application and the new gateway configuration do not work with the old
ones, so they switch together:

- ``GET`` and ``POST /_admin/internal/check-org-membership`` are removed. The
  service policy call ``POST /_admin/internal/check-service`` replaces them.
  Organization membership is still checked by the application on each tenant
  request. A project that added its own caller of the old route must move it
  before updating.
- The JWT audience is now ``api``. Every upstream that validates the old
  audience must change in the same window.
- Every identity without a gateway subject is denied, including all users who
  existed before, so enroll them **before** the switch.

The new application and gateway configuration switch together. Take backups
and apply the migrations with a one-off migration job. The old release keeps
serving, but its migration command cannot run again: its
``alembic upgrade head`` fails with ``Can't locate revision`` after the new
migrations. Remove the old migration Job, init container or ``app-migrate``
dependency before migrating, and do not redeploy or scale the old release in a
way that reruns it. Leave the additive migrations applied after a rollback.

While the old application and gateway serve traffic, stage only service
enrollment and adoption of approved existing identities. Those operations
create gateway records but do not change ``app_user.kratos_identity_id``.
Review identities privately and choose roles explicitly. Do not run
``map-user`` or create application links by another route during staging.
Close ingress, drain active traffic, and stop the old application and gateway
before mapping any approved identity that lacks the correct application link.
Verify each mapping before switching the application and gateway together.

#### Kubernetes cut-over

For Kubernetes, stop traffic in the maintenance window, keep registration
paused and use the deployment's existing Secret or secret-manager mount. Set
process settings on their owning Deployments. The public API receives
``KRATOS_ADMIN_URL`` for socket policy checks and its complete Oathkeeper JWT
trust settings (``OATHKEEPER_JWKS_URL``, ``OATHKEEPER_ISSUER`` and
``OATHKEEPER_AUDIENCE=api``), plus ``TRUST_GATEWAY_IDENTITY_HEADERS=true``;
it receives neither callback token. The optional
operator API receives its database settings only. The machine API receives its
database settings, ``KRATOS_ADMIN_URL``, ``GATEWAY_POLICY_TOKEN`` and
``KRATOS_REGISTRATION_TOKEN``; do not give it partial Oathkeeper JWT settings.
Keep the two callback tokens distinct. Oathkeeper receives the policy token in
its rendered private configuration and its signing key through its own Secret.
Kratos receives the registration token only in its rendered callback config.

Use separate NetworkPolicies for the public, operator and machine Deployments.
Allow Kratos and Oathkeeper to reach the machine API, allow the machine API to
reach Postgres and Kratos, and keep operator access separate. The machine
readiness probe must need only Postgres, so callers can wait for it without a
Kratos startup cycle.
Render Oathkeeper's ``config.yaml`` with the same policy token in place of
``__GATEWAY_POLICY_TOKEN__``, taking the token from your secret manager. Put
the rendered file in a Kubernetes Secret, or a secret-manager mount, and point
Oathkeeper's ``--config`` at that mount. Without this Oathkeeper reads the
placeholder token and every protected request is refused. The
``oathkeeper-config`` ConfigMap keeps only the placeholder: require exactly one
placeholder in the source, and verify none remain in the rendered file without
printing the config or token. Never write the token into the ConfigMap, and
never commit the rendered file.

Render Kratos's ``kratos.yaml`` the same way, with the registration token in
place of ``__KRATOS_REGISTRATION_TOKEN__``. First check in that same source that
the registration hook names the private application callback and keeps the
``api_key`` auth block and ``response.ignore: false``. Put the rendered file in
a Kubernetes Secret, or a secret-manager mount, and point Kratos's ``--config``
at that mount. The ``kratos-config`` ConfigMap keeps only the placeholder:
require exactly one in the source and none in the rendered file.

Use these same process-scoped settings and rendering steps for fresh
Kubernetes installs. Apply the public, operator and machine Deployments,
NetworkPolicies, Kratos configuration, Oathkeeper configuration and access
rules together with each process's scoped secrets. Start the machine Deployment
and wait for DB-only readiness before switching Kratos and Oathkeeper. Verify an
adopted account is admitted, an unadopted account gets 403, public ``/_admin``
access is refused and the registration callback checks above pass before
reopening traffic.

#### Compose cut-over

Use this sequence when an old Compose release is serving. Keep the old project
name, database and Kratos inputs. Back up the database, disable any old
migration Job or dependency that could rerun, and preserve the old image tag,
config directory, audience and rules. Build with a distinct ``FASTAPI_IMAGE``
tag and a separate absolute ``KRATOS_CONFIG_DIR``. Keep the policy token valid
and in the secret manager. Generate a ``KRATOS_REGISTRATION_TOKEN`` that differs
from it, keep it in the secret manager too and export both with the other
runtime inputs: every ``--run`` command requires them. Keep registration paused
until the last check passes, because Kratos stays up during this sequence.
Prefix every candidate Compose command below with
``./scripts/prepare-kratos.sh --run --project-name fastapi-ory``; check its
exit status before the next command.

Prepare the candidate while the old release serves:

```bash
./scripts/prepare-kratos.sh --run --project-name fastapi-ory build fastapi-template
./scripts/prepare-kratos.sh --run --project-name fastapi-ory run --rm -T --no-deps app-migrate
```

Create personal operator logins using the grants above. Review identities
individually through the private Kratos admin API, decide who may keep access,
and choose any role above ``member`` explicitly. While the old release still
serves, only enroll the API service and adopt approved existing identities:

```bash
./scripts/prepare-kratos.sh --run --project-name fastapi-ory run --rm -T --no-deps -e GATEWAY_OPERATOR_DATABASE_URL gateway-operator enroll api
./scripts/prepare-kratos.sh --run --project-name fastapi-ory run --rm -T --no-deps -e GATEWAY_OPERATOR_DATABASE_URL gateway-operator adopt <kratos-identity-uuid>
```

Record returned subject IDs and identify missing application links. Enrollment
creates a gateway service and adoption creates a gateway subject; neither
changes ``app_user.kratos_identity_id``. Do not run ``map-user`` or create an
application mapping by another route during staging. Confirm the old gateway
still denies a previously unmapped identity throughout this phase.

##### Stop traffic before mapping

Close ingress, drain active requests, and confirm that the old gateway and
application cannot serve traffic. For Compose, stop those services while
leaving Postgres and Kratos running:

```bash
docker compose --project-name fastapi-ory stop oathkeeper fastapi-template
```

Confirm both services stopped before changing an application mapping. For
each approved identity that lacks the correct link, run the candidate job,
check its returned subject and user, and verify the persisted mapping. Leave
existing correct mappings alone. Keep traffic closed if any command or check
fails.

```bash
./scripts/prepare-kratos.sh --run --project-name fastapi-ory run --rm -T --no-deps -e GATEWAY_OPERATOR_DATABASE_URL gateway-operator map-user <subject-uuid> --user-id <application-user-uuid>
```

With traffic still stopped, first attach the existing Postgres container to the
new private networks and wait for its health check. Its named data volume stays
mounted. Then recreate the machine listener and wait for its DB-only health
check before switching the application, gateway and Kratos together. Kratos
must be recreated to receive the registration token:

```bash
./scripts/prepare-kratos.sh --run --project-name fastapi-ory up --detach --wait --wait-timeout 90 --no-deps postgres
./scripts/prepare-kratos.sh --run --project-name fastapi-ory up --detach --wait --wait-timeout 90 --no-deps --force-recreate machine-api
./scripts/prepare-kratos.sh --run --project-name fastapi-ory up --detach --no-deps --force-recreate fastapi-template oathkeeper kratos ory-ui ory-edge
```

The command names ``ory-ui`` and ``ory-edge`` because ``--no-deps`` would not
create them, and a release that predates them would be left with no host path to
Kratos or the gateway.

Verify readiness, access for adopted identities, denial for an unadopted
identity, and refusal of public ``/_admin`` access through controlled probes,
and run the registration callback checks above. Confirm Postgres stayed up and
the recreated Kratos is running. Reopen traffic only after all checks pass.

After a successful switch, make the candidate values permanent. Without them
``compose.kratos.yaml`` uses ``fastapi-kratos-api:local``, which still holds
the preserved pre-policy image, and ``build/kratos``. A later command from a new
shell, such as the token rotation ``up`` or a ``gateway-operator`` job, would
then run the old image and the old config directory, and the service would not
come back. Add ``FASTAPI_IMAGE`` and ``KRATOS_CONFIG_DIR`` with the candidate
values to the deployment's persistent environment, so that every later Compose
command gets both.

Alternatively, once rollback is no longer needed, move the candidate to the
default tag. First keep the pre-policy image under its own tag, if it has no
other, then retag. The candidate image also keeps ``<candidate-image-tag>``, so
each image still has a tag of its own:

```bash
docker tag fastapi-kratos-api:local <preserved-old-image-tag>
docker tag <candidate-image-tag> fastapi-kratos-api:local
```

Retagging does not move the config directory. Either keep
``KRATOS_CONFIG_DIR`` set, or unset it and run every later command through
``./scripts/prepare-kratos.sh --run`` from the candidate checkout, which
prepares ``build/kratos`` again from that checkout.

#### Rollback if the candidate fails

Keep ingress closed until the last step here is done. Select the previous
release using the same inventory above. A split release and a policy-era
unsplit release still enforce gateway policy; preserve their subject, deny and
role state and skip the pre-policy account deactivation steps below. A
pre-policy release has no ``GATEWAY_POLICY_TOKEN`` and ignores
``gateway_subject``, ``gateway_deny`` and service roles. It can admit every
identity linked to an application user, including revoked, restricted and
recovering accounts and identities you chose not to adopt. Removing
organization memberships does not keep an account out, because a request that
selects no organization needs none.

For a pre-policy target only, complete the mapping review and keep-out steps
**before** restoring the previous application image. None needs a running
candidate application: run them as one-off jobs from the candidate checkout,
with the candidate ``FASTAPI_IMAGE`` and ``KRATOS_CONFIG_DIR`` still exported.
For every target, keep Postgres and Kratos running, and stop the candidate
public, machine and gateway services:

```bash
./scripts/prepare-kratos.sh --run --project-name fastapi-ory \
  stop machine-api oathkeeper fastapi-template
```

If the previous release has no ``ory-edge``, also stop ``ory-ui`` and
``ory-edge`` before you restore it: its Kratos publishes its own host port, and
the candidate edge must not keep serving beside it.

```bash
./scripts/prepare-kratos.sh --run --project-name fastapi-ory stop ory-ui ory-edge
```

For a pre-policy target, first do the mapping review. List every application
link the operator job created, and decide for each whether the previous
release's access rules may admit that account:

```sql
SELECT a.created_at, s.id AS subject_id, s.kratos_identity_id,
       s.invited_email, a.details->>'user_id' AS application_user_id
  FROM activity_log a
  JOIN gateway_subject s ON s.id = a.resource_id
 WHERE a.resource_type = 'gateway_subject' AND a.details->>'operation' = 'map_user'
 ORDER BY a.created_at;
```

Run the queries through
``./scripts/prepare-kratos.sh --run --project-name fastapi-ory exec postgres psql -U "$POSTGRES_USER" -d app``.
Next, list every subject the gateway policy refuses, one row for each refused
service:

```sql
WITH judged AS (
  SELECT s.id AS subject_id, s.kratos_identity_id, s.invited_email, s.state,
         v.service_id,
         concat_ws(', ',
           CASE WHEN NOT v.enabled THEN 'service_disabled' END,
           CASE WHEN s.state <> 'active' THEN 'subject_inactive' END,
           CASE WHEN s.remote_sync_status <> 'resolved'
                THEN 'remote_state_unresolved' END,
           CASE WHEN d.id IS NOT NULL THEN 'explicit_deny' END,
           CASE WHEN NOT s.roles ? 'member'
                  OR EXISTS (
                       SELECT 1 FROM jsonb_array_elements(s.roles) AS r(role)
                        WHERE jsonb_typeof(r.role) <> 'string'
                           OR r.role #>> '{}' !~ '^[a-z][a-z0-9-]{0,62}$')
                  OR (SELECT count(*) > count(DISTINCT r.role)
                        FROM jsonb_array_elements(s.roles) AS r(role))
                THEN 'invalid_policy' END,
           CASE WHEN NOT s.roles ? v.required_role THEN 'role_required' END
         ) AS refusals
    FROM gateway_subject s
    LEFT JOIN gateway_service v ON true
    LEFT JOIN gateway_deny d
      ON d.subject_id = s.id AND d.service_id = v.id AND d.denied
)
SELECT * FROM judged WHERE refusals <> '' ORDER BY invited_email, service_id;
```

The query cannot show ``identity_unverified``, ``password_not_enrolled`` or an
email address that is blank or no longer matches ``invited_email``. The policy
reads all three from Kratos and refuses such an account, but the previous
release admits it. Check the remaining identities for them on the private admin
API.

Every account found this way needs the same decision as a revoked one, as does
each identity you did not adopt: must it stay out? That includes an ``active``
account refused only by ``restrict``, ``remove-role`` or a disabled service. A
refusal covers one service, but the old release can only refuse the whole
account. For each account that must stay out:

1. If the subject is ``active`` or ``disabled``, deactivate it with the
   operator job. After ``recover``, which leaves the Kratos identity active,
   this makes it inactive and revokes its sessions. On an already deactivated
   subject it has nothing left to queue and prints ``already_converged``. If it
   reports unresolved intents, run ``reconcile`` or ``retry`` as listed, in the
   same job.

   ```bash
   ./scripts/prepare-kratos.sh --run --project-name fastapi-ory run --rm -T --no-deps -e GATEWAY_OPERATOR_DATABASE_URL gateway-operator deactivate <subject-uuid>
   ```

2. ``deactivate`` refuses a ``pending`` subject, and an identity you did not
   adopt has no subject. If there is a Kratos identity ID, use the private admin
   API directly, as below. A subject without one needs no step.
3. For every identity that must stay out, run the command below and check that
   it prints ``inactive``, which it does only after the identity is inactive and
   its sessions are deleted. It is safe to repeat.

```bash
./scripts/prepare-kratos.sh --run --project-name fastapi-ory run --rm -T --no-deps \
  --entrypoint /app/.venv/bin/python gateway-operator - <kratos-identity-uuid> <<'PY'
import os
import sys

import httpx

url = f"{os.environ['KRATOS_ADMIN_URL'].rstrip('/')}/admin/identities/{sys.argv[1]}"
patch = [{"op": "replace", "path": "/state", "value": "inactive"}]
httpx.patch(url, json=patch).raise_for_status()
sessions = httpx.delete(f"{url}/sessions")
if sessions.status_code != httpx.codes.NOT_FOUND:  # 404: no sessions to delete
    sessions.raise_for_status()
identity = httpx.get(url)
identity.raise_for_status()
print(identity.json()["state"])
PY
```

In Kubernetes, run the operator command and this Python as one-off Jobs from the
new image. These direct calls write no audit row, so record them yourself. When
you switch to the new release again, a ``pending`` subject cannot be activated
until its Kratos identity is set back to ``active``, and a deactivated account
needs ``reactivate``. Retain the candidate image, config directory and checkout
until account deactivation and session revocation are verified.

Then restore the preserved old image, config directory, rules and audience
together, with the Kratos configuration that belongs to that image (see "Rolling
back the registration credential" above). Do not run the previous image's
migration step: it does not contain the ``157a00000001`` and ``157a00000002``
revisions, so ``alembic upgrade head`` fails with
``Can't locate revision identified by '157a00000002'``, and an application that
waits for that step does not start. Do not downgrade with the
previous image either; it cannot resolve the newer revision. Leave the additive
migrations applied. In Kubernetes, leave out the migration Job or init
container.

Before restoring either pre-policy Compose topology, complete the mapping
review and keep-out actions above. This applies to the pre-policy release that
already ran Oathkeeper too: its ``OATHKEEPER_JWKS`` verifies signed identity,
but it does not provide current gateway policy controls. Keep ingress closed
until those account restrictions are in place.

With Compose, run a restore from the previous release's checkout, which has its
own Compose file, launcher and service names. Point ``FASTAPI_IMAGE`` at the
preserved old tag and ``KRATOS_CONFIG_DIR`` at the preserved old config
directory; keep the old callback and policy credentials from that release. Use
``--no-build`` and ``--no-deps`` so the existing database and preserved images
stay in place, and include Kratos so it stops serving the candidate callback.

- For a split release, restore the API, gateway, machine listener and Kratos:

```bash
export FASTAPI_IMAGE=<preserved-old-image-tag>
export KRATOS_CONFIG_DIR=<preserved-old-config-directory>
: "${GATEWAY_POLICY_TOKEN:?Set GATEWAY_POLICY_TOKEN}"
: "${KRATOS_REGISTRATION_TOKEN:?Set KRATOS_REGISTRATION_TOKEN}"
: "${OATHKEEPER_JWKS:?Set OATHKEEPER_JWKS}"
: "${POSTGRES_USER:?Set POSTGRES_USER}"
: "${POSTGRES_PASSWORD:?Set POSTGRES_PASSWORD}"
: "${SECRETS_COOKIE:?Set SECRETS_COOKIE}"
: "${SECRETS_CIPHER:?Set SECRETS_CIPHER}"
docker image inspect "$FASTAPI_IMAGE" >/dev/null
./scripts/prepare-kratos.sh --run --project-name fastapi-ory \
  up --detach --wait --wait-timeout 90 --no-build --no-deps --force-recreate machine-api fastapi-template oathkeeper kratos
```

For this ``--run`` restore, also export the old ``GATEWAY_POLICY_TOKEN``,
``KRATOS_REGISTRATION_TOKEN`` and ``OATHKEEPER_JWKS``, plus
``POSTGRES_USER``, ``POSTGRES_PASSWORD``, ``SECRETS_COOKIE`` and
``SECRETS_CIPHER``. Preserve any non-default ``KRATOS_PORT``,
``ORY_EDGE_PORT`` and ``CORS_ALLOWED_ORIGINS``.

- For an unsplit release that had registration credentials, restore its public
  API, Oathkeeper and Kratos. Its old Compose file has no ``machine-api``. Run
  this through that release's preparation launcher with its old
  ``GATEWAY_POLICY_TOKEN``, ``KRATOS_REGISTRATION_TOKEN``, ``OATHKEEPER_JWKS``,
  ``FASTAPI_IMAGE`` and ``KRATOS_CONFIG_DIR``. Also provide
  ``POSTGRES_USER``, ``POSTGRES_PASSWORD``, ``SECRETS_COOKIE`` and
  ``SECRETS_CIPHER``; preserve non-default ``KRATOS_PORT``, ``ORY_EDGE_PORT``
  and ``CORS_ALLOWED_ORIGINS`` values:

  ```bash
  : "${GATEWAY_POLICY_TOKEN:?Set GATEWAY_POLICY_TOKEN}"
  : "${KRATOS_REGISTRATION_TOKEN:?Set KRATOS_REGISTRATION_TOKEN}"
  : "${OATHKEEPER_JWKS:?Set OATHKEEPER_JWKS}"
  : "${FASTAPI_IMAGE:?Set FASTAPI_IMAGE}"
  : "${KRATOS_CONFIG_DIR:?Set KRATOS_CONFIG_DIR}"
  : "${POSTGRES_USER:?Set POSTGRES_USER}"
  : "${POSTGRES_PASSWORD:?Set POSTGRES_PASSWORD}"
  : "${SECRETS_COOKIE:?Set SECRETS_COOKIE}"
  : "${SECRETS_CIPHER:?Set SECRETS_CIPHER}"
  ./scripts/prepare-kratos.sh --run --project-name fastapi-ory \
    up --detach --wait --wait-timeout 90 --no-build --no-deps --force-recreate fastapi-template oathkeeper kratos
  ```

- For an unsplit policy-era release without registration credentials, use its
  previous launcher from that release's checkout. It has no
  ``KRATOS_REGISTRATION_TOKEN`` and no ``machine-api``; keep its old
  ``GATEWAY_POLICY_TOKEN``, ``OATHKEEPER_JWKS``, ``FASTAPI_IMAGE`` and
  ``KRATOS_CONFIG_DIR``. Also provide ``POSTGRES_USER``,
  ``POSTGRES_PASSWORD``, ``SECRETS_COOKIE`` and ``SECRETS_CIPHER``; preserve
  non-default ``KRATOS_PORT``, ``ORY_EDGE_PORT`` and ``CORS_ALLOWED_ORIGINS``.
  The launcher renders the Oathkeeper runtime secret required by that release:

  ```bash
  : "${GATEWAY_POLICY_TOKEN:?Set GATEWAY_POLICY_TOKEN}"
  : "${OATHKEEPER_JWKS:?Set OATHKEEPER_JWKS}"
  : "${FASTAPI_IMAGE:?Set FASTAPI_IMAGE}"
  : "${KRATOS_CONFIG_DIR:?Set KRATOS_CONFIG_DIR}"
  : "${POSTGRES_USER:?Set POSTGRES_USER}"
  : "${POSTGRES_PASSWORD:?Set POSTGRES_PASSWORD}"
  : "${SECRETS_COOKIE:?Set SECRETS_COOKIE}"
  : "${SECRETS_CIPHER:?Set SECRETS_CIPHER}"
  ./scripts/prepare-kratos.sh --run --project-name fastapi-ory \
    up --detach --wait --wait-timeout 90 --no-build --no-deps --force-recreate fastapi-template oathkeeper kratos
  ```

- For the pre-policy release with Oathkeeper and ``OATHKEEPER_JWKS`` but no
  ``--run`` launcher (including release ``3231758``), use direct Compose from
  that release's checkout. Set ``POSTGRES_USER``, ``POSTGRES_PASSWORD``,
  ``SECRETS_COOKIE``, ``SECRETS_CIPHER``, ``OATHKEEPER_JWKS``,
  ``FASTAPI_IMAGE`` and ``KRATOS_CONFIG_DIR``. Keep any non-default
  ``KRATOS_PORT``. Do not set ``GATEWAY_POLICY_TOKEN`` or
  ``KRATOS_REGISTRATION_TOKEN``; that historical Compose file does not use
  them:

  ```bash
  : "${POSTGRES_USER:?Set POSTGRES_USER}"
  : "${POSTGRES_PASSWORD:?Set POSTGRES_PASSWORD}"
  : "${SECRETS_COOKIE:?Set SECRETS_COOKIE}"
  : "${SECRETS_CIPHER:?Set SECRETS_CIPHER}"
  : "${OATHKEEPER_JWKS:?Set OATHKEEPER_JWKS}"
  : "${FASTAPI_IMAGE:?Set FASTAPI_IMAGE}"
  : "${KRATOS_CONFIG_DIR:?Set KRATOS_CONFIG_DIR}"
  docker compose --project-name fastapi-ory --file compose.kratos.yaml \
    up --detach --wait --wait-timeout 90 --no-build --no-deps --force-recreate fastapi-template oathkeeper kratos
  ```

- A pre-policy release without Oathkeeper has no launcher-rendered runtime
  secret. Use direct Compose from that release's checkout. Set
  ``POSTGRES_USER``, ``POSTGRES_PASSWORD``, ``SECRETS_COOKIE``,
  ``SECRETS_CIPHER``, ``FASTAPI_IMAGE`` and ``KRATOS_CONFIG_DIR``; preserve a
  non-default ``KRATOS_PORT``. It has no Oathkeeper or callback-token settings:

  ```bash
  : "${POSTGRES_USER:?Set POSTGRES_USER}"
  : "${POSTGRES_PASSWORD:?Set POSTGRES_PASSWORD}"
  : "${SECRETS_COOKIE:?Set SECRETS_COOKIE}"
  : "${SECRETS_CIPHER:?Set SECRETS_CIPHER}"
  : "${FASTAPI_IMAGE:?Set FASTAPI_IMAGE}"
  : "${KRATOS_CONFIG_DIR:?Set KRATOS_CONFIG_DIR}"
  docker compose --project-name fastapi-ory --file compose.kratos.yaml \
    up --detach --wait --wait-timeout 90 --no-build --no-deps --force-recreate fastapi-template kratos
  ```

  Stop the candidate edge before restoring a historical release that publishes
  Kratos directly. Keep the existing Postgres volume and do not run the old
  release's migrations. Add ``ory-ui`` or ``ory-edge`` only in a separate
  command when that service exists in the selected historical Compose file;
  do not pass a service name the old file does not define.

The ``export`` lines change only this shell. If the cut-over added the
candidate ``FASTAPI_IMAGE`` and ``KRATOS_CONFIG_DIR`` to the deployment's
persistent environment, change them in the deployment's persistent environment
before you reopen traffic: replace them with the preserved old image tag and old
config directory, or remove them if the old release used the defaults. Otherwise
a later Compose command from a new shell, such as the token rotation ``up``, a
restart or a redeploy, runs the candidate image and config directory under the
old release's Compose file, which breaks the restored service, and a build there
overwrites the retained candidate image tag.

If you also retagged the candidate to ``fastapi-kratos-api:local``, removing
``FASTAPI_IMAGE`` still selects the candidate. Either set it persistently to the
preserved old tag, or first confirm that the candidate image still has its own
tag, retag the old image back and then remove it:

```bash
docker image inspect <candidate-image-tag> >/dev/null &&
  docker tag <preserved-old-image-tag> fastapi-kratos-api:local
```

Verify readiness and one permitted and one denied identity under the selected
release's controls. For a pre-policy target, verify the account deactivated in
the keep-out steps is refused. Reopen traffic only after the selected
release's probes pass.

#### Adopting an existing identity

``adopt`` enrolls exactly the identity you name and makes it active at once.
It refuses an identity that is inactive, has no verified email address or no
password hash, or whose identity or address already has a gateway subject. It
never searches by email and there is no bulk mode. Identities that sign in
only through a social or single sign-on provider have no password and cannot
be adopted. The audit row records the operator and subject IDs. Audit details
never carry the Kratos identity ID; the subject row holds it.

#### Invitations whose identity was never created

If identity creation fails or its outcome is unknown, the pending subject
keeps the email address reserved. ``cancel <subject-uuid>`` removes it, along
with its remote intents; the audit rows remain. It applies only to a pending
subject with no bound identity, and waits out a live creation claim.

If Kratos did create the identity, a new ``invite`` for that address fails.
Look the identity up on the admin API
(``GET /admin/identities?credentials_identifier=<email>``), then:

- if it is a real, enrolled account, ``cancel`` and then ``adopt`` it;
- if it is the empty leftover of the failed call, run
  ``cancel <subject-uuid> --delete-orphan <identity-uuid>``. This deletes the
  identity only when its address matches the invitation, it has no password
  hash, verified address or other sign-in method, and no subject or
  application user is linked to it. If the command stops after Kratos deleted
  the identity, run it again: it finishes the cancel when the audit trail shows
  that this deletion was already authorized for this invitation.

Bootstrap service access and the first operator with an authenticated personal
login. The invite command creates a pending subject and a passwordless Kratos
identity, then returns the expiring recovery code/link once to the protected
operator channel. Deliver it privately. The invited person sets a password and
completes a separate email verification. Activate only after confirming those
steps. Do not enable public registration or store a role in editable Kratos
traits.

Invitation expiry and account disablement retain the subject row, invited
address and any bound Kratos identity. The policy uses that binding for current
identity checks, deny history and later reactivation. No automatic purge runs.
Operators review stale subjects and use the audited ``cancel`` command only for
pending invitations whose identity was never bound. Any further erasure policy,
including backup retention and deletion, belongs to the deployment owner.

Activation admits the account at the gateway, but the application still refuses
it until the identity is mapped to an application user. Run
``map-user <subject-uuid>`` after ``activate``. Without ``--user-id`` it creates
and links a new application user; ``--user-id`` links an existing one. Neither
creates tenant membership. Example commands:

```bash
export GATEWAY_OPERATOR_DATABASE_URL='postgresql+psycopg://gateway_op_<uuidhex>:<secret>@<private-db-host>/app?sslmode=verify-full'
export KRATOS_ADMIN_URL='http://<private-kratos-admin>:4434'
export GATEWAY_AUDIT_REFERENCE_KEY='<secret-from-your-secret-manager>'
uv run python -m fastapi_template.gateway_operator enroll api
uv run python -m fastapi_template.gateway_operator invite operator@example.com
uv run python -m fastapi_template.gateway_operator activate <subject-uuid>
uv run python -m fastapi_template.gateway_operator map-user <subject-uuid>
uv run python -m fastapi_template.gateway_operator restrict api operator
uv run python -m fastapi_template.gateway_operator grant-role <subject-uuid> operator
uv run python -m fastapi_template.gateway_operator revoke api <subject-uuid>
uv run python -m fastapi_template.gateway_operator restore api <subject-uuid>
uv run python -m fastapi_template.gateway_operator deactivate <subject-uuid>
uv run python -m fastapi_template.gateway_operator reactivate <subject-uuid>
uv run python -m fastapi_template.gateway_operator map-user <subject-uuid> --user-id <application-user-uuid>
uv run python -m fastapi_template.gateway_operator recover <subject-uuid>
uv run python -m fastapi_template.gateway_operator reinvite <subject-uuid>
uv run python -m fastapi_template.gateway_operator adopt <kratos-identity-uuid>
uv run python -m fastapi_template.gateway_operator cancel <subject-uuid>
```

An invitation lasts 24 hours and its recovery code one hour. ``reinvite``
renews a pending invitation whose identity was created: it starts a new
24-hour window and issues a new code. It does not repair an invitation whose
identity creation is itself unresolved (see ``cancel`` above). ``recover`` is
for an account that has been activated before. It denies access, revokes the
account's sessions and then issues a code; the account stays denied until
``reactivate`` succeeds.

**No access is restored while a session revocation is outstanding.** A recovery
code is not issued, and the account is not admitted, until a revocation has
completed.

``reactivate`` of a disabled subject revokes its sessions again before it
re-enables the identity. ``recover`` leaves the identity active, so someone who
holds the old password can still sign in after the first revocation; that
session ends here. The account holder's own session ends too, so they sign in
again. For a compromised password, reactivate only after the account holder
has set a new one: reactivation admits whoever can sign in.

Kratos does not revoke an earlier recovery code when it issues another, so
``reinvite`` and ``recover`` are refused until every earlier code for that
subject has expired: one hour after it was issued, plus a one-minute margin. A
request whose answer was lost counts too. The error names the time to retry.
A refused command changes nothing; to cut off an account before then, use
``deactivate``. ``grant-role`` and ``remove-role`` are refused while an identity
or recovery code request is in flight, so that its answer is not discarded.

When the identity lookup or binding check fails before the recovery-code POST
and the claim and policy are still current, the operator audit records
``pre_request_failed`` with ``recovery_code_not_requested``, the intent returns
to pending and its provisional code hold ends, so the operator can run
``retry <intent-uuid>`` immediately. A failed or unanswered POST, an expired
claim or changed policy keeps the conservative hold: the code
may have been issued, so wait the hour plus margin and reconcile it before a
new code request.

``deactivate`` and the session revocation in ``recover`` act on the identity ID,
so they still work after the account holder changes their Kratos email.
Reactivation, recovery code issue and admission require the invited address.

``enroll`` only creates a service. Enrolling it again succeeds when the role
matches and is refused otherwise, or when the service is disabled; change a
role with ``restrict``. A pending invitation is already denied, so
``deactivate`` and ``reactivate`` refuse it; it lapses at its expiry.

Activation and every admission check require a verified email address and a
stored password hash. The policy host reads the latter with
``include_credential=password`` on the private admin API and keeps only the
fact that a hash exists. Restrict that API accordingly.

Oathkeeper refuses a request that matches two access rules, so each rule
names its own paths. The public rules cover ``/health``, ``/ping``, ``/docs``
and ``/openapi.json``; the deny rules cover ``/_admin`` and ``/metrics``;
``authenticated:api-socket`` covers Socket.IO; and ``authenticated:api`` lists
the protected application prefixes. A path no rule names is closed.

#### Adding an API router

``./scripts/prepare-kratos.sh`` reads the routers included by ``api/routes.py``
and refuses to prepare the gateway until the rules name exactly those prefixes.

It reads source without importing it, so only one form is supported:

- ``api/routes.py`` includes each router as
  ``router.include_router(<module>.router)``, with no ``prefix`` or other
  argument, and sets no prefix on its own ``APIRouter``.
- ``<module>`` is a file ``api/<module>.py``, not a package.
- That file assigns ``router = APIRouter(...)`` once, writes any ``prefix`` as a
  literal string, and does not call ``include_router`` itself.
- Routes are registered only with ``@router.<method>`` decorators (``get``,
  ``post``, ``put``, ``patch``, ``delete``, ``options``, ``head``) in those
  files, with the path as a literal string, given first or as ``path=``.
- Nothing else names ``router``. In ``<module>`` only the assignment and those
  decorators may; in ``api/routes.py`` only the assignment and the
  ``include_router`` calls. ``websocket``, ``trace``, ``api_route``,
  ``add_api_route``, ``mount``, an alias, an import of a ``router`` or passing
  it to a helper are all refused.

Any other form stops preparation with a message that names it.

To add a router, for example ``/invoices``:

1. In ``k8s/oathkeeper-rules.yaml`` add ``invoices`` to the prefix group of the
   ``authenticated:api`` match.
2. If it uses a method the rule does not list, such as ``PUT``, add the method
   to ``authenticated:api`` and to every other upstream rule, and to both the
   ``requested_method`` pattern and the ``Access-Control-Allow-Methods`` header
   in ``scripts/ory-edge.cfg``.
3. Run ``./scripts/prepare-kratos.sh``. Its refusal names the prefixes that are
   missing from the rules or served by no router.

#### Protecting another upstream

Each upstream has its own service ID, written literally in its rule. To add
``reports``:

1. In ``k8s/oathkeeper-rules.yaml`` copy the ``authenticated:api`` rule. Give
   it a new ID, its own upstream, the match
   ``http://<[^/]+>/reports<(/.*)?>`` and ``"service_id": "reports"`` in the
   payload. Never build the service ID from anything the client sends. Replace
   the ``id_token`` and header mutators with one ``header`` mutator. Its
   ``headers`` map holds exactly nine entries. Keep the exact session-derived
   ``X-User-ID``, ``X-Email``, ``X-Name-First`` and ``X-Name-Last`` templates,
   and set ``X-User-Role``, ``X-Service-ID``, ``Authorization``, ``Cookie`` and
   ``X-Session-Token`` to empty strings. Authentication and remote authorization
   happen before the mutator, so the upstream receives verified identity headers
   without the app JWT, the Kratos session cookie or a native session token.
2. Run ``./scripts/prepare-kratos.sh``. It accepts the new rule only if the
   match is exactly one literal path and the payload binds the service of that
   name. Leave ``authenticated:api`` as it is. The name cannot be ``api``,
   ``ws``, a public, administrative or metrics path, or an application prefix.
   ``--reference`` and ``--run`` accept only the reference upstream, so prepare
   a second upstream without them.
3. Run ``enroll reports`` as a one-off operator job, with
   ``--required-role`` to restrict it.

**Migrating existing upstream rules.** A rule copied from ``authenticated:api``
with both of its mutators, as this guide used to describe, hands that upstream
the application JWT and the caller's Kratos session cookie on every request.
``./scripts/prepare-kratos.sh`` now refuses such a rule. Before the switch,
make sure the upstream reads only the verified identity headers, then replace
the mutators as in step 1. Both credentials can be replayed against the
application, so if the upstream or anything it logs to could have kept them,
revoke the affected Kratos sessions.

The upstream must accept traffic only from the gateway and must have no route
to private app, policy, Kratos admin, or database services. It needs no
database or Ory access. The disposable reports responder in
``./scripts/test-kratos.sh`` observes whether Oathkeeper forwarded nonempty
``Authorization`` or ``Cookie`` values and checks the verified identity
headers. This checks credential forwarding only; it does not prove network
isolation. The rehearsal also checks that a deny on ``api`` leaves reports
reachable and the reverse.

``revoke api <subject>`` sets only that user's deny for ``api``. ``restore``
clears only that pair's deny; it does not change the user's roles, tenant
membership, account state, or other service decisions. Gateway admission never
creates an ``app_user`` mapping or tenant membership. A protected upstream may
use its own existing identity or tenant checks after Oathkeeper forwards the
verified identity headers.

Every effective change and remote intent phase inserts a mandatory
``activity_log`` row in the same transaction. ``resource_type`` identifies
``gateway_subject``, ``gateway_service``, ``gateway_deny`` or
``gateway_remote_intent``; ``resource_id`` is that internal record's UUID.
``details.operator_id`` is the authenticated executor and
``details.initiated_by`` remains the original operator across retries. Remote
events include the intent ID, expected subject revision, attempt ID and
attempt number. Query by the internal record and then inspect the latest
revision and intent state:

```sql
SELECT created_at, action, resource_type, resource_id,
       details->>'operator_id' AS executing_operator,
       details->>'initiated_by' AS initiating_operator,
       details->>'operation' AS operation,
       details->>'phase' AS phase,
       details->>'expected_revision' AS expected_revision,
       details->>'outcome' AS outcome
FROM activity_log
WHERE resource_type = 'gateway_remote_intent'
  AND resource_id = '<intent-uuid>'
ORDER BY created_at;
```

After a process interruption, timeout, late Kratos response, or failed
completion commit, list the unfinished intents with ``reconcile`` and no ID.
Each line names the subject, step, status, the revision the work was recorded
for, the subject's current revision and ``initiated_by``; the audit query above
shows which operator executed each attempt. Then read their audit trail. Use the private ``retry <intent-uuid>`` only for a still-current
pending intent. For an uncertain state change use ``reconcile <intent-uuid>``;
it reads current Kratos evidence and retries only a current safe effect. An
unanswered recovery code request is never replayed: once any code it may have
made has expired, ``reconcile <intent-uuid>`` retires it, and before then the
error names the time. When a
late or earlier call left Kratos in the wrong state, the result lists
``corrective_intent_ids``; run ``retry`` for each, and the account stays denied
until they succeed. Running ``deactivate`` again resumes outstanding work and
names any step that still needs ``reconcile``. A command with several remote
steps stops at the first one that does not complete. It names the intents still
pending for the subject, in the order to ``retry`` them: in
``not_run_intent_ids`` when it returns a result, or in the error message when
the step fails or is refused. Resolve the failed step first. Never
copy or reconstruct recovery codes from logs or database rows. Keep admission
denied while account synchronization is pending or uncertain. That includes an
older deactivation or reactivation whose answer never arrived: a newer command
then reports ``blocking_intent_ids``, and ``retry`` or ``reconcile`` on each one
reads Kratos and retires it. Confirm the
intent's expected revision still equals the subject's latest revision and
verify Kratos state before declaring convergence.

Reconciliation can complete an uncertain step while leaving the subject
uncertain because a later step remains pending, such as a session revocation
after a state change. Access stays denied until the listed pending step succeeds
and no unresolved work remains.

The shared policy evaluator checks every protected HTTP request and socket
handshake. When it cannot reach Postgres or Kratos the policy route answers 503
and Oathkeeper answers the client with 500, forwarding nothing. Each Socket.IO replica renews policy with fresh database sessions;
denies, role loss, deactivation, revision changes, and policy outages evict
existing sockets within 60 seconds, including idle sockets and when Redis
notifications are unavailable. This guarantee covers the reference Socket.IO
server only. Every long-lived upstream must run an equivalent bounded local
renewal on every replica, or its ingress must deny upgrades and streams. A
300-second JWT TTL alone does not satisfy the revocation bound.

The reference stack has these limits:

- Nothing retries remote work on its own; an operator runs ``retry`` or
  ``reconcile``.
- One ``GATEWAY_POLICY_TOKEN`` is accepted at a time, so rotating it causes a
  short outage.
- Private traffic is plain HTTP inside the Compose network. TLS to Postgres and
  Kratos is the deployment's job.
- The operator CLI writes its events to the operator job's stderr. Collect that
  stream if you need them after the job ends. The audit rows do not depend on it.
- Kratos admin access is all or nothing: anyone who reaches that API can change
  identities without a gateway audit row.
<!-- COPIER:PROFILE-ORY-END -->

## Prerequisites

Before deploying, ensure you have:

- Docker installed and configured
- Access to a container registry (Docker Hub, ECR, GCR, ACR)
- PostgreSQL database provisioned
- (Optional) Kubernetes cluster for k8s deployment
- Environment variables configured (see the :doc:`configuration` reference)

## Deployment Options

| Method | Best For | Complexity |
|--------|----------|------------|
| [Docker Compose](#docker-compose-deployment) | Single server, small teams | Low |
| [Kubernetes](#kubernetes-deployment) | Production, scaling, HA | Medium |
| [Manual](#manual-deployment) | Debugging, development VMs | Low |

---

## Docker Compose Deployment

### 1. Build the Container Image

```bash
# Build production image
docker build -t fastapi_template:latest .

# Tag for registry (replace with your registry)
docker tag fastapi_template:latest your-registry.com/fastapi_template:v1.0.0

# Push to registry
docker push your-registry.com/fastapi_template:v1.0.0
```

### 2. Create docker-compose.prod.yml

```yaml
version: '3.8'

services:
  api:
    image: your-registry.com/fastapi_template:v1.0.0
    ports:
      - "8000:8000"
    environment:
      - DATABASE_URL=${DATABASE_URL}
      - ENVIRONMENT=production
      - LOG_LEVEL=info
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
      - AUTH_PROVIDER_TYPE=${AUTH_PROVIDER_TYPE}
      - AUTH_PROVIDER_URL=${AUTH_PROVIDER_URL}
      - AUTH_PROVIDER_ISSUER=${AUTH_PROVIDER_ISSUER}
      - AUTH_PROVIDER_AUDIENCE
      - KEYCLOAK_CLIENT_ID
      - KEYCLOAK_CLIENT_SECRET
      - JWT_PUBLIC_KEY=${JWT_PUBLIC_KEY}
<!-- COPIER:PROFILE-INTEGRATION-END -->
      - CORS_ALLOWED_ORIGINS=${CORS_ALLOWED_ORIGINS}
<!-- COPIER:PROFILE-DEMO-BEGIN -->
      - STORAGE_PROVIDER=${STORAGE_PROVIDER}
<!-- COPIER:PROFILE-DEMO-END -->
    healthcheck:
      test: ["CMD", "curl", "-f", "http://localhost:8000/healthz"]
      interval: 30s
      timeout: 10s
      retries: 3
      start_period: 40s
    restart: unless-stopped
    deploy:
      resources:
        limits:
          cpus: '2'
          memory: 2G
        reservations:
          cpus: '0.5'
          memory: 512M
```

<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
Leave unused provider variables unset. Set `KEYCLOAK_CLIENT_ID` and
`KEYCLOAK_CLIENT_SECRET` together from deployment configuration when using
Keycloak.

<!-- COPIER:PROFILE-INTEGRATION-END -->
### 3. Deploy

```bash
# Create .env file with production values
cp dotenv.example .env.prod
# Edit .env.prod with your production values

# Deploy
docker compose -f docker-compose.prod.yml --env-file .env.prod up -d

# Check status
docker compose -f docker-compose.prod.yml ps

# View logs
docker compose -f docker-compose.prod.yml logs -f api
```

---

## Kubernetes Deployment

### 1. Build and Push Image

```bash
# Build image
docker build -t your-registry.com/fastapi_template:v1.0.0 .

# Push to registry
docker push your-registry.com/fastapi_template:v1.0.0
```

### 2. Create Kubernetes Secret

Create the namespace before its database Secret. For in-cluster PostgreSQL,
`ensure-db-secret.sh` creates `postgres-secret` once and leaves an existing
Secret unchanged, so rerunning it reuses the same credentials. For an external
database, create the namespace but skip `ensure-db-secret.sh` and the helper
below; use [the external-database block](#external-database) instead.

```bash
# Create namespace
kubectl create namespace fastapi_template

# Generate the in-cluster database Secret if it does not already exist
./scripts/ensure-db-secret.sh fastapi_template
```

An authorized operator can build the application Secret input without printing
or putting database credentials in command arguments. The helper below reads
and base64-decodes `POSTGRES_USER`, `POSTGRES_PASSWORD`, and `POSTGRES_DB` from
`postgres-secret` in the same namespace. It percent-encodes the user and
password, and uses the database name as is, because SQLAlchemy decodes only
the user and password. A database name containing `?` cannot be carried in the
URL, so the helper stops before it creates anything. It keeps
the other `.env.prod` entries, and replaces any existing `DATABASE_URL` entry
with exactly one resolved URL. Shell expressions in an env file are literal;
`kubectl` does not expand `$(...)` there. Keep shell tracing disabled and do
not commit the temporary file.

```bash
(
set -euo pipefail
set +x
umask 077
secret_env="$(mktemp)"
trap 'rm -f "$secret_env"' EXIT
python3 - fastapi_template .env.prod "$secret_env" <<'PY'
import base64
import json
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

namespace, source_path, output_path = sys.argv[1:]
secret = subprocess.run(
    ["kubectl", "get", "secret", "postgres-secret", "--namespace", namespace, "--output=json"],
    check=True,
    capture_output=True,
    text=True,
)
encoded = json.loads(secret.stdout)["data"]

def secret_text(name: str) -> str:
    return base64.b64decode(encoded[name], validate=True).decode("utf-8")

user = quote(secret_text("POSTGRES_USER"), safe="")
password = quote(secret_text("POSTGRES_PASSWORD"), safe="")
database = secret_text("POSTGRES_DB")
if "?" in database:
    sys.exit("POSTGRES_DB contains '?', which DATABASE_URL cannot carry in the database name.")
database_url = f"postgresql+psycopg://{user}:{password}@postgres:5432/{database}"
other_lines = [
    line
    for line in Path(source_path).read_text(encoding="utf-8").splitlines()
    if line.partition("=")[0].strip() != "DATABASE_URL"
]
Path(output_path).write_text(
    "\n".join([*other_lines, f"DATABASE_URL={database_url}", ""]), encoding="utf-8"
)
PY
kubectl create secret generic fastapi_template-secrets --from-env-file="$secret_env" \
  --namespace fastapi_template
)
```

The subshell stops at the first failure, so a failed helper never creates an
empty Secret, and it removes the plaintext file when it exits.

#### External database

Skip only `ensure-db-secret.sh` and the helper above. The namespace is still
required, so run `kubectl create namespace fastapi_template` first. Put the
provider's `DATABASE_URL` in `.env.prod`, then create the application Secret:

```bash
kubectl create secret generic fastapi_template-secrets \
  --from-env-file=.env.prod \
  --namespace fastapi_template
```

The application deployment and migration Job both load
`fastapi_template-secrets`, so they use the same `DATABASE_URL`. The optional
JWT Secret below remains separate.
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->

A second secret is needed only for local key validation, where the app checks
tokens against `JWT_PUBLIC_KEY`. Without that key the app starts without this
secret, so skip the command below. `AUTH_PROVIDER_AUDIENCE` requires the key for
every provider except Cognito.

If you do set the key, keep `JWT_PUBLIC_KEY` out of `.env.prod` for this step:
kubectl keeps the quotes and `\n` escapes in an env file literally, so the pod
would get an invalid PEM. Whichever command you used above, also create a second
secret from the multi-line PEM file. It is separate because kubectl rejects
`--from-file` together with `--from-env-file`; the deployment below loads both
secrets and marks this one optional.

```bash
kubectl create secret generic fastapi_template-jwt \
  --from-file=JWT_PUBLIC_KEY=jwt_public_key.pem \
  --namespace fastapi_template
```
<!-- COPIER:PROFILE-INTEGRATION-END -->

### 3. Create Deployment Manifest

Save as `k8s/deployment.yaml`:

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: fastapi_template
  namespace: fastapi_template
  labels:
    app: fastapi_template
spec:
  replicas: 3
  selector:
    matchLabels:
      app: fastapi_template
  template:
    metadata:
      labels:
        app: fastapi_template
      annotations:
        prometheus.io/scrape: "true"
        prometheus.io/port: "8000"
        prometheus.io/path: "/metrics"
    spec:
      containers:
        - name: api
          image: your-registry.com/fastapi_template:v1.0.0
          ports:
            - containerPort: 8000
          envFrom:
            - secretRef:
                name: fastapi_template-secrets
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
            - secretRef:
                name: fastapi_template-jwt
                optional: true
<!-- COPIER:PROFILE-INTEGRATION-END -->
          env:
            - name: ENVIRONMENT
              value: "production"
            - name: LOG_LEVEL
              value: "info"
          resources:
            requests:
              cpu: "500m"
              memory: "512Mi"
            limits:
              cpu: "2000m"
              memory: "2Gi"
          readinessProbe:
            httpGet:
              path: /health
              port: 8000
            initialDelaySeconds: 10
            periodSeconds: 10
          livenessProbe:
            httpGet:
              path: /healthz
              port: 8000
            initialDelaySeconds: 30
            periodSeconds: 30
          securityContext:
            runAsNonRoot: true
            readOnlyRootFilesystem: true
            allowPrivilegeEscalation: false
---
apiVersion: v1
kind: Service
metadata:
  name: fastapi_template
  namespace: fastapi_template
spec:
  selector:
    app: fastapi_template
  ports:
    - port: 80
      targetPort: 8000
  type: ClusterIP
---
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: fastapi_template
  namespace: fastapi_template
  annotations:
    kubernetes.io/ingress.class: nginx
    cert-manager.io/cluster-issuer: letsencrypt-prod
spec:
  tls:
    - hosts:
        - api.example.com
      secretName: fastapi_template-tls
  rules:
    - host: api.example.com
      http:
        paths:
          - path: /
            pathType: Prefix
            backend:
              service:
                name: fastapi_template
                port:
                  number: 80
```

### 4. Apply Manifests

```bash
# Apply database manifests (if using in-cluster postgres)
kubectl apply -f k8s/postgres-service.yaml -n fastapi_template
kubectl apply -f k8s/postgres-statefulset.yaml -n fastapi_template

# Wait for database to be ready
kubectl wait --for=condition=ready pod -l app=postgres -n fastapi_template --timeout=120s

# Run database migrations
kubectl run migrations --rm -it --restart=Never \
  --image=your-registry.com/fastapi_template:v1.0.0 \
  --namespace=fastapi_template \
  --env-from=secret/fastapi_template-secrets \
  -- alembic upgrade head

# Apply application manifests
kubectl apply -f k8s/deployment.yaml

# Check rollout status
kubectl rollout status deployment/fastapi_template -n fastapi_template

# Verify pods are running
kubectl get pods -n fastapi_template
```

### 5. Verify Deployment

```bash
# Check pod logs
kubectl logs -f deployment/fastapi_template -n fastapi_template

# Test health endpoint (via port-forward)
kubectl port-forward svc/fastapi_template 8000:80 -n fastapi_template
curl http://localhost:8000/health

# Check metrics
curl http://localhost:8000/metrics
```

---

## Manual Deployment

For debugging or non-containerized deployments.

### 1. Install Dependencies

```bash
# Install Python 3.14.x
# Install uv package manager

# Clone and setup
git clone <your-repo> fastapi_template
cd fastapi_template
uv sync --frozen
```

### 2. Configure Environment

```bash
cp dotenv.example .env
# Edit .env with production values
```

### 3. Run Database Migrations

```bash
uv run alembic upgrade head
```

### 4. Start Application

```bash
# Direct Uvicorn invocation. For nginx on this host, trust its loopback peer.
FORWARDED_ALLOW_IPS=127.0.0.1 uv run uvicorn fastapi_template.main:app \
  --host 0.0.0.0 \
  --port 8000 \
  --workers 4 \
  --access-log \
  --log-level info
```

Direct Uvicorn invocation uses Uvicorn's own `127.0.0.1,::1` allowlist when
`FORWARDED_ALLOW_IPS` is unset. The `scripts/start.sh` entrypoint instead
defaults this value to `10.42.0.0/16` for the K3s/K3d pod network and passes it
explicitly. That script default trusts every reachable pod in that range. In a
shared or production cluster, restrict network access to trusted ingress and
set `FORWARDED_ALLOW_IPS` to the actual proxy addresses or CIDRs. Configure
the edge proxy to remove or overwrite untrusted forwarded headers. Setting the
value to `*` trusts every peer to provide forwarded client addresses.

### 5. Configure Reverse Proxy (nginx)

```nginx
upstream fastapi_template {
    server 127.0.0.1:8000;
}

server {
    listen 443 ssl http2;
    server_name api.example.com;

    ssl_certificate /etc/letsencrypt/live/api.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/api.example.com/privkey.pem;

    location / {
        proxy_pass http://fastapi_template;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Request-ID $request_id;

        # Timeouts
        proxy_connect_timeout 60s;
        proxy_send_timeout 60s;
        proxy_read_timeout 60s;
    }

    # Health check endpoint (no auth)
    location /health {
        proxy_pass http://fastapi_template/health;
    }
}
```

---

## Database Migrations in Production

### CI/CD Pipeline Migration

Add this step to your CI/CD pipeline:

```text
# GitHub Actions example
- name: Run Database Migrations
  env:
    DATABASE_URL: {% raw %}${{ secrets.DATABASE_URL }}{% endraw %}
  run: |
    uv run alembic upgrade head
```

### Kubernetes Job for Migrations

```yaml
apiVersion: batch/v1
kind: Job
metadata:
  name: fastapi_template-migration
  namespace: fastapi_template
spec:
  template:
    spec:
      containers:
        - name: migration
          image: your-registry.com/fastapi_template:v1.0.0
          command: ["alembic", "upgrade", "head"]
          envFrom:
            - secretRef:
                name: fastapi_template-secrets
      restartPolicy: Never
  backoffLimit: 3
```

Apply with:
```bash
kubectl apply -f k8s/migration-job.yaml
kubectl wait --for=condition=complete job/fastapi_template-migration -n fastapi_template
```

---

## Health Check Configuration

The application exposes health endpoints:

| Endpoint | Purpose | Auth Required |
|----------|---------|---------------|
| `/health` | Readiness (DB connected) | No |
| `/healthz` | Basic liveness check (no DB) | No |
| `/metrics` | Prometheus metrics | No |

### Load Balancer Configuration

Configure your load balancer health check:

- **Path**: `/health`
- **Port**: 8000
- **Interval**: 30 seconds
- **Timeout**: 10 seconds
- **Healthy threshold**: 2
- **Unhealthy threshold**: 3

---

## TLS/SSL Configuration

### Option 1: Let's Encrypt with cert-manager (Kubernetes)

```yaml
# Install cert-manager
kubectl apply -f https://github.com/cert-manager/cert-manager/releases/download/v1.14.0/cert-manager.yaml

# Create ClusterIssuer
apiVersion: cert-manager.io/v1
kind: ClusterIssuer
metadata:
  name: letsencrypt-prod
spec:
  acme:
    server: https://acme-v02.api.letsencrypt.org/directory
    email: your-email@example.com
    privateKeySecretRef:
      name: letsencrypt-prod
    solvers:
      - http01:
          ingress:
            class: nginx
```

### Option 2: Manual Certificate

```bash
# Generate certificate (or use existing)
# Place in /etc/ssl/certs/

# Update nginx config to use certificates
ssl_certificate /etc/ssl/certs/api.example.com.crt;
ssl_certificate_key /etc/ssl/private/api.example.com.key;
```

---

## Rollback Procedure

### Kubernetes Rollback

```bash
# View rollout history
kubectl rollout history deployment/fastapi_template -n fastapi_template

# Rollback to previous version
kubectl rollout undo deployment/fastapi_template -n fastapi_template

# Rollback to specific revision
kubectl rollout undo deployment/fastapi_template --to-revision=2 -n fastapi_template
```

### Docker Compose Rollback

```bash
# Pull previous image version
docker pull your-registry.com/fastapi_template:v0.9.0

# Update docker-compose.prod.yml with previous version
# Redeploy
docker compose -f docker-compose.prod.yml up -d
```

### Database Rollback

```bash
# Check current migration
uv run alembic current

# Rollback one migration
uv run alembic downgrade -1

# Rollback to specific revision
uv run alembic downgrade <revision_id>
```

**Warning**: Database rollbacks may cause data loss. Always backup before rolling back migrations.

---

## Monitoring & Logging

### Prometheus Metrics

The application exposes metrics at `/metrics` when `ENABLE_METRICS=true` (the
default).

<!-- COPIER:PROFILE-DEMO-BEGIN -->
Demo business metrics:

- `users_created_total` - Users created
- `organizations_created_total` - Organizations created
- `memberships_created_total` - Memberships created
- `active_memberships_gauge` - Current active memberships
- `document_upload_size_bytes` - Uploaded document sizes, in bytes
- `database_query_duration_seconds` - Database query latency, in seconds
- `cache_hits_total` - Cache hits
- `cache_misses_total` - Cache misses
- `cache_errors_total` - Cache backend and serialization errors
- `cache_operation_duration_seconds` - Cache operation latency, in seconds

The `cache_*` series have samples only after your own code calls the cache
helpers.

<!-- COPIER:PROFILE-STANDALONE-BEGIN -->
In shared mode, `users_created_total`, `organizations_created_total`,
`memberships_created_total` and `active_memberships_gauge` have no samples,
because shared mode refuses the writes that record them.

<!-- COPIER:PROFILE-STANDALONE-END -->
<!-- COPIER:PROFILE-DEMO-END -->
HTTP request latency requires optional OpenTelemetry instrumentation; it is
not registered by the default application metrics.

### Log Aggregation

Logs are output in JSON format (ECS-compatible) when `ENVIRONMENT=production`:

```json
{
  "@timestamp": "2024-01-15T10:30:00.000Z",
  "log.level": "info",
  "message": "Request completed",
  "request_id": "abc-123",
  "user_id": "user-456",
  "org_id": "org-789",
  "http.request.method": "GET",
  "http.response.status_code": 200
}
```

Configure log forwarding to your preferred platform (ELK, Datadog, CloudWatch).

---

## Troubleshooting

### Application Won't Start

```bash
# Check configuration validation errors
docker logs fastapi_template

# Common issues:
# - DATABASE_URL not set or invalid
# COPIER:PROFILE-INTEGRATION-BEGIN
# - AUTH_PROVIDER_URL required when AUTH_PROVIDER_TYPE != none
# COPIER:PROFILE-INTEGRATION-END
# COPIER:PROFILE-DEMO-BEGIN
# - STORAGE_* variables required for cloud storage providers
# COPIER:PROFILE-DEMO-END
```

### Database Connection Failures

```bash
# Test database connectivity
docker exec fastapi_template python -c "
from fastapi_template.core.config import settings
print(f'Connecting to: {settings.database_url.split(\"@\")[-1]}')
"
# COPIER:PROFILE-DEMO-BEGIN

# Check database query latency via metrics
curl http://localhost:8000/metrics | grep database_query_duration_seconds
# COPIER:PROFILE-DEMO-END
```

<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
### Authentication Errors

```bash
# Verify JWT configuration
# Check AUTH_PROVIDER_ISSUER matches token issuer
# Verify JWT_PUBLIC_KEY is correctly formatted (PEM)

# Test token validation manually
curl -H "Authorization: Bearer <token>" http://localhost:8000/api/v1/users/me
```

---

<!-- COPIER:PROFILE-INTEGRATION-END -->
## Next Steps

After deployment:

1. [ ] Run [Production Checklist](./PRODUCTION_CHECKLIST.md)
2. [ ] Configure [Alerting Rules](./alerting_rules.md)
3. [ ] Import [Grafana Dashboard](../k8s/grafana-dashboard.json)
4. [ ] Set up log aggregation
5. [ ] Configure backup schedule

---

**Last Updated**: 2026-01-15
**Maintainer**: fastapi_template team
