"""Regression test pinning the verified middleware execution order.

Guards against main.py's module docstring drifting from
app.user_middleware again.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from fastapi_template import main as main_module

# COPIER:PUBLIC-IMPORT-BEGIN
from fastapi_template.core import tenants as tenants_module

# COPIER:PUBLIC-IMPORT-END
from fastapi_template.core.config import Settings
from fastapi_template.core.logging import LoggingMiddleware


def _middleware_classes(application: FastAPI) -> list[object]:
    classes: list[object] = []
    for middleware in application.user_middleware:
        if isinstance(middleware.cls, type):
            classes.append(middleware.cls)
    return classes


@pytest.mark.parametrize("enable_metrics", [False, True], ids=["without-metrics", "with-metrics"])
def test_active_middleware_executes_logging_ratelimit_reserved_guard_then_cors(
    enable_metrics: bool,
    test_settings_factory: Callable[..., Settings],
) -> None:
    """Starlette executes middleware in reverse of add order.

    Factory instances own their middleware registration; no module reload or
    global application surgery is needed.
    """
    application = main_module.create_app(test_settings_factory(enable_metrics=enable_metrics))
    assert _middleware_classes(application) == [
        LoggingMiddleware,
        main_module.AsyncRateLimitMiddleware,
        main_module.ReservedAdminNamespaceMiddleware,
        CORSMiddleware,
    ]


# COPIER:PUBLIC-BEGIN
@pytest.mark.parametrize(
    ("mode", "tenant_registered"),
    [
        # (public opt-in, isolation enforced, gateway trust configured)
        ((False, True, False), False),
        ((True, False, False), True),
        ((True, False, True), False),
    ],
    ids=["ordinary", "public", "gateway"],
)
def test_middleware_stack_for_tenant_mode(
    mode: tuple[bool, bool, bool],
    tenant_registered: bool,
    test_settings_factory: Callable[..., Settings],
) -> None:
    """Only the eligible generated mode registers tenant middleware, in position."""
    public_single_tenant, enforce_isolation, gateway_configured = mode
    candidate = test_settings_factory(
        public_single_tenant=public_single_tenant,
        enforce_tenant_isolation=enforce_isolation,
        auth_provider_type="none",
        oathkeeper_jwks_url="https://gateway.test/jwks.json" if gateway_configured else None,
        oathkeeper_issuer="https://gateway.test/" if gateway_configured else None,
        oathkeeper_audience="template-test" if gateway_configured else None,
    )
    application = main_module.create_app(candidate)
    tenant_stack = [tenants_module.TenantIsolationMiddleware] if tenant_registered else []
    assert _middleware_classes(application) == [
        LoggingMiddleware,
        *tenant_stack,
        main_module.AsyncRateLimitMiddleware,
        main_module.ReservedAdminNamespaceMiddleware,
        CORSMiddleware,
    ]
    assert application.state.settings is candidate
    assert tenants_module.public_single_tenant_enabled(candidate) is tenant_registered


# COPIER:PUBLIC-END
