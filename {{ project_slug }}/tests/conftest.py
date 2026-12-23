"""Pytest fixtures for async API testing with Postgres + Alembic.

This module provides pytest-xdist compatible fixtures for parallel test execution.
Each xdist worker gets its own database (app_test_gw0, app_test_gw1, etc.) to
prevent data conflicts between parallel test runs.
"""

import asyncio
import contextlib
import json
import os
import socket
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from pathlib import Path
from typing import Annotated, Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import filelock
import jwt
import jwt.algorithms
import psycopg
import pytest
from alembic import command
from alembic.config import Config
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Depends, Request
from httpx import ASGITransport, AsyncClient
from psycopg import sql
from pytest_docker.plugin import DockerComposeExecutor, Services
from sqlalchemy import create_engine, select
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool
from sqlmodel import SQLModel, col
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

from {{ project_slug }}.core.auth import (
    AuthMiddleware,
    CurrentUser,
    _parse_user_headers,
    clear_jwks_cache,
    get_user_from_headers,
)
from {{ project_slug }}.core.config import settings as app_settings
from {{ project_slug }}.core.tenants import TenantContext
{% if not auth_enabled and not multi_tenant %}from {{ project_slug }}.core.tenants import TenantIsolationMiddleware as PublicTenantMiddleware
{% endif %}from {{ project_slug }}.db import session as db_session
from {{ project_slug }}.db.session import create_session_maker, get_session
from {{ project_slug }}.main import app
from {{ project_slug }}.models.membership import Membership, MembershipRole
from {{ project_slug }}.models.organization import Organization
from {{ project_slug }}.models.user import User

# Import settings fixtures for test isolation and pytest-xdist compatibility
from {{ project_slug }}.tests.fixtures.settings import (  # noqa: F401
    test_settings,
    test_settings_factory,
    test_settings_with_activity_logging_disabled,
    test_settings_with_auth,
    test_settings_with_storage,
)

MockHTTPClientFactory = Callable[..., MagicMock]

# Port constants
POSTGRES_PORT = 5432
REDIS_PORT = 6379
SOCKET_TIMEOUT_SECONDS = 1


{% if not auth_enabled and not multi_tenant %}@pytest.fixture(autouse=True)
def ordinary_app_stack(monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    """Run every test on the ordinary stack, whatever the ambient .env says.

    A rendered public-mode .env makes main.py register TenantIsolationMiddleware
    on the shared app at import time, so flipping settings is not enough. The
    registration is removed for the test and the original list restored after,
    which also discards middleware that client fixtures add. Modules that test
    public mode opt out by overriding this fixture.
    """
    monkeypatch.setattr(app_settings, "public_single_tenant", False)
    monkeypatch.setattr(app_settings, "enforce_tenant_isolation", True)
    registered = list(app.user_middleware)
    app.user_middleware = [m for m in registered if m.cls is not PublicTenantMiddleware]
    app.middleware_stack = None
    yield
    app.user_middleware = registered
    app.middleware_stack = None


{% endif %}@dataclass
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
async def org_a_with_user_a(
    tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
) -> tuple[Organization, User]:
    return await tenant_factory("Organization A", "User A", "user_a@example.com")


@pytest.fixture
async def org_b_with_user_b(
    tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
) -> tuple[Organization, User]:
    return await tenant_factory("Organization B", "User B", "user_b@example.com")


def _coordination_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Directory shared by this test session's xdist workers, and only by them.

    Under xdist each worker's basetemp is ``pytest-N/popen-gwX``, so its parent
    ``pytest-N`` is unique to the session. Without xdist the basetemp is
    ``pytest-N`` itself, and its parent is the machine-wide
    ``/tmp/pytest-of-<user>`` shared by every run; coordination files there
    (e.g. a saved Postgres port) leak into later runs and point them at a dead
    container.
    """
    basetemp = tmp_path_factory.getbasetemp()
    return basetemp.parent if os.environ.get("PYTEST_XDIST_WORKER") else basetemp


DOCKER_TIMEOUT_SECONDS = 30.0
DOCKER_PAUSE_SECONDS = 0.5


# =============================================================================
# pytest-xdist Docker Coordination
# =============================================================================


@pytest.fixture(scope="session")
def docker_compose_project_name(tmp_path_factory: pytest.TempPathFactory) -> str:
    """Generate a consistent Docker project name shared across all xdist workers.

    By default, pytest-docker uses os.getpid() for the project name, which causes
    each xdist worker to create its own Docker network. This exhausts Docker's
    default address pool (~16 networks) when running with many parallel workers.

    This fixture uses FileLock to coordinate: the first worker generates a project
    name and saves it to a shared file; subsequent workers read from that file.

    Args:
        tmp_path_factory: pytest temp path factory for cross-worker coordination

    Returns:
        A consistent project name like "pytest_abc123" shared across all workers
    """
    # Get root tmp dir shared across workers
    root_tmp = _coordination_dir(tmp_path_factory)
    lock_file = root_tmp / "docker_project.lock"
    name_file = root_tmp / "docker_project_name.txt"

    with filelock.FileLock(lock_file):
        if name_file.exists():
            # Another worker already generated the name - read it
            return name_file.read_text().strip()
        # First worker - generate a unique project name based on the shared tmp dir
        # Use the tmp dir basename which is consistent across workers (pytest-XXX)
        project_name = f"pytest_{root_tmp.name}"
        name_file.write_text(project_name)
        return project_name


@pytest.fixture(scope="session")
def docker_services(  # noqa: PLR0913 - pytest fixture params can't be restructured
    *,
    docker_compose_command: str,
    docker_compose_file: str,
    docker_compose_project_name: str,
    docker_setup: str,
    docker_cleanup: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> Generator[Services]:
    """Start Docker Compose services with xdist-safe coordination.

    This fixture overrides pytest-docker's docker_services to add FileLock
    coordination. Only the first worker starts Docker Compose; other workers
    wait for the startup file marker and then connect to the existing container.

    Uses reference counting to track active workers - the last worker to finish
    performs the cleanup.

    Args:
        docker_compose_command: Docker compose command (e.g., "docker compose")
        docker_compose_file: Path to docker-compose.yml
        docker_compose_project_name: Shared project name across workers
        docker_setup: Docker setup command (e.g., "up --build --wait")
        docker_cleanup: Docker cleanup command (e.g., "down -v")
        tmp_path_factory: pytest temp path factory for cross-worker coordination

    Yields:
        Services object from pytest-docker for port lookups
    """
    docker_compose = DockerComposeExecutor(docker_compose_command, docker_compose_file, docker_compose_project_name)

    # Get root tmp dir shared across workers
    root_tmp = _coordination_dir(tmp_path_factory)
    lock_file = root_tmp / "docker_startup.lock"
    ready_file = root_tmp / "docker_ready.txt"
    refcount_file = root_tmp / "docker_refcount.txt"

    # Startup: increment refcount and start Docker if first worker
    with filelock.FileLock(lock_file):
        # Increment reference count
        count = int(refcount_file.read_text()) if refcount_file.exists() else 0
        count += 1
        refcount_file.write_text(str(count))

        if not ready_file.exists():
            # First worker - start Docker
            if docker_setup:
                setup_commands = [docker_setup] if isinstance(docker_setup, str) else docker_setup
                for setup_cmd in setup_commands:
                    docker_compose.execute(setup_cmd)
            ready_file.write_text("ready")

    # All workers can now use the services
    yield Services(docker_compose)

    # Teardown: decrement refcount and cleanup if last worker
    with filelock.FileLock(lock_file):
        count = int(refcount_file.read_text()) if refcount_file.exists() else 1
        count -= 1
        refcount_file.write_text(str(count))

        if count == 0:
            # Last worker - clean up Docker
            if docker_cleanup:
                cleanup_commands = [docker_cleanup] if isinstance(docker_cleanup, str) else docker_cleanup
                for cleanup_cmd in cleanup_commands:
                    docker_compose.execute(cleanup_cmd)
            # Clean up marker files for next test run
            ready_file.unlink(missing_ok=True)
            refcount_file.unlink(missing_ok=True)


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
    docker_services: object,
    worker_id: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> Generator[str]:
    """Get database URL with per-worker isolation and shared Docker container.

    Uses FileLock to ensure only one worker starts Docker Compose.
    All workers share the same Postgres container but get separate databases.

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
    # Get root tmp dir shared across workers for coordination files
    root_tmp = _coordination_dir(tmp_path_factory)
    lock_file = root_tmp / "postgres.lock"
    port_file = root_tmp / "postgres_port.txt"

    with filelock.FileLock(lock_file):
        if port_file.exists():
            # Another worker already started Docker - read the port
            port = int(port_file.read_text())
        else:
            # First worker - start Docker and save port
            port = docker_services.port_for("postgres", POSTGRES_PORT)  # type: ignore[attr-defined]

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

            docker_services.wait_until_responsive(  # type: ignore[attr-defined]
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
    url = f"postgresql+asyncpg://app:app@{docker_ip}:{port}/{db_name}"
    os.environ["DATABASE_URL"] = url

    yield url

    # Cleanup: drop worker database (skip for master to allow debugging)
    if worker_id != "master":
        drop_database_if_exists(docker_ip, port, db_name)


@pytest.fixture(scope="session")
def redis_url(
    docker_ip: str,
    docker_services: object,
) -> str:
    """Get Redis URL from Docker Compose service.

    Safe to call from any xdist worker — docker_services already coordinates
    container startup via refcounting, and port_for() is a read-only lookup.
    """
    port = docker_services.port_for("redis", REDIS_PORT)  # type: ignore[attr-defined]

    def is_responsive() -> bool:
        try:
            socket.create_connection((docker_ip, port), timeout=SOCKET_TIMEOUT_SECONDS).close()
        except OSError:
            return False
        return True

    docker_services.wait_until_responsive(  # type: ignore[attr-defined]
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
    config.set_main_option(
        "sqlalchemy.url",
        database_url.replace("postgresql+asyncpg", "postgresql+psycopg"),
    )
    return config


@pytest.fixture(scope="session")
def alembic_engine(database_url: str) -> Generator[Engine]:
    url = make_url(database_url)
    if url.drivername.endswith("asyncpg"):
        url = url.set(drivername=url.drivername.replace("asyncpg", "psycopg"))
    engine = create_engine(url)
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

    This fixture is pytest-xdist compatible: it does NOT mutate the global
    db_session.engine or db_session.async_session_maker. Instead, tests
    use the fixtures directly and client fixtures inject them into app.state.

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

    # Update global session maker to use test engine for backward compatibility
    # with code that accesses db_session.async_session_maker directly
    # (e.g., activity_logging.py, tenants.py)
    db_session.engine = test_engine
    db_session.async_session_maker = create_session_maker(test_engine)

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
        call_next: Any,  # noqa: ANN401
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
                email="test@example.com",
                organization_id=UUID(org_id_header),
            )
        else:
            # Default fallback test user
            test_user = CurrentUser(
                id=UUID("00000000-0000-0000-0000-000000000001"),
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
            request.state.tenant = TenantContext(
                organization_id=test_user.organization_id,  # type: ignore[arg-type]
                user_id=test_user.id,
                role=user_role,
            )

        return await call_next(request)


@pytest.fixture
async def client_bypass_auth(
    engine: AsyncEngine,
    session_maker: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[AsyncClient]:
    """Test client that injects Oathkeeper-style auth headers.

    Simulates Oathkeeper API gateway by injecting X-User-ID and X-Email headers
    that the backend expects from the header-based authentication.

    Default test user:
    - X-User-ID: 00000000-0000-0000-0000-000000000001
    - X-Email: testuser@example.com
    """

    async def get_session_override() -> AsyncGenerator[AsyncSession]:
        async with session_maker() as session:
            yield session

    # Set app.state for pytest-xdist compatibility (lifespan pattern)
    app.state.engine = engine
    app.state.async_session_maker = session_maker

    # Override session dependency
    app.dependency_overrides[get_session] = get_session_override

    # Phase 4: Override get_user_from_headers to bypass org membership validation in tests
    # TestAuthMiddleware already validates membership when setting request.state.user
    async def get_user_from_headers_test_override(
        parsed_headers: Annotated[tuple[UUID, str, UUID | None], Depends(_parse_user_headers)],
    ) -> CurrentUser:
        """Test override that skips database membership validation.

        TestAuthMiddleware already ensures the default test user has a valid
        membership to the test organization. This override bypasses the database
        query while still parsing headers correctly.

        For tests that override headers (X-User-ID, X-Email), we construct a new
        CurrentUser from the parsed headers rather than using request.state.user.
        """
        user_id, email, organization_id = parsed_headers
        return CurrentUser(id=user_id, email=email, organization_id=organization_id)

    # We need both dependencies - parse headers normally, but skip DB validation
    app.dependency_overrides[get_user_from_headers] = get_user_from_headers_test_override

    # Reset middleware stack to allow modifications
    app.middleware_stack = None

    # Remove AuthMiddleware if present and add TestAuthMiddleware that injects test user
    app.user_middleware = [m for m in app.user_middleware if m.cls != AuthMiddleware]
    app.add_middleware(TestAuthMiddleware)

    # Need to rebuild the middleware stack
    app.middleware_stack = app.build_middleware_stack()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Inject default Oathkeeper headers for all requests
        # Phase 4: Added X-Selected-Org header for organization context
        client.headers.update(
            {
                "X-User-ID": "00000000-0000-0000-0000-000000000001",
                "X-Email": "testuser@example.com",
                "X-Selected-Org": "00000000-0000-0000-0000-000000000000",
            }
        )
        yield client

    app.dependency_overrides.clear()


@pytest.fixture
async def authenticated_client(
    engine: AsyncEngine,
    session_maker: async_sessionmaker[AsyncSession],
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

    async def get_session_override() -> AsyncGenerator[AsyncSession]:
        async with session_maker() as session:
            yield session

    # Set app.state for pytest-xdist compatibility (lifespan pattern)
    app.state.engine = engine
    app.state.async_session_maker = session_maker

    # Override session dependency
    app.dependency_overrides[get_session] = get_session_override

    # Reset middleware stack to allow modifications
    app.middleware_stack = None

    # Keep AuthMiddleware but rebuild stack to apply overrides
    app.middleware_stack = app.build_middleware_stack()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client

    app.dependency_overrides.clear()


@pytest.fixture
async def client(
    engine: AsyncEngine,
    session_maker: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[AsyncClient]:
    """HTTP client that injects Oathkeeper-style auth headers.

    Simulates Oathkeeper API gateway by injecting X-User-ID and X-Email headers
    that the backend expects from the header-based authentication.

    Default test user:
    - X-User-ID: 00000000-0000-0000-0000-000000000001
    - X-Email: testuser@example.com

    To test with different user:
        response = await client.get(
            "/users/123",
            headers={
                "X-User-ID": "different-user-id",
                "X-Email": "other@example.com"
            }
        )

    Note: These headers are automatically injected into all requests made
    through this client. Override by passing custom headers as shown above.
    """

    async def get_session_override() -> AsyncGenerator[AsyncSession]:
        async with session_maker() as session:
            yield session

    # Set app.state for pytest-xdist compatibility (lifespan pattern)
    app.state.engine = engine
    app.state.async_session_maker = session_maker

    # Override session dependency
    app.dependency_overrides[get_session] = get_session_override

    # Phase 4: Override get_user_from_headers to bypass org membership validation in tests
    # TestAuthMiddleware already validates membership when setting request.state.user
    async def get_user_from_headers_test_override(
        parsed_headers: Annotated[tuple[UUID, str, UUID | None], Depends(_parse_user_headers)],
    ) -> CurrentUser:
        """Test override that skips database membership validation.

        TestAuthMiddleware already ensures the default test user has a valid
        membership to the test organization. This override bypasses the database
        query while still parsing headers correctly.

        For tests that override headers (X-User-ID, X-Email), we construct a new
        CurrentUser from the parsed headers rather than using request.state.user.
        """
        user_id, email, organization_id = parsed_headers
        return CurrentUser(id=user_id, email=email, organization_id=organization_id)

    # We need both dependencies - parse headers normally, but skip DB validation
    app.dependency_overrides[get_user_from_headers] = get_user_from_headers_test_override

    # Reset middleware stack to allow modifications
    app.middleware_stack = None

    # Remove AuthMiddleware if present and add TestAuthMiddleware that injects test user
    app.user_middleware = [m for m in app.user_middleware if m.cls != AuthMiddleware]
    app.add_middleware(TestAuthMiddleware)

    # Need to rebuild the middleware stack
    app.middleware_stack = app.build_middleware_stack()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Inject default Oathkeeper headers for all requests
        # Phase 4: Added X-Selected-Org header for organization context
        client.headers.update(
            {
                "X-User-ID": "00000000-0000-0000-0000-000000000001",
                "X-Email": "testuser@example.com",
                "X-Selected-Org": "00000000-0000-0000-0000-000000000000",
            }
        )
        yield client

    app.dependency_overrides.clear()


@pytest.fixture
async def test_user(client: AsyncClient) -> dict[str, Any]:
    """Create a test user and return user data.

    Note: Uses a unique email to avoid conflict with the default test user
    created by default_auth_user_in_org fixture (testuser@example.com).
    """
    response = await client.post(
        "/users",
        json={
            "name": "Test User",
            "email": "fixture-test-user@example.com",
        },
    )
    assert response.status_code == HTTPStatus.CREATED
    return response.json()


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
    return response.json()


@pytest.fixture
async def multiple_users(client: AsyncClient) -> list[dict[str, Any]]:
    """Create multiple test users with varying data."""
    users = []
    for i in range(3):
        response = await client.post(
            "/users",
            json={
                "name": f"User {i}",
                "email": f"user{i}@example.com",
            },
        )
        assert response.status_code == HTTPStatus.CREATED
        users.append(response.json())
    return users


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


# =============================================================================
# HTTP Client Mock Fixtures for Auth Tests
# =============================================================================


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
            with patch("{{ project_slug }}.core.auth.http_client", return_value=mock_client):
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
