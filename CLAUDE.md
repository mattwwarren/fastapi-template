# Backend Project - Python FastAPI Microservice

Claude Code guidance for developing this FastAPI microservice.

## What's Included

### Agents (`.claude/agents/`)
Backend-specific review and implementation agents:

**Implementation Agents:**
- **api-designer.md** - Design REST API endpoints following best practices
- **backend-implementer.md** - Implement backend features with proper patterns
- **migration-creator.md** - Create Alembic migrations via autogenerate (never hand-written)
- **test-writer.md** - Write comprehensive tests for backend code

**Review Agents:**
- **code-reviewer.md** - Python code quality and patterns
- **security-reviewer.md** - Security vulnerabilities, auth, validation
- **database-migration-reviewer.md** - Database migrations and schema changes
- **async-patterns-reviewer.md** - Async/await patterns, N+1 queries, performance
- **observability-reviewer.md** - Logging, metrics, tracing, monitoring

### Skills (`.claude/skills/`)

- **implement** - Implement a feature from requirements (`/implement`)
- **[devspace](.claude/skills/devspace/SKILL.md)** - Look up DevSpace commands and troubleshoot the local cluster (`/devspace`)
- **[service-layer](.claude/skills/service-layer/SKILL.md)** - Place HTTP, business logic, and data responsibilities in the right layer
- **[db-migrations](.claude/skills/db-migrations/SKILL.md)** - Follow the ORM-only schema and Alembic migration workflow (`/db-migrations`)
- **follow-logs** - Follow service logs via DevSpace (`/follow-logs`)

### Shared Documentation (`.claude/shared/`)

- **testing-philosophy.md** - Backend testing best practices (pytest)
- **edge-cases.md** - Common edge cases to test
- **output-formats.md** - Standard review output formats

## Tech Stack

This project uses:
- **Language**: Python 3.11+
- **Framework**: FastAPI
- **Database**: PostgreSQL with SQLAlchemy/SQLModel
- **Testing**: pytest, pytest-asyncio
- **Linting**: ruff, mypy
- **Container**: Docker, Kubernetes
- **Cloud**: Generic cloud provider (Azure, AWS, GCP)

## Project Structure

```
my-service/
├── {{ project_slug }}/        # Application package and package tests
├── alembic/                 # Database migrations
├── docs/                    # Project and operations guides
├── scripts/                 # Local development helpers
├── tests/                   # PostgreSQL test services
├── .claude/                 # Claude Code configuration
├── AGENTS.md                # Shared project instructions
├── pyproject.toml           # Dependencies and tool settings
└── devspace.yaml            # Local Kubernetes development
```


## How to Use


### 1. Customize for Your Project

Edit paths and project-specific details:
- Replace generic paths in commands
- Add your specific database models/services
- Include business domain patterns
- Configure cloud provider specifics (if not generic)

### 2. Use the Agents

```bash
# In Claude Code chat
/implement Add user authentication
/security-review
/review-thorough
```

### 3. Add Project-Specific Guidance

Add domain guidance to this file or to a focused document under `docs/`:

```markdown
## Database Schema
- users table: id, email, password_hash
- sessions table: id, user_id, token, expires_at

## Business Domain
- User roles: admin, user, viewer
- Permissions: read, write, delete
```


## Key Patterns Enforced

### Code Quality
- **Zero linter violations** - `ruff check` must pass
- **Blocking type gate** - `mypy` must report zero errors.
- **Advisory** - CI runs `ty` with `continue-on-error: true`. Known diagnostics on `main` do not block changes.
- Run `uv run --with ty==0.0.84 ty check <changed files>`. Add no new diagnostics in touched files. Do not edit unrelated files to reduce the baseline.
- **100% test pass rate** - All tests must pass
- **No shortcuts** - Fix root causes, no suppressions

### Database Patterns
- Use async SQLAlchemy session management
- Alembic migrations for schema changes
- Proper transaction boundaries
- Index analysis before recommending new indexes

### API Patterns
{% if profile != 'minimal' %}- Service layer for business logic
{% endif %}{% if profile == 'minimal' %}- Business logic in its own modules
{% endif %}- API layer only handles HTTP concerns
- Proper error handling and status codes
- Request/response validation with Pydantic

### Testing Patterns
- AAA pattern (Arrange-Act-Assert)
- Real database data, not mocks
- Test behavior, not implementation
- Security test coverage (20+ cases for validators)

### Async Patterns
- Parallelize with `asyncio.gather()`
- Avoid N+1 database queries
- Proper async context manager usage
- Session lifecycle management

#### Async endpoints and blocking SDKs

Use `async def` for endpoints by default, including those that call a synchronous SDK. This rule
overrides upstream FastAPI skill advice to use plain `def` for blocking handlers: it keeps dispatch
consistent, matches established async test patterns, and avoids per-endpoint handler choices.

Prefer native async I/O. For a synchronous SDK, keep the endpoint async and
offload only the blocking operation with `asyncio.to_thread`. Pass the callable
and arguments separately so it runs in a worker thread without blocking the
event loop.
{% if profile != 'minimal' %}
For a synchronous storage SDK, offload inside the provider.
[`upload_document`]({{ project_slug }}/api/documents.py#L94) awaits the storage
service; [`GCSStorageService.upload`]({{ project_slug }}/core/storage_providers.py#L927)
wraps the GCS call like this:

```python
import asyncio

await asyncio.to_thread(
    blob.upload_from_string,
    file_data,
    content_type=content_type,
)
```
{% endif %}
Ask the user before switching to plain `def` when blocking work happens outside the handler or
cannot safely run in a worker thread. The per-route SlowAPI wrapper blocks on Redis before the
handler body, so offloading inside the handler cannot protect the event loop; see the comment above
`_route_limit` in [`main.py`]({{ project_slug }}/main.py). Describe the constraint and ask before
adding a similar exception.

### DevSpace Abstraction Layer

**All cluster operations go through DevSpace or the devspace-mcp server. Raw kubectl/k3d/docker/helm commands are blocked by `.claude/settings.json` deny rules.**

Use the [`devspace` skill](.claude/skills/devspace/SKILL.md) (`/devspace`) for command mappings and the standard troubleshooting workflow.

### ORM-Exclusive Database Policy

All database schema changes go through SQLModel/SQLAlchemy and Alembic autogenerate. Raw `op.execute()` SQL is a last resort after ORM and extension approaches and requires explicit user approval.

- Use the **migration-creator** agent to execute migrations.
- Read the [`db-migrations` skill](.claude/skills/db-migrations/SKILL.md) for the full workflow and generated-file restrictions.

## Review Process

### Quick Review (<5 files)
```bash
/review-quick
```

### Standard Review (5-20 files)
```bash
# In parent CLAUDE.md or workspace CLAUDE.md
/review-standard
```

### Thorough Review (security, architecture)
```bash
# In parent CLAUDE.md or workspace CLAUDE.md
/review-thorough
```

## Agent Model Selection

- **haiku** - Simple searches, file reads, status checks
- **sonnet** - Default for implementation, reviews
- **opus** - Only when user explicitly requests complex reasoning

Agents inherit model from parent unless specified in frontmatter.


## Common Workflows

### Implement New Feature
1. `/implement Add password reset endpoint` (uses api-designer, backend-implementer, test-writer)
2. Review changes with `/review-standard`
3. Run tests: `pytest`
4. Run linters: `ruff check .` and `mypy .`

### Review Pull Request
1. `/review-quick` for small changes
2. `/review-standard` for medium changes
3. `/review-thorough` for security/architecture changes

### Debug Production Issue
1. `devspace run status` - Check pod health
2. `/follow-logs` or `devspace logs -f` - Stream logs
3. `devspace run health` - Verify endpoint
4. Write test to reproduce
5. Fix and verify


## License

This is free and unencumbered software released into the public domain.

For more information, please refer to <http://unlicense.org/>
