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
def test_public_single_tenant_stack_isolated_from_gateway_settings(
    monkeypatch: pytest.MonkeyPatch,
    test_settings_factory: Callable[..., Settings],
) -> None:
    """Only the eligible generated mode registers tenant middleware."""
    original_app = main_module.app
    settings_modules = (config_module, auth_module, tenants_module, main_module)
    original_settings = tuple(module.settings for module in settings_modules)

    def install_settings(candidate: Settings) -> None:
        for module in settings_modules:
            monkeypatch.setattr(module, "settings", candidate)

    try:
        ordinary_settings = test_settings_factory(
            public_single_tenant=False,
            enforce_tenant_isolation=True,
            auth_provider_type="none",
            oathkeeper_jwks_url=None,
            oathkeeper_issuer=None,
            oathkeeper_audience=None,
        )
        install_settings(ordinary_settings)
        ordinary_main = importlib.reload(main_module)
        assert tenants_module.TenantIsolationMiddleware not in [m.cls for m in ordinary_main.app.user_middleware]

        public_settings = test_settings_factory(
            public_single_tenant=True,
            enforce_tenant_isolation=False,
            auth_provider_type="none",
            oathkeeper_jwks_url=None,
            oathkeeper_issuer=None,
            oathkeeper_audience=None,
        )
        install_settings(public_settings)
        public_main = importlib.reload(main_module)
        assert tenants_module.TenantIsolationMiddleware in [m.cls for m in public_main.app.user_middleware]
        assert tenants_module.public_single_tenant_enabled() is True

        gateway_settings = test_settings_factory(
            public_single_tenant=True,
            enforce_tenant_isolation=False,
            auth_provider_type="none",
            oathkeeper_jwks_url="https://gateway.test/jwks.json",
            oathkeeper_issuer="https://gateway.test/",
            oathkeeper_audience="template-test",
        )
        install_settings(gateway_settings)
        gateway_main = importlib.reload(main_module)
        assert tenants_module.TenantIsolationMiddleware not in [m.cls for m in gateway_main.app.user_middleware]
        assert tenants_module.public_single_tenant_enabled() is False
    finally:
        main_module.app = original_app
        for module, original in zip(settings_modules, original_settings, strict=True):
            monkeypatch.setattr(module, "settings", original)


# COPIER:PUBLIC-END
