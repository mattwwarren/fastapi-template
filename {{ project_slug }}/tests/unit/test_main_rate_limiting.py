"""Tests for main.py's rate limiter storage backend selection."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import cast

import pytest
from fastapi import Request
from httpx import ASGITransport, AsyncClient
from limits.storage.memory import MemoryStorage
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded

from {{ project_slug }}.core.config import Settings
from {{ project_slug }}.main import _rate_limit_storage_uri, _route_limit, create_app


class TestRateLimitStorageUri:
    def test_returns_none_when_redis_url_unset(self, test_settings_factory: Callable[..., Settings]) -> None:
        result = _rate_limit_storage_uri(test_settings_factory(redis_url=None))

        assert result is None

    def test_returns_redis_url_when_set(self, test_settings_factory: Callable[..., Settings]) -> None:
        result = _rate_limit_storage_uri(test_settings_factory(redis_url="redis://user:pw@localhost:6379/0"))

        assert result == "redis://user:pw@localhost:6379/0"

    def test_warns_when_redis_url_unset(
        self, test_settings_factory: Callable[..., Settings], caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="{{ project_slug }}.main"):
            _rate_limit_storage_uri(test_settings_factory(redis_url=None))

        assert any("REDIS_URL" in r.message for r in caplog.records)

    def test_logs_info_with_redacted_url_when_redis_url_set(
        self, test_settings_factory: Callable[..., Settings], caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.INFO, logger="{{ project_slug }}.main"):
            _rate_limit_storage_uri(test_settings_factory(redis_url="redis://user:pw@localhost:6379/0"))

        messages = " ".join(r.getMessage() for r in caplog.records)
        assert "localhost:6379/0" in messages
        assert "user:pw" not in messages  # credentials must never be logged


class TestLimiterWiring:
    def test_limiter_storage_uri_matches_helper(self, test_settings_factory: Callable[..., Settings]) -> None:
        """Regression guard: the app-owned Limiter must be wired from the
        helper, not a second hand-rolled expression (R3-style guard, mirrors
        test_client.py's test_wires_pool_timeout_into_blocking_pool)."""
        configuration = test_settings_factory(redis_url="redis://user:pw@localhost:6379/0")
        limiter = create_app(configuration).state.limiter
        assert limiter._storage_uri == _rate_limit_storage_uri(configuration)

    def test_redis_timeout_and_in_memory_fallback_are_configured(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        configuration = test_settings_factory(redis_socket_connect_timeout=2, redis_socket_timeout=3)
        limiter = create_app(configuration).state.limiter
        assert limiter._storage_options == {
            "socket_connect_timeout": configuration.redis_socket_connect_timeout,
            "socket_timeout": configuration.redis_socket_timeout,
        }
        assert int(limiter._storage_options["socket_connect_timeout"]) > 0
        assert int(limiter._storage_options["socket_timeout"]) > 0
        assert limiter._in_memory_fallback_enabled is True
        assert len(limiter._in_memory_fallback) == 2

    def test_redis_outage_falls_back_to_in_memory_limits(self) -> None:
        class UnavailableStorage(MemoryStorage):
            def incr(self, key: str, expiry: float, amount: int = 1) -> int:
                raise ConnectionError

            def check(self) -> bool:
                return False

        def key_func(request: Request) -> str:
            return request.client.host if request.client else "client"

        def endpoint(_request: Request) -> None:
            return None

        outage_storage_options: dict[str, int] = {
            "socket_connect_timeout": 1,
            "socket_timeout": 1,
        }
        outage_limiter = Limiter(
            key_func=key_func,
            default_limits=["1/minute"],
            storage_uri="redis://127.0.0.1:1/0",
            storage_options=cast(dict[str, str], outage_storage_options),
            in_memory_fallback=["1/minute"],
            in_memory_fallback_enabled=True,
        )
        unavailable_storage = UnavailableStorage()
        outage_limiter._storage = unavailable_storage
        outage_limiter._limiter.storage = unavailable_storage
        scope = {
            "type": "http",
            "path": "/health",
            "method": "GET",
            "client": ("127.0.0.1", 1234),
            "headers": [],
        }

        outage_limiter._check_request_limit(Request(scope), endpoint)

        assert outage_limiter._storage_dead is True
        with pytest.raises(RateLimitExceeded):
            outage_limiter._check_request_limit(Request(scope), endpoint)

    async def test_redis_outage_falls_back_through_async_middleware(
        self,
        monkeypatch: pytest.MonkeyPatch,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        class UnavailableStorage(MemoryStorage):
            def incr(self, key: str, expiry: float, amount: int = 1) -> int:
                raise ConnectionError

            def check(self) -> bool:
                return False

        test_app = create_app(test_settings_factory())

        async def inline_threadpool(
            func: Callable[..., tuple[Callable[..., object] | None, bool, Exception | None]],
            *args: object,
        ) -> tuple[Callable[..., object] | None, bool, Exception | None]:
            return func(*args)

        monkeypatch.setattr("{{ project_slug }}.main.run_in_threadpool", inline_threadpool)
        outage_storage_options: dict[str, int] = {
            "socket_connect_timeout": 1,
            "socket_timeout": 1,
        }
        outage_limiter = Limiter(
            key_func=lambda request: request.client.host if request.client else "client",
            default_limits=["1/minute"],
            storage_uri="redis://127.0.0.1:1/0",
            storage_options=cast(dict[str, str], outage_storage_options),
            in_memory_fallback=["1/minute"],
            in_memory_fallback_enabled=True,
        )
        unavailable_storage = UnavailableStorage()
        outage_limiter._storage = unavailable_storage
        outage_limiter._limiter.storage = unavailable_storage
        test_app.state.limiter = outage_limiter

        @test_app.get("/_probe/rate-limit")
        async def health() -> dict[str, bool]:
            return {"ok": True}

        async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as client:
            first_response = await client.get("/_probe/rate-limit")
            second_response = await client.get("/_probe/rate-limit")

        assert first_response.status_code == 200
        assert second_response.status_code == 429

    async def test_per_route_limit_uses_the_app_owned_limiter(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        application = create_app(test_settings_factory(redis_url=None))

        def limited_endpoint(request: Request) -> dict[str, bool]:
            del request
            return {"ok": True}

        application.add_api_route(
            "/_probe/per-route-limit",
            _route_limit(application, "1/minute")(limited_endpoint),
            methods=["GET"],
        )

        async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client:
            first_response = await client.get("/_probe/per-route-limit")
            second_response = await client.get("/_probe/per-route-limit")

        assert first_response.status_code == 200
        assert second_response.status_code == 429
