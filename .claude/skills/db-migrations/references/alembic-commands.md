# Alembic Commands

Use these steps for a schema change and its validation. Select a test PostgreSQL database and keep all commands in a round trip pointed at that same database.

1. Confirm the configured database is the intended test database. Bring its existing schema to head before generating.
2. Confirm the changed model is imported by `{{ project_slug }}/db/base.py`, which registers models in `SQLModel.metadata` for Alembic.
3. Generate the revision, then inspect the generated file in both directions: confirm `upgrade()` implements the requested change and `downgrade()` reverses it safely.

For DevSpace, run the wrappers from the project root:

```bash
devspace run alembic-upgrade
devspace run alembic-revision -- "message"
```

For a local PostgreSQL test database, start it with `docker compose -f tests/docker-compose.yml up -d --wait` and get its mapped port with `docker compose -f tests/docker-compose.yml port postgres 5432`. Prefix every local Alembic command with the explicit `DATABASE_URL` shown below. Without it, Alembic uses the URL from the environment or `.env` (default `localhost:5432/app`), and `downgrade` can destroy data in a developer's database.

```bash
DATABASE_URL=postgresql+psycopg://app:app@localhost:<port>/app_test uv run alembic upgrade head
DATABASE_URL=postgresql+psycopg://app:app@localhost:<port>/app_test uv run alembic revision --autogenerate -m "message"
```

Validate a generated revision on a disposable test database with this round trip. Run all three commands with the same explicit local test `DATABASE_URL`. This applies to DevSpace-generated revisions too: bring that local database to head first. `devspace run alembic-upgrade` targets the cluster database, so never mix it with a local downgrade in one round trip.

```bash
DATABASE_URL=postgresql+psycopg://app:app@localhost:<port>/app_test uv run alembic upgrade head
DATABASE_URL=postgresql+psycopg://app:app@localhost:<port>/app_test uv run alembic downgrade -1
DATABASE_URL=postgresql+psycopg://app:app@localhost:<port>/app_test uv run alembic upgrade head
```

If autogenerate is empty or partial, check model registration, database revision state, and whether the model differs from the database. Record any missed operation and use the [escalation ladder](escalation-ladder.md); do not fill or repair the generated file by hand.
