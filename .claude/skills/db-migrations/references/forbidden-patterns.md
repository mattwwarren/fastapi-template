# Forbidden Migration Patterns

Migration files are generated from model metadata and the selected database's current schema. Hand patches can drift from that metadata, so later autogeneration may miss, duplicate, or reverse changes unexpectedly.

- Do not hand-write a revision or create an empty revision to fill manually. Generate with `alembic revision --autogenerate` and inspect the result.
- Do not Edit or Write generated files under `alembic/versions/` or `.templatized/alembic/versions/`. `.claude/settings.json` denies both tools for these paths so generated artifacts stay tool-created.
- Do not use raw `op.execute()` SQL as a workaround for these restrictions. It is a last resort only after ORM and extension approaches fail, and requires explicit user approval; that approval does not grant permission to bypass the Edit/Write denials.

If autogenerate cannot represent a requested change, explain the gap and follow the [escalation ladder](escalation-ladder.md). Stop for approval before any last-resort SQL work.
