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
<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-ORY-BEGIN -->
Block public access to `/_admin` and keep the Ory and Oathkeeper endpoints on
private networks.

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
`./scripts/prepare-kratos.sh` without `--reference`.

The script stops unless these five variables are set in its environment:

- `POSTGRES_USER` and `POSTGRES_PASSWORD`: only RFC 3986 unreserved characters
  (letters, digits, `.`, `_`, `~`, `-`).
- `SECRETS_COOKIE`: at least 32 characters.
- `SECRETS_CIPHER`: exactly 32 characters.
- `OATHKEEPER_JWKS`: a JSON object whose `keys` list holds at least one private
  signing key (a key with a `d` member).

It checks these values and does not write them into the prepared files. Output
goes to `build/kratos/`, or to `KRATOS_CONFIG_DIR` when set (an absolute path,
or one starting with `./` or `../`).

Edit these keys first:

- In `k8s/kratos-config.yaml`, set `data.kratos.yaml.serve.public.base_url` to
  the public Kratos HTTPS origin and `data.kratos.yaml.serve.admin.base_url` to
  the private admin service. For example:
  `https://identity.example.org/` and `https://kratos-admin.auth.svc:9444`.
- In `k8s/oathkeeper-config.yaml`, set
  `data.config.yaml.authenticators.cookie_session.config.check_session_url`
  to the private Kratos service, retaining `/sessions/whoami`, such as
  `http://identity.auth.svc:8443/sessions/whoami`. Set
  `data.config.yaml.authorizers.remote_json.config.remote` to the private app
  service and retain `/_admin/internal/check-org-membership`, such as
  `http://api.apps.svc:8080/_admin/internal/check-org-membership`.
- In `k8s/oathkeeper-rules.yaml`, set `data.access-rules.yaml[].upstream.url`
  on every public and protected rule to the private app origin, such as
  `http://api.apps.svc:8080`. The administrative deny rule has no upstream.
- In `k8s/kratos-config.yaml`, set the registration hook at
  `data.kratos.yaml.selfservice.flows.registration.after.password.hooks` to
  `POST` `/_admin/webhooks/kratos/registration` on the private app service,
  such as `https://api.apps.svc:8443/_admin/webhooks/kratos/registration`.
- In `k8s/kratos-config.yaml`, set
  `data.kratos.yaml.courier.smtp.connection_uri`, replacing the Mailpit URI, to
  a credential-free SMTP relay URI that uses
  TLS, for example `smtp://smtp.auth.svc:587` for STARTTLS or
  `smtps://smtp.auth.svc:465` for implicit TLS. Keep relay credentials in the
  runtime secret input; do not disable STARTTLS outside the local Mailpit URI.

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
`default_browser_return_url`. Run preparation again and roll out the updated
Kratos ConfigMap.

The isolated Compose reference stack reads the same `k8s/` ConfigMaps as your
deployment. After you edit them in place, `--reference` and
`./scripts/test-kratos.sh` fail by design, and preparing without the flag would
start local Compose against your deployed addresses. Keep deployment edits on a
separate branch or copy, do not start `compose.kratos.yaml` from edited
ConfigMaps, and never point `scripts/test-kratos.sh` at deployed services.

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
<!-- COPIER:PROFILE-ORY-END -->

## Prerequisites

Before deploying, ensure you have:

- Docker installed and configured
- Access to a container registry (Docker Hub, ECR, GCR, ACR)
- PostgreSQL database provisioned
- (Optional) Kubernetes cluster for k8s deployment
- Environment variables configured (see [Configuration Guide](../CONFIGURATION-GUIDE.md))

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

```yaml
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
