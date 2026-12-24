"""JWT authentication middleware and dependency injection for FastAPI.

This module provides JWT token validation, authentication middleware, and
dependency injection for securing API endpoints. It supports multiple auth
providers (Ory, Auth0, Keycloak, AWS Cognito, etc.) through configuration.

Usage:

    # In main.py - Add middleware inside create_app(), above LoggingMiddleware
    from fastapi_template.core.auth import AuthMiddleware
    application.add_middleware(AuthMiddleware, configuration=configuration)

    # In endpoints - Require authentication
    from fastapi_template.core.auth import CurrentUserDep

    @router.get("/protected")
    async def protected_endpoint(current_user: CurrentUserDep) -> dict:
        return {"user_id": current_user.id, "email": current_user.email}

    # In endpoints - Optional authentication
    from fastapi_template.core.auth import get_current_user_optional

    @router.get("/public")
    async def public_endpoint(
        current_user: Annotated[CurrentUser | None, Depends(get_current_user_optional)]
    ) -> dict:
        if current_user:
            return {"message": f"Hello {current_user.email}"}
        return {"message": "Hello anonymous user"}
"""

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Annotated, Any, ClassVar, cast
from uuid import UUID

import httpx
import jwt
import jwt.algorithms
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from fastapi import Depends, Header, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp

from fastapi_template.core.config import Settings, injected_settings, settings
from fastapi_template.core.exemptions import is_exempt_path
from fastapi_template.core.http_client import http_client
from fastapi_template.core.logging import get_logging_context
from fastapi_template.db.session import get_session
from fastapi_template.services.membership_service import is_user_member
from fastapi_template.services.user_service import get_user_by_kratos_identity_id

LOGGER = logging.getLogger(__name__)

# Constants
AUTHORIZATION_HEADER = "Authorization"
BEARER_PREFIX = "Bearer "
TOKEN_EXPIRY_LEEWAY_SECONDS = 10
SUCCESSFUL_HTTP_STATUS = 200
JWKS_CACHE_TTL_SECONDS = 3600  # 1 hour cache for JWKS

# JWKS cache for providers that use JSON Web Key Sets (Cognito, Auth0, etc.)
# This avoids fetching JWKS on every request, significantly improving performance.
_jwks_cache: dict[str, Any] | None = None
_jwks_cache_url: str | None = None
_jwks_cache_expires: datetime | None = None


class AuthProviderType(StrEnum):
    """Supported authentication provider types."""

    NONE = "none"
    ORY = "ory"
    AUTH0 = "auth0"
    KEYCLOAK = "keycloak"
    COGNITO = "cognito"


class GatewayTokenFailure(StrEnum):
    TRUST_NOT_CONFIGURED = "trust_not_configured"
    MALFORMED = "malformed_token"
    INVALID_ALGORITHM = "invalid_algorithm"
    MISSING_KID = "missing_kid"
    INVALID_JWKS = "invalid_jwks"
    UNKNOWN_KID = "unknown_kid"
    INVALID_KEY = "invalid_key"
    EXPIRED = "expired"
    INVALID_ISSUER = "invalid_issuer"
    INVALID_AUDIENCE = "invalid_audience"
    MISSING_CLAIM = "missing_claim"
    INVALID_SIGNATURE = "invalid_signature"
    INVALID = "invalid_token"
    INVALID_SUBJECT = "invalid_subject"


class CurrentUser(BaseModel):
    """Authenticated user context extracted from JWT token.

    This model represents the authenticated user for the current request.
    It's populated by the auth middleware and available via dependency injection.

    Attributes:
        id: Unique user identifier (from 'sub' claim)
        email: User email address (from 'email' claim)
        organization_id: Tenant/organization ID (from 'org_id' claim)
    """

    id: UUID = Field(..., description="User ID from token 'sub' claim")
    email: str = Field(..., description="User email from token claims")
    organization_id: UUID | None = Field(default=None, description="Organization/tenant ID from token claims")

    # Contains PII (email) -- see ARCHITECTURE.md Invariant 10; enforced in cache_set
    pii: ClassVar[bool] = True


class TokenValidationError(Exception):
    """Raised when token validation fails."""


class JWKSFetchResult(BaseModel):
    """Result of fetching JWKS from an auth provider."""

    success: bool
    jwks: dict[str, Any] | None = None
    error_type: str | None = None


class TokenHeaderResult(BaseModel):
    """Result of extracting token header."""

    success: bool
    kid: str | None = None
    algorithm: str | None = None
    error_type: str | None = None


@dataclass(frozen=True)
class JWTDecodePolicy:
    """Optional issuer, audience, and required claims for shared JWT decoding."""

    issuer: str | None = None
    audience: str | None = None
    required_claims: tuple[str, ...] = ()
    gateway_mode: bool = False


class GatewayVerificationError(ValueError):
    """Internal failure carrying a fixed, sanitized gateway reason code."""

    def __init__(self, reason: GatewayTokenFailure | str) -> None:
        self.reason = reason.value if isinstance(reason, GatewayTokenFailure) else reason
        super().__init__()


def _gateway_error(reason: GatewayTokenFailure) -> GatewayVerificationError:
    return GatewayVerificationError(reason)


class JWKSValidationError(ValueError):
    """Raised when a JWKS response does not have the expected outer shape."""


def _gateway_trust_values(configuration: Settings | None = None) -> tuple[str | None, str | None, str | None]:
    """Return gateway trust settings without consulting provider settings."""
    selected = configuration if configuration is not None else settings
    return (
        getattr(selected, "oathkeeper_jwks_url", None),
        getattr(selected, "oathkeeper_issuer", None),
        getattr(selected, "oathkeeper_audience", None),
    )


def gateway_trust_configured(configuration: Settings | None = None) -> bool:
    """Whether all settings needed to validate Oathkeeper tokens are present."""
    return all(isinstance(value, str) and bool(value.strip()) for value in _gateway_trust_values(configuration))


def _extract_bearer_token(authorization_header: str | None) -> str | None:
    """Extract Bearer token from Authorization header.

    Args:
        authorization_header: Value of Authorization header

    Returns:
        Token string if valid Bearer format, None otherwise
    """
    if not authorization_header:
        return None

    if not authorization_header.startswith(BEARER_PREFIX):
        return None

    return authorization_header[len(BEARER_PREFIX) :].strip()


async def _verify_token_local(token: str, configuration: Settings | None = None) -> dict[str, Any] | None:
    """Verify JWT token using local public key validation (RS256).

    This validates the token signature, expiration, and issuer without
    making a network call to the auth provider. Faster but requires
    keeping the public key in sync.

    Args:
        token: JWT token string

    Returns:
        Decoded token claims if valid, None if invalid

    Example:
        claims = await _verify_token_local(token)
        if claims:
            user_id = claims["sub"]
    """
    selected = configuration if configuration is not None else settings
    if selected.auth_provider_type == AuthProviderType.NONE:
        return None

    if not selected.jwt_public_key:
        context = get_logging_context()
        LOGGER.warning(
            "jwt_public_key_not_configured",
            extra={
                **context,
                "detail": "Cannot validate tokens locally without JWT_PUBLIC_KEY",
            },
        )
        return None

    try:
        # Decode and verify JWT
        decoded = jwt.decode(
            token,
            selected.jwt_public_key,
            algorithms=[selected.jwt_algorithm],
            issuer=selected.auth_provider_issuer,
            leeway=TOKEN_EXPIRY_LEEWAY_SECONDS,
        )
    except jwt.ExpiredSignatureError:
        context = get_logging_context()
        LOGGER.info("token_expired", extra=context)
        return None
    except jwt.InvalidTokenError:
        context = get_logging_context()
        context["validation_method"] = "local"
        LOGGER.info("invalid_token", extra=context, exc_info=True)
        return None
    except Exception:
        context = get_logging_context()
        context["validation_method"] = "local"
        LOGGER.error("token_validation_error", extra=context, exc_info=True)
        return None

    # Log successful validation
    context = get_logging_context()
    context.update({"validation_method": "local", "subject": decoded.get("sub")})
    LOGGER.info("token_validated", extra=context)
    return decoded


async def get_jwks_cached(jwks_url: str) -> dict[str, Any]:
    """Fetch JWKS (JSON Web Key Set) with caching.

    Caches JWKS for 1 hour to avoid fetching on every request. This significantly
    improves performance for providers that use JWKS (Cognito, Auth0, etc.).

    Cache is invalidated if:
    - TTL expires (1 hour)
    - URL changes (different provider configured)

    Args:
        jwks_url: URL to fetch JWKS from (e.g., https://cognito-idp.../jwks.json)

    Returns:
        JWKS as a dictionary containing 'keys' array

    Raises:
        httpx.RequestError: If JWKS fetch fails
        httpx.HTTPStatusError: If JWKS endpoint returns non-200 status

    Example:
        jwks_url = f"{settings.auth_provider_url}/.well-known/jwks.json"
        jwks = await get_jwks_cached(jwks_url)
        # Use jwks['keys'] to find matching key for JWT 'kid' header
    """
    global _jwks_cache, _jwks_cache_url, _jwks_cache_expires  # noqa: PLW0603

    now = datetime.now(UTC)
    if (
        _jwks_cache is not None
        and _jwks_cache_url == jwks_url
        and _jwks_cache_expires is not None
        and now < _jwks_cache_expires
    ):
        context = get_logging_context()
        LOGGER.debug("jwks_cache_hit", extra={**context, "jwks_url": jwks_url})
        return _jwks_cache

    context = get_logging_context()
    LOGGER.info("jwks_cache_miss", extra={**context, "jwks_url": jwks_url})

    async with http_client(timeout=10.0) as client:
        response = await client.get(jwks_url)
        response.raise_for_status()
        try:
            payload = response.json()
        except ValueError as err:
            raise JWKSValidationError from err

    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("keys"), list)
        or any(not isinstance(key, dict) for key in payload["keys"])
    ):
        raise JWKSValidationError
    jwks = cast(dict[str, Any], payload)

    _jwks_cache = jwks
    _jwks_cache_url = jwks_url
    _jwks_cache_expires = datetime.now(UTC) + timedelta(seconds=JWKS_CACHE_TTL_SECONDS)

    context = get_logging_context()
    LOGGER.info(
        "jwks_cached",
        extra={
            **context,
            "jwks_url": jwks_url,
            "key_count": len(jwks["keys"]),
            "expires_at": _jwks_cache_expires.isoformat(),
        },
    )

    return jwks


def clear_jwks_cache() -> None:
    """Clear the JWKS cache.

    Useful for testing or when you need to force a refresh.
    """
    global _jwks_cache, _jwks_cache_url, _jwks_cache_expires  # noqa: PLW0603
    _jwks_cache = None
    _jwks_cache_url = None
    _jwks_cache_expires = None


async def _verify_token_remote_ory(
    token: str,
    configuration: Settings | None = None,
) -> dict[str, Any] | None:
    """Verify token by calling Ory Hydra introspection endpoint.

    Ory pattern: POST to /oauth2/introspect with token

    Args:
        token: JWT token string

    Returns:
        Token claims if valid, None if invalid

    Example Ory configuration:
        AUTH_PROVIDER_TYPE=ory
        AUTH_PROVIDER_URL=https://your-ory-instance.com
        AUTH_PROVIDER_ISSUER=https://your-ory-instance.com/
    """
    selected = configuration if configuration is not None else settings
    if not selected.auth_provider_url:
        context = get_logging_context()
        LOGGER.warning(
            "auth_provider_url_not_configured",
            extra={**context, "provider": "ory"},
        )
        return None

    introspection_url = f"{selected.auth_provider_url}/oauth2/introspect"

    try:
        async with http_client(timeout=5.0) as client:
            response = await client.post(
                introspection_url,
                data={"token": token},
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )

            if response.status_code != SUCCESSFUL_HTTP_STATUS:
                context = get_logging_context()
                context["status_code"] = str(response.status_code)
                LOGGER.info(
                    "ory_introspection_failed",
                    extra=context,
                )
                return None

            data: dict[str, Any] = response.json()
            if not data.get("active"):
                context = get_logging_context()
                context["provider"] = "ory"
                LOGGER.info("token_not_active", extra=context)
                return None

            context = get_logging_context()
            context.update({"validation_method": "ory", "subject": data.get("sub")})
            LOGGER.info("token_validated", extra=context)
            return data
    except httpx.RequestError:
        context = get_logging_context()
        context["introspection_url"] = introspection_url
        LOGGER.error(
            "ory_connection_failed",
            extra=context,
            exc_info=True,
        )
        return None


async def _verify_token_remote_auth0(
    token: str,
    configuration: Settings | None = None,
) -> dict[str, Any] | None:
    """Verify token by calling Auth0 userinfo endpoint.

    Auth0 pattern: GET /userinfo with Bearer token

    Args:
        token: JWT token string

    Returns:
        Token claims if valid, None if invalid

    Example Auth0 configuration:
        AUTH_PROVIDER_TYPE=auth0
        AUTH_PROVIDER_URL=https://your-tenant.auth0.com
        AUTH_PROVIDER_ISSUER=https://your-tenant.auth0.com/
        JWT_PUBLIC_KEY=<your-auth0-public-key>
    """
    selected = configuration if configuration is not None else settings
    if not selected.auth_provider_url:
        context = get_logging_context()
        LOGGER.warning(
            "auth_provider_url_not_configured",
            extra={**context, "provider": "auth0"},
        )
        return None

    userinfo_url = f"{selected.auth_provider_url}/userinfo"

    try:
        async with http_client(timeout=5.0) as client:
            response = await client.get(
                userinfo_url,
                headers={"Authorization": f"Bearer {token}"},
            )

            if response.status_code != SUCCESSFUL_HTTP_STATUS:
                context = get_logging_context()
                context["status_code"] = str(response.status_code)
                LOGGER.info(
                    "auth0_userinfo_failed",
                    extra=context,
                )
                return None

            data: dict[str, Any] = response.json()
            context = get_logging_context()
            context.update({"validation_method": "auth0", "subject": data.get("sub")})
            LOGGER.info("token_validated", extra=context)
            return data
    except httpx.RequestError:
        context = get_logging_context()
        LOGGER.error(
            "auth0_connection_failed",
            extra={**context, "userinfo_url": userinfo_url},
            exc_info=True,
        )
        return None


async def _verify_token_remote_keycloak(
    token: str,
    configuration: Settings | None = None,
) -> dict[str, Any] | None:
    """Verify token by calling Keycloak introspection endpoint.

    Keycloak pattern: POST to /protocol/openid-connect/token/introspect

    Args:
        token: JWT token string

    Returns:
        Token claims if valid, None if invalid

    Example Keycloak configuration:
        AUTH_PROVIDER_TYPE=keycloak
        AUTH_PROVIDER_URL=https://keycloak.example.com/realms/your-realm
        AUTH_PROVIDER_ISSUER=https://keycloak.example.com/realms/your-realm
        JWT_PUBLIC_KEY=<your-keycloak-public-key>
    """
    selected = configuration if configuration is not None else settings
    if not selected.auth_provider_url:
        context = get_logging_context()
        LOGGER.warning(
            "auth_provider_url_not_configured",
            extra={**context, "provider": "keycloak"},
        )
        return None

    introspection_url = f"{selected.auth_provider_url}/protocol/openid-connect/token/introspect"

    try:
        async with http_client(timeout=5.0) as client:
            response = await client.post(
                introspection_url,
                data={"token": token},
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )

            if response.status_code != SUCCESSFUL_HTTP_STATUS:
                context = get_logging_context()
                context["status_code"] = str(response.status_code)
                LOGGER.info(
                    "keycloak_introspection_failed",
                    extra=context,
                )
                return None

            data: dict[str, Any] = response.json()
            if not data.get("active"):
                context = get_logging_context()
                context["provider"] = "keycloak"
                LOGGER.info("token_not_active", extra=context)
                return None

            context = get_logging_context()
            context.update({"validation_method": "keycloak", "subject": data.get("sub")})
            LOGGER.info("token_validated", extra=context)
            return data
    except httpx.RequestError:
        context = get_logging_context()
        LOGGER.error(
            "keycloak_connection_failed",
            extra={**context, "introspection_url": introspection_url},
            exc_info=True,
        )
        return None


async def _fetch_jwks_for_cognito(jwks_url: str) -> JWKSFetchResult:
    """Fetch JWKS from Cognito with error handling.

    Args:
        jwks_url: URL to fetch JWKS from

    Returns:
        JWKSFetchResult with success status and JWKS or error info
    """
    try:
        jwks = await get_jwks_cached(jwks_url)
        return JWKSFetchResult(success=True, jwks=jwks)
    except httpx.RequestError:
        context = get_logging_context()
        LOGGER.exception(
            "cognito_jwks_fetch_failed",
            extra={**context, "jwks_url": jwks_url},
        )
        return JWKSFetchResult(success=False, error_type="request_error")
    except httpx.HTTPStatusError as e:
        context = get_logging_context()
        LOGGER.warning(
            "cognito_jwks_status_error",
            extra={**context, "jwks_url": jwks_url, "status_code": e.response.status_code},
        )
        return JWKSFetchResult(success=False, error_type="http_status_error")
    except JWKSValidationError:
        context = get_logging_context()
        LOGGER.warning("cognito_jwks_invalid", extra=context)
        return JWKSFetchResult(success=False, error_type="invalid_jwks")


def _extract_token_header(token: str) -> TokenHeaderResult:
    """Read unverified JWT header values without using them as trust inputs."""
    try:
        unverified_header = jwt.get_unverified_header(token)
    except jwt.InvalidTokenError:
        return TokenHeaderResult(success=False, error_type="decode_error")
    if not isinstance(unverified_header, dict):
        return TokenHeaderResult(success=False, error_type="decode_error")
    kid = unverified_header.get("kid")
    algorithm = unverified_header.get("alg")
    return TokenHeaderResult(
        success=True,
        kid=kid if isinstance(kid, str) else None,
        algorithm=algorithm if isinstance(algorithm, str) else None,
    )


def _extract_token_kid(token: str, *, log_provider_errors: bool = True) -> TokenHeaderResult:
    """Extract key ID (kid) from JWT token header.

    Args:
        token: JWT token string

    Returns:
        TokenHeaderResult with success status and kid or error info
    """
    header_result = _extract_token_header(token)
    if not header_result.success:
        if log_provider_errors:
            context = get_logging_context()
            LOGGER.warning("cognito_token_decode_error", extra=context)
        return header_result
    if not header_result.kid:
        if log_provider_errors:
            context = get_logging_context()
            LOGGER.warning("cognito_token_missing_kid", extra=context)
        return TokenHeaderResult(success=False, algorithm=header_result.algorithm, error_type="missing_kid")
    return header_result


def _find_public_key_in_jwks(
    jwks: dict[str, Any],
    kid: str,
    *,
    log_provider_errors: bool = True,
) -> RSAPublicKey | None:
    """Find and parse public key from JWKS by key ID.

    Args:
        jwks: JWKS dictionary containing keys array
        kid: Key ID to search for

    Returns:
        RSA public key object if found and parseable, None otherwise.
    """
    for key in jwks.get("keys", []):
        if key.get("kid") == kid:
            try:
                # JWKS keys from auth providers are always public keys
                return cast(RSAPublicKey, jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(key)))
            except (ValueError, KeyError, TypeError, jwt.PyJWTError):
                if log_provider_errors:
                    context = get_logging_context()
                    LOGGER.warning(
                        "cognito_jwk_parse_error",
                        extra={**context, "kid": kid},
                        exc_info=True,
                    )
                continue

    if log_provider_errors:
        context = get_logging_context()
        available_kids = [k.get("kid") for k in jwks.get("keys", [])]
        LOGGER.warning(
            "cognito_key_not_found",
            extra={**context, "kid": kid, "available_kids": available_kids},
        )
    return None


def _decode_jwt_with_key(
    token: str,
    public_key: RSAPublicKey,
    policy: JWTDecodePolicy | None = None,
    configuration: Settings | None = None,
) -> dict[str, Any] | None:
    """Decode and verify JWT token with public key.

    Args:
        token: JWT token string
        public_key: RSA public key for verification (from jwt.algorithms.RSAAlgorithm.from_jwk)

    Returns:
        Decoded claims if valid, None if invalid
    """
    options = {"require": list(policy.required_claims)} if policy and policy.required_claims else None
    selected = configuration if configuration is not None else settings
    decode_kwargs: dict[str, Any] = {
        "algorithms": ["RS256"],
        "issuer": policy.issuer if policy and policy.issuer is not None else selected.auth_provider_issuer,
        "leeway": TOKEN_EXPIRY_LEEWAY_SECONDS,
    }
    if policy and policy.audience is not None:
        decode_kwargs["audience"] = policy.audience
    if options is not None:
        decode_kwargs["options"] = options

    try:
        decoded = jwt.decode(
            token,
            public_key,
            **decode_kwargs,
        )
    except jwt.ExpiredSignatureError:
        if policy and policy.gateway_mode:
            raise
        context = get_logging_context()
        LOGGER.info("cognito_token_expired", extra=context)
        return None
    except jwt.InvalidTokenError:
        if policy and policy.gateway_mode:
            raise
        context = get_logging_context()
        LOGGER.info("cognito_token_invalid", extra=context, exc_info=True)
        return None
    else:
        if policy and policy.gateway_mode:
            return decoded
        context = get_logging_context()
        context.update({"validation_method": "cognito_jwks", "subject": decoded.get("sub")})
        LOGGER.info("token_validated", extra=context)
        return decoded


async def _verify_token_remote_cognito(
    token: str,
    configuration: Settings | None = None,
) -> dict[str, Any] | None:
    """Verify token using AWS Cognito JWKS.

    AWS Cognito uses JWT validation with JWKS (JSON Web Key Set).
    This implementation fetches and caches JWKS for production use.

    Args:
        token: JWT token string

    Returns:
        Token claims if valid, None if invalid

    Example AWS Cognito configuration:
        AUTH_PROVIDER_TYPE=cognito
        AUTH_PROVIDER_URL=https://cognito-idp.us-east-1.amazonaws.com/us-east-1_XXXXX
        AUTH_PROVIDER_ISSUER=https://cognito-idp.us-east-1.amazonaws.com/us-east-1_XXXXX
        # JWT_PUBLIC_KEY not needed - keys fetched from JWKS endpoint

    JWKS endpoint pattern:
        {AUTH_PROVIDER_URL}/.well-known/jwks.json
    """
    selected = configuration if configuration is not None else settings
    if not selected.auth_provider_url:
        context = get_logging_context()
        LOGGER.warning(
            "auth_provider_url_not_configured",
            extra={**context, "provider": "cognito"},
        )
        return None

    # If JWT_PUBLIC_KEY is configured, use local validation (faster)
    if selected.jwt_public_key:
        if configuration is None:
            local_claims = await _verify_token_local(token)
        else:
            local_claims = await _verify_token_local(token, selected)
        return local_claims

    # Fetch JWKS for key lookup
    jwks_url = f"{selected.auth_provider_url}/.well-known/jwks.json"
    jwks_result = await _fetch_jwks_for_cognito(jwks_url)
    if not jwks_result.success or jwks_result.jwks is None:
        return None

    # Extract key ID from token header
    header_result = _extract_token_kid(token)
    if not header_result.success or header_result.kid is None:
        return None

    # Find matching public key in JWKS
    public_key = _find_public_key_in_jwks(jwks_result.jwks, header_result.kid)
    if public_key is None:
        return None

    # Verify and decode token
    return _decode_jwt_with_key(token, public_key, configuration=selected)


def _log_gateway_rejection(reason: str) -> None:
    context = _gateway_logging_context()
    LOGGER.warning(
        "gateway_token_rejected",
        extra={**context, "validation_method": "oathkeeper_jwks", "reason": reason},
    )


def _gateway_logging_context() -> dict[str, str]:
    request_id = get_logging_context().get("request_id")
    return {"request_id": request_id} if request_id is not None else {}


def _gateway_trust_config(configuration: Settings | None = None) -> tuple[str, str, str]:
    values = _gateway_trust_values(configuration)
    if not all(isinstance(value, str) and value.strip() for value in values):
        raise _gateway_error(GatewayTokenFailure.TRUST_NOT_CONFIGURED)
    jwks_url, issuer, audience = values
    if not isinstance(jwks_url, str) or not isinstance(issuer, str) or not isinstance(audience, str):
        raise _gateway_error(GatewayTokenFailure.TRUST_NOT_CONFIGURED)
    return jwks_url, issuer, audience


def _gateway_key_id(token: str) -> str:
    header = _extract_token_header(token)
    if not header.success:
        raise _gateway_error(GatewayTokenFailure.MALFORMED)
    if header.algorithm != "RS256":
        raise _gateway_error(GatewayTokenFailure.INVALID_ALGORITHM)
    if not header.kid:
        raise _gateway_error(GatewayTokenFailure.MISSING_KID)
    return header.kid


def _log_gateway_jwks_fetch_failure(
    jwks_url: str,
    reason: str,
    status_code: int | None = None,
) -> None:
    context = _gateway_logging_context()
    details: dict[str, Any] = {**context, "reason": reason, "jwks_url": jwks_url}
    if status_code is not None:
        details["status_code"] = status_code
    LOGGER.error("gateway_jwks_fetch_failed", extra=details)


async def _fetch_gateway_jwks(jwks_url: str) -> dict[str, Any] | None:
    try:
        return await get_jwks_cached(jwks_url)
    except httpx.RequestError:
        _log_gateway_jwks_fetch_failure(jwks_url, "request_error")
    except httpx.HTTPStatusError as err:
        _log_gateway_jwks_fetch_failure(jwks_url, "http_status_error", err.response.status_code)
    except JWKSValidationError as err:
        raise _gateway_error(GatewayTokenFailure.INVALID_JWKS) from err
    return None


def _gateway_public_key(jwks: dict[str, Any], kid: str) -> RSAPublicKey:
    matching_keys = [key for key in jwks["keys"] if key.get("kid") == kid]
    if not matching_keys:
        raise _gateway_error(GatewayTokenFailure.UNKNOWN_KID)
    key = matching_keys[0]
    if key.get("kty") != "RSA" or key.get("alg") not in (None, "RS256") or key.get("use") not in (None, "sig"):
        raise _gateway_error(GatewayTokenFailure.INVALID_KEY)
    public_key = _find_public_key_in_jwks(jwks, kid, log_provider_errors=False)
    if public_key is None:
        raise _gateway_error(GatewayTokenFailure.INVALID_KEY)
    return public_key


def _gateway_decode_failure_reason(error: jwt.PyJWTError) -> str:
    reason_by_error = (
        (jwt.ExpiredSignatureError, "expired"),
        (jwt.InvalidIssuerError, "invalid_issuer"),
        (jwt.InvalidAudienceError, "invalid_audience"),
        (jwt.MissingRequiredClaimError, "missing_claim"),
        (jwt.InvalidSignatureError, "invalid_signature"),
        (jwt.InvalidAlgorithmError, "invalid_algorithm"),
        (jwt.InvalidKeyError, "invalid_key"),
        (jwt.DecodeError, "malformed_token"),
    )
    for error_type, reason in reason_by_error:
        if isinstance(error, error_type):
            return reason
    return "invalid_token"


def _decode_gateway_claims(
    token: str,
    public_key: RSAPublicKey,
    issuer: str,
    audience: str,
) -> dict[str, Any]:
    policy = JWTDecodePolicy(
        issuer=issuer,
        audience=audience,
        required_claims=("exp", "iss", "aud", "sub"),
        gateway_mode=True,
    )
    try:
        claims = _decode_jwt_with_key(token, public_key, policy)
    except jwt.PyJWTError as err:
        reason = GatewayTokenFailure(_gateway_decode_failure_reason(err))
        raise _gateway_error(reason) from None
    if claims is None:
        raise _gateway_error(GatewayTokenFailure.INVALID)
    subject = claims.get("sub")
    if not isinstance(subject, str):
        raise _gateway_error(GatewayTokenFailure.INVALID_SUBJECT)
    try:
        claims["sub"] = str(UUID(subject))
    except ValueError:
        raise _gateway_error(GatewayTokenFailure.INVALID_SUBJECT) from None
    return claims


async def verify_gateway_token(
    token: str,
    configuration: Settings | None = None,
) -> dict[str, Any] | None:
    """Verify gateway identity without provider fallback or organization claims."""
    try:
        jwks_url, issuer, audience = _gateway_trust_config(configuration)
        kid = _gateway_key_id(token)
        jwks = await _fetch_gateway_jwks(jwks_url)
        if jwks is None:
            return None
        public_key = _gateway_public_key(jwks, kid)
        claims = _decode_gateway_claims(token, public_key, issuer, audience)
    except GatewayVerificationError as err:
        _log_gateway_rejection(err.reason)
        return None

    context = _gateway_logging_context()
    LOGGER.info(
        "token_validated",
        extra={**context, "validation_method": "oathkeeper_jwks", "subject": claims["sub"]},
    )
    return claims


async def verify_token(token: str, configuration: Settings | None = None) -> dict[str, Any] | None:
    """Verify JWT token and return decoded claims.

    This is the main entry point for token validation. It supports both
    local validation (using public key) and remote validation (calling
    provider introspection endpoints).

    Validation strategy:
    1. Try local validation if JWT_PUBLIC_KEY is configured (faster)
    2. Fall back to remote validation based on AUTH_PROVIDER_TYPE
    3. Return None if all validation methods fail

    Args:
        token: JWT token string from Authorization header

    Returns:
        Decoded token claims if valid, None if invalid

    Example:
        claims = await verify_token(token)
        if not claims:
            raise HTTPException(status_code=401, detail="Invalid token")

        user_id = claims["sub"]
        email = claims.get("email")
    """
    selected = configuration if configuration is not None else settings
    if selected.auth_provider_type == AuthProviderType.NONE:
        context = get_logging_context()
        LOGGER.debug("auth_disabled", extra={**context, "auth_provider_type": "none"})
        return None

    # Try local validation first (faster, no network call)
    if selected.jwt_public_key:
        if configuration is None:
            claims = await _verify_token_local(token)
        else:
            claims = await _verify_token_local(token, selected)
        if claims:
            return claims

    # Fall back to remote validation based on provider
    provider_validators = {
        AuthProviderType.ORY: _verify_token_remote_ory,
        AuthProviderType.AUTH0: _verify_token_remote_auth0,
        AuthProviderType.KEYCLOAK: _verify_token_remote_keycloak,
        AuthProviderType.COGNITO: _verify_token_remote_cognito,
    }
    validator = provider_validators.get(AuthProviderType(selected.auth_provider_type))
    if validator:
        if configuration is None:
            return await validator(token)
        return await validator(token, selected)

    context = get_logging_context()
    LOGGER.warning(
        "no_validation_method_succeeded",
        extra={**context, "auth_provider_type": selected.auth_provider_type},
    )
    return None


def _extract_user_from_claims(
    claims: dict[str, Any],
    *,
    include_organization: bool = True,
) -> CurrentUser:
    """Extract CurrentUser from JWT claims.

    Maps standard JWT claims and custom claims to CurrentUser model.
    Handles different claim formats from various auth providers.

    Args:
        claims: Decoded JWT claims

    Returns:
        CurrentUser instance

    Raises:
        TokenValidationError: If required claims are missing or invalid
    """
    # Standard 'sub' claim for user ID
    user_id_str = claims.get("sub")
    if not user_id_str:
        msg = "Missing 'sub' claim in token"
        raise TokenValidationError(msg)

    try:
        user_id = UUID(user_id_str)
    except (ValueError, TypeError) as err:
        msg = "Invalid user ID format in 'sub' claim"
        raise TokenValidationError(msg) from err

    # Email claim (standard or custom)
    email = claims.get("email") or claims.get("preferred_username")
    if not email:
        msg = "Missing email claim in token"
        raise TokenValidationError(msg)

    # Organization/tenant ID (custom claim)
    org_id: UUID | None = None
    org_id_str = claims.get("org_id") or claims.get("organization_id") if include_organization else None
    if org_id_str:
        try:
            org_id = UUID(org_id_str)
        except (ValueError, TypeError):
            context = get_logging_context()
            LOGGER.warning(
                "invalid_organization_id_format",
                extra={**context, "org_id_str": org_id_str},
            )

    return CurrentUser(id=user_id, email=email, organization_id=org_id)


class AuthMiddleware(BaseHTTPMiddleware):
    """FastAPI middleware for JWT authentication.

    This middleware:
    1. Extracts Bearer token from Authorization header
    2. Validates token using verify_token()
    3. Adds user context to request.state for logging
    4. Returns 401 for invalid/missing tokens (configurable per endpoint)

    Public-route exemptions come from the shared, layer-specific policy in
    fastapi_template.core.exemptions. Optional header dependencies only
    provide endpoint identity; they do not exempt protected routes here.

    Usage in main.py, inside create_app():
        from fastapi_template.core.auth import AuthMiddleware

        # Add above LoggingMiddleware: the last added executes first.
        application.add_middleware(AuthMiddleware, configuration=configuration)
    """

    def __init__(self, app: ASGIApp, configuration: Settings | None = None) -> None:
        super().__init__(app)
        self.configuration = configuration

    async def dispatch(self, request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        """Process request and validate authentication.

        Args:
            request: FastAPI Request object
            call_next: Next middleware in chain

        Returns:
            Response from downstream middleware/endpoint
        """
        # Extract Authorization header
        auth_header = request.headers.get(AUTHORIZATION_HEADER)
        token = _extract_bearer_token(auth_header)

        # If auth is disabled, skip validation
        injected = injected_settings(request, self.configuration)
        configuration = injected if injected is not None else settings
        gateway_mode = gateway_trust_configured(configuration)
        if configuration.auth_provider_type == AuthProviderType.NONE and not gateway_mode:
            request.state.user = None
            return await call_next(request)

        # Exempt routes are shared with tenant isolation, with per-layer access.
        if is_exempt_path(request.url.path, layer="auth"):
            request.state.user = None
            return await call_next(request)

        # Validate token
        if not token:
            msg = "Missing or invalid Authorization header"
            return JSONResponse(
                status_code=status.HTTP_401_UNAUTHORIZED,
                content={"detail": msg},
            )

        if injected is None:
            claims = await verify_gateway_token(token) if gateway_mode else await verify_token(token)
        else:
            claims = (
                await verify_gateway_token(token, configuration)
                if gateway_mode
                else await verify_token(token, configuration)
            )
        if not claims:
            msg = "Invalid or expired token"
            return JSONResponse(
                status_code=status.HTTP_401_UNAUTHORIZED,
                content={"detail": msg},
            )

        # Extract user from claims
        try:
            current_user = _extract_user_from_claims(claims, include_organization=not gateway_mode)
            request.state.user = current_user

            # Log authentication success with user context
            context = _gateway_logging_context() if gateway_mode else get_logging_context()
            if gateway_mode:
                LOGGER.debug(
                    "user_authenticated",
                    extra={**context, "subject": str(current_user.id)},
                )
            else:
                LOGGER.debug(
                    "user_authenticated",
                    extra={
                        **context,
                        "user_id": str(current_user.id),
                        "email": current_user.email,
                        "organization_id": (
                            str(current_user.organization_id) if current_user.organization_id else None
                        ),
                    },
                )
        except TokenValidationError as err:
            context = _gateway_logging_context() if gateway_mode else get_logging_context()
            if gateway_mode:
                context["validation_reason"] = "invalid_principal"
            else:
                context["error"] = str(err)
            LOGGER.warning("token_validation_failed", extra=context)
            return JSONResponse(
                status_code=status.HTTP_401_UNAUTHORIZED,
                content={"detail": str(err)},
            )

        return await call_next(request)


def get_current_user(request: Request) -> CurrentUser:
    """Dependency for endpoints that require authentication.

    Extracts CurrentUser from request.state (populated by AuthMiddleware).
    Raises 401 if user is not authenticated.

    Args:
        request: FastAPI Request object

    Returns:
        CurrentUser instance

    Raises:
        HTTPException: 401 if user not authenticated

    Example:
        from fastapi_template.core.auth import CurrentUserDep

        @router.get("/protected")
        async def protected_endpoint(current_user: CurrentUserDep) -> dict:
            return {"user_id": current_user.id}
    """
    user: CurrentUser | None = getattr(request.state, "user", None)
    if not user:
        msg = "Authentication required"
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=msg)
    return user


def get_current_user_optional(request: Request) -> CurrentUser | None:
    """Dependency for endpoints with optional authentication.

    Returns CurrentUser if authenticated, None otherwise.
    Does not raise exceptions - allows public access.

    Args:
        request: FastAPI Request object

    Returns:
        CurrentUser if authenticated, None otherwise

    Example:
        from typing import Annotated
        from fastapi import Depends
        from fastapi_template.core.auth import get_current_user_optional, CurrentUser

        @router.get("/public")
        async def public_endpoint(
            current_user: Annotated[
                CurrentUser | None, Depends(get_current_user_optional)
            ]
        ) -> dict:
            if current_user:
                return {"message": f"Hello {current_user.email}"}
            return {"message": "Hello anonymous user"}
    """
    user: CurrentUser | None = getattr(request.state, "user", None)
    return user


def _parse_user_headers(
    x_user_id: Annotated[str | None, Header()] = None,
    x_email: Annotated[str | None, Header()] = None,
    x_selected_org: Annotated[str | None, Header()] = None,
) -> tuple[UUID, str, UUID | None]:
    """Parse and validate Oathkeeper headers (format only, no DB validation).

    Args:
        x_user_id: User ID from X-User-ID header
        x_email: Email from X-Email header
        x_selected_org: Organization ID from X-Selected-Org header

    Returns:
        Tuple of (user_id, email, organization_id)

    Raises:
        HTTPException: 401 if headers missing, 400 if IDs have invalid format
    """
    if not x_user_id or not x_email:
        msg = "Missing required authentication headers (X-User-ID, X-Email)"
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=msg,
        )

    try:
        user_id = UUID(x_user_id)
    except ValueError as err:
        msg = f"Invalid user ID format: {x_user_id}"
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=msg,
        ) from err

    organization_id: UUID | None = None
    if x_selected_org:
        try:
            organization_id = UUID(x_selected_org)
        except ValueError as err:
            msg = f"Invalid organization ID format: {x_selected_org}"
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=msg,
            ) from err

    return user_id, x_email, organization_id


async def get_user_from_headers(
    parsed_headers: Annotated[tuple[UUID, str, UUID | None], Depends(_parse_user_headers)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> CurrentUser:
    """Extract user from Oathkeeper headers with organization membership validation.

    Phase 4: Validates organization membership in backend.

    CRITICAL SECURITY: Oathkeeper only validates authentication (user is logged in).
    It does NOT validate organization membership. A malicious user could set
    X-Selected-Org to any UUID and access other orgs' data without backend validation.

    Security Model:
    - X-User-ID and X-Email are trusted from Oathkeeper (validated by Kratos)
    - X-Selected-Org is validated against database (user MUST be organization member)

    Oathkeeper provides these headers:
    - X-User-ID: User's identity ID from Kratos (trusted)
    - X-Email: User's email address (trusted)
    - X-Selected-Org: Organization ID from client (MUST BE VALIDATED)

    Args:
        parsed_headers: Parsed headers from _parse_user_headers dependency
        session: Database session for membership validation

    Returns:
        CurrentUser instance with id, email, and organization_id. With an
        organization selected, id is the application User.id; without one it is
        the X-User-ID value and no database lookup happens.

    Raises:
        HTTPException: 401 if an organization is selected by an unknown identity,
            403 if user is not a member of selected organization
    """
    user_id, email, organization_id = parsed_headers

    # Validate organization membership if org is selected
    if organization_id is not None:
        # Membership rows reference the application user, not the Kratos identity.
        user = await get_user_by_kratos_identity_id(session, user_id)
        if user is None or user.id is None:
            msg = "Unknown user identity"
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=msg)
        user_id = user.id

        is_member = await authorize_selected_organization(
            session,
            user_id,
            organization_id,
            source="X-Selected-Org",
        )
        if not is_member:
            msg = "User is not a member of the selected organization"
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=msg,
            )

    return CurrentUser(
        id=user_id,
        email=email,
        organization_id=organization_id,
    )


async def get_user_from_headers_optional(
    session: Annotated[AsyncSession, Depends(get_session)],
    x_user_id: Annotated[str | None, Header()] = None,
    x_email: Annotated[str | None, Header()] = None,
    x_selected_org: Annotated[str | None, Header()] = None,
) -> CurrentUser | None:
    """Resolve Oathkeeper identity when any identity header is supplied.

    Complete absence of all three headers is anonymous. Any supplied value is
    parsed by the required header parser and resolved by the same membership
    path, so incomplete or malformed credentials keep their existing errors.
    """
    if x_user_id is None and x_email is None and x_selected_org is None:
        return None

    parsed_headers = _parse_user_headers(x_user_id, x_email, x_selected_org)
    return await get_user_from_headers(parsed_headers, session)


async def authorize_selected_organization(
    session: AsyncSession,
    user_id: UUID,
    organization_id: UUID,
    *,
    source: str,
) -> bool:
    """Check membership for a selected organization and audit successful selection."""
    is_member = await is_user_member(session, user_id, organization_id)
    if is_member:
        LOGGER.debug(
            "organization_selected",
            extra={
                "user_id": str(user_id),
                "organization_id": str(organization_id),
                "source": source,
            },
        )
    return is_member


# Type alias for dependency injection
CurrentUserDep = Annotated[CurrentUser, Depends(get_current_user)]
CurrentUserFromHeaders = Annotated[CurrentUser, Depends(get_user_from_headers)]
OptionalUserFromHeaders = Annotated[CurrentUser | None, Depends(get_user_from_headers_optional)]
