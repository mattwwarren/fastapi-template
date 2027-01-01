# FastAPI Template Testing Guide

Complete testing workflow for verifying generated template instances are production-ready.

---

## Reproduce a fresh copy locally

Use a clean temporary root outside the template checkout. Do not copy the checkout's `.venv`, `uv.lock`, `node_modules`, or Git metadata into the Copier source. The source must have a local committed ref because `copier copy --vcs-ref` reads Git history. Do not add a remote to the generated project.

```bash
set -euo pipefail

uv run pytest tests/test_tasks.py -o addopts=
./scripts/templatize.sh .templatized
pipx install copier

RUN_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/template-validation.XXXXXX")"
TEMPLATE_PATH="$RUN_ROOT/copier-template"
PROJECT_DIR="$(mktemp -d "$RUN_ROOT/test-project.XXXXXX")"
UV_CACHE_DIR="$RUN_ROOT/uv-cache"
mkdir -p "$TEMPLATE_PATH" "$UV_CACHE_DIR"
cp -a .templatized/. "$TEMPLATE_PATH/"

git -C "$TEMPLATE_PATH" init -q --initial-branch=copier
git -C "$TEMPLATE_PATH" config user.name "Copier validation"
git -C "$TEMPLATE_PATH" config user.email "copier-validation@example.invalid"
git -C "$TEMPLATE_PATH" add -A
git -C "$TEMPLATE_PATH" rm --cached --quiet -- QUICKSTART.md
git -C "$TEMPLATE_PATH" commit -q -m "Create previous Copier template revision"
git -C "$TEMPLATE_PATH" tag v1.0.0
git -C "$TEMPLATE_PATH" add -- QUICKSTART.md
git -C "$TEMPLATE_PATH" commit -q -m "Add QUICKSTART.md to current Copier template revision"

unset VIRTUAL_ENV UV_PROJECT_ENVIRONMENT
export UV_CACHE_DIR
copier copy "$TEMPLATE_PATH" "$PROJECT_DIR" \
  --vcs-ref v1.0.0 --defaults --trust \
  --data project_name="Test Project"

cd "$PROJECT_DIR"
test -f .env
test -f uv.lock
test -x .venv/bin/python
test -f test_project/main.py
test ! -e .git
NODE_MODULES_DIR="$(find . -type d -name node_modules -print -quit)"
test -z "$NODE_MODULES_DIR"

git init -q
git config user.name "Copier validation"
git config user.email "copier-validation@example.invalid"
git add -A
git ls-files --error-unmatch test_project/main.py
git commit -q -m "Commit untouched generated project"
test -z "$(git remote)"
copier update --defaults --trust --vcs-ref HEAD
test -f QUICKSTART.md
test -z "$(git remote)"
uv sync --locked --dev
```

For every other row, use a new empty project directory, select `--vcs-ref HEAD`, and add the row's profile argument to `copier copy` (`minimal`, `external` for `auth-auth0`, `ory` for `auth-ory`):

```bash
--data profile=ory
```

Use an empty generated directory and isolated `UV_CACHE_DIR` for each copy. Keep `VIRTUAL_ENV` and `UV_PROJECT_ENVIRONMENT` unset from `copier copy` through the generated project's checks. The normal Copier tasks must run; do not use `--skip-tasks`.

---

## Comprehensive Testing Workflow

### Phase 1: Project Generation

Use the fresh-copy sequence above to templatize the candidate, create a local committed Copier source, and copy into an empty temporary directory with trusted tasks enabled. It never supplies a remote to the generated project.

The CI matrix has one row per profile: `default` (standalone), `minimal`, `auth-auth0` (external) and `auth-ory` (ory). The default row copies the previous local ref and updates to the candidate; the others copy the candidate directly. Every row runs the full gates, image build, migrations and a read-only boot. `tests/test_profiles.py` checks the rendered contract of each profile and needs `TEMPLATE_PATH` set to the committed templatized source.

### Phase 2: Environment Setup

Run from the generated project root after the fresh-copy sequence.

```bash
# Install dependencies via uv
uv sync --locked --dev

# Verify uv installation
uv --version
```

**Expected output:**
- ✅ Dependencies installed to `.venv`
- ✅ No errors or warnings about conflicting dependencies

**If installation fails:**
- Check `pyproject.toml` for syntax errors
- Verify Python 3.11+ is available: `python --version`
- Use a fresh temporary project directory and an isolated UV_CACHE_DIR for a clean install.

---

### Phase 3: Linting (Ruff)

```bash
# Run ruff check with statistics
uv run ruff check . --statistics

# Or just verify pass/fail
uv run ruff check .
```

**Expected output:**
```
All checks passed! ✅
```

**If violations found:**
- See [RUFF-GUIDE.md](RUFF-GUIDE.md) for violations and fixes
- Common violations:
  - **E501**: Line too long → Wrap at 88 characters
  - **I001**: Unsorted imports → Reorganize import groups
  - **ANN001**: Missing type annotation → Add type hints
  - **PLR0911**: Too many returns → Extract helper functions

**Suppress output by rule (for review):**
```bash
# Count violations by rule
uv run ruff check . --select E501 --statistics

# Check specific file
uv run ruff check test_project/api/users.py
```

---

### Phase 4: Type Checking (MyPy)

```bash
uv run mypy .
```

The generated hook and direct CI check both run mypy without lenient flags. Fix errors in the template source and regenerate the project.

### Phase 5: Generated project gates

Run these from the generated project root. The workflow first installs from the generated lock, then checks that the rendered CI unit and integration commands target `test_project`, that mypy targets the rendered package, and that coverage combines both artifacts at 90%. It also checks DevSpace's API probes target `/health` and `/healthz` on port 8000.

The unit and integration suites use `pytest-docker`; local runs need a working Docker Engine and Docker Compose.

The fresh base install runs the unit suite:

```bash
uv run pytest test_project/tests/unit/ \
  -v --tb=short -o "addopts=" \
  --cov=test_project --cov-report=term-missing
mv .coverage unit.covdata
```

Then install the integration extra from the same lock and run the integration suite in a separate process:

```bash
uv sync --locked --dev --extra otel
uv run --locked --extra otel pytest test_project/tests/ \
  --collect-only -v -o "addopts="
uv run --locked --extra otel pytest test_project/tests/integration/ \
  -v --tb=short -n auto -o "addopts=" \
  --cov=test_project --cov-report=term-missing
mv .coverage .coverage.integration
uv run coverage combine unit.covdata .coverage.integration
uv run coverage report --fail-under=90
```

Pytest's non-zero exit on zero collected tests makes an empty unit, integration, or full-tree collection fail. Both `unit/` and `integration/` must remain under `test_project/tests/`; do not replace these paths with repository-root `tests/`.

Run the generated project's own hooks and direct required checks:

```bash
git add -A
uv run pre-commit run --all-files
uv run ruff check .
uv run mypy .
```

Do not add lenient mypy flags. CI's advisory `ty` report remains in application CI and is separate from this generated-project gate.

### Phase 6: Application Launch

```bash
# Set environment variables
export DATABASE_URL="postgresql+psycopg://user:pass@localhost/db"
export SECRET_KEY="dev-key-change-in-production"

# Run development server
uv run fastapi dev test_project/main.py

# Or with uvicorn directly
uv run uvicorn test_project.main:app --reload
```

**Expected output:**
```
INFO:     Uvicorn running on http://127.0.0.1:8000
INFO:     Application startup complete
```

**Test endpoints:**
```bash
# Get OpenAPI documentation
curl http://localhost:8000/docs

# Create user
curl -X POST http://localhost:8000/users \
  -H "Content-Type: application/json" \
  -d '{"name": "Test User", "email": "test@example.com"}'

# Get users
curl http://localhost:8000/users
```

---

## Complete Verification (Recommended)

With the runnable-first architecture, verify directly on the template:

```bash
uv run ruff check .
uv run mypy .
uv run pytest
```

## Image, migration, and probe checks

The workflow needs Docker Engine and Compose. It builds the generated production image, starts Postgres using the generated `tests/docker-compose.yml`, upgrades migrations using the same image, then boots the unchanged image command with a read-only root filesystem and a writable `/tmp` tmpfs. It publishes the API on a dynamically assigned loopback port.

Both live probes must complete a successful curl and return HTTP 200 within 60 seconds. If the image declares a Docker healthcheck, that status must also become `healthy`. A stopped container, failed inspect, unhealthy healthcheck, failed migration, or timeout fails the job. The [validation workflow](../.github/workflows/validate-template.yml) contains the exact image build, migration, read-only launch, bounded probe loop, and cleanup commands. On boot failure, it prints app-container logs and removes the app and Compose project. For a manual run, reuse the same unique Compose project name for startup and cleanup:

```bash
PROJECT="template-validation-local-$$"
docker compose -p "$PROJECT" -f "$PROJECT_DIR/tests/docker-compose.yml" up -d --wait --wait-timeout 60 postgres
# Run the migration, read-only app, and bounded probe steps from validate-template.yml.
docker compose -p "$PROJECT" -f "$PROJECT_DIR/tests/docker-compose.yml" down -v
```

When diagnosing a local failure, inspect the failing step first. For container startup failures, capture `docker logs <container-id>` before removing the container. Do not edit generated output to make a check pass; fix the template source and regenerate.

## Troubleshooting

### "copier copy" fails

**Problem:** `ModuleNotFoundError: No module named 'copier'`

**Solution:**
```bash
pipx install copier
```

### Ruff violations in generated project

**Problem:** Generated project has ruff violations

**Solution:**
1. Fix violations in template source files
2. See [RUFF-GUIDE.md](RUFF-GUIDE.md) for violation patterns
3. Regenerate project and verify

### MyPy errors

**Problem:** Type checking failures in generated code

**Solution:**
1. Add type annotations to function parameters and returns
2. Use `cast()` for SQLAlchemy type mismatches
3. Check for missing `-> None` on functions without return values

### Pytest fails with database error

**Problem:** `Can't connect to postgresql+psycopg://localhost/test_db`

**Solution:**
1. Ensure Docker is running: `docker ps`
2. Check database container: `docker logs postgres`
3. Update `.env` file with correct `DATABASE_URL`
4. Run migrations: `uv run alembic upgrade head`

### Port 8000 already in use

**Problem:** `[Errno 98] Address already in use`

**Solution:**
```bash
# Use different port
uv run fastapi dev test_project/main.py --port 8001

# Or kill process using port
lsof -i :8000
kill -9 <PID>
```

---

## Files to Modify When Fixing Template Issues

When fixing template source files to improve the generated project:

**Template source files:**
- `alembic/env.py` - Database migrations
- `{{ project_slug }}/api/*.py` - API endpoints
- `{{ project_slug }}/core/*.py` - Config, auth, storage
- `{{ project_slug }}/models/*.py` - Pydantic schemas
- `{{ project_slug }}/services/*.py` - Business logic
- `{{ project_slug }}/tests/unit/*.py` and `{{ project_slug }}/tests/integration/*.py` - Test fixtures
- `pyproject.toml` - Dependencies and configuration

**Template configuration:**
- `copier.yaml` - Template parameters
- `_templates/` - Jinja2 template files
- `.claude/` - Claude Code configuration

---

## Related Documentation

- **[RUFF-GUIDE.md](RUFF-GUIDE.md)** - Linting rules and violation fixes
- **[README.md](README.md)** - Configuration and agents
- **[shared/testing-philosophy.md](shared/testing-philosophy.md)** - Pytest patterns
- **[shared/edge-cases.md](shared/edge-cases.md)** - FastAPI/SQLAlchemy edge cases
- **[../workspace-template/PYTHON-PATTERNS.md](../workspace-template/PYTHON-PATTERNS.md)** - Python conventions

---

## Fault and restoration verification

Test the faults one at a time on a disposable PR branch, changing runnable template source before generation. Cover a Dockerfile build failure, invalid probe path, failing image HEALTHCHECK, and missing Alembic directory. Each fault should fail at its intended build, probe validation, health inspection, or migration step. Restore each fault in its own commit and confirm green results before introducing the next fault. Do not edit generated migration revisions.

For every fault push, restoration push, and final clean run:

1. Record the PR number, fault or restoration label, expected outcome, and full `git rev-parse HEAD` SHA before pushing. After push, read the PR's `headRefOid` and require an exact match before collecting results.
2. Select the `.github/workflows/validate-template.yml` `pull_request` run for that PR and expected SHA. Confirm its PR association, event, workflow path, head SHA, run ID, and attempt. Inspect that attempt's jobs, linked check runs, and step logs. Each accepted check must have the expected SHA and match the check-run link for that job and attempt. Confirm the required name and GitHub App identity; the existing required checks come from app `15368`.
3. For a fault, require a completed failure in the expected validation job and log evidence of the intended step. For a restoration, require all five validation jobs to complete successfully. Skipped, cancelled, missing, unrelated, or mixed-attempt results do not count. Record check IDs, conclusions, and log links with the expected SHA, run ID, and attempt.
4. Immediately before accepting results, read the PR head SHA again. If it changed, discard the results and repeat for the intended fault or restoration at the new SHA. If a rerun superseded the selected attempt, repeat against the new attempt without mixing evidence.

Verify that main's required status checks still include exactly the intended baseline names: `Validate (default)`, `Validate (auth-ory)`, and `Validate (auth-auth0)`. Confirm the final clean PR results against the current PR head using the same SHA, run, attempt, and check-link procedure, and report any protection drift.

---

## Quick Reference

Use the following commands from the appropriate source or generated project root:

- `./scripts/templatize.sh .templatized` prepares a candidate Copier source.
- `copier copy ... --vcs-ref ... --defaults --trust` runs a fresh project copy.
- `uv sync --locked --dev` resolves generated dependencies from its lock.
- `uv run pytest test_project/tests/unit/ -o "addopts="` runs generated unit tests.
- `uv run --locked --extra otel pytest test_project/tests/integration/ -n auto -o "addopts="` runs generated integration tests.
- `uv run ruff check .` and `uv run mypy .` run required code checks.
- `uv run alembic upgrade head` applies migrations.
