"""Integration test for OpenTelemetry span emission through the real lifespan.

Proves end-to-end that with ``OTEL_ENABLED=true`` a request to ``/health``
produces a FastAPI server span plus a child span for its database query.
The factory app's lifespan creates the engine and request session maker, and
tracing instruments that same app-owned engine.

The real ``BatchSpanProcessor``/``OTLPSpanExporter`` pipeline is still
constructed against an unreachable endpoint; an ``InMemorySpanExporter`` is
attached alongside it to observe the finished spans.

Requires Docker Postgres (started by tests/docker-compose.yml) and the
``otel`` extra (``uv sync --extra otel``).
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Protocol, cast
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from fastapi_template.core.config import Settings
from fastapi_template.db import session as db_session
from fastapi_template.main import create_app, lifespan

if TYPE_CHECKING:
    from opentelemetry.sdk.trace import TracerProvider

OTEL_EXTRA_REASON = "requires the otel extra: uv sync --extra otel"
sdk_trace = pytest.importorskip("opentelemetry.sdk.trace", reason=OTEL_EXTRA_REASON)
sdk_export = pytest.importorskip("opentelemetry.sdk.trace.export", reason=OTEL_EXTRA_REASON)
sdk_in_memory = pytest.importorskip(
    "opentelemetry.sdk.trace.export.in_memory_span_exporter",
    reason=OTEL_EXTRA_REASON,
)
otel_trace = pytest.importorskip("opentelemetry.trace", reason=OTEL_EXTRA_REASON)


class _TracingModule(Protocol):
    def setup_tracing(self, app: FastAPI) -> TracerProvider:
        """Instrument the supplied app and database engines."""


tracing = cast(_TracingModule, pytest.importorskip("fastapi_template.core.tracing", reason=OTEL_EXTRA_REASON))

pytestmark = [pytest.mark.integration, pytest.mark.otel]

UNREACHABLE_OTLP_ENDPOINT = "http://127.0.0.1:4317"
PROBE_SERVICE_NAME = "tracing-span-probe"


# Override autouse fixtures that depend on the shared test DB schema -- the
# lifespan builds its own engine from settings.database_url.
@pytest.fixture(autouse=True)
def reset_db() -> None:
    """No-op: lifespan manages its own engine; no schema/rows needed."""


@pytest.fixture(autouse=True)
async def default_auth_user_in_org() -> None:
    """No-op: lifespan manages its own engine; no schema/rows needed."""


def _build_probe_app(configuration: Settings) -> FastAPI:
    """Build a fresh factory app wired to the real lifespan and /health."""
    # This probe skips schema setup, so it must not provision the shared actor.
    # COPIER:PUBLIC-BEGIN
    configuration = configuration.model_copy(update={"public_single_tenant": False})
    # COPIER:PUBLIC-END
    return create_app(configuration)


async def test_health_request_emits_server_span_with_db_child_span(
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Bound the shutdown flush's export retries against the unreachable collector.
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_TIMEOUT", "1")
    configuration = Settings(
        app_name=PROBE_SERVICE_NAME,
        DATABASE_URL=database_url,
        OTEL_ENABLED=True,
        OTEL_EXPORTER_OTLP_ENDPOINT=UNREACHABLE_OTLP_ENDPOINT,
    )
    app = _build_probe_app(configuration)
    # Under uvicorn, Starlette builds the middleware stack on the lifespan
    # scope before startup runs; tracing must still take effect afterwards.
    app.middleware_stack = app.build_middleware_stack()
    exporter = sdk_in_memory.InMemorySpanExporter()

    async with lifespan(app):
        # COPIER:PUBLIC-BEGIN
        assert getattr(app.state, "single_tenant_identity", None) is None
        # COPIER:PUBLIC-END
        assert isinstance(app.state.tracer_provider, sdk_trace.TracerProvider)
        app.state.tracer_provider.add_span_processor(sdk_export.SimpleSpanProcessor(exporter))
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/health")
        spans = exporter.get_finished_spans()

    assert response.status_code == 200
    server_spans = [span for span in spans if span.kind == otel_trace.SpanKind.SERVER and "/health" in span.name]
    assert len(server_spans) == 1
    server_span = server_spans[0]
    assert server_span.resource.attributes["service.name"] == PROBE_SERVICE_NAME
    db_spans = [
        span
        for span in spans
        if span.parent is not None
        and span.parent.span_id == server_span.context.span_id
        and "SELECT" in span.name.upper()
    ]
    assert len(db_spans) == 1
    assert db_spans[0].context.trace_id == server_span.context.trace_id


def test_setup_tracing_instruments_background_module_engine() -> None:
    """OTel covers background sessions that still use db.session.engine."""
    app = create_app(Settings(OTEL_ENABLED=True))
    request_engine = object()
    app.state.engine = SimpleNamespace(sync_engine=request_engine)

    with (
        patch("opentelemetry.instrumentation.fastapi.FastAPIInstrumentor.instrument_app"),
        patch("opentelemetry.instrumentation.httpx.HTTPXClientInstrumentor.instrument"),
        patch("opentelemetry.instrumentation.sqlalchemy.SQLAlchemyInstrumentor.instrument") as instrument_database,
    ):
        tracer_provider = tracing.setup_tracing(app)

    instrument_database.assert_called_once_with(
        engines=[request_engine, db_session.engine.sync_engine],
        tracer_provider=tracer_provider,
    )
    tracer_provider.shutdown()
