# Testing Guide

This template includes a comprehensive test suite with production-grade coverage patterns. This guide explains the testing architecture and how to extend it.

## Test Architecture

### Test Infrastructure

Tests use:
- **pytest**: Test framework with asyncio support
- **pytest-docker**: Automatically spins up Postgres via docker-compose.yml
<!-- COPIER:PROFILE-DEMO-BEGIN -->
- **pytest-alembic**: Integration with Alembic for schema validation
<!-- COPIER:PROFILE-DEMO-END -->
- **httpx**: Async HTTP client for API testing
- **Real Database**: Tests use real Postgres, not SQLite mocks

### Test Fixture Setup (conftest.py)

**Key fixtures:**

- `database_url` (session): Waits for Docker Postgres, returns connection URL
- `alembic_config` (session): Configures Alembic for migrations
- `alembic_engine` (session): Sync engine for running migrations
- `engine` (session): Async SQLAlchemy engine, runs migrations
- `session_maker` (session): Factory for creating test sessions
- `reset_db` (autouse): Truncates tables before each test
- `client` (function): AsyncClient with session dependency override

**Why real database?**
- Tests database layer directly (finds N+1 queries, constraint violations)
- Validates schema matches ORM definitions
- Catches migration bugs early
- More realistic than mocked SQLite

## Test Organization

### Test Structure: AAA Pattern

All tests follow Arrange-Act-Assert with blank lines:

```python
@pytest.mark.asyncio
async def test_ping_returns_pong(client: AsyncClient) -> None:
    """Ping returns 200 with a pong message."""
    # Arrange
    path = "/ping"

    # Act
    response = await client.get(path)

    # Assert
    assert response.status_code == HTTPStatus.OK
    assert response.json() == {"message": "pong"}
```

### Test Organization by Feature

Each module has test classes organizing related tests:

<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
**test_users.py:**
- `TestUserCRUD`: CRUD operations (create, read, update, delete)
- `TestUserOrganizationRelationship`: Relationship expansion, N+1 prevention
- `TestUserValidation`: Input validation (email format, length limits)
- `TestUserErrorHandling`: Error responses

<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-DEMO-BEGIN -->
**test_organizations.py:**
- `TestOrganizationCRUD`: Create, read, update, delete
- `TestOrganizationUserRelationship`: Related users expansion
- `TestOrganizationValidation`: Input validation

**test_memberships.py:**
- `TestMembershipCRUD`: Create, read, delete
- `TestMembershipConstraints`: Uniqueness, foreign key validation
- `TestMembershipCascadeDelete`: Deleting users/orgs cascades to memberships

**test_documents.py:**
- `TestDocumentUpload`: File upload with size validation
- `TestDocumentDownload`: File download and streaming
- `TestDocumentValidation`: Filename, content-type requirements

<!-- COPIER:PROFILE-DEMO-END -->
**test_health.py:**
- `TestHealthErrorPaths`: Database timeout and error responses
- `TestHealthLogging`: Health check log lines
- Module-level `test_ping`, `test_health_success` and `test_healthz_success`

<!-- COPIER:PROFILE-DEMO-BEGIN -->
**test_migrations.py:**
- Upgrade/downgrade cycles
- ORM models match the database schema

<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-MINIMAL-BEGIN -->
**test_migration_scaffold.py:**
- A fresh project has no revisions or application tables
- The first revision autogenerates

<!-- COPIER:PROFILE-MINIMAL-END -->
## Test Coverage Categories

Cover each endpoint's happy path, validation errors, missing resources,
constraints and pagination limits.

<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
### Happy Path Tests

Normal operation, valid inputs:

```python
async def test_create_user_success(client: AsyncClient) -> None:
    """Create user with valid data returns 201."""
    response = await client.post("/users", json={...})
    assert response.status_code == HTTPStatus.CREATED
    # Validate response structure
```

### Validation Error Tests

Invalid inputs, expected 422 responses:

```python
async def test_create_user_invalid_email(client: AsyncClient) -> None:
    """Create user with invalid email returns 422."""
    response = await client.post("/users", json={
        "name": "Jane",
        "email": "not-an-email"  # Invalid
    })
    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    # Validate error detail mentions email
```

### Not Found Tests

Resource not found, expected 404 responses:

```python
async def test_get_user_not_found(client: AsyncClient) -> None:
    """Get non-existent user returns 404."""
    response = await client.get(f"/users/{uuid4()}")
    assert response.status_code == HTTPStatus.NOT_FOUND
```

<!-- COPIER:PROFILE-INTEGRATION-END -->
<!-- COPIER:PROFILE-DEMO-BEGIN -->
### Constraint Tests

Database constraints enforced:

```python
async def test_create_duplicate_membership(client: AsyncClient) -> None:
    """Creating duplicate membership violates unique constraint."""
    # Create user and org
    # Create membership (succeeds)
    # Try duplicate (fails with 400 or constraint error)
```

<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
### Relationship Tests

Related data properly expanded:

```python
async def test_user_read_includes_organizations(client: AsyncClient) -> None:
    """User response includes related organizations."""
    # Create user, org, membership
    # Get user
    # Assert organizations list populated
```

### N+1 Prevention Tests

List endpoints don't have N+1 query problems:

```python
async def test_list_users_includes_organizations_efficiently(client: AsyncClient) -> None:
    """List users response includes organizations (batch loaded)."""
    # Create multiple users with organizations
    # List users
    # Assert all organizations populated (via batch loading, not N queries)
```

### Cascade Tests

Foreign key cascades work correctly:

```python
async def test_delete_user_cascades_to_memberships(client: AsyncClient) -> None:
    """Deleting user cascades delete to memberships."""
    # Create user with memberships
    # Delete user
    # Assert memberships also deleted
```

### Pagination Tests

Pagination parameters respected:

```python
async def test_list_users_respects_page_size(client: AsyncClient) -> None:
    """List respects pagination_page_size_max setting."""
    # Create 5 users
    # Request with size=1000 (over max)
    # Assert 422 validation error
```

<!-- COPIER:PROFILE-INTEGRATION-END -->
## Running Tests

### Run all tests
```bash
uv run pytest
```

A partial run cannot meet the coverage threshold, so it turns coverage off with `--no-cov`.

### Run specific file
```bash
uv run pytest fastapi_template/tests/integration/test_health.py --no-cov
```

### Run specific test
```bash
uv run pytest fastapi_template/tests/integration/test_health.py::TestHealthErrorPaths::test_health_returns_503_on_timeout --no-cov
```

### Run with coverage
```bash
uv run pytest --cov=fastapi_template --cov-report=html
```

### Run specific test class
```bash
uv run pytest fastapi_template/tests/integration/test_health.py::TestHealthErrorPaths --no-cov
```

### Watch mode (requires pytest-watch)
```bash
uv run pytest-watch fastapi_template/tests/
```

## Coverage Expectations

### Minimum Coverage Targets
- **Overall**: 90% line coverage (the CI combined unit and integration gate)
- **API endpoints**: 80% (every endpoint tested for happy path + common errors)
- **Business logic**: 85% (all paths, edge cases)
- **Critical operations**: 90% (auth, payments, data validation)

### What's OK to Skip
- Framework code (FastAPI decorators, Pydantic internals)
- Third-party library code
- Configuration files
<!-- COPIER:PROFILE-DEMO-BEGIN -->
- Database migrations (tested via pytest-alembic)
<!-- COPIER:PROFILE-DEMO-END -->
- Development-only scripts

### Coverage Report
```bash
uv run pytest --cov=fastapi_template --cov-report=term-missing
# Shows which lines aren't covered
```

### Async coverage core comparison

Measured 2026-12-23 on Linux, Python 3.13.18, pytest 9.1.1, pytest-cov 7.1.0
and coverage.py 7.15.2 with its C extension. The integration suite used Docker
Postgres and Redis and `-n auto` selected 24 xdist workers. Each run passed 460
unit tests and 387 integration tests with no skips or warning diagnostics.

After an untimed warm-up, three paired runs alternated core order. Both variants
used the same source, omissions, exclusions, dependencies, host and worker
count. The reference used `concurrency = ["greenlet", "thread"]`; the candidate
used a temporary config with `core = "sysmon"` and
`concurrency = ["thread"]`. Suite commands were:

```bash
uv run pytest fastapi_template/tests/unit/ -q --tb=short -o addopts= \
  --cov=fastapi_template --cov-report= --cov-config=<variant-config>
uv run --extra otel pytest fastapi_template/tests/integration/ -q \
  --tb=short -n auto -o addopts= --cov=fastapi_template --cov-report= \
  --cov-config=<variant-config>
```

Combined coverage reached 95% (2,861 of 3,011 lines) in every pair and passed
the 90% gate. Per-file executed and missing line sets matched exactly for the
unit, integration and combined reports in all three pairs. Untimed
`COVERAGE_DEBUG=core` probes confirmed `ctrace` and `sysmon` in the controller
and both xdist workers; no fallback or coverage warnings appeared in the full
runs.

Measured pytest runtime, unit plus integration:

- Greenlet/thread: 79.89s, 112.70s and 88.16s; median 88.16s, range 79.89–112.70s.
- Sysmon/thread: 63.20s, 75.42s and 94.29s; median 75.42s, range 63.20–94.29s.

Sysmon had a 14.5% lower median, but pair runtimes varied and the ranges
overlapped; sysmon was slower in the third pair. Since the speedup was not
consistent, keep greenlet/thread. The line-set comparison found no async
attribution difference between the cores.

<!-- COPIER:PROFILE-DEMO-BEGIN -->
As an attribution spot check, `test_health_success` alone covered the real
`SELECT 1`, timeout resumption, success timing log and response; the timeout
and database-error handlers remained cold. A real Postgres
`test_read_organization` run covered `session.execute`, result handling and
the service's post-await metric update.

<!-- COPIER:PROFILE-DEMO-END -->
## Adding New Tests

When adding a new endpoint:

1. **Create test in appropriate file** (test_<resource>.py)
2. **Add test class** if needed (TestNewResource)
3. **Write tests for:**
   - Happy path (201/200 success)
   - Validation errors (422)
   - Not found (404)
   - Constraints (400)
   - Edge cases (empty input, very long strings, etc.)
4. **Use fixtures** for shared setup
5. **Follow AAA pattern** with blank lines between sections
6. **Use HTTPStatus enums** for status codes
7. **Validate response structure** (not just status code)

### Test Template

```python
@pytest.mark.asyncio
async def test_endpoint_behavior(client: AsyncClient) -> None:
    """Brief description of what is tested and expected result."""
    # Arrange - set up data
    payload = {...}

    # Act - make the request
    response = await client.post("/endpoint", json=payload)

    # Assert - verify result
    assert response.status_code == HTTPStatus.CREATED
    data = response.json()
    assert data["field"] == expected_value
```

## Debugging Test Failures

### See detailed output
```bash
uv run pytest -vv --no-cov fastapi_template/tests/integration/test_health.py::test_ping
```

### Print debug info
```python
async def test_something(client: AsyncClient) -> None:
    response = await client.post(...)
    print(f"Status: {response.status_code}")
    print(f"Body: {response.json()}")
    assert ...
```

### Run with database echo
```bash
SQLALCHEMY_ECHO=true uv run pytest fastapi_template/tests/integration/test_health.py --no-cov
```

<!-- COPIER:PROFILE-DEMO-BEGIN -->
### Check database state during test
```python
async def test_something(session_maker: async_sessionmaker) -> None:
    # ... test code ...
    # Check database state
    async with session_maker() as session:
        result = await session.execute(select(User))
        users = result.scalars().all()
        print(f"Users in DB: {users}")
```

<!-- COPIER:PROFILE-DEMO-END -->
<!-- COPIER:PROFILE-INTEGRATION-BEGIN -->
## Common Test Patterns

### Testing with relationships
```python
async def test_user_with_organizations(client: AsyncClient) -> None:
    # Create user
    user = await client.post("/users", json={...}).json()
    # Create org
    org = await client.post("/organizations", json={...}).json()
    # Create membership
    await client.post("/memberships", json={
        "user_id": user["id"],
        "organization_id": org["id"]
    })
    # Get user - should include organizations
    response = await client.get(f"/users/{user['id']}")
    assert len(response.json()["organizations"]) == 1
```

### Testing error scenarios
```python
async def test_create_with_missing_field(client: AsyncClient) -> None:
    response = await client.post("/users", json={
        "name": "Jane"  # Missing email
    })
    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    error = response.json()
    assert "email" in error["detail"][0]["loc"]
```

### Testing cascade deletes
```python
async def test_cascade_deletes_memberships(client: AsyncClient) -> None:
    # Create related data
    user_id = (await client.post("/users", json={...})).json()["id"]
    org_id = (await client.post("/organizations", json={...})).json()["id"]
    await client.post("/memberships", json={...})

    # Delete user
    await client.delete(f"/users/{user_id}")

    # Verify memberships deleted (by trying to find them)
    # This depends on whether you expose a list endpoint for memberships
```

## Performance Testing Patterns

While not included in basic test suite, here's how to add performance tests:

```python
import time

@pytest.mark.asyncio
async def test_list_users_performance(client: AsyncClient) -> None:
    """List users should complete in <100ms with 100 items."""
    # Create 100 users
    for i in range(100):
        await client.post("/users", json={
            "name": f"User {i}",
            "email": f"user{i}@example.com"
        })

    # Time the list operation
    start = time.time()
    response = await client.get("/users?size=100")
    elapsed = time.time() - start

    # Should be fast
    assert elapsed < 0.1  # 100ms
    assert response.status_code == HTTPStatus.OK
    assert response.json()["total"] == 100
```

<!-- COPIER:PROFILE-INTEGRATION-END -->
## CI/CD Integration

When running in CI/CD:

```bash
# Run all checks
uv run ruff check .
uv run mypy fastapi_template
uv run pytest --cov=fastapi_template

# Generate coverage report
uv run pytest --cov=fastapi_template --cov-report=xml  # For CI upload
```

Tests should:
- Pass with zero failures
- Have 90%+ combined line coverage
- Use pytest-xdist for the integration command's parallel run

Pytest applies a 120-second per-test timeout, including fixture setup and
teardown, and treats warnings as errors. CI may clear ``addopts``; these
settings remain active because they are independent pytest configuration.

## Further Reading

- [pytest documentation](https://docs.pytest.org/)
- [httpx async client](https://www.python-httpx.org/)
- [pytest-asyncio](https://github.com/pytest-dev/pytest-asyncio)
- [sqlalchemy async](https://docs.sqlalchemy.org/en/20/orm/extensions/asyncio.html)
