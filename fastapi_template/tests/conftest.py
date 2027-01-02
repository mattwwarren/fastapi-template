"""Pytest fixtures for async API testing with Postgres + Alembic.

This module provides pytest-xdist compatible fixtures for parallel test execution.
Each xdist worker gets its own database (app_test_gw0, app_test_gw1, etc.) to
prevent data conflicts between parallel test runs.
"""

import asyncio
import contextlib

# COPIER:PROFILE-ORY-BEGIN
import copy
import dataclasses

# COPIER:PROFILE-ORY-END
import hashlib

# COPIER:PROFILE-INTEGRATION-BEGIN
import json

# COPIER:PROFILE-INTEGRATION-END
import os

# COPIER:PROFILE-INTEGRATION-BEGIN
import secrets

# COPIER:PROFILE-INTEGRATION-END
import socket
from collections.abc import (
    AsyncGenerator,
    # COPIER:PROFILE-DEMO-BEGIN
    Awaitable,
    # COPIER:PROFILE-DEMO-END
    Callable,
    Generator,
    # COPIER:PROFILE-DEMO-BEGIN
    Iterator,
    # COPIER:PROFILE-DEMO-END
    Sequence,
)

# COPIER:PROFILE-INTEGRATION-BEGIN
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

# COPIER:PROFILE-INTEGRATION-END
# COPIER:PROFILE-DEMO-BEGIN
from http import HTTPStatus

# COPIER:PROFILE-DEMO-END
from pathlib import Path

# COPIER:PROFILE-DEMO-BEGIN
from typing import (
    # COPIER:PROFILE-INTEGRATION-BEGIN
    Annotated,
    # COPIER:PROFILE-INTEGRATION-END
    Any,
    # COPIER:PROFILE-INTEGRATION-BEGIN
    LiteralString,
    # COPIER:PROFILE-INTEGRATION-END
    # COPIER:PROFILE-ORY-BEGIN
    cast,
    # COPIER:PROFILE-ORY-END
)

# COPIER:PROFILE-DEMO-END
# COPIER:PROFILE-INTEGRATION-BEGIN
from unittest.mock import AsyncMock, MagicMock

# COPIER:PROFILE-INTEGRATION-END
# COPIER:PROFILE-DEMO-BEGIN
from uuid import (
    UUID,
    # COPIER:PROFILE-INTEGRATION-BEGIN
    uuid4,
    # COPIER:PROFILE-INTEGRATION-END
)

# COPIER:PROFILE-DEMO-END
import filelock

# COPIER:PROFILE-ORY-BEGIN
import httpx

# COPIER:PROFILE-ORY-END
# COPIER:PROFILE-INTEGRATION-BEGIN
import jwt
import jwt.algorithms

# COPIER:PROFILE-INTEGRATION-END
import psycopg
import pytest
from alembic import command
from alembic.config import Config

# COPIER:PROFILE-INTEGRATION-BEGIN
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

# COPIER:PROFILE-INTEGRATION-END
from fastapi import (
    # COPIER:PROFILE-INTEGRATION-BEGIN
    Depends,
    # COPIER:PROFILE-INTEGRATION-END
    FastAPI,
    # COPIER:PROFILE-DEMO-BEGIN
    Request,
    # COPIER:PROFILE-DEMO-END
)
from httpx import ASGITransport, AsyncClient
from psycopg import sql
from pytest_docker.plugin import DockerComposeExecutor, Services
from sqlalchemy import (
    create_engine,
    # COPIER:PROFILE-DEMO-BEGIN
    event,
    func,
    select,
    text,
    # COPIER:PROFILE-DEMO-END
)
from sqlalchemy.engine import (
    Engine,
    # COPIER:PROFILE-INTEGRATION-BEGIN
    make_url,
    # COPIER:PROFILE-INTEGRATION-END
)
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

# COPIER:PROFILE-DEMO-BEGIN
from sqlalchemy.sql.selectable import FromClause, Join

# COPIER:PROFILE-DEMO-END
from sqlmodel import (
    SQLModel,
    # COPIER:PROFILE-DEMO-BEGIN
    col,
    # COPIER:PROFILE-DEMO-END
)

# COPIER:PROFILE-DEMO-BEGIN
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

# COPIER:PROFILE-DEMO-END
# COPIER:PROFILE-INTEGRATION-BEGIN
from fastapi_template.core.auth import (
    AuthMiddleware,
    _parse_user_headers,
    clear_jwks_cache,
    get_user_from_headers,
)

# COPIER:PROFILE-INTEGRATION-END
from fastapi_template.core.config import Settings

# COPIER:PROFILE-INTEGRATION-BEGIN
from fastapi_template.core.config import settings as app_settings

# COPIER:PROFILE-INTEGRATION-END
# COPIER:PROFILE-DEMO-BEGIN
from fastapi_template.core.tenants import TenantContext

# COPIER:PROFILE-DEMO-END
from fastapi_template.main import create_app

# COPIER:PROFILE-DEMO-BEGIN
from fastapi_template.models.activity_log import ActivityLog
from fastapi_template.models.document import Document

# COPIER:PROFILE-DEMO-END
# COPIER:PROFILE-ORY-BEGIN
from fastapi_template.models.gateway_policy import (
    GatewayDeny,
    GatewayService,
    GatewaySubject,
    GatewaySubjectState,
    GatewaySyncStatus,
)

# COPIER:PROFILE-ORY-END
# COPIER:PROFILE-DEMO-BEGIN
from fastapi_template.models.membership import Membership, MembershipRole
from fastapi_template.models.organization import Organization
from fastapi_template.models.shared import CurrentUser
from fastapi_template.models.user import ProviderIdentity, User, UserCreate, UserRead

# COPIER:PROFILE-ORY-BEGIN
from fastapi_template.services import gateway_policy as policy_service
from fastapi_template.services import kratos_admin

# COPIER:PROFILE-ORY-END
from fastapi_template.services.user_service import create_user

# COPIER:PROFILE-DEMO-END
# Import settings fixtures for test isolation and pytest-xdist compatibility.
from fastapi_template.tests.fixtures.settings import (
    test_settings,
    test_settings_factory,
    # COPIER:PROFILE-DEMO-BEGIN
    test_settings_with_activity_logging_disabled,
    # COPIER:PROFILE-DEMO-END
    # COPIER:PROFILE-INTEGRATION-BEGIN
    test_settings_with_auth,
    # COPIER:PROFILE-INTEGRATION-END
    # COPIER:PROFILE-DEMO-BEGIN
    test_settings_with_storage,
    # COPIER:PROFILE-DEMO-END
)

_SETTINGS_FIXTURES = (
    test_settings,
    test_settings_factory,
    # COPIER:PROFILE-DEMO-BEGIN
    test_settings_with_activity_logging_disabled,
    # COPIER:PROFILE-DEMO-END
    # COPIER:PROFILE-INTEGRATION-BEGIN
    test_settings_with_auth,
    # COPIER:PROFILE-INTEGRATION-END
    # COPIER:PROFILE-DEMO-BEGIN
    test_settings_with_storage,
    # COPIER:PROFILE-DEMO-END
)

# COPIER:PROFILE-INTEGRATION-BEGIN
MockHTTPClientFactory = Callable[..., MagicMock]
# COPIER:PROFILE-INTEGRATION-END
# COPIER:PROFILE-DEMO-BEGIN
SeedUser = Callable[[str, str], Awaitable[dict[str, Any]]]


def created_org_headers(organization_id: str) -> dict[str, str]:
    """Select an organization created by the seeded default test user."""
    return {
        "X-Test-User-ID": "00000000-0000-0000-0000-000000000001",
        "X-Test-Org-ID": organization_id,
    }


# COPIER:PROFILE-DEMO-END

# Port constants
# COPIER:PROFILE-DEMO-BEGIN
# The empty-scaffold contract belongs to the minimal profile, which ships no
# revisions; this project has them.
collect_ignore = ["integration/test_migration_scaffold.py"]

# COPIER:PROFILE-DEMO-END

POSTGRES_PORT = 5432
REDIS_PORT = 6379
SOCKET_TIMEOUT_SECONDS = 1


# COPIER:PROFILE-INTEGRATION-BEGIN
@dataclass
class GatewayTokenSigner:
    """Ephemeral local signer and public JWKS for gateway authentication tests."""

    private_key: rsa.RSAPrivateKey
    public_jwks: dict[str, Any]
    jwks_url: str
    issuer: str
    audience: str

    def sign(
        self,
        *,
        subject: UUID | str | None = None,
        claims: dict[str, Any] | None = None,
        excluded_claims: set[str] | None = None,
        headers: dict[str, Any] | None = None,
    ) -> str:
        token_claims: dict[str, Any] = {
            "sub": str(subject or uuid4()),
            "iss": self.issuer,
            "aud": self.audience,
            "iat": int(datetime.now(UTC).timestamp()),
            "exp": int((datetime.now(UTC) + timedelta(hours=1)).timestamp()),
        }
        if claims:
            token_claims.update(claims)
        for name in excluded_claims or set():
            token_claims.pop(name, None)
        token_headers = {"kid": "gateway-test-key", "alg": "RS256"}
        if headers:
            token_headers.update(headers)
        return jwt.encode(token_claims, self.private_key, algorithm="RS256", headers=token_headers)


@pytest.fixture
def gateway_signer(monkeypatch: pytest.MonkeyPatch) -> Generator[GatewayTokenSigner]:
    """Provide locally signed gateway JWTs and a matching ephemeral public JWKS."""
    clear_jwks_cache()
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk.update({"kid": "gateway-test-key", "alg": "RS256", "use": "sig"})
    signer = GatewayTokenSigner(
        private_key=private_key,
        public_jwks={"keys": [jwk]},
        jwks_url="https://oathkeeper.test/.well-known/jwks.json",
        issuer="https://oathkeeper.test/",
        audience="fastapi-template-test",
    )
    monkeypatch.setattr(app_settings, "oathkeeper_jwks_url", signer.jwks_url)
    monkeypatch.setattr(app_settings, "oathkeeper_issuer", signer.issuer)
    monkeypatch.setattr(app_settings, "oathkeeper_audience", signer.audience)
    yield signer
    clear_jwks_cache()


@pytest.fixture
def rsa_key_pair_factory() -> Callable[[], tuple[rsa.RSAPrivateKey, str]]:
    """Generate independent signing keys with their PEM-encoded public halves."""

    def create_key_pair() -> tuple[rsa.RSAPrivateKey, str]:
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public_pem = private_key.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        return private_key, public_pem.decode()

    return create_key_pair


@pytest.fixture
def gateway_signer_unconfigured() -> Generator[GatewayTokenSigner]:
    """Provide gateway keys without mutating the singleton trust settings."""
    clear_jwks_cache()
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk.update({"kid": "gateway-test-key", "alg": "RS256", "use": "sig"})
    signer = GatewayTokenSigner(
        private_key=private_key,
        public_jwks={"keys": [jwk]},
        jwks_url="https://oathkeeper.test/.well-known/jwks.json",
        issuer="https://oathkeeper.test/",
        audience="fastapi-template-test",
    )
    yield signer
    clear_jwks_cache()


# COPIER:PROFILE-INTEGRATION-END
# COPIER:PROFILE-DEMO-BEGIN
@pytest.fixture
def tenant_factory(
    session: AsyncSession,
) -> Callable[..., Awaitable[tuple[Organization, User]]]:
    """Create and commit one tenant membership seed using the shared session."""

    async def create_tenant(
        organization_name: str,
        user_name: str,
        email: str,
        *,
        kratos_identity_id: UUID | None = None,
        additional_organization_ids: list[UUID] | None = None,
    ) -> tuple[Organization, User]:
        organization = Organization(name=organization_name)
        user = User(name=user_name, email=email, kratos_identity_id=kratos_identity_id)
        session.add_all([organization, user])
        await session.flush()
        assert organization.id is not None
        assert user.id is not None
        session.add(Membership(user_id=user.id, organization_id=organization.id))
        for organization_id in additional_organization_ids or []:
            session.add(Membership(user_id=user.id, organization_id=organization_id))
        await session.commit()
        return organization, user

    return create_tenant


@pytest.fixture
def provider_identity_factory(
    session: AsyncSession,
) -> Callable[[UUID, str, str], Awaitable[ProviderIdentity]]:
    """Opt in to exact external-identity links for integration tests."""

    async def create_provider_identity(user_id: UUID, issuer: str, subject: str) -> ProviderIdentity:
        identity = ProviderIdentity(user_id=user_id, issuer=issuer, subject=subject)
        session.add(identity)
        await session.commit()
        return identity

    return create_provider_identity


def _statement_table_names(from_clause: FromClause) -> set[str]:
    """Name every table a FROM clause reads, joins included."""
    if isinstance(from_clause, Join):
        return _statement_table_names(from_clause.left) | _statement_table_names(from_clause.right)
    name: object = getattr(from_clause, "name", None)
    return {name} if isinstance(name, str) else set()


@pytest.fixture
def count_identity_queries(engine: AsyncEngine) -> Callable[[], contextlib.AbstractContextManager[dict[str, int]]]:
    """Count identity and membership SELECTs inside isolated measurement scopes."""

    @contextlib.contextmanager
    def measure() -> Iterator[dict[str, int]]:
        counts = {"kratos": 0, "provider": 0, "membership": 0}

        def before_cursor_execute(*event_args: object) -> None:
            execution_context = event_args[4]
            compiled = getattr(execution_context, "compiled", None)
            compiled_statement = getattr(compiled, "statement", None)
            if compiled_statement is None or not getattr(compiled_statement, "is_select", False):
                return
            tables: set[str] = set()
            for from_clause in compiled_statement.get_final_froms():
                tables.update(_statement_table_names(from_clause))
            predicate = str(compiled_statement.whereclause)
            if "app_user" in tables and "kratos_identity_id" in predicate:
                counts["kratos"] += 1
            elif "provider_identity" in tables and "issuer" in predicate and "subject" in predicate:
                counts["provider"] += 1
            elif "membership" in tables and "user_id" in predicate and "organization_id" in predicate:
                counts["membership"] += 1

        event.listen(engine.sync_engine, "before_cursor_execute", before_cursor_execute)
        try:
            yield counts
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", before_cursor_execute)

    return measure


@pytest.fixture
def count_member_queries(engine: AsyncEngine) -> Callable[[], contextlib.AbstractContextManager[dict[str, int]]]:
    """Count SELECTs that load member user records inside isolated measurement scopes.

    Identity resolution reads users without memberships, and authorization and
    organization visibility join memberships without selecting user columns.
    """

    @contextlib.contextmanager
    def measure() -> Iterator[dict[str, int]]:
        counts = {"members": 0}

        def before_cursor_execute(*event_args: object) -> None:
            execution_context = event_args[4]
            compiled = getattr(execution_context, "compiled", None)
            compiled_statement = getattr(compiled, "statement", None)
            if compiled_statement is None or not getattr(compiled_statement, "is_select", False):
                return
            tables: set[str] = set()
            for from_clause in compiled_statement.get_final_froms():
                tables.update(_statement_table_names(from_clause))
            selected_tables = {
                getattr(getattr(column, "table", None), "name", None) for column in compiled_statement.selected_columns
            }
            if "membership" in tables and "app_user" in selected_tables:
                counts["members"] += 1

        event.listen(engine.sync_engine, "before_cursor_execute", before_cursor_execute)
        try:
            yield counts
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", before_cursor_execute)

    return measure


@pytest.fixture
async def org_a_with_user_a(
    tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
) -> tuple[Organization, User]:
    return await tenant_factory("Organization A", "User A", "user_a@example.com")


@pytest.fixture
async def org_b_with_user_b(
    tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
) -> tuple[Organization, User]:
    return await tenant_factory("Organization B", "User B", "user_b@example.com")


# COPIER:PROFILE-DEMO-END
def _coordination_dir(tmp_path_factory: pytest.TempPathFactory, project_name: str) -> Path:
    """Return this pytest run's shared Compose coordination directory.

    xdist workers share the parent of their ``popen-gwX`` basetemp. Serial runs
    use their own basetemp. A child keyed by the run's Compose project name
    keeps markers and locks isolated even when a basetemp is reused.
    """
    basetemp = tmp_path_factory.getbasetemp()
    run_root = basetemp.parent if os.environ.get("PYTEST_XDIST_WORKER") else basetemp
    coordination_dir = run_root / project_name
    coordination_dir.mkdir(parents=True, exist_ok=True)
    return coordination_dir


DOCKER_TIMEOUT_SECONDS = 30.0
DOCKER_PAUSE_SECONDS = 0.5
DOCKER_SETUP_ATTEMPTS = 3
# Written by database_url and removed by docker_services' last worker.
POSTGRES_PORT_FILENAME = "postgres_port.txt"


# =============================================================================
# pytest-xdist Docker Coordination
# =============================================================================


@pytest.fixture(scope="session")
def docker_compose_project_name(testrun_uid: str) -> str:
    """Return a safe, deterministic Compose name shared by this pytest run.

    pytest-xdist supplies one run ID to every worker and a fresh ID to each
    serial invocation. Hashing it avoids Compose naming failures from custom
    IDs while keeping every worker on the same project.

    Returns:
        A lowercase project name that satisfies Docker Compose naming rules.
    """
    run_id_hash = hashlib.sha256(testrun_uid.encode("utf-8")).hexdigest()
    return f"pytest_{run_id_hash[:32]}"


def _execute_setup_command(docker_compose: DockerComposeExecutor, setup_command: str) -> None:
    """Retry Compose ``up`` only when a host port is already in use."""
    command_tokens = setup_command.split()
    if not command_tokens or command_tokens[0] != "up":
        docker_compose.execute(setup_command)
        return

    for attempt in range(DOCKER_SETUP_ATTEMPTS):
        try:
            docker_compose.execute(setup_command)
        except Exception as error:
            collision = "address already in use" in str(error).casefold()
            if not collision or attempt + 1 == DOCKER_SETUP_ATTEMPTS:
                raise
        else:
            return


@pytest.fixture(scope="session")
def docker_services(  # noqa: PLR0913 - pytest fixture params can't be restructured
    *,
    docker_compose_command: str,
    docker_compose_file: str,
    docker_compose_project_name: str,
    docker_setup: str | Sequence[str],
    docker_cleanup: str | Sequence[str],
    tmp_path_factory: pytest.TempPathFactory,
) -> Generator[Services]:
    """Start Compose once and reference-count workers in this pytest run.

    Only the first worker starts Docker Compose. A host-port collision on an
    ``up`` command gets up to three attempts; other failures propagate. Workers
    register after startup succeeds, and the last worker removes readiness,
    port and count markers.

    A failed startup leaves no worker registration. A failed final cleanup still
    invalidates the run's markers so a later run cannot reuse them.

    Args:
        docker_compose_command: Docker compose command (e.g., "docker compose")
        docker_compose_file: Path to docker-compose.yml
        docker_compose_project_name: Shared project name across workers
        docker_setup: One Docker setup command or a sequence of commands
        docker_cleanup: One Docker cleanup command or a sequence of commands
        tmp_path_factory: pytest temp path factory for cross-worker coordination

    Yields:
        Services object from pytest-docker for port lookups
    """
    docker_compose = DockerComposeExecutor(docker_compose_command, docker_compose_file, docker_compose_project_name)

    coordination_dir = _coordination_dir(tmp_path_factory, docker_compose_project_name)
    lock_file = coordination_dir / "docker_startup.lock"
    ready_file = coordination_dir / "docker_ready.txt"
    refcount_file = coordination_dir / "docker_refcount.txt"
    port_file = coordination_dir / POSTGRES_PORT_FILENAME

    # Start Compose before registering this worker, so failed setup is retryable.
    with filelock.FileLock(lock_file):
        if not ready_file.exists():
            if docker_setup:
                setup_commands = [docker_setup] if isinstance(docker_setup, str) else docker_setup
                for setup_cmd in setup_commands:
                    _execute_setup_command(docker_compose, setup_cmd)
            ready_file.write_text("ready")

        count = int(refcount_file.read_text()) if refcount_file.exists() else 0
        refcount_file.write_text(str(count + 1))

    # All workers can now use the services
    yield Services(docker_compose)

    # Only the last registered worker cleans Compose up and invalidates markers.
    with filelock.FileLock(lock_file):
        count = int(refcount_file.read_text()) if refcount_file.exists() else 1
        count -= 1
        if count == 0:
            try:
                if docker_cleanup:
                    cleanup_commands = [docker_cleanup] if isinstance(docker_cleanup, str) else docker_cleanup
                    for cleanup_cmd in cleanup_commands:
                        docker_compose.execute(cleanup_cmd)
            finally:
                ready_file.unlink(missing_ok=True)
                port_file.unlink(missing_ok=True)
                refcount_file.unlink(missing_ok=True)
        else:
            refcount_file.write_text(str(count))


# =============================================================================
# pytest-xdist Database Isolation Helpers
# =============================================================================


def get_worker_database_name(worker_id: str) -> str:
    """Return database name for xdist worker.

    For pytest-xdist, each worker (gw0, gw1, etc.) gets its own database
    to prevent data conflicts during parallel test execution.

    Args:
        worker_id: pytest-xdist worker ID ("master" when not using xdist)

    Returns:
        Database name: "app_test" for master, "app_test_gw0" etc. for workers
    """
    if worker_id == "master" or not worker_id:
        return "app_test"
    return f"app_test_{worker_id}"


def create_database_if_not_exists(host: str, port: int, db_name: str) -> None:
    """Create database using sync psycopg connection to postgres database.

    Handles race conditions where multiple workers may try to create the
    same database simultaneously by catching DuplicateDatabase errors.

    Args:
        host: PostgreSQL host
        port: PostgreSQL port
        db_name: Name of database to create
    """
    conn_str = f"host={host} port={port} user=app password=app dbname=postgres"
    # Another worker may have created it first - suppress that specific error
    with (
        psycopg.connect(conn_str, autocommit=True) as conn,
        contextlib.suppress(psycopg.errors.DuplicateDatabase),
    ):
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))


def drop_database_if_exists(host: str, port: int, db_name: str) -> None:
    """Drop database at session end for cleanup.

    Terminates any active connections to the database before dropping.

    Args:
        host: PostgreSQL host
        port: PostgreSQL port
        db_name: Name of database to drop
    """
    conn_str = f"host={host} port={port} user=app password=app dbname=postgres"
    with psycopg.connect(conn_str, autocommit=True) as conn:
        # Terminate active connections to the database
        conn.execute(
            sql.SQL("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s"),
            (db_name,),
        )
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(db_name)))


@pytest.fixture(scope="session")
def database_url(
    docker_ip: str,
    docker_services: Services,
    docker_compose_project_name: str,
    worker_id: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> Generator[str]:
    """Get database URL with per-worker isolation and shared Docker container.

    Uses FileLock to ensure only one worker starts Docker Compose.
    All workers share the same Postgres container but get separate databases.
    The port cache shares docker_services' run directory and is removed by its
    last worker.

    For pytest-xdist compatibility, creates a separate database for each worker:
    - master (no xdist): app_test
    - gw0: app_test_gw0
    - gw1: app_test_gw1
    - etc.

    Sets DATABASE_URL environment variable for Alembic migrations (which run in
    subprocess), but does NOT mutate the global settings singleton to preserve
    pytest-xdist compatibility. Individual test sessions create fresh Settings
    instances via test_settings fixture.

    Args:
        docker_ip: Docker host IP from docker_services
        docker_services: pytest-docker services fixture
        worker_id: pytest-xdist worker ID ("master" when not using xdist)
        tmp_path_factory: pytest temp path factory for cross-worker coordination

    Yields:
        Database URL for test Postgres instance
    """
    coordination_dir = _coordination_dir(tmp_path_factory, docker_compose_project_name)
    lock_file = coordination_dir / "postgres.lock"
    port_file = coordination_dir / POSTGRES_PORT_FILENAME

    with filelock.FileLock(lock_file):
        if port_file.exists():
            # Another worker already started Docker - read the port
            port = int(port_file.read_text())
        else:
            # First worker - start Docker and save port
            port = docker_services.port_for("postgres", POSTGRES_PORT)

            def is_responsive() -> bool:
                # A bare TCP connect is not enough: Docker's port proxy accepts
                # on the host port before Postgres in the container is ready
                # (and the image restarts the server after initdb), so only a
                # real login proves the server can take connections.
                conn_str = f"host={docker_ip} port={port} user=app password=app dbname=postgres"
                try:
                    psycopg.connect(conn_str, connect_timeout=SOCKET_TIMEOUT_SECONDS).close()
                except psycopg.OperationalError:
                    return False
                return True

            docker_services.wait_until_responsive(
                timeout=DOCKER_TIMEOUT_SECONDS,
                pause=DOCKER_PAUSE_SECONDS,
                check=is_responsive,
            )
            port_file.write_text(str(port))

    # Get worker-specific database name
    db_name = get_worker_database_name(worker_id)

    # Create the database if it doesn't exist
    create_database_if_not_exists(docker_ip, port, db_name)

    # Build URL with worker-specific database
    url = f"postgresql+psycopg://app:app@{docker_ip}:{port}/{db_name}"
    os.environ["DATABASE_URL"] = url

    yield url

    # Cleanup: drop worker database (skip for master to allow debugging)
    if worker_id != "master":
        drop_database_if_exists(docker_ip, port, db_name)


@pytest.fixture(scope="session")
def redis_url(
    docker_ip: str,
    docker_services: Services,
) -> str:
    """Get Redis URL from Docker Compose service.

    Safe to call from any xdist worker — docker_services already coordinates
    container startup via refcounting, and port_for() is a read-only lookup.
    """
    port = docker_services.port_for("redis", REDIS_PORT)

    def is_responsive() -> bool:
        try:
            socket.create_connection((docker_ip, port), timeout=SOCKET_TIMEOUT_SECONDS).close()
        except OSError:
            return False
        return True

    docker_services.wait_until_responsive(
        timeout=DOCKER_TIMEOUT_SECONDS,
        pause=DOCKER_PAUSE_SECONDS,
        check=is_responsive,
    )

    return f"redis://{docker_ip}:{port}/0"


@pytest.fixture(scope="session")
def alembic_config(database_url: str) -> Config:
    # Find alembic.ini at project root (3 levels up from conftest.py)
    project_root = Path(__file__).parent.parent.parent
    alembic_ini_path = project_root / "alembic.ini"

    config = Config(str(alembic_ini_path))
    config.set_main_option("sqlalchemy.url", database_url)
    return config


@pytest.fixture(scope="session")
def alembic_engine(database_url: str) -> Generator[Engine]:
    engine = create_engine(database_url)
    yield engine
    engine.dispose()


def run_migrations(config: Config, engine: Engine) -> None:
    with engine.connect() as connection:
        config.attributes["connection"] = connection
        try:
            command.upgrade(config, "head")
        finally:
            config.attributes.pop("connection", None)
        connection.commit()


async def delete_all_rows(engine: AsyncEngine) -> None:
    """Delete all rows from all tables in reverse FK order.

    Faster than TRUNCATE CASCADE for near-empty tables between tests:
    - Uses ROW EXCLUSIVE locks (not ACCESS EXCLUSIVE)
    - No CASCADE lock propagation to referencing tables
    - Allows concurrent deletes from parallel xdist workers without blocking
    """
    tables = list(reversed(SQLModel.metadata.sorted_tables))
    if not tables:
        return
    async with engine.begin() as connection:
        for table in tables:
            await connection.execute(table.delete())


@pytest.fixture(scope="session")
async def engine(
    database_url: str,
    alembic_config: Config,
    alembic_engine: Engine,
) -> AsyncGenerator[AsyncEngine]:
    """Create async database engine for test session.

    This fixture is pytest-xdist compatible: each app fixture receives this
    worker-specific engine and session maker through app.state.

    Args:
        database_url: Worker-specific database URL from database_url fixture
        alembic_config: Alembic configuration
        alembic_engine: Sync engine for running migrations

    Yields:
        AsyncEngine for this test worker's database
    """
    # Run migrations on the worker's database
    await asyncio.to_thread(run_migrations, alembic_config, alembic_engine)

    # Create async engine for this worker (NullPool avoids connection leaks)
    test_engine = create_async_engine(database_url, poolclass=NullPool)

    yield test_engine

    # Cleanup
    await delete_all_rows(test_engine)
    await test_engine.dispose()


@pytest.fixture
def session_maker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


@pytest.fixture
async def session(
    session_maker: async_sessionmaker[AsyncSession],
    reset_db: None,  # noqa: ARG001 - Ensure DB reset happens first
) -> AsyncGenerator[AsyncSession]:
    """Provide a database session for tests that need direct database access."""
    async with session_maker() as session:
        yield session


@pytest.fixture(autouse=True)
async def reset_db(engine: AsyncEngine) -> None:
    """Delete all rows between tests for isolation.

    Uses DELETE in reverse FK order instead of TRUNCATE CASCADE to avoid
    ACCESS EXCLUSIVE locks and allow concurrent xdist workers.
    """
    await delete_all_rows(engine)


@pytest.fixture
def app(
    engine: AsyncEngine,
    session_maker: async_sessionmaker[AsyncSession],
    database_url: str,
    request: pytest.FixtureRequest,
) -> FastAPI:
    """Build one isolated app configured for the current xdist database."""
    test_settings_factory: Callable[..., Settings] = request.getfixturevalue("test_settings_factory")
    configuration = test_settings_factory(database_url=database_url)
    application = create_app(configuration)
    application.state.engine = engine
    application.state.async_session_maker = session_maker
    return application


# COPIER:PROFILE-INTEGRATION-BEGIN
@pytest.fixture
def authenticated_app(
    engine: AsyncEngine,
    session_maker: async_sessionmaker[AsyncSession],
    database_url: str,
) -> FastAPI:
    """Build the app behind ``authenticated_client``, with authentication on.

    Copy module settings so a real provider from ``.env``, or one a test patches
    in, reaches AuthMiddleware without changing the settings singleton.
    """
    configuration = app_settings.model_copy(
        update={
            "database_url": database_url,
            "enforce_tenant_isolation": True,
            # COPIER:PUBLIC-BEGIN
            "public_single_tenant": False,
            # COPIER:PUBLIC-END
        },
    )
    application = create_app(configuration)
    application.state.engine = engine
    application.state.async_session_maker = session_maker
    return application


# COPIER:PROFILE-INTEGRATION-END
# COPIER:PROFILE-DEMO-BEGIN
class TestAuthMiddleware(BaseHTTPMiddleware):
    """Test middleware that injects a test user and tenant context into all requests.

    Supports header-based user and organization specification for test isolation:
    - X-Test-User-ID: UUID of the user to authenticate as
    - X-Test-Org-ID: UUID of the organization to scope to

    If headers are not provided, uses default test user.
    """

    async def dispatch(
        self,
        request: Request,
        call_next: RequestResponseEndpoint,
    ) -> Response:
        """Inject test user and tenant context into request state.

        Phase 4 update: Also injects Oathkeeper-style headers (X-User-ID, X-Email, X-Selected-Org)
        so that get_user_from_headers dependency can validate organization membership.

        Checks for X-Test-User-ID and X-Test-Org-ID headers to allow tests to
        specify which user is making the request. If headers are provided, uses
        those values. Otherwise uses default test user.

        Looks up the user's actual role from the database for proper RBAC testing.
        """
        # Try to get user and org from headers (for role-based testing)
        user_id_header = request.headers.get("X-Test-User-ID")
        org_id_header = request.headers.get("X-Test-Org-ID")

        if user_id_header and org_id_header:
            # Test-specified user
            test_user = CurrentUser(
                id=UUID(user_id_header),
                subject=user_id_header,
                issuer=None,
                email="test@example.com",
                organization_id=UUID(org_id_header),
            )
        else:
            # Default fallback test user
            test_user = CurrentUser(
                id=UUID("00000000-0000-0000-0000-000000000001"),
                subject="00000000-0000-0000-0000-000000000001",
                issuer=None,
                email="testuser@example.com",
                organization_id=UUID("00000000-0000-0000-0000-000000000000"),
            )

        # Phase 4: Inject Oathkeeper-style headers for get_user_from_headers validation
        # Modify the scope's headers list directly (lowercase keys as per ASGI spec)
        scope = request.scope
        headers_list = list(scope["headers"])
        headers_list.append((b"x-user-id", str(test_user.id).encode()))
        headers_list.append((b"x-email", test_user.email.encode()))
        if test_user.organization_id:
            headers_list.append((b"x-selected-org", str(test_user.organization_id).encode()))
        scope["headers"] = headers_list

        request.state.user = test_user

        # Look up the user's actual role from the database for proper RBAC testing
        async with request.app.state.async_session_maker() as session:
            result = await session.execute(
                select(col(Membership.role))
                .where(col(Membership.user_id) == test_user.id)
                .where(col(Membership.organization_id) == test_user.organization_id)
            )
            user_role = result.scalar_one_or_none()

            # Default to OWNER if no membership exists (for backwards compatibility with fixtures)
            if user_role is None:
                user_role = MembershipRole.OWNER

            # Set tenant context with actual role from database
            organization_id = test_user.organization_id
            if organization_id is None:
                msg = "TestAuthMiddleware requires an organization for tenant context"
                raise RuntimeError(msg)
            request.state.tenant = TenantContext(
                organization_id=organization_id,
                user_id=test_user.id,
                role=user_role,
            )

        return await call_next(request)


# COPIER:PROFILE-DEMO-END
# COPIER:PROFILE-INTEGRATION-BEGIN
def remove_auth_middleware(application: FastAPI) -> None:
    """Drop any AuthMiddleware that ``create_app()`` opted into."""
    auth_middleware_cls: object = AuthMiddleware
    application.user_middleware = [m for m in application.user_middleware if m.cls != auth_middleware_cls]


# COPIER:PROFILE-INTEGRATION-END
# COPIER:PROFILE-DEMO-BEGIN
async def wait_for_session_blocker(
    session_maker: async_sessionmaker[AsyncSession],
    waiter_pid: int,
    blocker_pid: int,
) -> None:
    """Wait a bounded time for one test connection to block on another."""
    deadline = asyncio.get_running_loop().time() + 5
    while asyncio.get_running_loop().time() < deadline:
        async with session_maker() as observer:
            blocked = await observer.scalar(
                text("SELECT :blocker_pid = ANY(pg_blocking_pids(:waiter_pid))"),
                {"waiter_pid": waiter_pid, "blocker_pid": blocker_pid},
            )
        if blocked:
            return
        await asyncio.sleep(0.01)
    pytest.fail(f"PostgreSQL backend {waiter_pid} did not block on {blocker_pid}")


async def snapshot_tenant_state(session_maker: async_sessionmaker[AsyncSession]) -> list[object]:
    """Read persisted tenant state in a fresh session for denial assertions."""
    async with session_maker() as session:
        counts = [
            await session.scalar(select(func.count()).select_from(model))
            for model in (Organization, Membership, Document, User)
        ]
        organizations = list(
            (
                await session.execute(
                    select(col(Organization.id), col(Organization.name), col(Organization.enabled)).order_by(
                        col(Organization.id)
                    )
                )
            ).all()
        )
        memberships = list(
            (
                await session.execute(select(col(Membership.id), col(Membership.role)).order_by(col(Membership.id)))
            ).all()
        )
        activity_ids = list((await session.scalars(select(col(ActivityLog.id)).order_by(col(ActivityLog.id)))).all())
    return [counts, organizations, memberships, activity_ids]


def _install_test_auth(application: FastAPI) -> None:
    """Install test identity injection on one factory-created application."""
    # COPIER:PROFILE-INTEGRATION-BEGIN

    async def get_user_from_headers_test_override(
        parsed_headers: Annotated[tuple[UUID, str, UUID | None], Depends(_parse_user_headers)],
    ) -> CurrentUser:
        user_id, email, organization_id = parsed_headers
        return CurrentUser(
            id=user_id,
            subject=str(user_id),
            issuer=None,
            email=email,
            organization_id=organization_id,
        )

    application.dependency_overrides[get_user_from_headers] = get_user_from_headers_test_override
    # The real middleware would reset request.state.user after the test identity is set.
    remove_auth_middleware(application)
    # COPIER:PROFILE-INTEGRATION-END
    application.add_middleware(TestAuthMiddleware)


# COPIER:PROFILE-DEMO-END
# COPIER:PROFILE-DEMO-BEGIN
@pytest.fixture
async def client_bypass_auth(
    app: FastAPI,
) -> AsyncGenerator[AsyncClient]:
    """Test client that injects Oathkeeper-style auth headers.

    Simulates Oathkeeper API gateway by injecting X-User-ID and X-Email headers
    that the backend expects from the header-based authentication.

    Default test user:
    - X-User-ID: 00000000-0000-0000-0000-000000000001
    - X-Email: testuser@example.com
    """

    _install_test_auth(app)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # COPIER:PROFILE-INTEGRATION-BEGIN
        # Inject default Oathkeeper headers for all requests
        # Phase 4: Added X-Selected-Org header for organization context
        client.headers.update(
            {
                "X-User-ID": "00000000-0000-0000-0000-000000000001",
                "X-Email": "testuser@example.com",
                "X-Selected-Org": "00000000-0000-0000-0000-000000000000",
            }
        )
        # COPIER:PROFILE-INTEGRATION-END
        yield client

    app.dependency_overrides.clear()


# COPIER:PROFILE-DEMO-END
# COPIER:PROFILE-INTEGRATION-BEGIN
@pytest.fixture
async def authenticated_client(
    authenticated_app: FastAPI,
) -> AsyncGenerator[AsyncClient]:
    """Test client that keeps AuthMiddleware and requires valid JWT tokens.

    Use this fixture for tests that need to verify auth behavior. Set Authorization
    header with a valid JWT token.

    Example:
        async def test_protected_endpoint(authenticated_client):
            response = await authenticated_client.get(
                "/protected",
                headers={"Authorization": f"Bearer {valid_token}"}
            )
            assert response.status_code == 200
    """

    transport = ASGITransport(app=authenticated_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client

    authenticated_app.dependency_overrides.clear()


# COPIER:PROFILE-INTEGRATION-END


# COPIER:PROFILE-DEMO-BEGIN
@pytest.fixture
def seed_user(session_maker: async_sessionmaker[AsyncSession]) -> SeedUser:
    """Create and commit one user through the service, shaped like the API response."""

    async def seed(name: str, email: str) -> dict[str, Any]:
        async with session_maker() as session:
            user = await create_user(session, UserCreate(name=name, email=email))
            response = UserRead.model_validate(user).model_dump(mode="json")
            await session.commit()
        return response

    return seed


@pytest.fixture
async def test_user(seed_user: SeedUser) -> dict[str, Any]:
    """Create a test user and return user data.

    Uses an email distinct from the default test user's.
    """
    return await seed_user("Test User", "fixture-test-user@example.com")


@pytest.fixture
async def test_organization(client: AsyncClient) -> dict[str, Any]:
    """Create a test organization and return organization data.

    Note: Uses client_bypass_auth which bypasses AuthMiddleware,
    so no membership creation is needed for the default test user.
    """
    response = await client.post(
        "/organizations",
        json={"name": "Test Organization"},
    )
    assert response.status_code == HTTPStatus.CREATED
    organization_data = response.json()
    assert isinstance(organization_data, dict)
    return organization_data


@pytest.fixture
async def multiple_users(seed_user: SeedUser) -> list[dict[str, Any]]:
    """Create multiple test users with varying data."""
    return [await seed_user(f"User {i}", f"user{i}@example.com") for i in range(3)]


@pytest.fixture
async def user_with_org(
    client: AsyncClient,
    test_user: dict[str, Any],
    test_organization: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Create a user with an organization membership."""
    # Create membership
    membership_response = await client.post(
        "/memberships",
        json={
            "user_id": test_user["id"],
            "organization_id": test_organization["id"],
        },
        headers=created_org_headers(test_organization["id"]),
    )
    assert membership_response.status_code == HTTPStatus.CREATED

    # Return user and org
    return test_user, test_organization


@pytest.fixture(autouse=True)
async def default_auth_user_in_org(
    session_maker: async_sessionmaker[AsyncSession],
    reset_db: None,  # noqa: ARG001 - Ensure DB is reset before creating default user/org
) -> None:
    """Create default test user, org, and membership for auth context.

    Since reset_db deletes all rows, we INSERT directly without existence
    checks. Uses a single flush + commit instead of 3 SELECT/INSERT/COMMIT cycles.
    """
    test_org_id = UUID("00000000-0000-0000-0000-000000000000")
    test_user_id = UUID("00000000-0000-0000-0000-000000000001")

    async with session_maker() as session:
        # Why: sqlmodel's presence hides some AsyncSession proxy methods from
        # mypy (same suppression as services/membership_service.py flush).
        session.add_all(
            [
                User(id=test_user_id, email="testuser@example.com", name="Test User"),
                Organization(id=test_org_id, name="Test Organization"),
            ]
        )
        await session.flush()
        session.add(
            Membership(
                user_id=test_user_id,
                organization_id=test_org_id,
                role=MembershipRole.OWNER,
            )
        )
        await session.commit()


# COPIER:PROFILE-DEMO-END
# COPIER:PROFILE-INTEGRATION-BEGIN
# =============================================================================
# HTTP Client Mock Fixtures for Auth Tests
# =============================================================================


def _admin_connection(database_url: str) -> psycopg.Connection:
    """Open an autocommit owner connection to the current xdist worker database."""
    dsn = make_url(database_url).set(drivername="postgresql").render_as_string(hide_password=False)
    return psycopg.connect(dsn, autocommit=True)


@contextlib.contextmanager
def _login(database_url: str, name: str, attributes: LiteralString = "") -> Iterator[str]:
    """Create a disposable SCRAM login with only base database connectivity."""
    password = secrets.token_urlsafe(32)
    async_url = make_url(database_url).set(username=name, password=password)
    database_name = async_url.database
    if database_name is None:
        msg = "test database name is unavailable"
        raise RuntimeError(msg)
    with _admin_connection(database_url) as admin:
        admin.execute(
            sql.SQL("CREATE ROLE {} LOGIN " + attributes + " PASSWORD {}").format(
                sql.Identifier(name), sql.Literal(password)
            )
        )
        try:
            admin.execute(
                sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                    sql.Identifier(database_name), sql.Identifier(name)
                )
            )
            admin.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(sql.Identifier(name)))
        except BaseException:
            admin.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(name)))
            admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(name)))
            raise
    try:
        yield async_url.render_as_string(hide_password=False)
    finally:
        with _admin_connection(database_url) as admin:
            admin.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(name)))
            admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(name)))


@dataclass(frozen=True)
class PrivilegedAuditSessions:
    """Dedicated service and CLI database sessions for append-only audit tests."""

    service: async_sessionmaker[AsyncSession]
    cli: async_sessionmaker[AsyncSession]
    service_login: str
    cli_login: str


@pytest.fixture
async def privileged_audit_sessions(database_url: str) -> AsyncGenerator[PrivilegedAuditSessions]:
    """Provision two real non-owner logins with event-only INSERT privileges."""
    service_login = f"audit_service_{uuid4().hex}"
    cli_login = f"audit_cli_{uuid4().hex}"
    engines: list[AsyncEngine] = []
    with contextlib.ExitStack() as login_stack:
        service_url = login_stack.enter_context(_login(database_url, service_login))
        cli_url = login_stack.enter_context(_login(database_url, cli_login))
        with _admin_connection(database_url) as admin:
            for login in (service_login, cli_login):
                identifier = sql.Identifier(login)
                admin.execute(
                    sql.SQL(
                        "GRANT INSERT (action, resource_type, resource_id, details) ON TABLE public.activity_log TO {}"
                    ).format(identifier)
                )
                admin.execute(
                    sql.SQL("GRANT SELECT (id, created_at, updated_at) ON TABLE public.activity_log TO {}").format(
                        identifier
                    )
                )
                admin.execute(
                    sql.SQL("GRANT SELECT (id, enabled), UPDATE (enabled) ON TABLE public.organization TO {}").format(
                        identifier
                    )
                )
            isolation_row = admin.execute(
                """
                WITH RECURSIVE reachable(role_oid) AS (
                    SELECT role.oid
                    FROM pg_catalog.pg_roles AS role
                    WHERE role.rolname = ANY(%s)
                    UNION
                    SELECT membership.roleid
                    FROM pg_catalog.pg_auth_members AS membership
                    JOIN reachable ON reachable.role_oid = membership.member
                ), audit_logins AS (
                    SELECT role.rolname
                    FROM pg_catalog.pg_roles AS role
                    WHERE role.rolname = ANY(%s)
                )
                SELECT
                    NOT EXISTS (
                        SELECT 1
                        FROM pg_catalog.pg_roles AS gateway_group
                        JOIN reachable ON reachable.role_oid = gateway_group.oid
                        WHERE gateway_group.rolname = 'gateway_policy_operators'
                    )
                    AND NOT EXISTS (
                        SELECT 1
                        FROM pg_catalog.pg_class AS relation
                        JOIN pg_catalog.pg_namespace AS namespace ON namespace.oid = relation.relnamespace
                        CROSS JOIN audit_logins AS login
                        WHERE namespace.nspname = 'public'
                          AND relation.relname LIKE 'gateway_%%'
                          AND relation.relkind IN ('r', 'p', 'v', 'm', 'f')
                          AND (
                              has_table_privilege(login.rolname, relation.oid, 'SELECT')
                              OR has_table_privilege(login.rolname, relation.oid, 'INSERT')
                              OR has_table_privilege(login.rolname, relation.oid, 'UPDATE')
                              OR has_table_privilege(login.rolname, relation.oid, 'DELETE')
                              OR has_table_privilege(login.rolname, relation.oid, 'TRUNCATE')
                              OR has_table_privilege(login.rolname, relation.oid, 'TRIGGER')
                              OR has_any_column_privilege(login.rolname, relation.oid, 'SELECT')
                              OR has_any_column_privilege(login.rolname, relation.oid, 'INSERT')
                              OR has_any_column_privilege(login.rolname, relation.oid, 'UPDATE')
                          )
                    ) AS isolated
                """,
                ([service_login, cli_login], [service_login, cli_login]),
            ).fetchone()
            assert isolation_row is not None
            assert isolation_row[0] is True
        makers: list[async_sessionmaker[AsyncSession]] = []
        try:
            for url in (service_url, cli_url):
                engine = create_async_engine(url, poolclass=NullPool, hide_parameters=True)
                engines.append(engine)
                makers.append(async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession))
            yield PrivilegedAuditSessions(makers[0], makers[1], service_login, cli_login)
        finally:
            for engine in engines:
                await engine.dispose()


@pytest.fixture
def mock_http_client_factory() -> MockHTTPClientFactory:
    """Factory for creating properly configured mock HTTP clients.

    Creates mock HTTP clients that correctly implement the async context manager
    protocol to avoid RuntimeWarnings from unawaited coroutines.

    Usage:
        def test_auth0_success(mock_http_client_factory):
            mock_client = mock_http_client_factory(
                get_response={"sub": "user-123", "email": "test@example.com"},
                get_status=200,
            )
            with patch("fastapi_template.core.auth.http_client", return_value=mock_client):
                # test code

    Args:
        get_response: JSON response for GET requests
        post_response: JSON response for POST requests
        get_status: HTTP status code for GET responses (default: 200)
        post_status: HTTP status code for POST responses (default: 200)
        get_side_effect: Exception to raise on GET (for error testing)
        post_side_effect: Exception to raise on POST (for error testing)

    Returns:
        Factory function that creates configured mock clients
    """

    def _create_mock(  # noqa: PLR0913 - factory needs all params for flexibility
        *,
        get_response: dict[str, Any] | None = None,
        post_response: dict[str, Any] | None = None,
        get_status: int = 200,
        post_status: int = 200,
        get_side_effect: Exception | None = None,
        post_side_effect: Exception | None = None,
    ) -> MagicMock:
        mock_client = AsyncMock()

        # Configure async context manager properly to avoid RuntimeWarnings
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__ = AsyncMock(return_value=None)

        # Configure GET
        if get_side_effect:
            mock_client.get = AsyncMock(side_effect=get_side_effect)
        else:
            get_mock_response = MagicMock()
            get_mock_response.status_code = get_status
            get_mock_response.json.return_value = get_response or {}
            get_mock_response.raise_for_status = MagicMock()
            mock_client.get = AsyncMock(return_value=get_mock_response)

        # Configure POST
        if post_side_effect:
            mock_client.post = AsyncMock(side_effect=post_side_effect)
        else:
            post_mock_response = MagicMock()
            post_mock_response.status_code = post_status
            post_mock_response.json.return_value = post_response or {}
            post_mock_response.raise_for_status = MagicMock()
            mock_client.post = AsyncMock(return_value=post_mock_response)

        return mock_client

    return _create_mock


# COPIER:PROFILE-INTEGRATION-END


@pytest.fixture
async def client(
    app: FastAPI,
) -> AsyncGenerator[AsyncClient]:
    """HTTP client for one isolated application."""

    # COPIER:PROFILE-DEMO-BEGIN
    _install_test_auth(app)
    # COPIER:PROFILE-DEMO-END

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # COPIER:PROFILE-INTEGRATION-BEGIN
        # Oathkeeper-style identity headers; a request may override them.
        client.headers.update(
            {
                "X-User-ID": "00000000-0000-0000-0000-000000000001",
                "X-Email": "testuser@example.com",
                "X-Selected-Org": "00000000-0000-0000-0000-000000000000",
            }
        )
        # COPIER:PROFILE-INTEGRATION-END
        yield client

    app.dependency_overrides.clear()


# COPIER:PROFILE-ORY-BEGIN
@dataclass(frozen=True)
class GatewayPolicySeed:
    """Committed policy rows for one identity/service integration case."""

    subject_id: UUID
    identity_id: UUID
    service_row_id: UUID
    service_id: str
    email: str


@dataclass(frozen=True)
class GatewayPolicySeedOptions:
    """Optional row values for a committed policy fixture seed."""

    service_id: str = "api"
    required_role: str = "member"
    roles: tuple[str, ...] = ("member",)
    denied: bool = False
    state: GatewaySubjectState = GatewaySubjectState.ACTIVE
    sync_status: GatewaySyncStatus = GatewaySyncStatus.RESOLVED
    identity_id: UUID | None = None
    email: str | None = None


GatewayPolicyFactory = Callable[..., Awaitable[GatewayPolicySeed]]


@pytest.fixture
def gateway_policy_factory(session_maker: async_sessionmaker[AsyncSession]) -> GatewayPolicyFactory:
    """Seed explicit subject/service policy without creating a tenant mapping."""

    async def create(options: GatewayPolicySeedOptions | None = None) -> GatewayPolicySeed:
        selected = options if options is not None else GatewayPolicySeedOptions()
        selected_identity = selected.identity_id or uuid4()
        selected_email = selected.email or f"gateway-{selected_identity.hex}@example.com"
        async with session_maker() as session, session.begin():
            service = await session.scalar(
                select(GatewayService).where(col(GatewayService.service_id) == selected.service_id).with_for_update()
            )
            if service is None:
                service = GatewayService(
                    service_id=selected.service_id,
                    required_role=selected.required_role,
                    enabled=True,
                )
                session.add(service)
                await session.flush()
            subject = GatewaySubject(
                kratos_identity_id=selected_identity,
                invited_email=selected_email,
                state=selected.state,
                invitation_expires_at=datetime.now(UTC) + timedelta(days=1),
                roles=list(selected.roles),
                remote_sync_status=selected.sync_status,
            )
            session.add(subject)
            await session.flush()
            if subject.id is None or service.id is None:
                message = "gateway test policy IDs were not assigned"
                raise RuntimeError(message)
            if selected.denied:
                session.add(GatewayDeny(subject_id=subject.id, service_id=service.id, denied=True))
            return GatewayPolicySeed(
                subject.id,
                selected_identity,
                service.id,
                selected.service_id,
                selected_email,
            )

    return create


@dataclass
class KratosIdentityTransport:
    """HTTPX transport backed by captured pinned Kratos identity response shapes."""

    templates: dict[str, dict[str, object]]
    identities: dict[str, dict[str, object]]
    requests: list[tuple[str, str]]
    fail_session_revocation: bool = False
    # Kratos v26.2.0 answers 404 when an identity has no session rows to delete.
    sessionless: bool = False
    # Identities still holding a session created before the last revocation.
    live_sessions: set[str] = dataclasses.field(default_factory=set)

    def add_identity(
        self,
        identity_id: UUID,
        email: str,
        template_name: str = "active",
        *,
        email_verified: bool = False,
    ) -> None:
        identity = copy.deepcopy(self.templates[template_name])
        identity["id"] = str(identity_id)
        traits = identity.get("traits")
        if isinstance(traits, dict):
            traits["email"] = email
        addresses = identity.get("verifiable_addresses")
        if isinstance(addresses, list):
            for address in addresses:
                if isinstance(address, dict) and address.get("via") == "email":
                    address["value"] = email
                    address["verified"] = email_verified
        self.identities[str(identity_id)] = identity

    def complete_enrollment(self, identity_id: UUID) -> None:
        """Do what the invitee does: set a password and verify the address."""
        identity = self.identities[str(identity_id)]
        credentials = cast(dict[str, dict[str, object]], identity["credentials"])
        credentials["password"]["config"] = {"hashed_password": "synthetic-hash"}
        for address in cast(list[dict[str, object]], identity["verifiable_addresses"]):
            address["verified"] = True

    async def _create(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads((await request.aread()).decode("utf-8"))
        email = payload["traits"]["email"].casefold()
        if any(
            cast(dict[str, str], known["traits"])["email"].casefold() == email for known in self.identities.values()
        ):
            return httpx.Response(409, json={"error": {"id": "conflict"}})
        identity_id = uuid4()
        self.add_identity(identity_id, payload["traits"]["email"], "unverified")
        # Kratos derives password identifiers from the schema, with no hash yet.
        credentials = cast(dict[str, dict[str, object]], self.identities[str(identity_id)]["credentials"])
        credentials["password"]["config"] = {}
        return httpx.Response(201, json={"id": str(identity_id)})

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.method, request.url.path))
        if request.method == "POST" and request.url.path == "/admin/identities":
            return await self._create(request)
        if request.method == "POST" and request.url.path == "/admin/recovery/code":
            return httpx.Response(
                200,
                json={
                    "recovery_code": "synthetic-recovery-code-canary",
                    "recovery_link": "http://localhost:5173/recovery?flow=synthetic",
                },
            )
        identity_key = request.url.path.removeprefix("/admin/identities/").removesuffix("/sessions")
        identity = self.identities.get(identity_key)
        if identity is None:
            return httpx.Response(404, json={"error": {"id": "not_found"}})
        return await self._existing(request, identity)

    async def _existing(self, request: httpx.Request, identity: dict[str, object]) -> httpx.Response:
        if request.method == "DELETE":
            if request.url.path.endswith("/sessions") and self.sessionless:
                return httpx.Response(404, json={"error": {"id": "not_found"}})
            if request.url.path.endswith("/sessions") and self.fail_session_revocation:
                return httpx.Response(503, json={"error": {"id": "unavailable"}})
            if request.url.path.endswith("/sessions"):
                self.live_sessions.discard(str(identity["id"]))
            if not request.url.path.endswith("/sessions"):
                del self.identities[str(identity["id"])]
            return httpx.Response(204)
        if request.method == "PATCH":
            payload = json.loads((await request.aread()).decode("utf-8"))
            # Kratos accepts only a JSON Patch document here.
            if not isinstance(payload, list):
                return httpx.Response(400, json={"error": {"id": "bad_request"}})
            identity["state"] = payload[0]["value"]
        visible = copy.deepcopy(identity)
        if request.url.params.get("include_credential") != "password":
            cast(dict[str, dict[str, object]], visible["credentials"])["password"].pop("config", None)
        return httpx.Response(200, json=visible)

    @contextlib.asynccontextmanager
    async def client(self, timeout: float = 3.0) -> AsyncGenerator[httpx.AsyncClient]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.handle), timeout=timeout) as client:
            yield client


@pytest.fixture
def kratos_identity_transport(monkeypatch: pytest.MonkeyPatch) -> KratosIdentityTransport:
    """Patch the real private HTTP boundary with captured identity responses."""
    fixture_path = Path(__file__).parent / "fixtures/kratos_identity.json"
    captured = json.loads(fixture_path.read_text(encoding="utf-8"))
    templates = cast(dict[str, dict[str, object]], captured)
    transport = KratosIdentityTransport(templates=templates, identities={}, requests=[])
    monkeypatch.setattr(kratos_admin, "http_client", transport.client)
    return transport


@pytest.fixture
def gateway_policy_deadlines(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    """Allow deterministic short policy deadlines for timeout and outage tests."""

    def set_deadline(seconds: float) -> None:
        monkeypatch.setattr(policy_service, "POLICY_DECISION_TIMEOUT_SECONDS", seconds)

    return set_deadline


@dataclass(frozen=True)
class GatewayOperatorSessions:
    """Three isolated connections: operator A, operator B, and an untrusted login."""

    operator_a: async_sessionmaker[AsyncSession]
    operator_b: async_sessionmaker[AsyncSession]
    unauthorized: async_sessionmaker[AsyncSession]
    logins: tuple[str, str, str]


POLICY_GRANTS = sql.SQL("GRANT SELECT, INSERT, UPDATE ON TABLE gateway_service, gateway_subject TO {}")


@pytest.fixture
async def gateway_operator_sessions(
    database_url: str,
) -> AsyncGenerator[GatewayOperatorSessions]:
    """Provision worker-owned SCRAM logins for authenticated audit attribution."""
    group_name = "gateway_policy_operators"
    logins: tuple[str, str, str] = (
        f"gateway_op_{uuid4().hex}",
        f"gateway_op_{uuid4().hex}",
        f"gateway_op_{uuid4().hex}",
    )
    engines: list[AsyncEngine] = []
    makers: list[async_sessionmaker[AsyncSession]] = []
    with contextlib.ExitStack() as login_stack:
        urls = [login_stack.enter_context(_login(database_url, login)) for login in logins]
        with _admin_connection(database_url) as connection:
            # Every xdist worker shares the cluster-wide group; the loser of this
            # create race is allowed to keep using the pre-existing group.
            connection.execute(
                "DO $$ BEGIN CREATE ROLE gateway_policy_operators NOLOGIN; "
                "EXCEPTION WHEN duplicate_object OR unique_violation THEN NULL; END $$"
            )
            for index, login in enumerate(logins):
                identifier = sql.Identifier(login)
                connection.execute(sql.SQL("GRANT DELETE ON TABLE gateway_subject TO {}").format(identifier))
                connection.execute(
                    sql.SQL(
                        "GRANT SELECT, INSERT, UPDATE ON TABLE app_user, gateway_subject, "
                        "gateway_service, gateway_deny, gateway_remote_intent TO {}"
                    ).format(identifier)
                )
                connection.execute(sql.SQL("GRANT SELECT, INSERT ON TABLE activity_log TO {}").format(identifier))
                connection.execute(POLICY_GRANTS.format(identifier))
                if index < 2:
                    connection.execute(sql.SQL("GRANT {} TO {}").format(sql.Identifier(group_name), identifier))
        try:
            for url in urls:
                engine = create_async_engine(url, poolclass=NullPool, hide_parameters=True)
                engines.append(engine)
                makers.append(async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession))
            yield GatewayOperatorSessions(makers[0], makers[1], makers[2], logins)
        finally:
            for engine in engines:
                await engine.dispose()
            with _admin_connection(database_url) as connection:
                for login in logins[:2]:
                    connection.execute(
                        sql.SQL("REVOKE {} FROM {}").format(sql.Identifier(group_name), sql.Identifier(login))
                    )


# COPIER:PROFILE-ORY-END
