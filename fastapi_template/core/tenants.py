"""Tenant isolation middleware and dependencies for multi-tenant applications.

This module provides critical security controls to prevent cross-tenant data access
in multi-tenant SaaS applications. It enforces tenant isolation at the middleware
level and provides utilities for service-layer query filtering.

Key Security Principles:
- DENY BY DEFAULT: All endpoints must explicitly opt into tenant context
- FAIL CLOSED: Missing tenant context returns 401/403, never serves data
- DEFENSE IN DEPTH: Multiple layers (middleware, dependencies, query filters)
- EXPLICIT PUBLIC: Tenant exemptions are explicit in the shared layer policy

Usage:

    # In main.py, inside create_app() - add this BEFORE AuthMiddleware's
    # add_middleware call, and both above LoggingMiddleware. Starlette executes
    # middleware in reverse of add order, so adding Tenant, then Auth, then
    # Logging makes Logging execute FIRST, Auth SECOND and Tenant THIRD.
    from fastapi_template.core.tenants import TenantIsolationMiddleware
    application.add_middleware(TenantIsolationMiddleware, configuration=configuration)

    # In endpoints - Require tenant isolation
    from fastapi_template.core.tenants import TenantDep

    @router.get("/documents")
    async def list_documents(
        session: SessionDep,
        tenant: TenantDep,
    ) -> list[DocumentRead]:
        # All queries automatically scoped to tenant.organization_id
        stmt = select(Document).where(
            Document.organization_id == tenant.organization_id
        )
        result = await session.execute(stmt)
        return list(result.scalars().all())

    # In services - Add tenant filters to queries
    from fastapi_template.core.tenants import add_tenant_filter

    async def get_documents(
        session: AsyncSession, tenant: TenantContext
    ) -> list[Document]:
        stmt = select(Document)
        stmt = add_tenant_filter(stmt, tenant, Document.organization_id)
        result = await session.execute(stmt)
        return list(result.scalars().all())
"""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated, Protocol, Self
from uuid import UUID

from fastapi import Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp

# COPIER:PROFILE-INTEGRATION-BEGIN
from fastapi_template.core.auth import (
    TRUSTED_HEADER_SOURCE,
    RefusalReason,
    _log_access_refusal,
    get_user_from_headers_optional,
)

# COPIER:PROFILE-INTEGRATION-END
from fastapi_template.core.config import (
    # COPIER:PUBLIC-BEGIN
    AUTH_PROVIDER_NONE,
    # COPIER:PUBLIC-END
    Settings,
    # COPIER:PUBLIC-BEGIN
    gateway_trust_configured,
    # COPIER:PUBLIC-END
    injected_settings,
    settings,
)
from fastapi_template.core.exemptions import disabled_organization_policy, is_exempt_path, tenant_selection_optional
from fastapi_template.db.session import SessionDep
from fastapi_template.models.membership import MembershipRole
from fastapi_template.models.shared import CurrentUser
from fastapi_template.services.identity_service import IdentityResolver

# COPIER:PUBLIC-IMPORT-BEGIN
from fastapi_template.services.single_tenant import (
    SingleTenantIdentity,
    SingleTenantInvariantError,
    verify_single_tenant_identity,
)

# COPIER:PUBLIC-IMPORT-END

LOGGER = logging.getLogger(__name__)


class TenantContext(BaseModel):
    """Tenant context for the current request.

    This model represents the active tenant (organization) for the current request.
    It's populated by TenantIsolationMiddleware and enforced via TenantDep.

    Security Implications:
    - All data access MUST be scoped to organization_id
    - User must be a member of the organization (verified by middleware)
    - Missing tenant context indicates authentication/authorization failure

    Attributes:
        organization_id: UUID of the current tenant/organization
        user_id: UUID of the authenticated user making the request
        role: User's role in the organization (cached from validation query)
    """

    organization_id: UUID = Field(..., description="Current tenant/organization identifier")
    user_id: UUID = Field(..., description="Authenticated user making the request")
    role: MembershipRole = Field(..., description="User's role in the organization")
    gateway_mode: bool = Field(default=False, exclude=True)

    @property
    def is_isolated(self) -> bool:
        """Check if tenant isolation is properly configured.

        Returns:
            True if tenant has valid organization_id and user_id
        """
        return bool(self.organization_id and self.user_id)


# COPIER:PUBLIC-BEGIN
class SharedTenantContext(TenantContext):
    """Tenant context created only by the anonymous single-tenant path."""


def public_single_tenant_enabled(configuration: Settings | None = None) -> bool:
    """Return whether this generated application can use its shared actor."""
    selected = configuration if configuration is not None else settings
    return (
        selected.public_single_tenant
        and not selected.enforce_tenant_isolation
        and selected.auth_provider_type == AUTH_PROVIDER_NONE
        and not gateway_trust_configured(selected)
    )


async def revalidate_shared_tenant(session: AsyncSession, tenant: TenantContext) -> None:
    """Verify the shared actor still has exactly its initialized MEMBER grant."""
    if not isinstance(tenant, SharedTenantContext):
        return

    expected_identity = SingleTenantIdentity(
        user_id=tenant.user_id,
        organization_id=tenant.organization_id,
    )
    try:
        await verify_single_tenant_identity(session, expected_identity)
    except SingleTenantInvariantError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Shared tenant identity is no longer valid",
        ) from exc


# COPIER:PUBLIC-END


def _extract_org_id_from_jwt(current_user: object) -> UUID | None:
    """Extract organization_id from JWT claims.

    Args:
        current_user: Authenticated user object from AuthMiddleware

    Returns:
        UUID if found in JWT claims, None otherwise
    """
    organization_id = getattr(current_user, "organization_id", None)
    if isinstance(organization_id, UUID):
        LOGGER.debug("Extracted tenant from JWT claims: %s", str(organization_id))
        return organization_id
    return None


def _extract_org_id_from_path(request: Request) -> tuple[UUID | None, Response | None]:
    """Extract organization_id from path parameters.

    Args:
        request: FastAPI Request object

    Returns:
        Tuple of (organization_id, error_response)
        If successful, returns (UUID, None)
        If error, returns (None, JSONResponse with 400)
    """
    if "org_id" not in request.path_params:
        return None, None

    try:
        org_id_str = request.path_params["org_id"]
        organization_id = UUID(org_id_str)
        LOGGER.debug("Extracted tenant from path parameter: %s", str(organization_id))
    except (ValueError, TypeError) as err:
        invalid_org_msg = "Invalid organization ID format in path"
        LOGGER.warning("Invalid org_id in path: %s", str(err))
        error_response = JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"detail": invalid_org_msg},
        )
        return None, error_response
    else:
        return organization_id, None


def _extract_org_id_from_query(request: Request) -> tuple[UUID | None, Response | None]:
    """Extract organization_id from query parameters.

    Args:
        request: FastAPI Request object

    Returns:
        Tuple of (organization_id, error_response)
        If successful, returns (UUID, None)
        If error, returns (None, JSONResponse with 400)
    """
    org_id_values = request.query_params.getlist("org_id")
    if not org_id_values:
        return None, None
    if len(org_id_values) > 1:
        return None, JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"detail": "Duplicate organization selector"},
        )
    org_id_query = org_id_values[0]

    try:
        organization_id = UUID(org_id_query)
        LOGGER.debug("Extracted tenant from query param: %s", str(organization_id))
    except (ValueError, TypeError) as err:
        invalid_org_msg = "Invalid organization ID format in query"
        LOGGER.warning("Invalid org_id in query: %s", str(err))
        error_response = JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"detail": invalid_org_msg},
        )
        return None, error_response
    else:
        return organization_id, None


async def _validate_tenant_context(
    request: Request,
    current_user: CurrentUser,
    session: AsyncSession | None = None,
) -> tuple[TenantContext | None, Response | None]:
    """Validate and extract tenant context for request.

    Validates that the authenticated user has access to the requested organization.
    If session is not provided, creates a temporary session for validation.

    Args:
        request: FastAPI Request object
        current_user: Authenticated user from auth middleware
        session: Optional AsyncSession to reuse (avoids creating new connection).
            If None, creates a temporary session for validation. Useful when called
            from endpoints that already have a session to avoid extra connections.

    Returns:
        Tuple of (tenant_context, error_response):
        - On success: (TenantContext, None)
        - On failure: (None, JSONResponse with 401/403)
    """
    # Validate every supplied selector before using the established source priority.
    claim_organization_id = _extract_org_id_from_jwt(current_user)
    path_organization_id, error_response = _extract_org_id_from_path(request)
    if error_response:
        return None, error_response
    query_organization_id, error_response = _extract_org_id_from_query(request)
    if error_response:
        return None, error_response
    supplied_ids = {
        organization_id
        for organization_id in (claim_organization_id, path_organization_id, query_organization_id)
        if organization_id is not None
    }
    if len(supplied_ids) > 1:
        return None, JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={"detail": "Conflicting organization selectors"},
        )
    organization_id = claim_organization_id or path_organization_id or query_organization_id

    # Fail closed if no organization_id found
    if not organization_id:
        no_org_msg = "Organization context required but not provided"
        LOGGER.warning("Tenant isolation check failed: no organization_id found")
        return None, JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={"detail": no_org_msg},
        )

    # Validate user has access to this organization and get their role
    # Reuse provided session if available, otherwise create temporary one
    resolver = getattr(request.state, "identity_resolver", None)
    if not isinstance(resolver, IdentityResolver):
        resolver = IdentityResolver.for_request(request)
    if session is not None:
        user_role = await resolver.membership_role(session, current_user.id, organization_id)
    else:
        async with request.app.state.async_session_maker() as temp_session:
            user_role = await resolver.membership_role(temp_session, current_user.id, organization_id)

    if user_role is None:
        access_denied_msg = "User does not have access to this organization"
        LOGGER.warning(
            "Tenant isolation check failed: user %s attempted access to org %s",
            str(current_user.id),
            str(organization_id),
        )
        return None, JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={"detail": access_denied_msg},
        )

    tenant_context = TenantContext(
        organization_id=organization_id,
        user_id=current_user.id,
        role=user_role,
        gateway_mode=_trusts_gateway(request),
    )
    LOGGER.debug(
        "Tenant isolation validated",
        extra={
            "user_id": str(current_user.id),
            "organization_id": str(organization_id),
        },
    )
    return tenant_context, None


# COPIER:PUBLIC-BEGIN
async def _dispatch_shared_tenant_request(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    current_user: CurrentUser | None = getattr(request.state, "user", None)
    if current_user:
        tenant_context, error_response = await _validate_tenant_context(request, current_user)
        if error_response:
            return error_response
        request.state.tenant = tenant_context
        return await call_next(request)

    identity = getattr(request.app.state, "single_tenant_identity", None)
    if not isinstance(identity, SingleTenantIdentity):
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"detail": "Shared tenant identity is not initialized"},
        )

    try:
        async with request.app.state.async_session_maker() as temp_session:
            verified_identity = await verify_single_tenant_identity(temp_session, identity)
    except SingleTenantInvariantError:
        LOGGER.exception("Shared tenant identity validation failed")
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={"detail": "Shared tenant identity is no longer valid"},
        )

    request.state.user = None
    request.state.tenant = SharedTenantContext(
        organization_id=verified_identity.organization_id,
        user_id=verified_identity.user_id,
        role=MembershipRole.MEMBER,
    )
    return await call_next(request)


# COPIER:PUBLIC-END


class TenantIsolationMiddleware(BaseHTTPMiddleware):
    """Middleware to enforce tenant isolation for multi-tenant applications.

    This middleware extracts tenant context from requests and validates that
    users have access to the requested organization. It provides defense-in-depth
    security by enforcing tenant isolation at the middleware level.

    Organization selectors (every supplied one must name the same organization):
    - JWT claims (organization_id or org_id field)
    - Path parameters (e.g., /orgs/{org_id}/resources) - For org-scoped endpoints
    - Query parameters (org_id=xxx) - Legacy/convenience method

    Security Guarantees:
    - Returns 403 if user doesn't belong to requested organization
    - Returns 401 if tenant extraction fails
    - Skips validation only for routes exempt from the tenant layer's shared policy
    - Stores tenant in request.state for downstream access

    # COPIER:PROFILE-INTEGRATION-BEGIN
    Usage in main.py, inside create_app():
        from fastapi_template.core.tenants import TenantIsolationMiddleware
        from fastapi_template.core.auth import AuthMiddleware

        # ADD-ORDER NOTE: add TenantIsolationMiddleware BEFORE AuthMiddleware,
        # and both above LoggingMiddleware. Starlette executes middleware in
        # reverse add order, so Auth runs before Tenant.
        application.add_middleware(TenantIsolationMiddleware, configuration=configuration)
        application.add_middleware(AuthMiddleware, configuration=configuration)
    # COPIER:PROFILE-INTEGRATION-END
    """

    def __init__(self, app: ASGIApp, configuration: Settings | None = None) -> None:
        super().__init__(app)
        self.configuration = configuration

    async def dispatch(self, request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        """Process request and enforce tenant isolation.

        Args:
            request: FastAPI Request object
            call_next: Next middleware in chain

        Returns:
            Response from downstream middleware/endpoint

        Raises:
            Returns JSONResponse with 401/403 for tenant isolation failures
        """
        # Exempt routes are shared with authentication, with per-layer access.
        if is_exempt_path(request.url.path, layer="tenant"):
            request.state.tenant = None
            return await call_next(request)

        injected = injected_settings(request, self.configuration)
        configuration = injected if injected is not None else settings
        early_response = await _dispatch_before_tenant_auth(request, call_next, configuration)
        if early_response is not None:
            return early_response

        # Get authenticated user from AuthMiddleware
        current_user: CurrentUser | None = getattr(request.state, "user", None)
        if tenant_selection_optional(request.method, request.url.path):
            current_user, optional_response = await _optional_tenant_selection_response(
                request,
                current_user,
                call_next,
            )
            if optional_response is not None:
                return optional_response
        _, organization_target_id = disabled_organization_policy(request.method, request.url.path)
        if (
            _trusts_gateway(request)
            and current_user is None
            and organization_target_id is not None
            and any(request.headers.getlist(name) for name in ("x-user-id", "x-email", "x-selected-org"))
        ):
            # A trusted gateway dependency resolves header identity and selection
            # after routing, including organization lifecycle paths whose target
            # parameter is named organization_id rather than org_id.
            request.state.tenant = None
            return await call_next(request)
        return await _dispatch_authenticated_tenant_request(request, current_user, call_next)


async def _dispatch_authenticated_tenant_request(
    request: Request,
    current_user: CurrentUser | None,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    """Validate the resolved principal's tenant and continue the request."""
    if not current_user:
        missing_auth_msg = "Authentication required for tenant-isolated endpoint"
        LOGGER.warning("Tenant isolation check failed: no authenticated user")
        return JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={"detail": missing_auth_msg},
        )

    tenant_context, error_response = await _validate_tenant_context(request, current_user)
    if error_response:
        return error_response

    request.state.tenant = tenant_context
    return await call_next(request)


async def _dispatch_before_tenant_auth(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
    configuration: Settings,
) -> Response | None:
    """Handle shared-tenant and disabled-enforcement requests."""
    # COPIER:PUBLIC-BEGIN
    if public_single_tenant_enabled(configuration):
        return await _dispatch_shared_tenant_request(request, call_next)
    # COPIER:PUBLIC-END
    if not configuration.enforce_tenant_isolation:
        LOGGER.debug("Tenant isolation enforcement disabled by configuration")
        request.state.tenant = None
        return await call_next(request)
    return None


async def _optional_tenant_selection_response(
    request: Request,
    current_user: CurrentUser | None,
    call_next: Callable[[Request], Awaitable[Response]],
) -> tuple[CurrentUser | None, Response | None]:
    """Allow optional-selection routes through only when no selection was supplied."""
    has_selection = (
        (current_user is not None and current_user.organization_id is not None)
        or "org_id" in request.query_params
        or "org_id" in request.path_params
    )
    if current_user is not None and not has_selection:
        request.state.tenant = None
        return current_user, await call_next(request)
    # COPIER:PROFILE-INTEGRATION-BEGIN
    if _trusts_gateway(request) and current_user is None:
        try:
            async with request.app.state.async_session_maker() as session:
                current_user = await get_user_from_headers_optional(request, session)
        except HTTPException as error:
            # Middleware sits outside the exception handlers, so answer here.
            return None, JSONResponse(status_code=error.status_code, content={"detail": error.detail})
        if current_user is None:
            request.state.tenant = None
            return None, await call_next(request)
        request.state.user = current_user
        if current_user.organization_id is None and "org_id" not in request.query_params:
            request.state.tenant = None
            return current_user, await call_next(request)
    # COPIER:PROFILE-INTEGRATION-END
    return current_user, None


def _trusts_gateway(request: Request) -> bool:
    """Whether this application trusts gateway identity headers.

    Profiles without provider authentication have no such setting.
    """
    configuration = injected_settings(request, None) or settings
    return bool(getattr(configuration, "trust_gateway_identity_headers", False))


# COPIER:PROFILE-INTEGRATION-BEGIN
async def _gateway_caller(request: Request, session: AsyncSession) -> CurrentUser:
    """Resolve the caller from trusted gateway headers, refusing their absence."""
    current_user = await get_user_from_headers_optional(request, session)
    if current_user is None:
        _log_access_refusal(RefusalReason.INVALID_IDENTITY, auth_source=TRUSTED_HEADER_SOURCE)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Gateway identity is required",
        )
    return current_user


async def _gateway_tenant_context(request: Request, session: AsyncSession) -> TenantContext:
    """Build tenant state for a gateway request without requiring optional middleware.

    Middleware that already established a tenant keeps its authority, and any
    gateway headers on the same request must agree with it.
    """
    query_organization_id, error_response = _extract_org_id_from_query(request)
    if error_response is not None:
        raise HTTPException(status_code=error_response.status_code, detail="Organization selection is invalid")
    existing: TenantContext | None = getattr(request.state, "tenant", None)
    if existing is not None:
        current_user = await get_user_from_headers_optional(request, session)
        if current_user is not None and (
            current_user.id != existing.user_id or current_user.organization_id not in (None, existing.organization_id)
        ):
            _log_access_refusal(
                RefusalReason.CONFLICTING_ORG,
                auth_source=TRUSTED_HEADER_SOURCE,
                user_id=existing.user_id,
                organization_id=existing.organization_id,
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Conflicting tenant contexts",
            )
        if query_organization_id is not None and query_organization_id != existing.organization_id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Conflicting tenant contexts")
        return existing

    current_user = await _gateway_caller(request, session)
    organization_id = current_user.organization_id
    if organization_id is not None and query_organization_id not in (None, organization_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Conflicting organization selections")
    if organization_id is None:
        _log_access_refusal(
            RefusalReason.MISSING_ORG_SELECTOR,
            auth_source=TRUSTED_HEADER_SOURCE,
            user_id=current_user.id,
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Organization selector required",
        )

    resolver = getattr(request.state, "identity_resolver", None)
    if not isinstance(resolver, IdentityResolver):
        resolver = IdentityResolver.for_request(request)
    role = await resolver.membership_role(session, current_user.id, organization_id)
    if role is None:
        _log_access_refusal(
            RefusalReason.NOT_MEMBER,
            auth_source=TRUSTED_HEADER_SOURCE,
            user_id=current_user.id,
            organization_id=organization_id,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User is not a member of the selected organization",
        )
    tenant = TenantContext(
        organization_id=organization_id,
        user_id=current_user.id,
        role=role,
        gateway_mode=True,
    )
    request.state.user = current_user
    request.state.tenant = tenant
    return tenant


# COPIER:PROFILE-INTEGRATION-END


def get_tenant_context(request: Request) -> TenantContext:
    """Dependency for endpoints that require tenant isolation.

    Extracts TenantContext from request.state (populated by TenantIsolationMiddleware).
    Raises 401 if tenant context is not available.

    This dependency enforces that:
    1. TenantIsolationMiddleware has run and validated access
    2. User belongs to the organization
    3. All data access will be scoped to tenant.organization_id

    Args:
        request: FastAPI Request object

    Returns:
        TenantContext instance with organization_id and user_id

    Raises:
        HTTPException: 401 if tenant context not available

    Example:
        from fastapi_template.core.tenants import TenantDep

        @router.get("/documents")
        async def list_documents(tenant: TenantDep) -> list[DocumentRead]:
            # tenant.organization_id is guaranteed to be valid
            # User has been verified as member of this organization
            ...
    """
    tenant: TenantContext | None = getattr(request.state, "tenant", None)
    if not tenant:
        missing_tenant_msg = "Tenant context required but not available"
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=missing_tenant_msg,
        )

    # COPIER:PUBLIC-BEGIN
    if isinstance(tenant, SharedTenantContext):
        method = request.method.upper()
        is_document_upload = method == "POST" and request.url.path == "/documents"
        if method not in {"GET", "HEAD", "OPTIONS"} and not is_document_upload:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Shared tenant access does not allow this operation",
            )
    # COPIER:PUBLIC-END
    return tenant


# Type alias for dependency injection
async def require_tenant_context(request: Request, session: SessionDep) -> TenantContext:
    """Resolve the tenant for a route, authorizing gateway callers on the spot.

    A gateway request is authorized here against its selected organization, so
    it does not depend on the optional tenant middleware. Every other request
    keeps the middleware's verdict.
    """
    _ = session  # Only the gateway path below resolves membership here.
    # COPIER:PROFILE-INTEGRATION-BEGIN
    if _trusts_gateway(request):
        return await _gateway_tenant_context(request, session)
    # COPIER:PROFILE-INTEGRATION-END
    return get_tenant_context(request)


TenantDep = Annotated[TenantContext, Depends(require_tenant_context)]


@dataclass(frozen=True)
class DiscoveryContext:
    """Who is listing organizations, and which one they have validly selected.

    A gateway caller may list their organizations before selecting one, so
    ``organization_id`` and ``tenant`` can both be absent.
    """

    user_id: UUID
    organization_id: UUID | None
    gateway_mode: bool
    tenant: TenantContext | None


async def get_discovery_context(request: Request, session: SessionDep) -> DiscoveryContext:
    """Dependency for organization discovery, the one tenant-less tenant read."""
    current_user: CurrentUser | None = getattr(request.state, "user", None)
    # COPIER:PROFILE-INTEGRATION-BEGIN
    if _trusts_gateway(request) and getattr(request.state, "tenant", None) is None:
        current_user = await _gateway_caller(request, session)
        if "org_id" in request.query_params:
            # A query selector is checked, but only the header selects here.
            _, error_response = await _validate_tenant_context(request, current_user, session)
            if error_response is not None:
                raise HTTPException(status_code=error_response.status_code, detail="Organization selection is invalid")
        return DiscoveryContext(
            user_id=current_user.id,
            organization_id=current_user.organization_id,
            gateway_mode=True,
            tenant=None,
        )
    # COPIER:PROFILE-INTEGRATION-END
    if current_user is not None and current_user.organization_id is None and "org_id" not in request.query_params:
        return DiscoveryContext(
            user_id=current_user.id,
            organization_id=None,
            gateway_mode=False,
            tenant=None,
        )
    tenant = await require_tenant_context(request, session)
    return DiscoveryContext(
        user_id=tenant.user_id,
        organization_id=tenant.organization_id,
        gateway_mode=tenant.gateway_mode,
        tenant=tenant,
    )


DiscoveryDep = Annotated[DiscoveryContext, Depends(get_discovery_context)]


async def set_repeatable_read(session: SessionDep) -> None:
    """Start list reads from one snapshot before identity and pagination queries."""
    await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))


def require_tenant_target(tenant: TenantContext, organization_id: UUID) -> None:
    """Keep a selected organization's role bound to the organization it targets."""
    if organization_id == tenant.organization_id:
        return
    # COPIER:PROFILE-INTEGRATION-BEGIN
    if tenant.gateway_mode:
        _log_access_refusal(
            RefusalReason.TARGET_MISMATCH,
            auth_source=TRUSTED_HEADER_SOURCE,
            user_id=tenant.user_id,
            organization_id=tenant.organization_id,
        )
    # COPIER:PROFILE-INTEGRATION-END
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Resource not found")


class _TenantFilterStatement(Protocol):
    """SQLAlchemy statement shape needed to add a tenant predicate."""

    def where(self, *whereclause: ColumnElement[bool]) -> Self: ...


def add_tenant_filter[StatementT: _TenantFilterStatement](
    statement: StatementT,
    tenant: TenantContext,
    organization_column: ColumnElement[UUID],
) -> StatementT:
    """Add tenant isolation filter to SQLAlchemy query.

    This helper ensures all queries are scoped to the current tenant's organization.
    Using this function prevents accidental data leaks by enforcing WHERE clauses.

    Security Note:
        ALWAYS use this helper in service layer queries that access tenant-scoped data.
        Forgetting to filter by organization_id is a CRITICAL security vulnerability.

    Args:
        statement: SQLAlchemy Select statement to filter
        tenant: Current tenant context with organization_id
        organization_column: The organization_id column to filter on

    Returns:
        Modified Select statement with tenant filter applied

    Example:
        from fastapi_template.core.tenants import add_tenant_filter

        async def list_documents(
            session: AsyncSession,
            tenant: TenantContext,
        ) -> list[Document]:
            stmt = select(Document)
            stmt = add_tenant_filter(stmt, tenant, Document.organization_id)
            result = await session.execute(stmt)
            return list(result.scalars().all())
    """
    return statement.where(organization_column == tenant.organization_id)


async def validate_tenant_ownership(
    session: AsyncSession,
    tenant: TenantContext,
    organization_id: UUID,
) -> None:
    """Validate that a resource belongs to the current tenant.

    Use this helper when accepting organization_id as input (e.g., creating resources)
    to ensure users can't create resources in other organizations.

    Args:
        session: Database session (required for signature consistency)
        tenant: Current tenant context
        organization_id: Organization ID from request payload

    Raises:
        HTTPException: 403 if organization_id doesn't match tenant

    Example:
        @router.post("/documents")
        async def create_document(
            session: SessionDep,
            tenant: TenantDep,
            payload: DocumentCreate,
        ) -> DocumentRead:
            # Prevent user from creating documents in other orgs
            await validate_tenant_ownership(session, tenant, payload.organization_id)
            ...
    """
    # session parameter accepted for consistency but not used
    # Keep for potential future use (e.g., organization existence check)
    _ = session

    if organization_id != tenant.organization_id:
        ownership_violation_msg = "Cannot create resource for different organization"
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=ownership_violation_msg,
        )
