---
name: db-migrations
description: "Use when the user asks about database schema changes, Alembic migrations, new tables, or new columns."
---

# Database Migrations

Use `/db-migrations` for schema changes, new tables or columns, and Alembic work. Authors and reviewers should follow this policy; the `migration-creator` agent remains responsible for executing migrations.

## Policy and workflow

- Define schema changes in SQLModel/SQLAlchemy models and generate revisions with Alembic autogenerate.
- Confirm the target PostgreSQL database and that the model is registered through `{{ project_slug }}/db/base.py` before generation.
- Inspect generated operations for completeness and safety, then validate upgrade and downgrade behavior against the same test database.
- Keep generated revisions tool-created. Do not hand-write or edit migration files.
- Treat `op.execute()` SQL as a last resort after ORM and extension approaches; explain the remaining gap and get explicit user approval first. Approval does not bypass generated-file restrictions.

## Topic guides

- Open the [escalation ladder](references/escalation-ladder.md) when autogenerate cannot express a requested schema change.
- Open [Alembic commands](references/alembic-commands.md) when selecting a database, generating a revision, or validating its upgrade and downgrade.
- Open [forbidden patterns](references/forbidden-patterns.md) before handling raw SQL or when deciding whether a migration artifact may be edited.
