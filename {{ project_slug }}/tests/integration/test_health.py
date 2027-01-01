"""Tests for health check endpoints including error path coverage."""

from collections.abc import Generator
from http import HTTPStatus
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from slowapi import Limiter
from slowapi.util import get_remote_address
from sqlalchemy.exc import DatabaseError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from {{ project_slug }}.db.session import get_session


@pytest.mark.asyncio
async def test_default_rate_limit_only_covers_direct_routes(
    client: AsyncClient,
    app: FastAPI,
) -> None:
    """Characterize default-limit coverage for direct, included, and mounted routes."""
    app.state.limiter = Limiter(
        key_func=get_remote_address,
        default_limits=["1/minute"],
        storage_uri="memory://",
    )

    docs_responses = [await client.get("/docs") for _ in range(2)]
    assert [response.status_code for response in docs_responses] == [
        HTTPStatus.OK,
        HTTPStatus.TOO_MANY_REQUESTS,
    ]

    for path in ("/health", "/ping", "/healthz", "/metrics/"):
        responses = [await client.get(path) for _ in range(2)]
        assert [response.status_code for response in responses] == [
            HTTPStatus.OK,
            HTTPStatus.OK,
        ]
        if path == "/health":
            assert [response.json() for response in responses] == [
                {"status": "ok"},
                {"status": "ok"},
            ]


@pytest.fixture
def failing_health_execute(
    client: AsyncClient,
    session: AsyncSession,
    app: FastAPI,
) -> Generator[AsyncMock]:
    """Route readiness through the test session and observe its awaited query."""
    assert not client.is_closed

    async def get_session_override() -> AsyncSession:
        return session

    with (
        patch.dict(app.dependency_overrides, {get_session: get_session_override}),
        patch.object(session, "execute", new_callable=AsyncMock) as execute,
    ):
        yield execute


@pytest.mark.asyncio
async def test_ping(client: AsyncClient) -> None:
    """Ping endpoint returns pong message."""
    response = await client.get("/ping")

    assert response.status_code == HTTPStatus.OK
    assert response.json() == {"message": "pong"}


@pytest.mark.asyncio
async def test_health_success(client: AsyncClient) -> None:
    """Health endpoint returns ok status when database is healthy."""
    response = await client.get("/health")

    assert response.status_code == HTTPStatus.OK
    assert response.json() == {"status": "ok"}


@pytest.mark.asyncio
async def test_healthz_success(client: AsyncClient) -> None:
    """Liveness endpoint returns ok status without touching the database."""
    response = await client.get("/healthz")

    assert response.status_code == HTTPStatus.OK
    assert response.json() == {"status": "ok"}


class TestHealthErrorPaths:
    """Test error handling paths in health endpoint."""

    @pytest.mark.asyncio
    async def test_healthz_returns_200_when_health_returns_503(
        self,
        client: AsyncClient,
        failing_health_execute: AsyncMock,
    ) -> None:
        """Liveness stays healthy while readiness fails on a dead database."""
        failing_health_execute.side_effect = OperationalError(None, None, Exception("connection refused"))

        healthz_response = await client.get("/healthz")
        failing_health_execute.assert_not_awaited()
        health_response = await client.get("/health")

        assert healthz_response.status_code == HTTPStatus.OK
        assert healthz_response.json() == {"status": "ok"}
        assert health_response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
        failing_health_execute.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_health_returns_503_on_timeout(
        self,
        client: AsyncClient,
        failing_health_execute: AsyncMock,
    ) -> None:
        """Health endpoint returns 503 when database times out."""
        failing_health_execute.side_effect = TimeoutError()

        response = await client.get("/health")

        assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
        assert response.json()["detail"] == "Database timeout"
        failing_health_execute.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_health_returns_503_on_operational_error(
        self,
        client: AsyncClient,
        failing_health_execute: AsyncMock,
    ) -> None:
        """Health endpoint returns 503 when database connection fails."""
        failing_health_execute.side_effect = OperationalError(None, None, Exception("connection refused"))

        response = await client.get("/health")

        assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
        assert response.json()["detail"] == "Database unavailable"
        failing_health_execute.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_health_returns_503_on_database_error(
        self,
        client: AsyncClient,
        failing_health_execute: AsyncMock,
    ) -> None:
        """Health endpoint returns 503 on generic database error."""
        failing_health_execute.side_effect = DatabaseError(None, None, Exception("query failed"))

        response = await client.get("/health")

        assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
        assert response.json()["detail"] == "Database error"
        failing_health_execute.assert_awaited_once()


class TestHealthLogging:
    """Test logging behavior in health endpoint."""

    @pytest.mark.asyncio
    async def test_health_logs_success_with_timing(self, client: AsyncClient) -> None:
        """Health check logs success with response time."""
        with patch("{{ project_slug }}.api.health.logger") as mock_logger:
            response = await client.get("/health")

            assert response.status_code == HTTPStatus.OK
            mock_logger.info.assert_called()
            call_args = mock_logger.info.call_args
            assert call_args[0][0] == "health_check_success"
            assert "db_response_time_ms" in call_args[1]["extra"]

    @pytest.mark.asyncio
    async def test_health_logs_timeout_warning(
        self,
        client: AsyncClient,
        failing_health_execute: AsyncMock,
    ) -> None:
        """Health check logs warning on timeout."""
        failing_health_execute.side_effect = TimeoutError()

        with patch("{{ project_slug }}.api.health.logger") as mock_logger:
            response = await client.get("/health")

            assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
            mock_logger.warning.assert_called()
            call_args = mock_logger.warning.call_args
            assert call_args[0][0] == "health_check_timeout"
        failing_health_execute.assert_awaited_once()
