# Getting Started with Your FastAPI Project

Set up and run your FastAPI microservice locally or with DevSpace.

## Prerequisites

Install these tools before starting:

```bash
# Copier - template engine
pip install copier
# or
uv tool install copier

# uv - Python package manager (recommended)
curl -LsSf https://astral.sh/uv/install.sh | sh

# Optional: DevSpace for Kubernetes development
curl -s https://raw.githubusercontent.com/loft-sh/devspace/main/install.sh | bash
```

<!-- COPIER:MAINTAINER-BEGIN -->
## Generate a New Project

### Create a New Project

Review the template source before using `--trust`; it allows Copier to execute
task code from the template. Without `--data project_name=...`, Copier prompts
for the human-readable project name and derives `project_slug` from it.

```bash
# From GitHub (recommended)
copier copy gh:mattwwarren/fastapi-template --vcs-ref copier --trust my-new-service

# Or with explicit options
copier copy gh:mattwwarren/fastapi-template --vcs-ref copier --trust my-new-service \
  --data project_name="My API Service" \
  --data profile=ory
```

The `copier` branch is published automatically after application CI and template
validation pass for a `main` commit that is still current at publication time.
Maintainers can recover a failed or superseded publication by dispatching
**Publish Copier Template** from `main`; the same checks still apply.

### Configuration Options

| Option | Type | Default | Description |
|----------|------|---------|-------------|
| `project_name` | string | required | Project name (e.g., "User Auth Service") |
| `project_slug` | string | auto | Python package name (lowercase with underscores) |
| `description` | string | "A FastAPI microservice" | Brief project description |
| `profile` | choice | standalone | `minimal`, `standalone`, `external` or `ory` |
| `cors_origins` | string | `http://localhost:5173` | Comma-separated browser origins allowed by FastAPI |

Profiles:

- `minimal`: FastAPI and PostgreSQL essentials; no demo data or authentication.
- `standalone`: demo APIs with one shared workspace and no sign-in.
- `external`: demo APIs and realtime with an external identity provider.
- `ory`: `external` plus bundled Ory infrastructure and admin endpoints.

A profile cannot be changed by `copier update`. A project generated before
profiles existed must pass one explicitly: `ory` if its provider was Ory,
`external` or `ory` if it otherwise used
authentication or tenant isolation, otherwise `standalone`.

Warning: Selecting standalone for a legacy public demo project can delete
template-managed files and directories such as `core/auth.py`, `api/users.py`
and `realtime/` if present. Commit or back up your work first. Preview the
deletions first. With everything committed, run these commands in the project
directory to update a throwaway clone:

```bash
preview="$(mktemp -d)"
prefix="$(git rev-parse --show-prefix)"
git clone --quiet "$(git rev-parse --show-toplevel)" "$preview"
cd "$preview/$prefix"
copier update --trust --skip-tasks --defaults --vcs-ref copier --data profile=standalone
git diff --name-only --diff-filter=D --relative
```

The last command lists the files the update deletes. After reviewing them, delete
the clone, return to your project and apply the update with
`copier update --trust --defaults --vcs-ref copier --data profile=standalone`.
<!-- COPIER:MAINTAINER-END -->

## Quick Start

For local React development, FastAPI allows `http://localhost:5173` by
default. Set the Copier `cors_origins` answer during generation, or update
`CORS_ALLOWED_ORIGINS` in `.env` for an existing project. Use a comma-separated
list for multiple origins.
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
Socket.IO inherits this list unless `SOCKETIO_CORS_ORIGINS` is set.
<!-- COPIER:PROFILE-INTEGRATION-END -->
See the [stack contract](https://github.com/mattwwarren/fastapi-template/blob/main/ARCHITECTURE.md#stack-contract)
for shared ports, OpenAPI generation order, and realtime event behavior.

<!-- COPIER:PROFILE-ORY-BEGIN -->
For existing Ory projects, changing this value updates FastAPI and the
Socket.IO fallback, not the Kratos browser allowlist. Update Kratos origins and
return URLs in `k8s/kratos-config.yaml` separately.
<!-- COPIER:PROFILE-ORY-END -->

### Initial Setup

<!-- COPIER:PROFILE-STANDALONE-BEGIN -->
Every caller of the standalone profile acts as the same MEMBER in one shared
workspace (`PUBLIC_SINGLE_TENANT=true`, `ENFORCE_TENANT_ISOLATION=false`). Use
it for local or standalone deployments only, behind an access-controlled
network edge; it is not suitable for multi-user deployments. Startup creates
the reserved shared user, workspace and membership after migrations and reuses
their stable database IDs on restart.

Public mode is active wherever the rendered `.env` file is loaded, such as a
local `uv run` or pytest from the project root. Container, DevSpace and
Kubernetes deployments do not read `.env`; set `PUBLIC_SINGLE_TENANT=true` and
`ENFORCE_TENANT_ISOLATION=false` as environment variables there.

Callers can read the workspace and upload documents. Organization creation and
document deletion are denied. Example without credentials:

```bash
curl -F 'file=@notes.txt' http://localhost:8000/documents
curl http://localhost:8000/documents/DOCUMENT_ID
```

Set `PUBLIC_SINGLE_TENANT=false` to opt out. Leave provider auth and gateway
trust settings unset for shared mode. The shared actor does not satisfy
dependencies that require an authenticated principal. The shared user and
workspace rows remain in the database after opting out.
<!-- COPIER:PROFILE-STANDALONE-END -->
<!-- COPIER:PROFILE-MINIMAL-BEGIN -->
This project has no authentication or tenant isolation. Protect exposed
endpoints at the network edge.
<!-- COPIER:PROFILE-MINIMAL-END -->
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
Tenant isolation is enabled with no anonymous fallback. Configure the
authentication middleware and provider trust before deployment.
<!-- COPIER:PROFILE-INTEGRATION-END -->

For a standalone project outside an existing Git repository, initialize Git and install hooks from your project root:

```bash
# 1. Configure environment if the setup task did not create it
if [ ! -f .env ]; then cp dotenv.example .env; fi
# Edit .env and set DATABASE_URL

# 2. Install dependencies (if not done automatically)
uv sync

# 3. Initialize Git (standalone projects only)
git init

# 4. Install pre-commit hooks (standalone projects only, if not done automatically)
pre-commit install

# 5. Start development server
uv run fastapi dev fastapi_template/main.py
```

### GitHub Actions for Projects in a Monorepo

GitHub loads workflows only from the repository-root `.github/workflows/`.
For nested `api/` generation, `api/.github/workflows/ci.yml` stays as a
reference but does not run. Setup prints filters for a root workflow and never
edits the parent repository.

If setup tasks did not run, add filters like these to a root workflow:

```yaml
"on":
  push:
    branches: [main]
    paths: ["api/**"]
  pull_request:
    branches: [main]
    paths: ["api/**"]
```

Use a dedicated root workflow if unrelated checks must still run: path filters
skip the whole workflow. Keep or add jobs there. Set job-level
`defaults.run.working-directory: api` for service commands; update action
inputs such as cache and artifact paths separately because this setting only
applies to shell `run` steps.

## Development Workflow

### Option A: Local Development (No Kubernetes)

```bash
# Start PostgreSQL (via Docker)
docker run -d --name postgres \
  -e POSTGRES_PASSWORD=postgres \
  -p 5432:5432 \
  postgres:16

# Create database
docker exec postgres createdb fastapi_template

# Run migrations
uv run alembic upgrade head

# Start server
uv run fastapi dev fastapi_template/main.py

# Visit http://localhost:8000/docs
```

### Option B: DevSpace Development (Kubernetes)

```bash
# Start local k3d cluster (if not running)
./scripts/k3d-up.sh

# Start development environment
devspace dev

# In another terminal, create database
kubectl exec -it postgres -- createdb fastapi_template

# Run migrations
devspace run alembic-upgrade
```

DevSpace builds Dockerfile target `dev` with locked development dependencies,
including Ruff. Final target `runtime` keeps `UV_NO_DEV=1` and omits them.
Rebuild after Dockerfile or dependency changes with `devspace build`, then restart `devspace dev`; parent workspaces supplying this image must select target `dev`.

The DevSpace revision command takes one positional message; `--` is optional. Locally use `uv run`:

```bash
devspace run alembic-revision -- "add <model>"
uv run alembic revision --autogenerate -m "add <model>"
```

Formatting stays opt-in: Ruff `extend-exclude` omits migrations from global lint/format discovery, and existing revisions have generated historical formatting.
Downstream projects can remove `alembic/versions/*` from exclusions and add this hook to `alembic.ini`:

```ini
[post_write_hooks]
hooks = ruff
ruff.type = module
ruff.module = ruff
ruff.options = format REVISION_SCRIPT_FILENAME
```

The template leaves the hook disabled to avoid pulling old revisions into lint/format work. Check new files with
`uv run ruff format --check alembic/versions/<new-revision>.py` because directory discovery excludes them.

### Running Tests

```bash
# Run all tests (uses pytest-docker for PostgreSQL)
uv run pytest

# Run with coverage
uv run pytest --cov=fastapi_template --cov-report=term-missing

# Run specific test file
uv run pytest fastapi_template/tests/integration/test_health.py --no-cov
```

### Code Quality

```bash
# Linting
uv run ruff check .
uv run ruff check . --fix  # Auto-fix issues

# Formatting
uv run ruff format .

# Type checking
uv run mypy .

# All checks (via pre-commit)
pre-commit run --all-files
```

## Updating from Template

Existing profiles cannot be changed in place. Keep the recorded profile when
updating a project that already has one. A project generated before profiles
existed has no recorded profile; choose a compatible profile explicitly. For
legacy public demo projects, select `standalone`.

Warning: Selecting standalone for a legacy public demo project can delete
template-managed files and directories such as `core/auth.py`, `api/users.py`
and `realtime/` if present. Commit or back up your work first. Preview the
deletions first. With everything committed, run these commands in the project
directory to update a throwaway clone:

```bash
preview="$(mktemp -d)"
prefix="$(git rev-parse --show-prefix)"
git clone --quiet "$(git rev-parse --show-toplevel)" "$preview"
cd "$preview/$prefix"
copier update --trust --skip-tasks --defaults --vcs-ref copier --data profile=standalone
git diff --name-only --diff-filter=D --relative
```

The last command lists the files the update deletes. After reviewing them, delete
the clone, return to your project and apply the update with
`copier update --trust --defaults --vcs-ref copier --data profile=standalone`.

When the template receives improvements, update your project:

```bash
cd my-new-service

# Apply updates (interactive merge)
copier update --trust --vcs-ref copier

# Review and resolve any conflicts
git diff
git add -A && git commit -m "chore: update from template"
```

## Project Structure

This tree uses profile-specific entries. In nested generation,
`.github/workflows/ci.yml` is not discovered by GitHub; use the filters above.

```
my-new-service/
├── fastapi_template/         # Python package and tests
│   ├── api/                  # API endpoints
│   │   ├── health.py         # Health check endpoint
<!-- COPIER:PROFILE-DEMO-BEGIN -->
│   │   ├── documents.py      # Document endpoints
│   │   ├── organizations.py  # Organization endpoints
│   │   ├── memberships.py    # Membership endpoints
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
│   │   ├── users.py          # User endpoints
│   │   ├── realtime_schemas.py # Socket.IO event schemas
<!-- COPIER:PROFILE-INTEGRATION-END -->
│   │   └── routes.py         # Router aggregation
│   ├── core/                 # Core utilities
│   │   ├── config.py         # Settings via pydantic-settings
<!-- COPIER:PROFILE-DEMO-BEGIN -->
│   │   ├── permissions.py    # Demo route authorization
│   │   ├── storage_providers.py # Document storage backends
│   │   ├── tenants.py        # Tenant context
<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
│   │   ├── auth.py           # Authentication
│   │   ├── http_client.py    # Provider HTTP client
<!-- COPIER:PROFILE-INTEGRATION-END -->
│   │   └── middleware.py     # Request middleware
│   ├── db/                   # Database
│   │   ├── session.py        # Async session management
│   │   └── base.py           # SQLAlchemy base
│   ├── models/               # SQLModel models and schemas
<!-- COPIER:PROFILE-DEMO-BEGIN -->
│   ├── services/             # Demo business logic, including user_service.py
<!-- COPIER:PROFILE-DEMO-END -->
│   └── main.py               # FastAPI application
├── alembic/                  # Database migrations
├── tests/                    # Test suite
├── k8s/                      # Kubernetes manifests
├── .github/workflows/        # CI/CD (standalone projects)
├── devspace.yaml             # DevSpace configuration
├── pyproject.toml            # Python dependencies
└── Dockerfile                # Production container
```

## Key Patterns

<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
### Service Layer

Business logic lives in `services/`, not in API endpoints:

```python
# services/user_service.py
class UserService:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def create_user(self, data: UserCreate) -> User:
        # Business logic here
        ...

# api/users.py
@router.post("/users")
async def create_user(
    data: UserCreate,
    session: AsyncSession = Depends(get_session),
):
    service = UserService(session)
    return await service.create_user(data)
```
<!-- COPIER:PROFILE-INTEGRATION-END -->

### Configuration

Settings are loaded from environment variables via pydantic-settings:

```python
# core/config.py
class Settings(BaseSettings):
    database_url: str = Field(alias="DATABASE_URL")
    environment: str = "local"

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

settings = Settings()
```

### Database Sessions

Use the async session dependency:

```python
from fastapi_template.db.session import get_session

@router.get("/items")
async def list_items(session: AsyncSession = Depends(get_session)):
    result = await session.execute(select(Item))
    return result.scalars().all()
```

## Troubleshooting

### "Database does not exist"

```bash
# Local Docker
docker exec postgres createdb fastapi_template

# DevSpace/Kubernetes
kubectl exec -it postgres -- createdb fastapi_template
```

### "Alembic migration failed"

```bash
# Check current migration state
uv run alembic current

# If needed, stamp to a known state
uv run alembic stamp head

# Then run migrations
uv run alembic upgrade head
```

### "Pre-commit hooks failing"

```bash
# Update hooks
pre-commit autoupdate

# Run manually to see errors
pre-commit run --all-files
```

## Next Steps

- Review [CONFIGURATION-GUIDE.md](CONFIGURATION-GUIDE.md) for advanced configuration
<!-- COPIER:PROFILE-DEMO-BEGIN -->
- Check [docs/TENANT_ISOLATION.md](docs/TENANT_ISOLATION.md) if using multi-tenant mode
<!-- COPIER:PROFILE-DEMO-END -->
- See [TESTING_GUIDE.md](TESTING_GUIDE.md) for testing best practices

## License

This is free and unencumbered software released into the public domain.
