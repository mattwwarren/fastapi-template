"""Authentication security tests.

Comprehensive testing of JWT validation, provider-specific flows,
and authentication bypass prevention.
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, HTTPException, Request
from httpx import ASGITransport, AsyncClient, BasicAuth, RequestError, Response
from pydantic import SecretStr
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import col

from fastapi_template.api import organizations as organizations_api
from fastapi_template.core import auth as auth_module
from fastapi_template.core import config as config_module
from fastapi_template.core import tenants as tenants_module
from fastapi_template.core.auth import (
    AuthMiddleware,
    AuthProviderType,
    CurrentUserFromHeaders,
    OptionalUserFromHeaders,
    TokenValidationError,
    _extract_bearer_token,
    _extract_verified_identity,
    get_user_from_headers,
)
from fastapi_template.core.config import Settings
from fastapi_template.core.config import settings as app_settings
from fastapi_template.core.tenants import TenantIsolationMiddleware
from fastapi_template.db.session import get_session
from fastapi_template.models.activity_log import ActivityAction, ActivityLog
from fastapi_template.models.document import Document
from fastapi_template.models.membership import Membership, MembershipRole
from fastapi_template.models.organization import Organization
from fastapi_template.models.shared import CurrentUser
from fastapi_template.models.user import ProviderIdentity, User
from fastapi_template.services.identity_service import IdentityResolver
from fastapi_template.services.organization_service import (
    list_users_for_organization,
    list_users_for_organizations,
)
from fastapi_template.tests.conftest import remove_auth_middleware, snapshot_tenant_state

if TYPE_CHECKING:
    from fastapi_template.tests.conftest import GatewayTokenSigner, MockHTTPClientFactory

# Test constants
VALID_USER_ID = str(uuid4())
VALID_USER_EMAIL = "testuser@example.com"
VALID_ORG_ID = str(uuid4())
# Direct providers name users opaquely; this is neither the app ID nor the Kratos UUID.
PROVIDER_SUBJECT = "auth0|opaque-provider-subject"
PRINCIPAL_PROBE = "/_probe/principal"
TEST_SECRET = "test-secret-key-for-jwt-signing-do-not-use-in-production"
TEST_ISSUER = "https://test-auth.example.com"
PROTECTED_ENDPOINT = "/users"
MALFORMED_HEADER_NO_BEARER = "InvalidHeader token123"
MALFORMED_HEADER_EMPTY = ""
EXPIRED_TOKEN_CLAIM_EXP = int((datetime.now(UTC) - timedelta(hours=1)).timestamp())
FUTURE_TOKEN_CLAIM_EXP = int((datetime.now(UTC) + timedelta(hours=1)).timestamp())
INVALID_SIGNATURE_TOKEN = "eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.invalid"
WRONG_ALGORITHM = "HS512"
INTROSPECTION_TIMEOUT_SECONDS = 5.0
SUCCESSFUL_HTTP_STATUS = 200
UNAUTHORIZED_HTTP_STATUS = 401
ORY_INTROSPECTION_PATH = "/oauth2/introspect"
AUTH0_USERINFO_PATH = "/userinfo"
KEYCLOAK_INTROSPECTION_PATH = "/protocol/openid-connect/token/introspect"


@pytest.fixture
def auth_settings(
    test_settings_factory: Callable[..., Settings],
    database_url: str,
) -> Settings:
    """Auth-enabled settings injected into ``auth_client``'s AuthMiddleware.

    Tests select a provider by assigning attributes on this object.
    """
    return test_settings_factory(
        database_url=database_url,
        auth_provider_type=AuthProviderType.ORY,
        auth_provider_url=TEST_ISSUER,
        auth_provider_issuer=TEST_ISSUER,
    )


@pytest.fixture
def verify_spy() -> Generator[AsyncMock]:
    """Record calls to the real token verifier."""
    with patch.object(auth_module, "verify_token", AsyncMock(wraps=auth_module.verify_token)) as spy:
        yield spy


@pytest.fixture
async def provider_user(
    tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
    provider_identity_factory: Callable[[UUID, str, str], Awaitable[ProviderIdentity]],
) -> User:
    """Application user linked to ``PROVIDER_SUBJECT`` at every issuer the provider tests use."""
    _organization, user = await tenant_factory(
        "Provider Authorization Tenant",
        "Provider Authorization User",
        # The autouse default user already owns VALID_USER_EMAIL; identity
        # resolution never matches on email, so the linked user needs its own.
        "provider-authorization@example.com",
        kratos_identity_id=UUID(VALID_USER_ID),
    )
    assert user.id is not None
    for issuer in (
        TEST_ISSUER,
        "https://test-ory.example.com/",
        "https://test.auth0.com/",
        "https://keycloak.example.com/realms/test-realm",
        "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_XXXXX",
        "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_ABCDEF123",
    ):
        await provider_identity_factory(user.id, issuer, PROVIDER_SUBJECT)
    return user


@pytest.fixture
async def auth_client(
    app: FastAPI,
    auth_settings: Settings,
    mock_http_client_factory: MockHTTPClientFactory,
    provider_user: User,
) -> AsyncGenerator[AsyncClient]:
    """Client with real AuthMiddleware for testing authentication security.

    Unlike the default client fixture, this uses the real AuthMiddleware
    instead of TestAuthMiddleware, allowing us to test actual auth failures.

    Every request carries the identity headers ``/users`` requires, so a 401
    can only come from the middleware and skipped verification yields a 200.
    The provider rejects every token unless a test patches its own client.
    ``PRINCIPAL_PROBE`` reports the principal the middleware published.
    """
    del provider_user  # Its links are what the middleware resolves.
    auth_settings.trust_gateway_identity_headers = True

    @app.get(PRINCIPAL_PROBE)
    async def principal_probe(request: Request) -> dict[str, str]:
        return {"id": str(request.state.user.id), "subject": request.state.user.subject}

    # This per-test app has not built its stack yet, so the opt-in middleware
    # can be added without mutating any other test's application. One that
    # create_app() opted into would run inside it and reset the verified user.
    remove_auth_middleware(app)
    app.state.settings = auth_settings
    app.add_middleware(AuthMiddleware, configuration=auth_settings)

    inactive_provider = mock_http_client_factory(post_response={"active": False})
    with patch("fastapi_template.core.auth.http_client", return_value=inactive_provider):
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport,
            base_url="http://test",
            headers={"X-User-ID": VALID_USER_ID, "X-Email": VALID_USER_EMAIL},
        ) as client:
            yield client


@pytest.fixture
async def direct_credential_client(
    app: FastAPI,
    auth_settings: Settings,
    mock_http_client_factory: MockHTTPClientFactory,
    provider_user: User,
) -> AsyncGenerator[AsyncClient]:
    """Use real auth and tenant middleware without default identity headers."""
    del mock_http_client_factory, provider_user
    auth_settings.trust_gateway_identity_headers = False
    auth_settings.enforce_tenant_isolation = True
    # COPIER:PUBLIC-BEGIN
    auth_settings.public_single_tenant = False
    # COPIER:PUBLIC-END
    remove_auth_middleware(app)
    tenant_middleware_cls: object = TenantIsolationMiddleware
    app.user_middleware = [m for m in app.user_middleware if m.cls != tenant_middleware_cls]
    app.state.settings = auth_settings
    app.add_middleware(TenantIsolationMiddleware, configuration=auth_settings)
    app.add_middleware(AuthMiddleware, configuration=auth_settings)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


class TestAuthClientFixture:
    """``auth_client`` on an app that already opted into AuthMiddleware."""

    @pytest.fixture
    def app(self, app: FastAPI) -> FastAPI:
        app.add_middleware(AuthMiddleware)
        return app

    @pytest.mark.asyncio
    async def test_replaces_the_opted_in_middleware(self, app: FastAPI, auth_client: AsyncClient) -> None:
        del auth_client  # Its setup is what is under test.
        stack: list[object] = [middleware.cls for middleware in app.user_middleware]

        assert stack.count(AuthMiddleware) == 1


class TestAuthenticatedClientFixture:
    """``authenticated_client`` must be able to enforce authentication."""

    @pytest.fixture
    def real_provider(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(app_settings, "auth_provider_type", AuthProviderType.ORY)
        monkeypatch.setattr(app_settings, "auth_provider_url", TEST_ISSUER)

    @pytest.mark.asyncio
    async def test_opted_in_middleware_rejects_a_missing_token(
        self,
        real_provider: None,
        authenticated_app: FastAPI,
        authenticated_client: AsyncClient,
    ) -> None:
        del real_provider
        configuration = authenticated_app.state.settings.model_copy(update={"trust_gateway_identity_headers": True})
        authenticated_app.state.settings = configuration
        authenticated_app.add_middleware(AuthMiddleware, configuration=configuration)

        # The identity headers satisfy /users, so only the middleware can reject.
        response = await authenticated_client.get(
            PROTECTED_ENDPOINT,
            headers={"X-User-ID": VALID_USER_ID, "X-Email": VALID_USER_EMAIL},
        )

        assert response.status_code == HTTPStatus.UNAUTHORIZED
        # VALID_USER_ID is unmapped here, so the header dependency would answer 401 too.
        assert response.json() == {"detail": "Missing or invalid Authorization header"}


class TestJWTValidation:
    """Core JWT validation tests."""

    @pytest.mark.asyncio
    async def test_missing_authorization_header(self, auth_client: AsyncClient, verify_spy: AsyncMock) -> None:
        """Verify missing auth header returns 401."""
        response = await auth_client.get(PROTECTED_ENDPOINT)
        assert response.status_code == HTTPStatus.UNAUTHORIZED
        assert "detail" in response.json()
        verify_spy.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_malformed_authorization_header(self, auth_client: AsyncClient, verify_spy: AsyncMock) -> None:
        """Verify malformed Authorization header returns 401."""
        # Test header without "Bearer " prefix
        response = await auth_client.get(
            PROTECTED_ENDPOINT,
            headers={"Authorization": MALFORMED_HEADER_NO_BEARER},
        )
        assert response.status_code == HTTPStatus.UNAUTHORIZED

        # Test empty Authorization header
        response = await auth_client.get(
            PROTECTED_ENDPOINT,
            headers={"Authorization": MALFORMED_HEADER_EMPTY},
        )
        assert response.status_code == HTTPStatus.UNAUTHORIZED
        verify_spy.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_expired_token(
        self, auth_client: AsyncClient, auth_settings: Settings, verify_spy: AsyncMock
    ) -> None:
        """Verify expired JWT token returns 401."""
        # Create expired token
        expired_claims = {
            "sub": PROVIDER_SUBJECT,
            "email": VALID_USER_EMAIL,
            "exp": EXPIRED_TOKEN_CLAIM_EXP,
            "iat": int(time.time()) - 7200,
            "iss": TEST_ISSUER,
        }
        expired_token = jwt.encode(expired_claims, TEST_SECRET, algorithm="HS256")

        # Mock settings with public key
        auth_settings.auth_provider_type = AuthProviderType.AUTH0
        auth_settings.jwt_public_key = TEST_SECRET
        auth_settings.jwt_algorithm = "HS256"
        auth_settings.auth_provider_issuer = TEST_ISSUER
        auth_settings.auth_provider_url = None

        response = await auth_client.get(
            PROTECTED_ENDPOINT,
            headers={"Authorization": f"Bearer {expired_token}"},
        )
        assert response.status_code == HTTPStatus.UNAUTHORIZED
        verify_spy.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_invalid_signature(self, auth_client: AsyncClient, verify_spy: AsyncMock) -> None:
        """Verify token with invalid signature returns 401."""
        # Token with obviously invalid signature
        response = await auth_client.get(
            PROTECTED_ENDPOINT,
            headers={"Authorization": f"Bearer {INVALID_SIGNATURE_TOKEN}"},
        )
        assert response.status_code == HTTPStatus.UNAUTHORIZED
        verify_spy.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_missing_required_claims(
        self, auth_client: AsyncClient, auth_settings: Settings, verify_spy: AsyncMock
    ) -> None:
        """Verify token without required claims (sub, email) returns 401."""
        # Token missing 'sub' claim
        missing_sub_claims = {
            "email": VALID_USER_EMAIL,
            "exp": FUTURE_TOKEN_CLAIM_EXP,
            "iat": int(time.time()),
            "iss": TEST_ISSUER,
        }
        token_no_sub = jwt.encode(missing_sub_claims, TEST_SECRET, algorithm="HS256")

        auth_settings.auth_provider_type = AuthProviderType.AUTH0
        auth_settings.jwt_public_key = TEST_SECRET
        auth_settings.jwt_algorithm = "HS256"
        auth_settings.auth_provider_issuer = TEST_ISSUER
        auth_settings.auth_provider_url = None

        response = await auth_client.get(
            PROTECTED_ENDPOINT,
            headers={"Authorization": f"Bearer {token_no_sub}"},
        )
        assert response.status_code == HTTPStatus.UNAUTHORIZED

        # Token missing 'email' claim
        missing_email_claims = {
            "sub": PROVIDER_SUBJECT,
            "exp": FUTURE_TOKEN_CLAIM_EXP,
            "iat": int(time.time()),
            "iss": TEST_ISSUER,
        }
        token_no_email = jwt.encode(missing_email_claims, TEST_SECRET, algorithm="HS256")

        auth_settings.auth_provider_type = AuthProviderType.AUTH0
        auth_settings.jwt_public_key = TEST_SECRET
        auth_settings.jwt_algorithm = "HS256"
        auth_settings.auth_provider_issuer = TEST_ISSUER
        auth_settings.auth_provider_url = None

        response = await auth_client.get(
            PROTECTED_ENDPOINT,
            headers={"Authorization": f"Bearer {token_no_email}"},
        )
        assert response.status_code == HTTPStatus.UNAUTHORIZED
        assert verify_spy.await_count == 2

    @pytest.mark.asyncio
    async def test_invalid_token_format(self, auth_client: AsyncClient, verify_spy: AsyncMock) -> None:
        """Verify completely invalid token format returns 401."""
        invalid_tokens = [
            "not-a-jwt-token",
            "malformed.token",
            "a.b",  # Too few segments
            "a.b.c.d.e",  # Too many segments
        ]

        for invalid_token in invalid_tokens:
            response = await auth_client.get(
                PROTECTED_ENDPOINT,
                headers={"Authorization": f"Bearer {invalid_token}"},
            )
            assert response.status_code == HTTPStatus.UNAUTHORIZED
        assert verify_spy.await_count == len(invalid_tokens)

    @pytest.mark.asyncio
    async def test_token_with_wrong_algorithm(
        self, auth_client: AsyncClient, auth_settings: Settings, verify_spy: AsyncMock
    ) -> None:
        """Verify token signed with wrong algorithm is rejected."""
        # Create token with HS512 when we expect RS256/HS256
        wrong_algo_claims = {
            "sub": PROVIDER_SUBJECT,
            "email": VALID_USER_EMAIL,
            "exp": FUTURE_TOKEN_CLAIM_EXP,
            "iat": int(time.time()),
            "iss": TEST_ISSUER,
        }
        wrong_algo_token = jwt.encode(wrong_algo_claims, TEST_SECRET, algorithm=WRONG_ALGORITHM)

        auth_settings.auth_provider_type = AuthProviderType.AUTH0
        auth_settings.jwt_public_key = TEST_SECRET
        auth_settings.jwt_algorithm = "HS256"  # Expect HS256
        auth_settings.auth_provider_issuer = TEST_ISSUER
        auth_settings.auth_provider_url = None

        response = await auth_client.get(
            PROTECTED_ENDPOINT,
            headers={"Authorization": f"Bearer {wrong_algo_token}"},
        )
        assert response.status_code == HTTPStatus.UNAUTHORIZED
        verify_spy.assert_awaited_once()


class TestOryProvider:
    """Ory-specific authentication tests."""

    @pytest.mark.asyncio
    async def test_ory_token_validation_success(
        self, auth_client: AsyncClient, auth_settings: Settings, verify_spy: AsyncMock, provider_user: User
    ) -> None:
        """Verify successful Ory token introspection returns 200 with user context."""
        test_token = "ory_valid_token_12345"
        ory_introspection_response = {
            "active": True,
            "sub": PROVIDER_SUBJECT,
            "email": VALID_USER_EMAIL,
            "scope": "openid profile email",
            "exp": FUTURE_TOKEN_CLAIM_EXP,
        }

        auth_settings.auth_provider_type = AuthProviderType.ORY
        auth_settings.auth_provider_url = "https://test-ory.example.com"
        auth_settings.auth_provider_issuer = "https://test-ory.example.com/"
        auth_settings.jwt_public_key = None  # Remote validation only

        with patch("fastapi_template.core.auth.http_client") as mock_http_client:
            mock_client = AsyncMock()
            mock_response = MagicMock()
            mock_response.status_code = SUCCESSFUL_HTTP_STATUS
            mock_response.json.return_value = ory_introspection_response
            mock_client.post = AsyncMock(return_value=mock_response)
            mock_client.__aenter__.return_value = mock_client
            mock_client.__aexit__ = AsyncMock(return_value=None)
            mock_http_client.return_value = mock_client

            response = await auth_client.get(
                PRINCIPAL_PROBE,
                headers={"Authorization": f"Bearer {test_token}"},
            )
            assert response.status_code == HTTPStatus.OK
            assert response.json() == {"id": str(provider_user.id), "subject": PROVIDER_SUBJECT}
            verify_spy.assert_awaited_once()
            mock_client.post.assert_awaited_once()
            assert [call.args for call in mock_client.post.await_args_list] == [
                (f"https://test-ory.example.com{ORY_INTROSPECTION_PATH}",)
            ]

    @pytest.mark.asyncio
    async def test_ory_introspection_endpoint_failure(
        self, auth_client: AsyncClient, auth_settings: Settings, verify_spy: AsyncMock
    ) -> None:
        """Verify Ory introspection endpoint failure returns 401."""
        test_token = "ory_test_token"

        auth_settings.auth_provider_type = AuthProviderType.ORY
        auth_settings.auth_provider_url = "https://test-ory.example.com"
        auth_settings.jwt_public_key = None

        with patch("fastapi_template.core.auth.http_client") as mock_http_client:
            mock_client = AsyncMock()
            mock_response = MagicMock()
            mock_response.status_code = 500  # Ory server error
            mock_client.post = AsyncMock(return_value=mock_response)
            mock_client.__aenter__.return_value = mock_client
            mock_client.__aexit__ = AsyncMock(return_value=None)
            mock_http_client.return_value = mock_client

            response = await auth_client.get(
                PROTECTED_ENDPOINT,
                headers={"Authorization": f"Bearer {test_token}"},
            )
            assert response.status_code == HTTPStatus.UNAUTHORIZED
            verify_spy.assert_awaited_once()
            mock_client.post.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_ory_invalid_token(
        self, auth_client: AsyncClient, auth_settings: Settings, verify_spy: AsyncMock
    ) -> None:
        """Verify Ory returns 401 for inactive token."""
        test_token = "ory_inactive_token"
        ory_inactive_response = {
            "active": False,  # Token not active
        }

        auth_settings.auth_provider_type = AuthProviderType.ORY
        auth_settings.auth_provider_url = "https://test-ory.example.com"
        auth_settings.jwt_public_key = None

        with patch("fastapi_template.core.auth.http_client") as mock_http_client:
            mock_client = AsyncMock()
            mock_response = MagicMock()
            mock_response.status_code = SUCCESSFUL_HTTP_STATUS
            mock_response.json.return_value = ory_inactive_response
            mock_client.post = AsyncMock(return_value=mock_response)
            mock_client.__aenter__.return_value = mock_client
            mock_client.__aexit__ = AsyncMock(return_value=None)
            mock_http_client.return_value = mock_client

            response = await auth_client.get(
                PROTECTED_ENDPOINT,
                headers={"Authorization": f"Bearer {test_token}"},
            )
            assert response.status_code == HTTPStatus.UNAUTHORIZED
            verify_spy.assert_awaited_once()
            mock_client.post.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_ory_network_timeout(
        self, auth_client: AsyncClient, auth_settings: Settings, verify_spy: AsyncMock
    ) -> None:
        """Verify Ory network timeout returns 401."""
        test_token = "ory_timeout_token"

        auth_settings.auth_provider_type = AuthProviderType.ORY
        auth_settings.auth_provider_url = "https://test-ory.example.com"
        auth_settings.jwt_public_key = None

        with patch("fastapi_template.core.auth.http_client") as mock_http_client:
            mock_client = AsyncMock()
            mock_client.post = AsyncMock(side_effect=RequestError("Connection timeout"))
            mock_client.__aenter__.return_value = mock_client
            mock_client.__aexit__ = AsyncMock(return_value=None)
            mock_http_client.return_value = mock_client

            response = await auth_client.get(
                PROTECTED_ENDPOINT,
                headers={"Authorization": f"Bearer {test_token}"},
            )
            assert response.status_code == HTTPStatus.UNAUTHORIZED
            verify_spy.assert_awaited_once()
            mock_client.post.assert_awaited_once()


class TestAuth0Provider:
    """Auth0-specific authentication tests."""

    @pytest.mark.asyncio
    async def test_auth0_jwks_validation_success(
        self, auth_client: AsyncClient, auth_settings: Settings, verify_spy: AsyncMock, provider_user: User
    ) -> None:
        """Verify successful Auth0 JWT validation returns 200."""
        test_token = "auth0_valid_token_12345"
        auth0_userinfo_response = {
            "sub": PROVIDER_SUBJECT,
            "email": VALID_USER_EMAIL,
            "email_verified": True,
        }

        auth_settings.auth_provider_type = AuthProviderType.AUTH0
        auth_settings.auth_provider_url = "https://test.auth0.com"
        auth_settings.auth_provider_issuer = "https://test.auth0.com/"
        auth_settings.jwt_public_key = None

        with patch("fastapi_template.core.auth.http_client") as mock_http_client:
            mock_client = AsyncMock()
            mock_response = MagicMock()
            mock_response.status_code = SUCCESSFUL_HTTP_STATUS
            mock_response.json.return_value = auth0_userinfo_response
            mock_client.get = AsyncMock(return_value=mock_response)
            mock_client.__aenter__.return_value = mock_client
            mock_client.__aexit__ = AsyncMock(return_value=None)
            mock_http_client.return_value = mock_client

            response = await auth_client.get(
                PRINCIPAL_PROBE,
                headers={"Authorization": f"Bearer {test_token}"},
            )
            assert response.status_code == HTTPStatus.OK
            assert response.json() == {"id": str(provider_user.id), "subject": PROVIDER_SUBJECT}
            verify_spy.assert_awaited_once()
            mock_client.get.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_auth0_jwks_endpoint_unavailable(
        self, auth_client: AsyncClient, auth_settings: Settings, verify_spy: AsyncMock
    ) -> None:
        """Verify Auth0 JWKS endpoint unavailable returns 401."""
        test_token = "auth0_test_token"

        auth_settings.auth_provider_type = AuthProviderType.AUTH0
        auth_settings.auth_provider_url = "https://test.auth0.com"
        auth_settings.jwt_public_key = None

        with patch("fastapi_template.core.auth.http_client") as mock_http_client:
            mock_client = AsyncMock()
            mock_response = MagicMock()
            mock_response.status_code = 503  # Service unavailable
            mock_client.get = AsyncMock(return_value=mock_response)
            mock_client.__aenter__.return_value = mock_client
            mock_client.__aexit__ = AsyncMock(return_value=None)
            mock_http_client.return_value = mock_client

            response = await auth_client.get(
                PROTECTED_ENDPOINT,
                headers={"Authorization": f"Bearer {test_token}"},
            )
            assert response.status_code == HTTPStatus.UNAUTHORIZED
            verify_spy.assert_awaited_once()
            mock_client.get.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_auth0_invalid_audience(
        self,
        auth_client: AsyncClient,
        auth_settings: Settings,
        verify_spy: AsyncMock,
        provider_user: User,
        mock_http_client_factory: MockHTTPClientFactory,
    ) -> None:
        """Reject wrong audience even when a reachable Auth0 fallback accepts the token."""
        # Create token with wrong audience
        wrong_audience_claims = {
            "sub": PROVIDER_SUBJECT,
            "email": VALID_USER_EMAIL,
            "aud": "https://wrong-audience.example.com",
            "exp": FUTURE_TOKEN_CLAIM_EXP,
            "iat": int(time.time()),
            "iss": TEST_ISSUER,
        }
        wrong_aud_token = jwt.encode(wrong_audience_claims, TEST_SECRET, algorithm="HS256")

        auth_settings.auth_provider_type = AuthProviderType.AUTH0
        auth_settings.jwt_public_key = TEST_SECRET
        auth_settings.jwt_algorithm = "HS256"
        auth_settings.auth_provider_issuer = TEST_ISSUER
        auth_settings.auth_provider_audience = "expected-api-audience"
        auth_settings.auth_provider_url = "https://test.auth0.com"
        reachable_provider = mock_http_client_factory(
            get_response={"sub": PROVIDER_SUBJECT, "email": provider_user.email},
            get_status=SUCCESSFUL_HTTP_STATUS,
        )

        with patch("fastapi_template.core.auth.http_client", return_value=reachable_provider):
            response = await auth_client.get(
                PROTECTED_ENDPOINT,
                headers={"Authorization": f"Bearer {wrong_aud_token}"},
            )

        assert response.status_code == HTTPStatus.UNAUTHORIZED
        verify_spy.assert_awaited_once()
        reachable_provider.get.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_auth0_issuer_mismatch(
        self, auth_client: AsyncClient, auth_settings: Settings, verify_spy: AsyncMock
    ) -> None:
        """Verify Auth0 token with wrong issuer is rejected."""
        wrong_issuer = "https://wrong-issuer.auth0.com/"
        wrong_issuer_claims = {
            "sub": PROVIDER_SUBJECT,
            "email": VALID_USER_EMAIL,
            "exp": FUTURE_TOKEN_CLAIM_EXP,
            "iat": int(time.time()),
            "iss": wrong_issuer,
        }
        wrong_issuer_token = jwt.encode(wrong_issuer_claims, TEST_SECRET, algorithm="HS256")

        auth_settings.auth_provider_type = AuthProviderType.AUTH0
        auth_settings.jwt_public_key = TEST_SECRET
        auth_settings.jwt_algorithm = "HS256"
        auth_settings.auth_provider_issuer = TEST_ISSUER  # Different from token
        auth_settings.auth_provider_url = None

        response = await auth_client.get(
            PROTECTED_ENDPOINT,
            headers={"Authorization": f"Bearer {wrong_issuer_token}"},
        )
        assert response.status_code == HTTPStatus.UNAUTHORIZED
        verify_spy.assert_awaited_once()


class TestKeycloakProvider:
    """Keycloak-specific authentication tests."""

    @pytest.mark.asyncio
    async def test_keycloak_token_validation(
        self, auth_client: AsyncClient, auth_settings: Settings, verify_spy: AsyncMock, provider_user: User
    ) -> None:
        """Verify Keycloak token validation succeeds with valid token."""
        test_token = "keycloak_valid_token_12345"
        keycloak_introspection_response = {
            "active": True,
            "sub": PROVIDER_SUBJECT,
            "email": VALID_USER_EMAIL,
            "exp": FUTURE_TOKEN_CLAIM_EXP,
            "realm_access": {"roles": ["user"]},
        }

        auth_settings.auth_provider_type = AuthProviderType.KEYCLOAK
        auth_settings.auth_provider_url = "https://keycloak.example.com/realms/test-realm"
        auth_settings.jwt_public_key = None
        auth_settings.keycloak_client_id = "test-api-client"
        auth_settings.keycloak_client_secret = SecretStr("test-only-secret")

        with patch("fastapi_template.core.auth.http_client") as mock_http_client:
            mock_client = AsyncMock()
            mock_response = MagicMock()
            mock_response.status_code = SUCCESSFUL_HTTP_STATUS
            mock_response.json.return_value = keycloak_introspection_response
            mock_client.post = AsyncMock(return_value=mock_response)
            mock_client.__aenter__.return_value = mock_client
            mock_client.__aexit__ = AsyncMock(return_value=None)
            mock_http_client.return_value = mock_client

            response = await auth_client.get(
                PRINCIPAL_PROBE,
                headers={"Authorization": f"Bearer {test_token}"},
            )
            assert response.status_code == HTTPStatus.OK
            assert response.json() == {"id": str(provider_user.id), "subject": PROVIDER_SUBJECT}
            verify_spy.assert_awaited_once()
            mock_client.post.assert_awaited_once()
            post_call = mock_client.post.await_args
            assert post_call is not None
            assert isinstance(post_call.kwargs["auth"], BasicAuth)

    @pytest.mark.asyncio
    async def test_keycloak_realm_configuration(
        self, auth_client: AsyncClient, auth_settings: Settings, verify_spy: AsyncMock
    ) -> None:
        """Verify Keycloak realm is properly configured in provider URL."""
        test_token = "keycloak_token"
        realm_name = "custom-realm"
        expected_url = f"https://keycloak.example.com/realms/{realm_name}"

        auth_settings.auth_provider_type = AuthProviderType.KEYCLOAK
        auth_settings.auth_provider_url = expected_url
        auth_settings.jwt_public_key = None
        auth_settings.keycloak_client_id = "test-api-client"
        auth_settings.keycloak_client_secret = SecretStr("test-only-secret")

        with patch("fastapi_template.core.auth.http_client") as mock_http_client:
            mock_client = AsyncMock()
            mock_response = MagicMock()
            mock_response.status_code = SUCCESSFUL_HTTP_STATUS
            mock_response.json.return_value = {
                "active": True,
                "sub": PROVIDER_SUBJECT,
                "email": VALID_USER_EMAIL,
            }
            mock_client.post = AsyncMock(return_value=mock_response)
            mock_client.__aenter__.return_value = mock_client
            mock_client.__aexit__ = AsyncMock(return_value=None)
            mock_http_client.return_value = mock_client

            # Make request to verify realm is used in introspection URL
            response = await auth_client.get(
                PROTECTED_ENDPOINT,
                headers={"Authorization": f"Bearer {test_token}"},
            )
            assert response.status_code == HTTPStatus.OK
            verify_spy.assert_awaited_once()
            mock_client.post.assert_awaited_once()
            introspection_url = f"{expected_url}/protocol/openid-connect/token/introspect"
            assert [call.args for call in mock_client.post.await_args_list] == [(introspection_url,)]
            post_call = mock_client.post.await_args
            assert post_call is not None
            assert isinstance(post_call.kwargs["auth"], BasicAuth)

    @pytest.mark.asyncio
    async def test_keycloak_offline_token(
        self, auth_client: AsyncClient, auth_settings: Settings, verify_spy: AsyncMock
    ) -> None:
        """Verify Keycloak offline token (long-lived) is validated correctly."""
        offline_token = "keycloak_offline_token_12345"
        keycloak_offline_response = {
            "active": True,
            "sub": PROVIDER_SUBJECT,
            "email": VALID_USER_EMAIL,
            "typ": "Offline",
            "exp": FUTURE_TOKEN_CLAIM_EXP + 86400 * 30,  # 30 days from now
        }

        auth_settings.auth_provider_type = AuthProviderType.KEYCLOAK
        auth_settings.auth_provider_url = "https://keycloak.example.com/realms/test-realm"
        auth_settings.jwt_public_key = None
        auth_settings.keycloak_client_id = "test-api-client"
        auth_settings.keycloak_client_secret = SecretStr("test-only-secret")

        with patch("fastapi_template.core.auth.http_client") as mock_http_client:
            mock_client = AsyncMock()
            mock_response = MagicMock()
            mock_response.status_code = SUCCESSFUL_HTTP_STATUS
            mock_response.json.return_value = keycloak_offline_response
            mock_client.post = AsyncMock(return_value=mock_response)
            mock_client.__aenter__.return_value = mock_client
            mock_client.__aexit__ = AsyncMock(return_value=None)
            mock_http_client.return_value = mock_client

            response = await auth_client.get(
                PROTECTED_ENDPOINT,
                headers={"Authorization": f"Bearer {offline_token}"},
            )
            assert response.status_code == HTTPStatus.OK
            verify_spy.assert_awaited_once()
            mock_client.post.assert_awaited_once()
            post_call = mock_client.post.await_args
            assert post_call is not None
            assert isinstance(post_call.kwargs["auth"], BasicAuth)


class TestCognitoProvider:
    """AWS Cognito-specific tests."""

    @pytest.mark.asyncio
    async def test_cognito_jwks_validation(
        self,
        auth_client: AsyncClient,
        auth_settings: Settings,
        verify_spy: AsyncMock,
        provider_user: User,
        rsa_key_pair_factory: Callable[[], tuple[rsa.RSAPrivateKey, str]],
    ) -> None:
        """Check direct Cognito JWT audience and reject mismatches without JWKS fallback."""
        private_key, public_key = rsa_key_pair_factory()
        expected_audience = "cognito-app-client"
        auth_settings.auth_provider_type = AuthProviderType.COGNITO
        auth_settings.auth_provider_url = "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_XXXXX"
        auth_settings.jwt_public_key = public_key
        auth_settings.jwt_algorithm = "RS256"
        auth_settings.auth_provider_issuer = TEST_ISSUER
        auth_settings.auth_provider_audience = expected_audience

        def token(audience: str | None) -> str:
            claims: dict[str, Any] = {
                "sub": PROVIDER_SUBJECT,
                "email": provider_user.email,
                "email_verified": True,
                "token_use": "access",
                "exp": FUTURE_TOKEN_CLAIM_EXP,
                "iat": int(time.time()),
                "iss": TEST_ISSUER,
            }
            if audience is not None:
                claims["aud"] = audience
            return jwt.encode(claims, private_key, algorithm="RS256")

        with patch("fastapi_template.core.auth._fetch_jwks_for_cognito", new_callable=AsyncMock) as jwks_fetch:
            responses = [
                await auth_client.get(PRINCIPAL_PROBE, headers={"Authorization": f"Bearer {token(aud)}"})
                for aud in (expected_audience, None, "wrong-audience")
            ]

        assert [response.status_code for response in responses] == [200, 401, 401]
        assert responses[0].json() == {"id": str(provider_user.id), "subject": PROVIDER_SUBJECT}
        assert verify_spy.await_count == 3
        jwks_fetch.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_cognito_user_pool_validation(
        self, auth_client: AsyncClient, auth_settings: Settings, verify_spy: AsyncMock
    ) -> None:
        """Verify Cognito validates user pool ID in issuer claim."""
        user_pool_id = "us-east-1_ABCDEF123"
        correct_issuer = f"https://cognito-idp.us-east-1.amazonaws.com/{user_pool_id}"

        cognito_claims = {
            "sub": PROVIDER_SUBJECT,
            "email": VALID_USER_EMAIL,
            "token_use": "access",
            "exp": FUTURE_TOKEN_CLAIM_EXP,
            "iat": int(time.time()),
            "iss": correct_issuer,
        }
        cognito_token = jwt.encode(cognito_claims, TEST_SECRET, algorithm="HS256")

        auth_settings.auth_provider_type = AuthProviderType.COGNITO
        auth_settings.auth_provider_url = correct_issuer
        auth_settings.jwt_public_key = TEST_SECRET
        auth_settings.jwt_algorithm = "HS256"
        auth_settings.auth_provider_issuer = correct_issuer

        response = await auth_client.get(
            PROTECTED_ENDPOINT,
            headers={"Authorization": f"Bearer {cognito_token}"},
        )
        assert response.status_code == HTTPStatus.OK
        verify_spy.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_cognito_id_token_vs_access_token(
        self, auth_client: AsyncClient, auth_settings: Settings, verify_spy: AsyncMock
    ) -> None:
        """Verify Cognito distinguishes between ID tokens and access tokens."""
        # Create ID token (typically used for user info)
        id_token_claims = {
            "sub": PROVIDER_SUBJECT,
            "email": VALID_USER_EMAIL,
            "token_use": "id",  # ID token
            "exp": FUTURE_TOKEN_CLAIM_EXP,
            "iat": int(time.time()),
            "iss": TEST_ISSUER,
        }
        id_token = jwt.encode(id_token_claims, TEST_SECRET, algorithm="HS256")

        # Create access token (typically used for API authorization)
        access_token_claims = {
            "sub": PROVIDER_SUBJECT,
            "email": VALID_USER_EMAIL,
            "token_use": "access",  # Access token
            "exp": FUTURE_TOKEN_CLAIM_EXP,
            "iat": int(time.time()),
            "iss": TEST_ISSUER,
        }
        access_token = jwt.encode(access_token_claims, TEST_SECRET, algorithm="HS256")

        auth_settings.auth_provider_type = AuthProviderType.COGNITO
        auth_settings.jwt_public_key = TEST_SECRET
        auth_settings.jwt_algorithm = "HS256"
        auth_settings.auth_provider_issuer = TEST_ISSUER

        # Both token types should be accepted (implementation-dependent)
        for token in [id_token, access_token]:
            response = await auth_client.get(
                PROTECTED_ENDPOINT,
                headers={"Authorization": f"Bearer {token}"},
            )
            assert response.status_code == HTTPStatus.OK
        assert verify_spy.await_count == 2


class TestAuthBypass:
    """Authentication bypass attempt prevention."""

    @pytest.mark.asyncio
    async def test_null_token_rejected(self, auth_client: AsyncClient, verify_spy: AsyncMock) -> None:
        """Verify null/None token is rejected."""
        # Try various null-like values
        null_values = [
            "null",
            "None",
            "undefined",
            "nil",
        ]

        for null_value in null_values:
            response = await auth_client.get(
                PROTECTED_ENDPOINT,
                headers={"Authorization": f"Bearer {null_value}"},
            )
            assert response.status_code == HTTPStatus.UNAUTHORIZED
        assert verify_spy.await_count == len(null_values)

    @pytest.mark.asyncio
    async def test_empty_bearer_token(self, auth_client: AsyncClient, verify_spy: AsyncMock) -> None:
        """Verify empty Bearer token is rejected."""
        # Test with just "Bearer " and no token
        response = await auth_client.get(
            PROTECTED_ENDPOINT,
            headers={"Authorization": "Bearer "},
        )
        assert response.status_code == HTTPStatus.UNAUTHORIZED

        # Test with "Bearer" followed by whitespace
        response = await auth_client.get(
            PROTECTED_ENDPOINT,
            headers={"Authorization": "Bearer    "},
        )
        assert response.status_code == HTTPStatus.UNAUTHORIZED
        verify_spy.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_sql_injection_in_token(self, auth_client: AsyncClient, verify_spy: AsyncMock) -> None:
        """Verify SQL injection attempts in token are rejected."""
        sql_injection_payloads = [
            "' OR '1'='1",
            "'; DROP TABLE users; --",
            "admin'--",
            "1' UNION SELECT * FROM users--",
        ]

        for payload in sql_injection_payloads:
            response = await auth_client.get(
                PROTECTED_ENDPOINT,
                headers={"Authorization": f"Bearer {payload}"},
            )
            assert response.status_code == HTTPStatus.UNAUTHORIZED
        assert verify_spy.await_count == len(sql_injection_payloads)

    @pytest.mark.asyncio
    async def test_unmapped_opaque_subject_is_rejected_after_verification(
        self, auth_client: AsyncClient, auth_settings: Settings, verify_spy: AsyncMock
    ) -> None:
        """Provider subject remains opaque and requires an explicit identity link."""
        path_traversal_claims = {
            "sub": "../../etc/passwd",
            "email": VALID_USER_EMAIL,
            "exp": FUTURE_TOKEN_CLAIM_EXP,
            "iat": int(time.time()),
            "iss": TEST_ISSUER,
        }
        traversal_token = jwt.encode(path_traversal_claims, TEST_SECRET, algorithm="HS256")

        auth_settings.auth_provider_type = AuthProviderType.AUTH0
        auth_settings.jwt_public_key = TEST_SECRET
        auth_settings.jwt_algorithm = "HS256"
        auth_settings.auth_provider_issuer = TEST_ISSUER

        response = await auth_client.get(
            PROTECTED_ENDPOINT,
            headers={"Authorization": f"Bearer {traversal_token}"},
        )
        assert response.status_code == HTTPStatus.UNAUTHORIZED
        assert response.json() == {"detail": "Unknown user identity"}
        verify_spy.assert_awaited_once()


class TestAuthHelperFunctions:
    """Test authentication helper functions directly."""

    def test_extract_bearer_token_success(self) -> None:
        """Verify _extract_bearer_token extracts token correctly."""
        auth_header = "Bearer valid_token_12345"
        token = _extract_bearer_token(auth_header)
        assert token == "valid_token_12345"

    def test_extract_bearer_token_with_whitespace(self) -> None:
        """Verify _extract_bearer_token handles extra whitespace."""
        auth_header = "Bearer    token_with_spaces   "
        token = _extract_bearer_token(auth_header)
        assert token == "token_with_spaces"

    def test_extract_bearer_token_missing_bearer(self) -> None:
        """Verify _extract_bearer_token returns None for invalid format."""
        auth_header = "InvalidFormat token123"
        token = _extract_bearer_token(auth_header)
        assert token is None

    def test_extract_bearer_token_none_input(self) -> None:
        """Verify _extract_bearer_token handles None input."""
        token = _extract_bearer_token(None)
        assert token is None

    def test_extract_verified_identity_keeps_external_subject_separate(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """Verified provider subjects remain external until identity mapping."""
        configuration = test_settings_factory(auth_provider_type="ory", auth_provider_issuer=TEST_ISSUER)
        claims: dict[str, Any] = {
            "sub": "opaque-provider-subject",
            "email": VALID_USER_EMAIL,
            "org_id": VALID_ORG_ID,
            "iss": TEST_ISSUER,
        }
        identity = _extract_verified_identity(claims, configuration=configuration, gateway_mode=False)
        assert identity.subject == "opaque-provider-subject"
        assert identity.issuer == TEST_ISSUER
        assert identity.namespace == "provider"
        assert identity.email == VALID_USER_EMAIL
        assert identity.organization_id == UUID(VALID_ORG_ID)

    def test_extract_verified_identity_rejects_missing_sub(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        claims: dict[str, Any] = {
            "email": VALID_USER_EMAIL,
        }
        configuration = test_settings_factory(auth_provider_type="ory", auth_provider_issuer=TEST_ISSUER)
        with pytest.raises(TokenValidationError, match="sub"):
            _extract_verified_identity(claims, configuration=configuration, gateway_mode=False)

    def test_extract_verified_identity_rejects_wrong_issuer(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        claims: dict[str, Any] = {
            "sub": PROVIDER_SUBJECT,
            "email": VALID_USER_EMAIL,
            "iss": "https://wrong.example/",
        }
        configuration = test_settings_factory(auth_provider_type="ory", auth_provider_issuer=TEST_ISSUER)
        with pytest.raises(TokenValidationError, match="issuer"):
            _extract_verified_identity(claims, configuration=configuration, gateway_mode=False)


@pytest.mark.integration
class TestGatewayJWTValidation:
    @pytest.mark.asyncio
    async def test_real_middleware_uses_gateway_trust_and_does_not_authorize_org_claim(
        self,
        gateway_signer: GatewayTokenSigner,
        mock_http_client_factory: MockHTTPClientFactory,
        tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
        session_maker: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.DEBUG)
        organization, user = await tenant_factory(
            "Gateway Middleware Organization",
            "Gateway Middleware User",
            "gateway-middleware@example.com",
            kratos_identity_id=GATEWAY_SUBJECT,
        )
        assert organization.id is not None
        assert user.id is not None
        assert user.kratos_identity_id is not None
        gateway_app = FastAPI()
        gateway_app.state.async_session_maker = session_maker
        gateway_app.add_middleware(AuthMiddleware)

        @gateway_app.get("/protected")
        async def protected(request: Request) -> dict[str, Any]:
            user = request.state.user
            return {
                "id": str(user.id),
                "email": user.email,
                "organization_id": str(user.organization_id) if user.organization_id else None,
                "subject": user.subject,
                "issuer": user.issuer,
            }

        transport = ASGITransport(app=gateway_app)
        mock_client = mock_http_client_factory(get_response=gateway_signer.public_jwks)
        with (
            patch("fastapi_template.core.auth.http_client", return_value=mock_client),
            patch(
                "fastapi_template.core.auth.get_logging_context",
                return_value={"request_id": "request-123", "user_id": "ambient-user", "org_id": "ambient-org"},
            ),
        ):
            async with AsyncClient(transport=transport, base_url="http://test") as http:
                token = gateway_signer.sign(
                    subject=UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
                    claims={"email": VALID_USER_EMAIL, "org_id": VALID_ORG_ID},
                )
                response = await http.get("/protected", headers={"Authorization": f"Bearer {token}"})
                assert response.status_code == HTTPStatus.OK
                assert response.json() == {
                    "id": str(user.id),
                    "email": VALID_USER_EMAIL,
                    "organization_id": None,
                    "subject": str(GATEWAY_SUBJECT),
                    "issuer": gateway_signer.issuer,
                }

                token_without_email = gateway_signer.sign(
                    subject=UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
                    excluded_claims={"email"},
                )
                missing_email = await http.get(
                    "/protected",
                    headers={"Authorization": f"Bearer {token_without_email}"},
                )
                assert missing_email.status_code == HTTPStatus.UNAUTHORIZED
        gateway_auth_events = [
            record
            for record in caplog.records
            if record.message in {"token_validated", "user_authenticated", "token_validation_failed"}
        ]
        assert gateway_auth_events
        assert all(getattr(record, "request_id", None) == "request-123" for record in gateway_auth_events)
        assert all(not hasattr(record, "subject") and not hasattr(record, "issuer") for record in gateway_auth_events)
        authenticated = next(record for record in gateway_auth_events if record.message == "user_authenticated")
        assert getattr(authenticated, "user_id", None) == str(user.id)
        assert not hasattr(authenticated, "org_id")
        assert app_settings.oathkeeper_jwks_url == gateway_signer.jwks_url

    @pytest.mark.asyncio
    async def test_direct_token_selection_audits_mapped_app_user_without_external_identity_fields(
        self,
        session_maker: async_sessionmaker[AsyncSession],
        tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
        provider_identity_factory: Callable[[UUID, str, str], Awaitable[ProviderIdentity]],
        test_settings_factory: Callable[..., Settings],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.DEBUG, logger="fastapi_template.core.auth")
        organization, user = await tenant_factory(
            "Direct Selection Organization",
            "Direct Selection User",
            "direct-selection@example.com",
        )
        assert organization.id is not None
        assert user.id is not None
        subject = "opaque-direct-selection-subject"
        await provider_identity_factory(user.id, TEST_ISSUER, subject)
        configuration = test_settings_factory(
            auth_provider_type=AuthProviderType.ORY,
            auth_provider_issuer=TEST_ISSUER,
        )
        app = FastAPI()
        app.state.async_session_maker = session_maker
        app.add_middleware(AuthMiddleware, configuration=configuration)

        @app.get("/principal")
        async def principal(request: Request) -> dict[str, str | None]:
            current_user = request.state.user
            return {
                "id": str(current_user.id),
                "subject": current_user.subject,
                "issuer": current_user.issuer,
                "organization_id": str(current_user.organization_id) if current_user.organization_id else None,
            }

        claims = {
            "sub": subject,
            "iss": TEST_ISSUER,
            "email": user.email,
            "org_id": str(organization.id),
        }
        with patch.object(auth_module, "verify_token", new=AsyncMock(return_value=claims)):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
                response = await http.get("/principal", headers={"Authorization": "Bearer direct-token"})

        assert response.status_code == HTTPStatus.OK
        assert response.json() == {
            "id": str(user.id),
            "subject": subject,
            "issuer": TEST_ISSUER,
            "organization_id": str(organization.id),
        }
        selections = _selection_events(caplog)
        assert len(selections) == 1
        assert getattr(selections[0], "user_id", None) == str(user.id)
        assert getattr(selections[0], "organization_id", None) == str(organization.id)
        assert getattr(selections[0], "source", None) == str(AuthProviderType.ORY)
        authenticated = next(record for record in caplog.records if record.message == "user_authenticated")
        assert getattr(authenticated, "user_id", None) == str(user.id)
        assert getattr(authenticated, "auth_source", None) == str(AuthProviderType.ORY)
        assert not hasattr(authenticated, "subject")
        assert not hasattr(authenticated, "issuer")

        caplog.clear()
        nonmember_claims = {**claims, "org_id": str(uuid4())}
        with patch.object(auth_module, "verify_token", new=AsyncMock(return_value=nonmember_claims)):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
                nonmember_response = await http.get("/principal", headers={"Authorization": "Bearer direct-token"})
        assert nonmember_response.status_code == HTTPStatus.FORBIDDEN
        assert _selection_events(caplog) == []
        assert _refusals(caplog) == [
            {
                "reason": "not_member",
                "auth_source": str(AuthProviderType.ORY),
                "user_id": str(user.id),
                "organization_id": nonmember_claims["org_id"],
            }
        ]

        caplog.clear()
        unmapped_claims = {**claims, "sub": "unmapped-direct-subject"}
        with patch.object(auth_module, "verify_token", new=AsyncMock(return_value=unmapped_claims)):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
                unmapped_response = await http.get("/principal", headers={"Authorization": "Bearer direct-token"})
        assert unmapped_response.status_code == HTTPStatus.UNAUTHORIZED
        assert _refusals(caplog) == [{"reason": "unknown_identity", "auth_source": str(AuthProviderType.ORY)}]
        assert not [record for record in caplog.records if record.message == "token_validation_failed"]

    @pytest.mark.asyncio
    async def test_header_dependency_resolves_kratos_identity_before_membership(
        self,
        session: AsyncSession,
        tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
        test_settings_factory: Callable[..., Settings],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.DEBUG)
        organization, user = await tenant_factory(
            "Header Gateway Organization",
            "Header Gateway User",
            "header_gateway@example.com",
            kratos_identity_id=UUID("cccccccc-cccc-cccc-cccc-cccccccccccc"),
        )
        assert organization.id is not None
        assert user.id is not None
        assert user.kratos_identity_id is not None
        trusted_settings = test_settings_factory(trust_gateway_identity_headers=True)
        first_app = FastAPI()
        first_app.state.settings = trusted_settings
        header_request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/principal",
                "headers": [],
                "query_string": b"",
                "server": ("test", 80),
                "client": ("test", 1),
                "scheme": "http",
                "http_version": "1.1",
                "app": first_app,
                "state": {},
            }
        )
        principal = await get_user_from_headers(
            header_request,
            (user.kratos_identity_id, user.email, organization.id),
            session,
        )
        assert principal.id == user.id
        assert principal.id != user.kratos_identity_id
        assert principal.subject == str(user.kratos_identity_id)
        assert any(
            record.message == "organization_selected"
            and getattr(record, "user_id", None) == str(user.id)
            and getattr(record, "source", None) == "X-Selected-Org"
            for record in caplog.records
        )

        another_app = FastAPI()
        another_app.state.settings = trusted_settings
        another_request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/principal",
                "headers": [],
                "query_string": b"",
                "server": ("test", 80),
                "client": ("test", 1),
                "scheme": "http",
                "http_version": "1.1",
                "app": another_app,
                "state": {},
            }
        )
        with pytest.raises(HTTPException) as error:
            await get_user_from_headers(
                another_request,
                (user.id, user.email, organization.id),
                session,
            )
        assert error.value.status_code == HTTPStatus.UNAUTHORIZED

    @pytest.mark.parametrize(
        "gateway_issuer",
        [pytest.param("https://gateway.example/", id="gateway-configured"), pytest.param(None, id="no-gateway")],
    )
    @pytest.mark.asyncio
    async def test_header_only_principal_takes_the_trusted_gateway_issuer(
        self,
        session: AsyncSession,
        tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
        test_settings_factory: Callable[..., Settings],
        gateway_issuer: str | None,
    ) -> None:
        _organization, user = await tenant_factory(
            "Header Issuer Organization",
            "Header Issuer User",
            "header-issuer@example.com",
            kratos_identity_id=uuid4(),
        )
        assert user.kratos_identity_id is not None
        application = FastAPI()
        application.state.settings = test_settings_factory(
            trust_gateway_identity_headers=True,
            oathkeeper_jwks_url="https://gateway.example/jwks.json" if gateway_issuer else None,
            oathkeeper_issuer=gateway_issuer,
            oathkeeper_audience="gateway-audience" if gateway_issuer else None,
        )
        request = Request({"type": "http", "headers": [], "app": application, "state": {}})

        principal = await get_user_from_headers(request, (user.kratos_identity_id, user.email, None), session)

        assert principal.issuer == gateway_issuer

    @pytest.mark.asyncio
    async def test_unmapped_identity_is_rejected_without_or_with_organization_selection(
        self,
        session_maker: async_sessionmaker[AsyncSession],
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        unmapped_identity = uuid4()

        async def get_session_override() -> AsyncGenerator[AsyncSession]:
            async with session_maker() as session:
                yield session

        header_app = FastAPI()
        header_app.state.settings = test_settings_factory(trust_gateway_identity_headers=True)
        header_app.dependency_overrides[get_session] = get_session_override

        @header_app.get("/principal")
        async def principal(current_user: CurrentUserFromHeaders) -> dict[str, str]:
            return {"id": str(current_user.id)}

        headers = {"X-User-ID": str(unmapped_identity), "X-Email": VALID_USER_EMAIL}
        async with AsyncClient(transport=ASGITransport(app=header_app), base_url="http://test") as http:
            unselected = await http.get("/principal", headers=headers)
            selected = await http.get("/principal", headers={**headers, "X-Selected-Org": str(uuid4())})

        assert unselected.status_code == HTTPStatus.UNAUTHORIZED
        assert selected.status_code == HTTPStatus.UNAUTHORIZED
        assert selected.json() == {"detail": "Unknown user identity"}


def _header_identity_middleware_app(
    session_maker: async_sessionmaker[AsyncSession],
    configuration: Settings | None = None,
    *,
    set_app_settings: bool = True,
) -> tuple[FastAPI, list[str]]:
    handled: list[str] = []
    header_app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    header_app.state.async_session_maker = session_maker
    if configuration is not None and set_app_settings:
        header_app.state.settings = configuration

    async def get_session_override() -> AsyncGenerator[AsyncSession]:
        async with session_maker() as session:
            yield session

    header_app.dependency_overrides[get_session] = get_session_override
    # Starlette executes middleware in reverse add order: auth runs first.
    header_app.add_middleware(TenantIsolationMiddleware)
    header_app.add_middleware(AuthMiddleware, configuration=configuration)

    def identity_payload(
        request: Request,
        current_user: CurrentUser | None,
    ) -> dict[str, str | None]:
        return {
            "id": str(current_user.id) if current_user else None,
            "email": current_user.email if current_user else None,
            "organization_id": (
                str(current_user.organization_id) if current_user and current_user.organization_id else None
            ),
            "middleware_user": str(request.state.user.id) if request.state.user else None,
            "middleware_tenant": (str(request.state.tenant.organization_id) if request.state.tenant else None),
        }

    @header_app.get("/health")
    async def optional_principal(
        request: Request,
        current_user: OptionalUserFromHeaders,
    ) -> dict[str, str | None]:
        handled.append("optional")
        return identity_payload(request, current_user)

    @header_app.get("/ping")
    async def required_principal(
        request: Request,
        current_user: CurrentUserFromHeaders,
    ) -> dict[str, str | None]:
        handled.append("required")
        return identity_payload(request, current_user)

    @header_app.get("/users")
    async def protected_optional_principal(
        current_user: OptionalUserFromHeaders,
    ) -> dict[str, str | None]:
        handled.append("protected")
        return {"id": str(current_user.id) if current_user else None}

    @header_app.get("/combined")
    async def combined_principal(current_user: CurrentUserFromHeaders) -> dict[str, str | None]:
        handled.append("combined")
        return {
            "id": str(current_user.id),
            "subject": current_user.subject,
            "issuer": current_user.issuer,
            "organization_id": str(current_user.organization_id) if current_user.organization_id else None,
        }

    @header_app.get("/combined-optional")
    async def combined_optional_principal(current_user: OptionalUserFromHeaders) -> dict[str, str | None]:
        handled.append("combined-optional")
        assert current_user is not None
        return {
            "id": str(current_user.id),
            "subject": current_user.subject,
            "issuer": current_user.issuer,
            "organization_id": str(current_user.organization_id) if current_user.organization_id else None,
        }

    @header_app.get("/redoc")
    async def redoc_probe() -> dict[str, str]:
        handled.append("redoc")
        return {"status": "ok"}

    return header_app, handled


def _selection_events(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.message == "organization_selected"]


def _refusals(caplog: pytest.LogCaptureFixture) -> list[dict[str, str | None]]:
    """Return the identifying fields of each refusal record, checking its level."""
    records = [record for record in caplog.records if record.message == "access_refused"]
    assert all(record.levelno == logging.WARNING for record in records)
    keys = ("reason", "auth_source", "user_id", "organization_id", "subject", "issuer", "email", "token", "error")
    return [{key: record.__dict__[key] for key in keys if key in record.__dict__} for record in records]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_gateway_header_trust_is_app_local_and_fails_closed_before_lookup(
    session_maker: async_sessionmaker[AsyncSession],
    session: AsyncSession,
    tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
    count_identity_queries: Callable[[], AbstractContextManager[dict[str, int]]],
    test_settings_factory: Callable[..., Settings],
) -> None:
    # A mapped member, so a lookup that wrongly ran would be counted.
    organization, user = await tenant_factory(
        "Header Trust Organization",
        "Header Trust User",
        "header-trust@example.com",
        kratos_identity_id=uuid4(),
    )
    assert organization.id is not None
    assert user.id is not None
    assert user.kratos_identity_id is not None
    trusted_settings = test_settings_factory(trust_gateway_identity_headers=True)
    disabled_settings = test_settings_factory(trust_gateway_identity_headers=False)
    missing_app, _ = _header_identity_middleware_app(
        session_maker,
        trusted_settings,
        set_app_settings=False,
    )
    disabled_app, _ = _header_identity_middleware_app(session_maker, disabled_settings)
    trusted_app, _ = _header_identity_middleware_app(session_maker, trusted_settings)
    valid_headers = {"X-User-ID": str(user.kratos_identity_id), "X-Email": user.email}
    selected_headers = {**valid_headers, "X-Selected-Org": str(organization.id)}
    supplied_headers = (
        {"X-User-ID": str(user.kratos_identity_id)},
        {"X-User-ID": "", "X-Email": ""},
        {"X-Selected-Org": str(organization.id)},
        {"X-User-ID": "not-a-uuid", "X-Email": user.email},
        valid_headers,
        selected_headers,
    )
    # /ping takes the required dependency, /health the optional one.
    paths = ("/ping", "/health")
    fixed_refusal = {"detail": "Identity headers are not trusted"}

    for untrusted_app in (missing_app, disabled_app):
        async with AsyncClient(transport=ASGITransport(app=untrusted_app), base_url="http://test") as http:
            anonymous = await http.get("/health")
            assert anonymous.status_code == HTTPStatus.OK
            for path in paths:
                for headers in supplied_headers:
                    with count_identity_queries() as counts:
                        refused = await http.get(path, headers=headers)
                    assert refused.status_code == HTTPStatus.UNAUTHORIZED, (path, headers)
                    assert refused.json() == fixed_refusal, (path, headers)
                    assert counts == {"kratos": 0, "provider": 0, "membership": 0}, (path, headers)

    async with AsyncClient(transport=ASGITransport(app=trusted_app), base_url="http://test") as trusted_http:
        for path in paths:
            with count_identity_queries() as trusted_counts:
                accepted = await trusted_http.get(path, headers=selected_headers)
            assert accepted.status_code == HTTPStatus.OK, path
            assert accepted.json()["id"] == str(user.id)
            assert trusted_counts == {"kratos": 1, "provider": 0, "membership": 1}
            unselected = await trusted_http.get(path, headers=valid_headers)
            assert unselected.status_code == HTTPStatus.OK, path
            assert unselected.json()["id"] == str(user.id)

    bare_application = FastAPI()
    direct_request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/principal",
            "headers": [],
            "query_string": b"",
            "server": ("test", 80),
            "client": ("test", 1),
            "scheme": "http",
            "http_version": "1.1",
            "app": bare_application,
            "state": {},
        }
    )
    with count_identity_queries() as direct_counts, pytest.raises(HTTPException) as direct_error:
        await get_user_from_headers(
            direct_request,
            (user.kratos_identity_id, user.email, None),
            session,
        )
    assert direct_error.value.status_code == HTTPStatus.UNAUTHORIZED
    assert direct_error.value.detail == "Identity headers are not trusted"
    assert direct_counts == {"kratos": 0, "provider": 0, "membership": 0}


@pytest.mark.integration
@pytest.mark.asyncio
async def test_optional_header_dependency_preserves_strict_credentials(
    session_maker: async_sessionmaker[AsyncSession],
    tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
    test_settings_with_auth: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for module in (config_module, auth_module, tenants_module):
        monkeypatch.setattr(module, "settings", test_settings_with_auth)
    _organization, user = await tenant_factory(
        "Optional Header Probe Organization",
        "Optional Header Probe User",
        "optional-header-probe@example.com",
        kratos_identity_id=UUID(VALID_USER_ID),
    )
    assert user.id is not None
    trusted_settings = test_settings_with_auth.model_copy(update={"trust_gateway_identity_headers": True})
    header_app, handled = _header_identity_middleware_app(session_maker, trusted_settings)

    valid_headers = {"X-User-ID": VALID_USER_ID, "X-Email": VALID_USER_EMAIL}
    async with AsyncClient(transport=ASGITransport(app=header_app), base_url="http://test") as http:
        anonymous = await http.get("/health")
        missing_required = await http.get("/ping")
        partial_required = await http.get("/ping", headers={"X-User-ID": VALID_USER_ID})
        empty_required = await http.get(
            "/ping",
            headers={"X-User-ID": "", "X-Email": VALID_USER_EMAIL},
        )
        selector_only = await http.get("/ping", headers={"X-Selected-Org": str(uuid4())})
        partial_optional = await http.get("/health", headers={"X-User-ID": VALID_USER_ID})
        selector_only_optional = await http.get("/health", headers={"X-Selected-Org": str(uuid4())})
        email_only_optional = await http.get("/health", headers={"X-Email": VALID_USER_EMAIL})
        empty_user_optional = await http.get("/health", headers={"X-User-ID": ""})
        malformed_user = await http.get(
            "/health",
            headers={"X-User-ID": "not-a-uuid", "X-Email": VALID_USER_EMAIL},
        )
        malformed_organization = await http.get(
            "/health",
            headers={**valid_headers, "X-Selected-Org": "not-an-organization"},
        )
        unselected_required = await http.get("/ping", headers=valid_headers)
        unselected_optional = await http.get("/health", headers=valid_headers)
        empty_selector = await http.get(
            "/health",
            headers={**valid_headers, "X-Selected-Org": ""},
        )
        protected_headers_only = await http.get("/users", headers=valid_headers)
        redoc_without_token = await http.get("/redoc")

    assert anonymous.status_code == HTTPStatus.OK
    assert anonymous.json() == {
        "id": None,
        "email": None,
        "organization_id": None,
        "middleware_user": None,
        "middleware_tenant": None,
    }
    for response in (
        missing_required,
        partial_required,
        empty_required,
        selector_only,
        partial_optional,
        selector_only_optional,
        email_only_optional,
        empty_user_optional,
    ):
        assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert malformed_user.status_code == HTTPStatus.BAD_REQUEST
    assert malformed_organization.status_code == HTTPStatus.BAD_REQUEST
    for response in (unselected_required, unselected_optional, empty_selector):
        assert response.status_code == HTTPStatus.OK
        assert response.json()["id"] == str(user.id)
        assert response.json()["email"] == VALID_USER_EMAIL
        assert response.json()["organization_id"] is None
        assert response.json()["middleware_user"] is None
        assert response.json()["middleware_tenant"] is None
    assert protected_headers_only.status_code == HTTPStatus.UNAUTHORIZED
    assert redoc_without_token.status_code == HTTPStatus.UNAUTHORIZED
    assert "protected" not in handled
    assert "redoc" not in handled


@pytest.mark.integration
@pytest.mark.asyncio
async def test_optional_header_dependency_reuses_membership_and_audit_path(
    session_maker: async_sessionmaker[AsyncSession],
    tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
    test_settings_with_auth: Settings,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    for module in (config_module, auth_module, tenants_module):
        monkeypatch.setattr(module, "settings", test_settings_with_auth)
    caplog.set_level(logging.DEBUG, logger="fastapi_template.core.auth")
    first_identity = uuid4()
    second_identity = uuid4()
    first_org, first_user = await tenant_factory(
        "Optional Header Organization A",
        "Optional Header User A",
        "optional_header_a@example.com",
        kratos_identity_id=first_identity,
    )
    second_org, _ = await tenant_factory(
        "Optional Header Organization B",
        "Optional Header User B",
        "optional_header_b@example.com",
        kratos_identity_id=second_identity,
    )
    assert first_org.id is not None
    assert first_user.id is not None
    assert second_org.id is not None
    assert first_user.kratos_identity_id is not None

    trusted_settings = test_settings_with_auth.model_copy(update={"trust_gateway_identity_headers": True})
    header_app, _ = _header_identity_middleware_app(session_maker, trusted_settings)
    first_headers = {
        "X-User-ID": str(first_user.kratos_identity_id),
        "X-Email": first_user.email,
    }
    async with AsyncClient(transport=ASGITransport(app=header_app), base_url="http://test") as http:
        caplog.clear()
        anonymous = await http.get("/health")
        assert anonymous.status_code == HTTPStatus.OK
        assert _selection_events(caplog) == []

        caplog.clear()
        unselected = await http.get("/health", headers=first_headers)
        assert unselected.status_code == HTTPStatus.OK
        assert unselected.json()["id"] == str(first_user.id)
        assert unselected.json()["organization_id"] is None
        assert _selection_events(caplog) == []

        caplog.clear()
        selected = await http.get(
            "/health",
            headers={**first_headers, "X-Selected-Org": str(first_org.id)},
        )
        assert selected.status_code == HTTPStatus.OK
        assert selected.json()["id"] == str(first_user.id)
        assert selected.json()["organization_id"] == str(first_org.id)
        assert selected.json()["middleware_user"] is None
        assert selected.json()["middleware_tenant"] is None
        events = _selection_events(caplog)
        assert len(events) == 1
        assert getattr(events[0], "user_id", None) == str(first_user.id)
        assert getattr(events[0], "organization_id", None) == str(first_org.id)
        assert getattr(events[0], "source", None) == "X-Selected-Org"

        caplog.clear()
        unknown = await http.get(
            "/health",
            headers={
                "X-User-ID": str(uuid4()),
                "X-Email": VALID_USER_EMAIL,
                "X-Selected-Org": str(first_org.id),
            },
        )
        assert unknown.status_code == HTTPStatus.UNAUTHORIZED
        assert _selection_events(caplog) == []
        assert _refusals(caplog) == [{"reason": "unknown_identity", "auth_source": "trusted_headers"}]

        caplog.clear()
        other_tenant = await http.get(
            "/health",
            headers={**first_headers, "X-Selected-Org": str(second_org.id)},
        )
        assert other_tenant.status_code == HTTPStatus.FORBIDDEN
        assert _selection_events(caplog) == []
        assert _refusals(caplog) == [
            {
                "reason": "not_member",
                "auth_source": "trusted_headers",
                "user_id": str(first_user.id),
                "organization_id": str(second_org.id),
            }
        ]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_identity_query_counter_scopes_mapping_and_membership_reads(
    session_maker: async_sessionmaker[AsyncSession],
    tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
    count_identity_queries: Callable[[], AbstractContextManager[dict[str, int]]],
    test_settings_with_auth: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for module in (config_module, auth_module, tenants_module):
        monkeypatch.setattr(module, "settings", test_settings_with_auth)
    organization, user = await tenant_factory(
        "Query Counter Organization",
        "Query Counter User",
        "query-counter@example.com",
        kratos_identity_id=UUID(VALID_USER_ID),
    )
    assert organization.id is not None
    assert user.id is not None
    trusted_settings = test_settings_with_auth.model_copy(update={"trust_gateway_identity_headers": True})
    app, _handled = _header_identity_middleware_app(session_maker, trusted_settings)
    headers = {"X-User-ID": VALID_USER_ID, "X-Email": VALID_USER_EMAIL}
    selected_headers = {**headers, "X-Selected-Org": str(organization.id)}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        with count_identity_queries() as unselected_counts:
            unselected = await http.get("/health", headers=headers)
        assert unselected.status_code == HTTPStatus.OK
        assert unselected_counts == {"kratos": 1, "provider": 0, "membership": 0}

        with count_identity_queries() as selected_counts:
            selected = await http.get("/health", headers=selected_headers)
        assert selected.status_code == HTTPStatus.OK
        assert selected_counts == {"kratos": 1, "provider": 0, "membership": 1}

        async with session_maker() as session:
            await session.execute(
                delete(Membership).where(
                    col(Membership.user_id) == user.id,
                    col(Membership.organization_id) == organization.id,
                )
            )
            await session.commit()

        measurement_exit_message = "measurement exit"

        async def request_and_abort_measurement() -> None:
            denied = await http.get("/health", headers=selected_headers)
            assert denied.status_code == HTTPStatus.FORBIDDEN
            raise RuntimeError(measurement_exit_message)

        with pytest.raises(RuntimeError, match=measurement_exit_message), count_identity_queries() as denied_counts:
            await request_and_abort_measurement()
        denied_snapshot = dict(denied_counts)
        assert denied_snapshot == {"kratos": 1, "provider": 0, "membership": 1}

        denied_again = await http.get("/health", headers=selected_headers)
        assert denied_again.status_code == HTTPStatus.FORBIDDEN
        assert denied_counts == denied_snapshot
        assert unselected_counts == {"kratos": 1, "provider": 0, "membership": 0}


@pytest.fixture
def combined_identity_audit_helpers(
    count_identity_queries: Callable[[], AbstractContextManager[dict[str, int]]],
    test_settings_factory: Callable[..., Settings],
    caplog: pytest.LogCaptureFixture,
) -> tuple[Callable[[], AbstractContextManager[dict[str, int]]], Callable[..., Settings], pytest.LogCaptureFixture]:
    return count_identity_queries, test_settings_factory, caplog


@pytest.mark.integration
@pytest.mark.asyncio
async def test_combined_direct_and_kratos_paths_share_request_resolver_and_selection_audit(
    session_maker: async_sessionmaker[AsyncSession],
    tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
    provider_identity_factory: Callable[[UUID, str, str], Awaitable[ProviderIdentity]],
    combined_identity_audit_helpers: tuple[
        Callable[[], AbstractContextManager[dict[str, int]]], Callable[..., Settings], pytest.LogCaptureFixture
    ],
) -> None:
    count_identity_queries, test_settings_factory, caplog = combined_identity_audit_helpers
    caplog.set_level(logging.DEBUG, logger="fastapi_template.core.auth")
    organization, user = await tenant_factory(
        "Combined Identity Organization",
        "Combined Identity User",
        "combined-identity@example.com",
        kratos_identity_id=UUID("cccccccc-cccc-cccc-cccc-cccccccccccc"),
    )
    assert organization.id is not None
    assert user.id is not None
    assert user.kratos_identity_id is not None
    direct_subject = "opaque-combined-provider-subject"
    direct_issuer = "https://combined-provider.example/"
    await provider_identity_factory(user.id, direct_issuer, direct_subject)
    configuration = test_settings_factory(
        trust_gateway_identity_headers=True,
        auth_provider_type="ory",
        auth_provider_issuer=direct_issuer,
        oathkeeper_jwks_url=None,
        oathkeeper_issuer=None,
        oathkeeper_audience=None,
    )
    app, handled = _header_identity_middleware_app(session_maker, configuration)
    headers = {
        "Authorization": "Bearer direct-token",
        "X-User-ID": str(user.kratos_identity_id),
        "X-Email": user.email,
        "X-Selected-Org": str(organization.id),
    }
    claims = {
        "sub": direct_subject,
        "iss": direct_issuer,
        "email": user.email,
        "org_id": str(organization.id),
    }
    with patch.object(auth_module, "verify_token", new=AsyncMock(return_value=claims)):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            with count_identity_queries() as counts:
                response = await http.get("/combined", headers=headers)

    assert response.status_code == HTTPStatus.OK
    assert response.json() == {
        "id": str(user.id),
        "subject": direct_subject,
        "issuer": direct_issuer,
        "organization_id": str(organization.id),
    }
    assert counts == {"kratos": 1, "provider": 1, "membership": 1}
    selections = _selection_events(caplog)
    assert len(selections) == 1
    assert getattr(selections[0], "source", None) == "ory"
    assert getattr(selections[0], "user_id", None) == str(user.id)

    caplog.clear()
    other_organization = str(uuid4())
    conflicting_headers = {**headers, "X-Selected-Org": other_organization}
    with patch.object(auth_module, "verify_token", new=AsyncMock(return_value=claims)):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            conflict = await http.get("/combined", headers=conflicting_headers)
    assert conflict.status_code == HTTPStatus.FORBIDDEN
    assert handled == ["combined"]
    assert _refusals(caplog) == [
        {
            "reason": "conflicting_org",
            "auth_source": "trusted_headers",
            "user_id": str(user.id),
            "organization_id": other_organization,
        }
    ]


@dataclass(frozen=True)
class _GatewayProbe:
    signer: GatewayTokenSigner
    configuration: Settings
    count_identity_queries: Callable[[], AbstractContextManager[dict[str, int]]]
    caplog: pytest.LogCaptureFixture


@pytest.fixture
def gateway_probe(
    test_settings_factory: Callable[..., Settings],
    gateway_signer_unconfigured: GatewayTokenSigner,
    mock_http_client_factory: MockHTTPClientFactory,
    count_identity_queries: Callable[[], AbstractContextManager[dict[str, int]]],
    caplog: pytest.LogCaptureFixture,
) -> Generator[_GatewayProbe]:
    """Serve the gateway JWKS; only the injected settings carry gateway trust."""
    caplog.set_level(logging.DEBUG, logger="fastapi_template.core.auth")
    signer = gateway_signer_unconfigured
    configuration = test_settings_factory(
        trust_gateway_identity_headers=True,
        oathkeeper_jwks_url=signer.jwks_url,
        oathkeeper_issuer=signer.issuer,
        oathkeeper_audience=signer.audience,
    )
    mock_client = mock_http_client_factory(get_response=signer.public_jwks)
    with patch("fastapi_template.core.auth.http_client", return_value=mock_client):
        yield _GatewayProbe(signer, configuration, count_identity_queries, caplog)


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "settings_overrides",
    [
        pytest.param(
            {
                "auth_provider_type": AuthProviderType.AUTH0,
                "auth_provider_url": TEST_ISSUER,
                "auth_provider_issuer": TEST_ISSUER,
            },
            id="provider-configured-alone",
        ),
        pytest.param(
            {
                "oathkeeper_jwks_url": "https://oathkeeper.example/.well-known/jwks.json",
                "oathkeeper_issuer": "https://oathkeeper.example/",
                "oathkeeper_audience": "fastapi-template",
            },
            id="gateway-jwt-configured-alone",
        ),
    ],
)
async def test_auth_configuration_alone_does_not_trust_identity_headers(
    app: FastAPI,
    test_settings_factory: Callable[..., Settings],
    settings_overrides: dict[str, object],
) -> None:
    remove_auth_middleware(app)
    app.state.settings = test_settings_factory(**settings_overrides)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        response = await http.get(
            PROTECTED_ENDPOINT, headers={"X-User-ID": VALID_USER_ID, "X-Email": VALID_USER_EMAIL}
        )

    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert response.json() == {"detail": "Identity headers are not trusted"}


@pytest.mark.integration
@pytest.mark.asyncio
async def test_verified_bearer_token_does_not_trust_identity_headers(
    app: FastAPI,
    test_user: dict[str, Any],
    provider_user: User,
    rsa_key_pair_factory: Callable[[], tuple[rsa.RSAPrivateKey, str]],
    test_settings_factory: Callable[..., Settings],
) -> None:
    victim_id = UUID(str(test_user["id"]))
    private_key, public_key = rsa_key_pair_factory()
    configuration = test_settings_factory(
        auth_provider_type=AuthProviderType.AUTH0,
        auth_provider_url=TEST_ISSUER,
        auth_provider_issuer=TEST_ISSUER,
        jwt_algorithm="RS256",
        jwt_public_key=public_key,
        trust_gateway_identity_headers=False,
    )
    token = jwt.encode(
        {
            "sub": PROVIDER_SUBJECT,
            "email": provider_user.email,
            "iss": TEST_ISSUER,
            "exp": FUTURE_TOKEN_CLAIM_EXP,
        },
        private_key,
        algorithm="RS256",
    )
    middleware_app, middleware_handled = _middleware_app(app.state.async_session_maker, configuration)
    middleware_response = await _get_protected(middleware_app, token)
    assert middleware_response.status_code == HTTPStatus.OK
    assert middleware_response.json() == {"id": str(provider_user.id)}
    assert middleware_handled == [str(provider_user.id)]

    remove_auth_middleware(app)
    app.state.settings = configuration
    app.add_middleware(AuthMiddleware, configuration=configuration)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        response = await http.patch(
            f"/users/{victim_id}",
            headers={
                "Authorization": f"Bearer {token}",
                "X-User-ID": str(victim_id),
                "X-Email": str(test_user["email"]),
            },
            json={"name": "Spoofed update"},
        )

    # The dependency's own refusal shows the token got past the middleware.
    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert response.json() == {"detail": "Identity headers are not trusted"}
    async with app.state.async_session_maker() as session:
        victim = await session.get(User, victim_id)
    assert victim is not None
    assert victim.name == test_user["name"]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_direct_bearer_and_headers_for_another_user_are_refused(
    session_maker: async_sessionmaker[AsyncSession],
    tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
    provider_identity_factory: Callable[[UUID, str, str], Awaitable[ProviderIdentity]],
    test_settings_factory: Callable[..., Settings],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="fastapi_template.core.auth")
    first_org, first_user = await tenant_factory("Mismatch A", "Mismatch User A", "mismatch-a@example.com")
    second_org, second_user = await tenant_factory(
        "Mismatch B",
        "Mismatch User B",
        "mismatch-b@example.com",
        kratos_identity_id=uuid4(),
    )
    assert first_user.id is not None
    issuer = "https://mismatch-provider.example/"
    await provider_identity_factory(first_user.id, issuer, "opaque-mismatch-subject")
    configuration = test_settings_factory(
        trust_gateway_identity_headers=True,
        auth_provider_type="ory",
        auth_provider_issuer=issuer,
        oathkeeper_jwks_url=None,
        oathkeeper_issuer=None,
        oathkeeper_audience=None,
    )
    app, handled = _header_identity_middleware_app(session_maker, configuration)
    claims = {"sub": "opaque-mismatch-subject", "iss": issuer, "email": first_user.email}
    headers = {
        "Authorization": "Bearer direct-token",
        "X-User-ID": str(second_user.kratos_identity_id),
        "X-Email": second_user.email,
        "X-Selected-Org": str(second_org.id),
    }
    with patch.object(auth_module, "verify_token", new=AsyncMock(return_value=claims)):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            # The tenant layer admits the bearer user's own organization.
            response = await http.get(f"/combined?org_id={first_org.id}", headers=headers)

    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert response.json() == {"detail": "Authentication identities do not resolve to the same user"}
    assert handled == []
    assert _selection_events(caplog) == []
    assert _refusals(caplog) == [
        {"reason": "identity_mismatch", "auth_source": "trusted_headers", "user_id": str(first_user.id)}
    ]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_gateway_bearer_and_headers_for_another_subject_are_refused_without_lookup(
    session_maker: async_sessionmaker[AsyncSession],
    tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
    gateway_probe: _GatewayProbe,
) -> None:
    signer, caplog = gateway_probe.signer, gateway_probe.caplog
    first_identity = uuid4()
    first_org, first_user = await tenant_factory(
        "Gateway Mismatch A",
        "Gateway Mismatch User A",
        "gateway-mismatch-a@example.com",
        kratos_identity_id=first_identity,
    )
    _second_org, second_user = await tenant_factory(
        "Gateway Mismatch B",
        "Gateway Mismatch User B",
        "gateway-mismatch-b@example.com",
        kratos_identity_id=uuid4(),
    )
    app, handled = _header_identity_middleware_app(session_maker, gateway_probe.configuration)
    token = signer.sign(subject=first_identity, claims={"email": first_user.email})
    headers = {
        "Authorization": f"Bearer {token}",
        "X-User-ID": str(second_user.kratos_identity_id),
        "X-Email": second_user.email,
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        with gateway_probe.count_identity_queries() as counts:
            response = await http.get(f"/combined?org_id={first_org.id}", headers=headers)

    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert response.json() == {"detail": "Authentication identities do not resolve to the same user"}
    assert handled == []
    assert counts == {"kratos": 1, "provider": 0, "membership": 1}
    assert _selection_events(caplog) == []
    assert _refusals(caplog) == [
        {"reason": "identity_mismatch", "auth_source": "trusted_headers", "user_id": str(first_user.id)}
    ]


@pytest.mark.parametrize("path", ["/combined", "/combined-optional"])
@pytest.mark.integration
@pytest.mark.asyncio
async def test_gateway_bearer_and_headers_share_one_resolution(
    path: str,
    session_maker: async_sessionmaker[AsyncSession],
    tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
    gateway_probe: _GatewayProbe,
) -> None:
    signer, caplog = gateway_probe.signer, gateway_probe.caplog
    identity = uuid4()
    organization, user = await tenant_factory(
        "Gateway Combined Organization",
        "Gateway Combined User",
        "gateway-combined@example.com",
        kratos_identity_id=identity,
    )
    app, handled = _header_identity_middleware_app(session_maker, gateway_probe.configuration)
    token = signer.sign(subject=identity, claims={"email": user.email})
    headers = {
        "Authorization": f"Bearer {token}",
        "X-User-ID": str(identity),
        "X-Email": user.email,
        "X-Selected-Org": str(organization.id),
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        with gateway_probe.count_identity_queries() as counts:
            response = await http.get(f"{path}?org_id={organization.id}", headers=headers)

    assert response.status_code == HTTPStatus.OK
    assert response.json() == {
        "id": str(user.id),
        "subject": str(identity),
        "issuer": signer.issuer,
        "organization_id": str(organization.id),
    }
    assert handled == [path.removeprefix("/")]
    assert counts == {"kratos": 1, "provider": 0, "membership": 1}
    assert len(_selection_events(caplog)) == 1


@pytest.mark.integration
@pytest.mark.asyncio
async def test_provider_identity_pairs_are_exact_unique_and_cascade_with_user(
    session_maker: async_sessionmaker[AsyncSession],
    database_url: str,
    tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
    provider_identity_factory: Callable[[UUID, str, str], Awaitable[ProviderIdentity]],
    test_settings_factory: Callable[..., Settings],
) -> None:
    _first_org, first_user = await tenant_factory("Provider A", "Provider User A", "provider-a@example.com")
    _second_org, second_user = await tenant_factory("Provider B", "Provider User B", "provider-b@example.com")
    assert first_user.id is not None
    assert second_user.id is not None
    subject = "shared-opaque-subject"
    await provider_identity_factory(first_user.id, "issuer-one", subject)
    await provider_identity_factory(second_user.id, "issuer-two", subject)

    resolver = IdentityResolver()
    async with session_maker() as session:
        assert await resolver.resolve_provider(session, "issuer-one", subject) == first_user.id
        assert await resolver.resolve_provider(session, "issuer-two", subject) == second_user.id
        assert await resolver.resolve_provider(session, "issuer-one", str(second_user.id)) is None

    configuration = test_settings_factory(
        database_url=database_url,
        auth_provider_type="ory",
        auth_provider_issuer="issuer-one",
    )
    probe = FastAPI()
    probe.state.async_session_maker = session_maker
    probe.add_middleware(AuthMiddleware, configuration=configuration)

    @probe.get("/identity")
    async def identity_probe(request: Request) -> dict[str, str]:
        return {"id": str(request.state.user.id)}

    claims = {"sub": str(second_user.id), "email": second_user.email}
    with patch.object(auth_module, "verify_token", new=AsyncMock(return_value=claims)):
        async with AsyncClient(transport=ASGITransport(app=probe), base_url="http://test") as http:
            response = await http.get("/identity", headers={"Authorization": "Bearer verified-token"})
    assert response.status_code == HTTPStatus.UNAUTHORIZED

    async with session_maker() as session:
        session.add(ProviderIdentity(user_id=first_user.id, issuer="issuer-one", subject=subject))
        with pytest.raises(IntegrityError):
            await session.flush()
        await session.rollback()

    async with session_maker() as session:
        session.add(ProviderIdentity(user_id=uuid4(), issuer="issuer-three", subject="orphan-subject"))
        with pytest.raises(IntegrityError):
            await session.flush()
        await session.rollback()

    async with session_maker() as session:
        await session.execute(delete(User).where(col(User.id) == first_user.id))
        await session.commit()

    async with session_maker() as session:
        after_delete = IdentityResolver()
        assert await after_delete.resolve_provider(session, "issuer-one", subject) is None
        assert await after_delete.resolve_provider(session, "issuer-two", subject) == second_user.id


GATEWAY_SUBJECT = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
HOUR_AGO_CLAIM = int((datetime.now(UTC) - timedelta(hours=1)).timestamp())


def _middleware_app(
    session_maker: async_sessionmaker[AsyncSession],
    configuration: Settings | None = None,
) -> tuple[FastAPI, list[str]]:
    """Build an app behind the real AuthMiddleware that records handler hits."""
    handled: list[str] = []
    middleware_app = FastAPI()
    middleware_app.state.async_session_maker = session_maker
    middleware_app.add_middleware(AuthMiddleware, configuration=configuration)

    @middleware_app.get("/protected")
    async def protected(request: Request) -> dict[str, str]:
        handled.append(str(request.state.user.id))
        return {"id": str(request.state.user.id)}

    return middleware_app, handled


async def _get_protected(middleware_app: FastAPI, token: str) -> Response:
    async with AsyncClient(transport=ASGITransport(app=middleware_app), base_url="http://test") as http:
        return await http.get("/protected", headers={"Authorization": f"Bearer {token}"})


@pytest.mark.integration
@pytest.mark.asyncio
async def test_unmapped_gateway_identity_is_recorded_as_unknown_identity(
    session_maker: async_sessionmaker[AsyncSession],
    gateway_signer: GatewayTokenSigner,
    mock_http_client_factory: MockHTTPClientFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    middleware_app, handled = _middleware_app(session_maker)
    mock_client = mock_http_client_factory(get_response=gateway_signer.public_jwks)
    token = gateway_signer.sign(subject=uuid4(), claims={"email": VALID_USER_EMAIL})

    with patch("fastapi_template.core.auth.http_client", return_value=mock_client):
        response = await _get_protected(middleware_app, token)

    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert handled == []
    assert _refusals(caplog) == [{"reason": "unknown_identity", "auth_source": "gateway"}]


@pytest.mark.integration
class TestGatewayMiddlewareRejections:
    @pytest.mark.parametrize(
        ("claims", "headers"),
        [
            pytest.param({"exp": HOUR_AGO_CLAIM}, None, id="expired"),
            pytest.param({"iss": "https://wrong.example/"}, None, id="wrong-issuer"),
            pytest.param({"aud": "wrong-audience"}, None, id="wrong-audience"),
            pytest.param({}, {"kid": ""}, id="missing-kid"),
            pytest.param({}, {"kid": "unknown-key"}, id="unknown-kid"),
        ],
    )
    async def test_invalid_gateway_token_never_reaches_the_handler(
        self,
        gateway_signer: GatewayTokenSigner,
        mock_http_client_factory: MockHTTPClientFactory,
        session_maker: async_sessionmaker[AsyncSession],
        claims: dict[str, Any],
        headers: dict[str, Any] | None,
    ) -> None:
        middleware_app, handled = _middleware_app(session_maker)
        token = gateway_signer.sign(claims={"email": VALID_USER_EMAIL, **claims}, headers=headers)
        mock_client = mock_http_client_factory(get_response=gateway_signer.public_jwks)

        with patch("fastapi_template.core.auth.http_client", return_value=mock_client):
            response = await _get_protected(middleware_app, token)

        assert response.status_code == HTTPStatus.UNAUTHORIZED
        assert handled == []

    async def test_token_signed_by_another_key_never_reaches_the_handler(
        self,
        gateway_signer: GatewayTokenSigner,
        mock_http_client_factory: MockHTTPClientFactory,
        session_maker: async_sessionmaker[AsyncSession],
    ) -> None:
        middleware_app, handled = _middleware_app(session_maker)
        forger = replace(gateway_signer, private_key=rsa.generate_private_key(public_exponent=65537, key_size=2048))
        token = forger.sign(claims={"email": VALID_USER_EMAIL})
        mock_client = mock_http_client_factory(get_response=gateway_signer.public_jwks)

        with patch("fastapi_template.core.auth.http_client", return_value=mock_client):
            response = await _get_protected(middleware_app, token)

        assert response.status_code == HTTPStatus.UNAUTHORIZED
        assert handled == []

    async def test_complete_gateway_settings_authenticate_with_provider_disabled(
        self,
        gateway_signer: GatewayTokenSigner,
        mock_http_client_factory: MockHTTPClientFactory,
        session_maker: async_sessionmaker[AsyncSession],
        tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(app_settings, "auth_provider_type", AuthProviderType.NONE)
        _organization, user = await tenant_factory(
            "Configured Gateway Organization",
            "Configured Gateway User",
            "configured-gateway@example.com",
            kratos_identity_id=GATEWAY_SUBJECT,
        )
        assert user.id is not None
        middleware_app, handled = _middleware_app(session_maker)
        valid = gateway_signer.sign(subject=GATEWAY_SUBJECT, claims={"email": VALID_USER_EMAIL})
        provider_style = jwt.encode(
            {"sub": str(GATEWAY_SUBJECT), "email": VALID_USER_EMAIL, "exp": FUTURE_TOKEN_CLAIM_EXP},
            TEST_SECRET,
            algorithm="HS256",
        )
        mock_client = mock_http_client_factory(get_response=gateway_signer.public_jwks)

        with patch("fastapi_template.core.auth.http_client", return_value=mock_client):
            accepted = await _get_protected(middleware_app, valid)
            rejected = await _get_protected(middleware_app, provider_style)

        assert accepted.status_code == HTTPStatus.OK
        assert rejected.status_code == HTTPStatus.UNAUTHORIZED
        assert handled == [str(user.id)]

    async def test_provider_behavior_is_retained_without_gateway_settings(
        self,
        mock_http_client_factory: MockHTTPClientFactory,
        session_maker: async_sessionmaker[AsyncSession],
        tenant_factory: Callable[..., Awaitable[tuple[Organization, User]]],
        provider_identity_factory: Callable[[UUID, str, str], Awaitable[ProviderIdentity]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        for name in ("oathkeeper_jwks_url", "oathkeeper_issuer", "oathkeeper_audience", "jwt_public_key"):
            monkeypatch.setattr(app_settings, name, None)
        monkeypatch.setattr(app_settings, "auth_provider_type", AuthProviderType.ORY)
        monkeypatch.setattr(app_settings, "auth_provider_url", TEST_ISSUER)
        monkeypatch.setattr(app_settings, "auth_provider_issuer", TEST_ISSUER)
        _organization, user = await tenant_factory(
            "Direct Provider Org", "Direct Provider User", "direct-provider@example.com"
        )
        assert user.id is not None
        await provider_identity_factory(user.id, TEST_ISSUER, "opaque-provider-subject")
        middleware_app, handled = _middleware_app(session_maker)
        mock_client = mock_http_client_factory(
            post_response={"active": True, "sub": "opaque-provider-subject", "email": VALID_USER_EMAIL},
        )

        with patch("fastapi_template.core.auth.http_client", return_value=mock_client):
            response = await _get_protected(middleware_app, "provider-token")

        assert response.status_code == HTTPStatus.OK
        assert handled == [str(user.id)]
        mock_client.post.assert_awaited_once()
        mock_client.get.assert_not_awaited()


@dataclass(frozen=True)
class _DirectRecoveryDependencies:
    auth_settings: Settings
    provider_user: User
    session: AsyncSession
    session_maker: async_sessionmaker[AsyncSession]
    monkeypatch: pytest.MonkeyPatch


@pytest.fixture
def direct_recovery_dependencies(
    auth_settings: Settings,
    provider_user: User,
    session: AsyncSession,
    session_maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> _DirectRecoveryDependencies:
    return _DirectRecoveryDependencies(auth_settings, provider_user, session, session_maker, monkeypatch)


@dataclass(frozen=True)
class _DirectRecoveryCase:
    organization_a: Organization
    organization_b: Organization
    peer_a: User
    peer_b: User
    secondary_subject: str
    owner_visible_organization_ids: set[str]
    document_a_id: UUID


@dataclass(frozen=True)
class _DirectRecoveryMocks:
    plain_headers: dict[str, str]
    many_expansions: AsyncMock
    one_expansion: AsyncMock
    count_member_queries: Callable[[], AbstractContextManager[dict[str, int]]]


async def _seed_direct_recovery_case(
    session: AsyncSession,
    provider_user: User,
    issuer: str,
) -> _DirectRecoveryCase:
    organization_a = Organization(name=f"Recovery A {uuid4()}")
    organization_b = Organization(name=f"Recovery B {uuid4()}")
    second_owner = User(name="Second enabled owner", email=f"recovery-owner-{uuid4()}@example.com")
    peer_a = User(name="Recovery A peer", email=f"recovery-peer-a-{uuid4()}@example.com")
    peer_b = User(name="Recovery B peer", email=f"recovery-peer-b-{uuid4()}@example.com")
    session.add_all([organization_a, organization_b, second_owner, peer_a, peer_b])
    await session.flush()
    assert provider_user.id is not None
    assert organization_a.id is not None
    assert organization_b.id is not None
    assert second_owner.id is not None
    assert peer_a.id is not None
    assert peer_b.id is not None
    session.add_all(
        [
            Membership(user_id=provider_user.id, organization_id=organization_a.id, role=MembershipRole.OWNER),
            Membership(user_id=second_owner.id, organization_id=organization_a.id, role=MembershipRole.OWNER),
            Membership(user_id=peer_a.id, organization_id=organization_a.id),
            Membership(user_id=provider_user.id, organization_id=organization_b.id, role=MembershipRole.MEMBER),
            Membership(user_id=peer_b.id, organization_id=organization_b.id),
        ]
    )
    secondary_subject = f"{PROVIDER_SUBJECT}-second"
    session.add(ProviderIdentity(user_id=provider_user.id, issuer=issuer, subject=secondary_subject))
    document_a = Document(
        filename="recovery.txt",
        content_type="text/plain",
        file_size=1,
        organization_id=organization_a.id,
        storage_path=f"{organization_a.id}/recovery.txt",
        storage_url="file:///recovery.txt",
    )
    session.add(document_a)
    await session.commit()
    assert document_a.id is not None
    visible_ids = await session.scalars(
        select(col(Membership.organization_id)).where(col(Membership.user_id) == provider_user.id)
    )
    return _DirectRecoveryCase(
        organization_a,
        organization_b,
        peer_a,
        peer_b,
        secondary_subject,
        {str(organization_id) for organization_id in visible_ids},
        document_a.id,
    )


def _configure_direct_recovery_mocks(
    case: _DirectRecoveryCase,
    issuer: str,
    dependencies: _DirectRecoveryDependencies,
    count_member_queries: Callable[[], AbstractContextManager[dict[str, int]]],
) -> _DirectRecoveryMocks:
    provider_user = dependencies.provider_user
    monkeypatch = dependencies.monkeypatch
    claims = {
        "plain": {"sub": PROVIDER_SUBJECT, "email": provider_user.email, "iss": issuer},
        "selected_b": {
            "sub": PROVIDER_SUBJECT,
            "email": provider_user.email,
            "iss": issuer,
            "org_id": str(case.organization_b.id),
        },
        "selected_a": {
            "sub": PROVIDER_SUBJECT,
            "email": provider_user.email,
            "iss": issuer,
            "org_id": str(case.organization_a.id),
        },
        "second": {"sub": case.secondary_subject, "email": provider_user.email, "iss": issuer},
    }

    async def verify(token: str, *_args: object) -> dict[str, Any]:
        return claims[token]

    monkeypatch.setattr(auth_module, "verify_token", AsyncMock(side_effect=verify))
    many_expansions = AsyncMock(wraps=list_users_for_organizations)
    one_expansion = AsyncMock(wraps=list_users_for_organization)
    monkeypatch.setattr(organizations_api, "list_users_for_organizations", many_expansions)
    monkeypatch.setattr(organizations_api, "list_users_for_organization", one_expansion)
    return _DirectRecoveryMocks(
        {"Authorization": "Bearer plain"}, many_expansions, one_expansion, count_member_queries
    )


async def _assert_direct_discovery_and_rejections(
    client: AsyncClient,
    session_maker: async_sessionmaker[AsyncSession],
    case: _DirectRecoveryCase,
    mocks: _DirectRecoveryMocks,
) -> None:
    with mocks.count_member_queries() as unselected_queries:
        unselected = await client.get("/organizations", headers=mocks.plain_headers)
    assert unselected_queries["members"] == 0
    assert unselected.status_code == HTTPStatus.OK, unselected.text
    assert all(item["users"] == [] for item in unselected.json()["items"])
    unselected_items = {item["id"]: item for item in unselected.json()["items"]}
    assert {
        str(case.organization_a.id): unselected_items[str(case.organization_a.id)]["caller_role"],
        str(case.organization_b.id): unselected_items[str(case.organization_b.id)]["caller_role"],
    } == {
        str(case.organization_a.id): MembershipRole.OWNER.value,
        str(case.organization_b.id): MembershipRole.MEMBER.value,
    }
    assert case.peer_a.name not in unselected.text
    assert case.peer_b.name not in unselected.text
    mocks.many_expansions.assert_not_awaited()
    mocks.one_expansion.assert_not_awaited()

    with mocks.count_member_queries() as selected_queries:
        claim_selected = await client.get("/organizations", headers={"Authorization": "Bearer selected_b"})
    # Positive control: the counter sees the expansion of a selected, enabled organization.
    assert selected_queries["members"] == 1
    assert claim_selected.status_code == HTTPStatus.OK, claim_selected.text
    selected_items = {item["id"]: item for item in claim_selected.json()["items"]}
    selected_b = next(item for item in claim_selected.json()["items"] if item["id"] == str(case.organization_b.id))
    assert {
        str(case.organization_a.id): selected_items[str(case.organization_a.id)]["caller_role"],
        str(case.organization_b.id): selected_b["caller_role"],
    } == {
        str(case.organization_a.id): MembershipRole.OWNER.value,
        str(case.organization_b.id): MembershipRole.MEMBER.value,
    }
    assert any(user["name"] == case.peer_b.name for user in selected_b["users"])
    assert mocks.many_expansions.await_count == 1

    before_cross_target_write = await snapshot_tenant_state(session_maker)
    cross_target_write = await client.patch(
        f"/organizations/{case.organization_b.id}?org_id={case.organization_a.id}",
        headers={"Authorization": "Bearer selected_a"},
        json={"name": "Must remain unchanged"},
    )
    assert cross_target_write.status_code == HTTPStatus.NOT_FOUND, cross_target_write.text
    assert await snapshot_tenant_state(session_maker) == before_cross_target_write

    empty_selector = await client.get("/organizations?org_id=", headers=mocks.plain_headers)
    duplicate_selector = await client.get(
        f"/organizations?org_id={case.organization_b.id}&org_id={case.organization_b.id}",
        headers=mocks.plain_headers,
    )
    conflicting_selector = await client.get(
        f"/organizations?org_id={case.organization_a.id}", headers={"Authorization": "Bearer selected_b"}
    )
    assert empty_selector.status_code == HTTPStatus.BAD_REQUEST
    assert duplicate_selector.status_code == HTTPStatus.BAD_REQUEST
    assert conflicting_selector.status_code == HTTPStatus.FORBIDDEN

    unauthenticated_action = await client.post(
        f"/organizations/{case.organization_a.id}/disable?org_id={case.organization_a.id}"
    )
    wrong_method = await client.get(
        f"/organizations/{case.organization_b.id}/disable", headers={"Authorization": "Bearer selected_b"}
    )
    lookalike_path = await client.post(
        f"/organizations/{case.organization_b.id}/disable/extra", headers={"Authorization": "Bearer selected_b"}
    )
    assert unauthenticated_action.status_code == HTTPStatus.UNAUTHORIZED
    assert wrong_method.status_code == HTTPStatus.METHOD_NOT_ALLOWED
    assert lookalike_path.status_code == HTTPStatus.NOT_FOUND


async def _assert_direct_disabled_organization_denials(
    client: AsyncClient,
    case: _DirectRecoveryCase,
    mocks: _DirectRecoveryMocks,
) -> None:
    """A disabled selection opens nothing but the recovery routes, even for its owner."""
    organization_id = case.organization_a.id
    claim_headers = {"Authorization": "Bearer selected_a"}
    for headers, selector in ((mocks.plain_headers, f"?org_id={organization_id}"), (claim_headers, "")):
        memberships = await client.get(f"/memberships{selector}", headers=headers)
        document = await client.get(f"/documents/{case.document_a_id}{selector}", headers=headers)
        assert memberships.status_code == HTTPStatus.FORBIDDEN, memberships.text
        assert document.status_code == HTTPStatus.FORBIDDEN, document.text

    renamed = await client.patch(
        f"/organizations/{organization_id}", headers=claim_headers, json={"name": "Renamed while disabled"}
    )
    metadata = await client.get(f"/organizations/{organization_id}", headers=claim_headers)
    assert renamed.status_code == HTTPStatus.FORBIDDEN, renamed.text
    assert metadata.status_code == HTTPStatus.OK, metadata.text
    assert metadata.json()["enabled"] is False
    assert metadata.json()["users"] == []
    assert case.peer_a.name not in metadata.text
    mocks.one_expansion.assert_not_awaited()


async def _assert_direct_organization_recovery(
    client: AsyncClient,
    case: _DirectRecoveryCase,
    mocks: _DirectRecoveryMocks,
) -> None:
    organization_a = case.organization_a
    plain_headers = mocks.plain_headers
    disabled = await client.post(
        f"/organizations/{organization_a.id}/disable?org_id={organization_a.id}", headers=plain_headers
    )
    assert disabled.status_code == HTTPStatus.NO_CONTENT, disabled.text
    repeated_disable = await client.post(
        f"/organizations/{organization_a.id}/disable?org_id={organization_a.id}", headers=plain_headers
    )
    assert repeated_disable.status_code == HTTPStatus.NO_CONTENT, repeated_disable.text

    expansion_calls_before_recovery_list = mocks.many_expansions.await_count
    with mocks.count_member_queries() as recovery_queries:
        recovery_list = await client.get("/organizations", headers=plain_headers)
    assert recovery_list.status_code == HTTPStatus.OK, recovery_list.text
    listed = recovery_list.json()
    assert {item["id"] for item in listed["items"]} == case.owner_visible_organization_ids
    assert listed["total"] == len(case.owner_visible_organization_ids)
    assert all(item["users"] == [] for item in listed["items"])
    assert case.peer_a.name not in recovery_list.text
    assert case.peer_b.name not in recovery_list.text
    assert mocks.many_expansions.await_count == expansion_calls_before_recovery_list
    mocks.one_expansion.assert_not_awaited()
    assert recovery_queries["members"] == 0
    recovered_metadata = next(item for item in recovery_list.json()["items"] if item["id"] == str(organization_a.id))
    assert {
        "enabled": recovered_metadata["enabled"],
        "caller_role": recovered_metadata["caller_role"],
        "users": recovered_metadata["users"],
    } == {"enabled": False, "caller_role": MembershipRole.OWNER.value, "users": []}

    expansion_calls_before_disabled_selection = mocks.many_expansions.await_count
    disabled_selected = await client.get(f"/organizations?org_id={organization_a.id}", headers=plain_headers)
    assert disabled_selected.status_code == HTTPStatus.OK, disabled_selected.text
    disabled_items = {item["id"]: item for item in disabled_selected.json()["items"]}
    assert all(item["users"] == [] for item in disabled_items.values())
    assert {
        str(organization_a.id): disabled_items[str(organization_a.id)]["caller_role"],
        str(case.organization_b.id): disabled_items[str(case.organization_b.id)]["caller_role"],
    } == {
        str(organization_a.id): MembershipRole.OWNER.value,
        str(case.organization_b.id): MembershipRole.MEMBER.value,
    }
    assert case.peer_a.name not in disabled_selected.text
    assert case.peer_b.name not in disabled_selected.text
    assert mocks.many_expansions.await_count == expansion_calls_before_disabled_selection

    disabled_get = await client.get(
        f"/organizations/{organization_a.id}?org_id={organization_a.id}", headers=plain_headers
    )
    assert disabled_get.status_code == HTTPStatus.OK, disabled_get.text
    assert disabled_get.json()["enabled"] is False
    assert disabled_get.json()["caller_role"] == MembershipRole.OWNER.value
    assert disabled_get.json()["users"] == []
    mocks.one_expansion.assert_not_awaited()

    await _assert_direct_disabled_organization_denials(client, case, mocks)

    restored = await client.post(
        f"/organizations/{organization_a.id}/enable?org_id={organization_a.id}", headers=plain_headers
    )
    repeated_enable = await client.post(
        f"/organizations/{organization_a.id}/enable?org_id={organization_a.id}", headers=plain_headers
    )
    assert restored.status_code == HTTPStatus.NO_CONTENT, restored.text
    assert repeated_enable.status_code == HTTPStatus.NO_CONTENT, repeated_enable.text
    enabled_get = await client.get(
        f"/organizations/{organization_a.id}?org_id={organization_a.id}", headers=plain_headers
    )
    assert enabled_get.status_code == HTTPStatus.OK, enabled_get.text
    assert enabled_get.json()["enabled"] is True
    assert enabled_get.json()["caller_role"] == MembershipRole.OWNER.value
    assert any(user["name"] == case.peer_a.name for user in enabled_get.json()["users"])
    assert mocks.one_expansion.await_count == 1
    restored_memberships = await client.get(f"/memberships?org_id={organization_a.id}", headers=plain_headers)
    assert restored_memberships.status_code == HTTPStatus.OK, restored_memberships.text


async def _assert_direct_self_disable(
    client: AsyncClient,
    session_maker: async_sessionmaker[AsyncSession],
    provider_user: User,
    case: _DirectRecoveryCase,
    mocks: _DirectRecoveryMocks,
) -> None:
    disabled_self = await client.post("/users/me/disable", headers=mocks.plain_headers)
    assert disabled_self.status_code == HTTPStatus.NO_CONTENT, disabled_self.text
    retry_same_identity = await client.get("/organizations", headers=mocks.plain_headers)
    retry_linked_identity = await client.post("/users/me/disable", headers={"Authorization": "Bearer second"})
    assert retry_same_identity.status_code == HTTPStatus.UNAUTHORIZED
    assert retry_linked_identity.status_code == HTTPStatus.UNAUTHORIZED

    assert provider_user.id is not None
    assert case.organization_a.id is not None
    async with session_maker() as verification_session:
        activity_rows = list(
            (
                await verification_session.scalars(
                    select(ActivityLog).where(
                        col(ActivityLog.resource_id) == case.organization_a.id,
                        col(ActivityLog.resource_type) == "organization",
                        col(ActivityLog.action) == ActivityAction.UPDATE,
                    )
                )
            ).all()
        )
        stored_user = await verification_session.get(User, provider_user.id)
        linked_identities = list(
            (
                await verification_session.scalars(
                    select(ProviderIdentity).where(col(ProviderIdentity.user_id) == provider_user.id)
                )
            ).all()
        )
    assert len(activity_rows) == 2
    assert stored_user is not None
    assert stored_user.enabled is False
    assert {identity.subject for identity in linked_identities} >= {PROVIDER_SUBJECT, case.secondary_subject}


@pytest.mark.parametrize(
    ("provider", "issuer"),
    [
        (AuthProviderType.ORY, "https://test-ory.example.com/"),
        (AuthProviderType.AUTH0, "https://test.auth0.com/"),
        (AuthProviderType.KEYCLOAK, "https://keycloak.example.com/realms/test-realm"),
        (AuthProviderType.COGNITO, "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_XXXXX"),
    ],
)
@pytest.mark.asyncio
async def test_direct_credentials_discover_and_restore_disabled_organization_then_disable_self(
    provider: AuthProviderType,
    issuer: str,
    direct_credential_client: AsyncClient,
    direct_recovery_dependencies: _DirectRecoveryDependencies,
    count_member_queries: Callable[[], AbstractContextManager[dict[str, int]]],
) -> None:
    """All direct providers share the same tenant recovery and account-disable path."""
    provider_user = direct_recovery_dependencies.provider_user
    assert provider_user.id is not None
    assert provider_user.email is not None
    direct_recovery_dependencies.auth_settings.auth_provider_type = provider
    direct_recovery_dependencies.auth_settings.auth_provider_issuer = issuer
    direct_recovery_dependencies.auth_settings.auth_provider_url = issuer
    case = await _seed_direct_recovery_case(direct_recovery_dependencies.session, provider_user, issuer)
    mocks = _configure_direct_recovery_mocks(case, issuer, direct_recovery_dependencies, count_member_queries)

    await _assert_direct_discovery_and_rejections(
        direct_credential_client,
        direct_recovery_dependencies.session_maker,
        case,
        mocks,
    )
    await _assert_direct_organization_recovery(direct_credential_client, case, mocks)
    await _assert_direct_self_disable(
        direct_credential_client,
        direct_recovery_dependencies.session_maker,
        provider_user,
        case,
        mocks,
    )
