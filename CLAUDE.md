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
- Service layer for business logic
- API layer only handles HTTP concerns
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

### DevSpace Abstraction Layer

**All cluster operations go through DevSpace or the devspace-mcp server. Raw kubectl/k3d/docker/helm commands are blocked by `.claude/settings.json` deny rules.**

Full command map: [`.claude/domain/devspace-command-map.md`](.claude/domain/devspace-command-map.md)

| Task | DevSpace Command | MCP Tool |
|------|-----------------|----------|
| Check cluster status | `devspace run status` | `devspace_status` |
| View logs | `devspace logs -f` | `devspace_logs` |
| Health check | `devspace run health` | `devspace_health_check` |
| Enter container | `devspace enter --container api` | `devspace_container_exec` |
| Run migrations | `devspace run alembic-upgrade` | `devspace_alembic_upgrade` |
| Generate migration | `devspace run alembic-revision -- "msg"` | `devspace_alembic_revision` |
| psql shell | `devspace run db-shell` | — |
| Full diagnostics | `devspace run troubleshoot` | — |
| Create cluster | `devspace run cluster-up` | — |
| Tear down cluster | `devspace run k3d-down` | — |
| Restart service | `devspace restart` | `devspace_restart` |
| Rebuild & redeploy | `devspace deploy` | `devspace_redeploy` |

**Standard workflow pattern:** status → changes → health → tests → logs

### ORM-Exclusive Database Policy

All database schema management goes through the ORM. No exceptions without explicit user approval.

- All schema changes **MUST** go through SQLModel/SQLAlchemy model definitions
- Migrations **MUST** be generated via `alembic revision --autogenerate`, never hand-written
- Migration files in `alembic/versions/` are **generated artifacts** — agents must never Edit or Write them (enforced by `.claude/settings.json` deny rules)
- Use the **migration-creator** agent to generate migrations (handles DB availability, model registration, and validation)

**Escalation ladder** when autogenerate can't express a change:
1. Model change → autogenerate
2. Research SQLAlchemy extension packages (`sqlalchemy-utils`, `alembic-utils`, etc.)
3. Ask user for approval before any raw SQL

Raw `op.execute()` SQL is a **last resort** — only after exhausting ORM/extension approaches AND getting explicit user approval.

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
