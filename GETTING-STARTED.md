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
and `realtime/` if present. Commit or back up your work first. For the published
snapshot workflow, follow [Updating from Template](#updating-from-template).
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
legacy public demo projects, select `standalone`. Choose `ory` if the provider
was Ory, or `external` or `ory` if the project otherwise used authentication or
tenant isolation. Create a separate minimal project. If the compatible profile
is unknown, stop and restore the original answers or migrate into a separate
project.

Warning: Selecting standalone for a legacy public demo project can delete
template-managed files and directories such as `core/auth.py`, `api/users.py`
and `realtime/` if present. Commit or back up your work first. Review the
template before using `--trust`.

The published `copier` ref is replaced with an untagged snapshot. The previous
template commit in `.copier-answers.yml` can disappear, and Copier can reject a
downgrade before it prints the template's warning. Renaming or repinning the
same commit does not fix version ordering. Stop the in-place update if its old
revision is unavailable or Copier rejects the downgrade. Start from the
intended clean project branch with `.copier-answers.yml` and all relevant files
committed, and keep a backup. Set `template_url` below to the source recorded in
your answers file; this example uses the published FastAPI template. A recorded
`gh:OWNER/REPO` or `gl:OWNER/REPO` can be pasted as is: plain Git cannot resolve
those Copier shorthands, so the block expands them to the GitHub or GitLab URL.

Capture the project commit and published template commit once. Fetch the exact
published commit into a scratch directory, confirm it has the `profile`
question, and inspect that exact source before running trusted template code.
The fetch check stops if the published branch moved between lookup and review.
The saved project commit is separate from the template revision.

```bash
set -euo pipefail
repo="$(git rev-parse --show-toplevel)"
prefix="$(git rev-parse --show-prefix)"
status="$(git -C "$repo" status --porcelain --untracked-files=all)"
test -z "$status"
project_head="$(git -C "$repo" rev-parse --verify HEAD)"
template_url="https://github.com/mattwwarren/fastapi-template.git"
case "$template_url" in
  gh:*) template_url="${template_url#gh:}"; template_url="https://github.com/${template_url%.git}.git" ;;
  gl:*) template_url="${template_url#gl:}"; template_url="https://gitlab.com/${template_url%.git}.git" ;;
esac
template_sha="$(git ls-remote --exit-code "$template_url" refs/heads/copier | awk 'NR == 1 {print $1}')"
if [[ ! "$template_sha" =~ ^[0-9a-f]{40,64}$ ]]; then
  printf '%s\n' 'Stop: could not capture one published template commit.' >&2
  exit 1
fi
preview="$(mktemp -d)"
mkdir "$preview/current" "$preview/candidate" "$preview/template-source"
printf '%s\n' "$project_head" > "$preview/project-head"
printf '%s\n' "$template_sha" > "$preview/template-sha"
git init --quiet "$preview/template-source"
git -C "$preview/template-source" remote add origin "$template_url"
git -C "$preview/template-source" fetch --quiet --depth=1 origin refs/heads/copier
fetched_sha="$(git -C "$preview/template-source" rev-parse FETCH_HEAD)"
if [ "$fetched_sha" != "$template_sha" ]; then
  printf '%s\n' 'Stop: published template changed during review. Start a new preview.' >&2
  exit 1
fi
git -C "$preview/template-source" checkout --quiet --detach "$template_sha"
template_config="$preview/template-source/copier"
template_config+=".yaml"
if ! grep -q '^profile:' "$template_config"; then
  printf '%s\n' 'Stop: this template revision has no profile question.' >&2
  exit 1
fi
tree="$project_head"
if [ -n "$prefix" ]; then
  tree="$project_head:${prefix%/}"
fi
git -C "$repo" archive "$tree" | tar -x -C "$preview/current"
cp "$preview/current/.copier-answers.yml" "$preview/candidate/.copier-answers.yml"
printf 'Preview: %s\nTemplate revision: %s\n' "$preview" "$template_sha"
```

Inspect the complete source at `$preview/template-source` and review it before
using `--trust`. If the source is acceptable, regenerate only the candidate.
This example selects `standalone` for a legacy public demo; use the recorded or
compatible profile for other projects. Never force regeneration in the working
project. Keep the same shell session so `preview` remains set, or set it to the
printed preview path before continuing.

```bash
set -euo pipefail
template_sha="$(cat "$preview/template-sha")"
copier recopy --trust --skip-tasks --force --vcs-ref "$template_sha" \
  --data profile=standalone "$preview/candidate"
```

Open `$preview/candidate/.copier-answers.yml` and verify `_src_path` is the
expected source, `project_slug` matches the project, and `profile` is the
compatible choice. Set `candidate_commit` to its `_commit` value and resolve it
with `git -C "$preview/template-source" rev-parse "${candidate_commit}^{commit}"`.
Copier may store an abbreviated commit, but it must resolve to the full SHA in
`$preview/template-sha`. Stop if validation fails, the selected profile differs,
or the exact revision became unavailable.
Review the candidate again, then compare it with the captured project tree. A
missing path is only a removal candidate because it may be project-owned.

```bash
set -euo pipefail
set +e
git diff --no-index --no-renames --name-status "$preview/current" "$preview/candidate"
all_status=$?
git diff --no-index --no-renames --name-status --diff-filter=D \
  "$preview/current" "$preview/candidate"
deletions_status=$?
set -e
if [ "$all_status" -gt 1 ] || [ "$deletions_status" -gt 1 ]; then
  printf '%s\n' 'Stop: comparison failed; regenerate the preview.' >&2
  exit 1
fi
```

Exit 1 from either diff means files differ; exit 0 means no differences. Any
larger exit code is an error. Keep the exact candidate and saved project HEAD
until review and adoption finish.

Immediately before the first edit in the original project, run this check from
that project directory. It fails closed if HEAD changed, the tree became dirty,
or the saved baseline is missing. This separate check lets you reject a stale
comparison after either a clean intervening commit or an uncommitted edit.

```bash
set -euo pipefail
reviewed_head="$(cat "$preview/project-head")"
current_head="$(git rev-parse --verify HEAD)"
status="$(git status --porcelain --untracked-files=all)"
if [ -z "$reviewed_head" ] || [ "$current_head" != "$reviewed_head" ] || [ -n "$status" ]; then
  printf '%s\n' 'Stop. The project changed since preview. Regenerate and review the comparison before adoption.' >&2
  exit 1
fi
```

A failed check invalidates the comparison and deletion list. Preserve
intervening work, return to the intended clean branch, create a fresh preview
from its current commit, and repeat source review, candidate validation, and
comparison. Do not refresh only the saved SHA or apply an earlier deletion
list. After the check succeeds, selectively port reviewed changes from that
candidate. Preserve custom files and secrets, review each removal, adopt the
candidate answers only with the matching template changes, and run setup and
verification before committing. Do not rerender from a moving ref during
adoption.

For a trusted, versioned source with reachable history and an ordered target,
an in-place update can be previewed in a disposable project copy and applied
with the same pinned tag or commit. Keep the published moving `copier` ref out
of this path:

```bash
target="v2.0.0"
profile="standalone" # the recorded profile, or a compatible one
(
  set -euo pipefail
  prefix="$(git rev-parse --show-prefix)"
  preview="$(mktemp -d)"
  git clone --quiet "$(git rev-parse --show-toplevel)" "$preview"
  cd "$preview/$prefix"
  copier update --trust --skip-tasks --defaults --vcs-ref "$target" --data "profile=$profile"
  git status --short
  git diff --name-only --diff-filter=D --relative
  printf 'Review the disposable copy: %s\n' "$preview"
)
```

The last list names the files the update deletes. After reviewing the copy with
`git diff`, apply the same target and profile from the original project:

```bash
copier update --trust --defaults --vcs-ref "$target" --data "profile=$profile"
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
