"""Private machine application factory for Ory callbacks."""

from fastapi import FastAPI

from fastapi_template.api.admin import router as admin_internal_router
from fastapi_template.api.admin import webhooks_router as admin_webhooks_router
from fastapi_template.api.health import router as health_router
from fastapi_template.app_runtime import install_exception_handlers, lifespan
from fastapi_template.core.config import Settings
from fastapi_template.core.config import settings as default_settings
from fastapi_template.core.logging import LoggingMiddleware


def create_machine_app(configuration: Settings | None = None) -> FastAPI:
    """Build a private app that mounts only infrastructure and Ory callbacks."""
    selected = configuration if configuration is not None else default_settings
    application = FastAPI(
        title="FastAPI Template Machine API",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
    )
    application.state.settings = selected
    application.include_router(health_router, include_in_schema=False)
    application.include_router(admin_internal_router)
    application.include_router(admin_webhooks_router)
    application.add_middleware(LoggingMiddleware, configuration=selected)
    install_exception_handlers(application)
    return application
