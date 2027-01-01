FROM ghcr.io/astral-sh/uv:0.12.19-python3.14-alpine@sha256:b165481b747c340b4b3b820f6e453c3aea939c8b583cbfc01c4e99ec61181bc2 AS base

ENV PYTHONUNBUFFERED=1 \
    UV_PYTHON_INSTALL_DIR=/app/.python

WORKDIR /app

COPY pyproject.toml uv.lock ./
# Production builds may prefer psycopg[c] against system libpq; binary remains the default.
RUN uv sync --locked --no-dev -n --no-progress \
    --no-build-package psycopg \
    --no-build-package psycopg-binary \
    --no-build-package psycopg-pool \
    --no-build-package uvloop \
    --no-build-package greenlet
COPY scripts ./scripts
COPY alembic ./alembic
COPY alembic.ini ./alembic.ini
COPY {{ project_slug }} ./{{ project_slug }}/

RUN addgroup -g 1000 -S app && adduser -u 1000 -S app -G app \
    && chown -R app:app /app

USER app

EXPOSE 8000

CMD ["sh", "scripts/start.sh"]

FROM base AS dev
RUN uv sync --locked --group dev -n --no-progress

FROM base AS runtime
ENV UV_NO_DEV=1
