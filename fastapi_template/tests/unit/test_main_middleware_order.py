"""Regression test pinning the verified middleware execution order.

Guards against main.py's module docstring drifting from
app.user_middleware again.
"""

from __future__ import annotations

import importlib

# COPIER:PUBLIC-IMPORT-BEGIN
from collections.abc import Callable

import pytest

# COPIER:PUBLIC-IMPORT-END
from fastapi_template import main as main_module

# COPIER:PUBLIC-IMPORT-BEGIN
from fastapi_template.core import auth as auth_module
from fastapi_template.core import config as config_module
from fastapi_template.core import tenants as tenants_module
from fastapi_template.core.config import Settings, settings

# COPIER:PUBLIC-IMPORT-END
from fastapi_template.core.logging import LoggingMiddleware


# COPIER:PUBLIC-BEGIN
@pytest.fixture(autouse=True)
def ordinary_stack_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep a rendered public-mode .env from changing the ordinary stack."""
    monkeypatch.setattr(settings, "public_single_tenant", False)
    monkeypatch.setattr(settings, "enforce_tenant_isolation", True)


# COPIER:PUBLIC-END
def test_active_middleware_executes_logging_then_ratelimit_then_cors() -> None:
    """Starlette executes middleware in reverse of add order.

    Reloads main.py for a fresh FastAPI instance rather than importing the
    shared `app` singleton: other fixtures (e.g. conftest's
    client_bypass_auth) mutate app.user_middleware in place with no
    teardown, so under -n auto whichever test ran first leaks its
    middleware stack into this assertion.
    """
    fresh_main = importlib.reload(main_module)
    assert [m.cls for m in fresh_main.app.user_middleware] == [
        LoggingMiddleware,
        fresh_main.AsyncRateLimitMiddleware,
        main_module.CORSMiddleware,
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
    monkeypatch: pytest.MonkeyPatch,
    test_settings_factory: Callable[..., Settings],
) -> None:
    """Only the eligible generated mode registers tenant middleware, in position."""
    public_single_tenant, enforce_isolation, gateway_configured = mode
    original_app = main_module.app
    candidate = test_settings_factory(
        public_single_tenant=public_single_tenant,
        enforce_tenant_isolation=enforce_isolation,
        auth_provider_type="none",
        oathkeeper_jwks_url="https://gateway.test/jwks.json" if gateway_configured else None,
        oathkeeper_issuer="https://gateway.test/" if gateway_configured else None,
        oathkeeper_audience="template-test" if gateway_configured else None,
    )
    for module in (config_module, auth_module, tenants_module, main_module):
        monkeypatch.setattr(module, "settings", candidate)

    try:
        fresh_main = importlib.reload(main_module)
        tenant_stack = [tenants_module.TenantIsolationMiddleware] if tenant_registered else []
        assert [m.cls for m in fresh_main.app.user_middleware] == [
            LoggingMiddleware,
            *tenant_stack,
            fresh_main.AsyncRateLimitMiddleware,
            main_module.CORSMiddleware,
        ]
        assert tenants_module.public_single_tenant_enabled() is tenant_registered
    finally:
        main_module.app = original_app


# COPIER:PUBLIC-END
