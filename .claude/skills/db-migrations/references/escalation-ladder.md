# Escalation Ladder

Use these steps when autogenerate does not represent the requested schema change:

1. **Change the model.** Express the intended schema in SQLModel/SQLAlchemy model definitions.
2. **Autogenerate and inspect.** Generate a revision, then inspect its operations and compare them with the requested change. Diagnose empty or partial output before escalating.
3. **Research extensions.** Check whether a suitable SQLAlchemy or Alembic extension, such as `alembic-utils`, can represent the change. If so, propose the needed extension and configuration, then regenerate and inspect the revision.
4. **Ask before raw SQL.** If a gap remains, explain what the ORM and extension approaches cannot express. Stop and get explicit user approval before any last-resort `op.execute()` SQL. Approval does not permit hand-editing generated revisions or bypassing their Edit/Write restrictions.
