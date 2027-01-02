"""Private operator contract and application factory."""

from typing import NoReturn

from fastapi import APIRouter, Depends, FastAPI, status

from fastapi_template.api.health import router as health_router
from fastapi_template.app_runtime import install_exception_handlers, lifespan
from fastapi_template.core.config import Settings
from fastapi_template.core.config import settings as default_settings
from fastapi_template.core.logging import LoggingMiddleware
from fastapi_template.core.operator_auth import operator_access_denied, require_operator

OPERATOR_ACCESS_DESCRIPTION = (
    "This endpoint is reserved for operator identity and capabilities. "
    "Operator sign-in is unavailable. Every request is denied."
)
OPERATOR_ACCESS_RESPONSE_DESCRIPTION = (
    "Operator access denied. This endpoint always returns HTTP 403 until operator authentication is available."
)

operator_router = APIRouter(
    prefix="/_admin/platform/v1",
    tags=["operator-access"],
    dependencies=[Depends(require_operator)],
)


@operator_router.get(
    "/me",
    operation_id="checkOperatorAccess",
    description=OPERATOR_ACCESS_DESCRIPTION,
    response_model=None,
    status_code=status.HTTP_403_FORBIDDEN,
    responses={
        status.HTTP_403_FORBIDDEN: {
            "description": OPERATOR_ACCESS_RESPONSE_DESCRIPTION,
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "properties": {"detail": {"type": "string"}},
                        "required": ["detail"],
                    },
                    "example": {"detail": "Operator access denied"},
                }
            },
        }
    },
)
async def check_operator_access() -> NoReturn:
    """Refuse the reserved access probe until F4 implements sign-in."""
    operator_access_denied()


def create_operator_app(configuration: Settings | None = None) -> FastAPI:
    """Build a private app that serves only infrastructure probes and access denial."""
    selected = configuration if configuration is not None else default_settings
    application = FastAPI(
        title="FastAPI Template Operator API",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
    )
    application.state.settings = selected
    application.include_router(health_router, include_in_schema=False)
    application.include_router(operator_router)
    application.add_middleware(LoggingMiddleware, configuration=selected)
    install_exception_handlers(application)
    return application
