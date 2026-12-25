"""Authentication security tests.

Comprehensive testing of JWT validation, provider-specific flows,
and authentication bypass prevention.
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, HTTPException, Request
from httpx import ASGITransport, AsyncClient, RequestError, Response
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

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
    _extract_user_from_claims,
    get_user_from_headers,
)
from fastapi_template.core.config import Settings
from fastapi_template.core.config import settings as app_settings
from fastapi_template.core.tenants import TenantIsolationMiddleware
from fastapi_template.db.session import get_session
from fastapi_template.models.organization import Organization
from fastapi_template.models.shared import CurrentUser
from fastapi_template.models.user import User
from fastapi_template.services.user_service import get_user
from fastapi_template.tests.conftest import remove_auth_middleware

if TYPE_CHECKING:
    from fastapi_template.tests.conftest import GatewayTokenSigner, MockHTTPClientFactory

# Test constants
VALID_USER_ID = str(uuid4())
VALID_USER_EMAIL = "testuser@example.com"
VALID_ORG_ID = str(uuid4())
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
async def auth_client(
    app: FastAPI,
    auth_settings: Settings,
    mock_http_client_factory: MockHTTPClientFactory,
) -> AsyncGenerator[AsyncClient]:
    """Client with real AuthMiddleware for testing authentication security.

    Unlike the default client fixture, this uses the real AuthMiddleware
    instead of TestAuthMiddleware, allowing us to test actual auth failures.

    Every request carries the identity headers ``/users`` requires, so a 401
    can only come from the middleware and skipped verification yields a 200.
    The provider rejects every token unless a test patches its own client.
    """

    # This per-test app has not built its stack yet, so the opt-in middleware
    # can be added without mutating any other test's application. One that
    # create_app() opted into would run inside it and reset the verified user.
    remove_auth_middleware(app)
    auth_settings.trust_gateway_identity_headers = True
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
        authenticated_app.state.settings.trust_gateway_identity_headers = True
        authenticated_app.add_middleware(AuthMiddleware, configuration=authenticated_app.state.settings)

        # The identity headers satisfy /users, so only the middleware can reject.
        response = await authenticated_client.get(
            PROTECTED_ENDPOINT,
            headers={"X-User-ID": VALID_USER_ID, "X-Email": VALID_USER_EMAIL},
        )

        assert response.status_code == HTTPStatus.UNAUTHORIZED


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
            "sub": VALID_USER_ID,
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
            "sub": VALID_USER_ID,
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
            "sub": VALID_USER_ID,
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
        self, auth_client: AsyncClient, auth_settings: Settings, verify_spy: AsyncMock
    ) -> None:
        """Verify successful Ory token introspection returns 200 with user context."""
        test_token = "ory_valid_token_12345"
        ory_introspection_response = {
            "active": True,
            "sub": VALID_USER_ID,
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
                PROTECTED_ENDPOINT,
                headers={"Authorization": f"Bearer {test_token}"},
            )
            # Note: Will return 401 because TestAuthMiddleware overrides auth
            # This test verifies the introspection logic itself
            assert response.status_code == HTTPStatus.OK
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
        self, auth_client: AsyncClient, auth_settings: Settings, verify_spy: AsyncMock
    ) -> None:
        """Verify successful Auth0 JWT validation returns 200."""
        test_token = "auth0_valid_token_12345"
        auth0_userinfo_response = {
            "sub": VALID_USER_ID,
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
                PROTECTED_ENDPOINT,
                headers={"Authorization": f"Bearer {test_token}"},
            )
            # Note: Will return 401 because TestAuthMiddleware overrides
            assert response.status_code == HTTPStatus.OK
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
        self, auth_client: AsyncClient, auth_settings: Settings, verify_spy: AsyncMock
    ) -> None:
        """Verify Auth0 token with wrong audience is rejected."""
        # Create token with wrong audience
        wrong_audience_claims = {
            "sub": VALID_USER_ID,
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
        auth_settings.auth_provider_url = None

        response = await auth_client.get(
            PROTECTED_ENDPOINT,
            headers={"Authorization": f"Bearer {wrong_aud_token}"},
        )
        # Token will be invalid due to audience mismatch (if validated)
        assert response.status_code == HTTPStatus.UNAUTHORIZED
        verify_spy.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_auth0_issuer_mismatch(
        self, auth_client: AsyncClient, auth_settings: Settings, verify_spy: AsyncMock
    ) -> None:
        """Verify Auth0 token with wrong issuer is rejected."""
        wrong_issuer = "https://wrong-issuer.auth0.com/"
        wrong_issuer_claims = {
            "sub": VALID_USER_ID,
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
        self, auth_client: AsyncClient, auth_settings: Settings, verify_spy: AsyncMock
    ) -> None:
        """Verify Keycloak token validation succeeds with valid token."""
        test_token = "keycloak_valid_token_12345"
        keycloak_introspection_response = {
            "active": True,
            "sub": VALID_USER_ID,
            "email": VALID_USER_EMAIL,
            "exp": FUTURE_TOKEN_CLAIM_EXP,
            "realm_access": {"roles": ["user"]},
        }

        auth_settings.auth_provider_type = AuthProviderType.KEYCLOAK
        auth_settings.auth_provider_url = "https://keycloak.example.com/realms/test-realm"
        auth_settings.jwt_public_key = None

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
                PROTECTED_ENDPOINT,
                headers={"Authorization": f"Bearer {test_token}"},
            )
            assert response.status_code == HTTPStatus.OK
            verify_spy.assert_awaited_once()
            mock_client.post.assert_awaited_once()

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

        with patch("fastapi_template.core.auth.http_client") as mock_http_client:
            mock_client = AsyncMock()
            mock_response = MagicMock()
            mock_response.status_code = SUCCESSFUL_HTTP_STATUS
            mock_response.json.return_value = {
                "active": True,
                "sub": VALID_USER_ID,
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

    @pytest.mark.asyncio
    async def test_keycloak_offline_token(
        self, auth_client: AsyncClient, auth_settings: Settings, verify_spy: AsyncMock
    ) -> None:
        """Verify Keycloak offline token (long-lived) is validated correctly."""
        offline_token = "keycloak_offline_token_12345"
        keycloak_offline_response = {
            "active": True,
            "sub": VALID_USER_ID,
            "email": VALID_USER_EMAIL,
            "typ": "Offline",
            "exp": FUTURE_TOKEN_CLAIM_EXP + 86400 * 30,  # 30 days from now
        }

        auth_settings.auth_provider_type = AuthProviderType.KEYCLOAK
        auth_settings.auth_provider_url = "https://keycloak.example.com/realms/test-realm"
        auth_settings.jwt_public_key = None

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


class TestCognitoProvider:
    """AWS Cognito-specific tests."""

    @pytest.mark.asyncio
    async def test_cognito_jwks_validation(
        self, auth_client: AsyncClient, auth_settings: Settings, verify_spy: AsyncMock
    ) -> None:
        """Verify Cognito JWKS validation succeeds with valid token."""
        # Cognito uses local JWT validation, so create valid token
        cognito_claims = {
            "sub": VALID_USER_ID,
            "email": VALID_USER_EMAIL,
            "email_verified": True,
            "token_use": "access",
            "exp": FUTURE_TOKEN_CLAIM_EXP,
            "iat": int(time.time()),
            "iss": TEST_ISSUER,
        }
        cognito_token = jwt.encode(cognito_claims, TEST_SECRET, algorithm="HS256")

        auth_settings.auth_provider_type = AuthProviderType.COGNITO
        auth_settings.auth_provider_url = "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_XXXXX"
        auth_settings.jwt_public_key = TEST_SECRET
        auth_settings.jwt_algorithm = "HS256"
        auth_settings.auth_provider_issuer = TEST_ISSUER

        response = await auth_client.get(
            PROTECTED_ENDPOINT,
            headers={"Authorization": f"Bearer {cognito_token}"},
        )
        # Will be 401 due to TestAuthMiddleware override
        assert response.status_code == HTTPStatus.OK
        verify_spy.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_cognito_user_pool_validation(
        self, auth_client: AsyncClient, auth_settings: Settings, verify_spy: AsyncMock
    ) -> None:
        """Verify Cognito validates user pool ID in issuer claim."""
        user_pool_id = "us-east-1_ABCDEF123"
        correct_issuer = f"https://cognito-idp.us-east-1.amazonaws.com/{user_pool_id}"

        cognito_claims = {
            "sub": VALID_USER_ID,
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
            "sub": VALID_USER_ID,
            "email": VALID_USER_EMAIL,
            "token_use": "id",  # ID token
            "exp": FUTURE_TOKEN_CLAIM_EXP,
            "iat": int(time.time()),
            "iss": TEST_ISSUER,
        }
        id_token = jwt.encode(id_token_claims, TEST_SECRET, algorithm="HS256")

        # Create access token (typically used for API authorization)
        access_token_claims = {
            "sub": VALID_USER_ID,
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
    async def test_path_traversal_in_sub_claim(
        self, auth_client: AsyncClient, auth_settings: Settings, verify_spy: AsyncMock
    ) -> None:
        """Verify path traversal attempts in 'sub' claim are rejected."""
        # Create token with path traversal in sub claim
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
        # Should fail because sub claim is not a valid UUID
        assert response.status_code == HTTPStatus.UNAUTHORIZED
        assert response.json() == {"detail": "Invalid user ID format in 'sub' claim"}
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

    def test_extract_user_from_claims_success(self) -> None:
        """Verify _extract_user_from_claims creates CurrentUser correctly."""
        claims: dict[str, Any] = {
            "sub": VALID_USER_ID,
            "email": VALID_USER_EMAIL,
            "org_id": VALID_ORG_ID,
        }
        user = _extract_user_from_claims(claims)
        assert str(user.id) == VALID_USER_ID
        assert user.email == VALID_USER_EMAIL
        assert str(user.organization_id) == VALID_ORG_ID

    def test_extract_user_from_claims_missing_sub(self) -> None:
        """Verify _extract_user_from_claims raises error for missing sub."""
        claims: dict[str, Any] = {
            "email": VALID_USER_EMAIL,
        }
        with pytest.raises(TokenValidationError, match="Missing 'sub' claim"):
            _extract_user_from_claims(claims)

    def test_extract_user_from_claims_missing_email(self) -> None:
        """Verify _extract_user_from_claims raises error for missing email."""
        claims: dict[str, Any] = {
            "sub": VALID_USER_ID,
        }
        with pytest.raises(TokenValidationError, match="Missing email claim"):
            _extract_user_from_claims(claims)

    def test_extract_user_from_claims_invalid_uuid(self) -> None:
        """Verify _extract_user_from_claims raises error for invalid UUID."""
        claims: dict[str, Any] = {
            "sub": "not-a-valid-uuid",
            "email": VALID_USER_EMAIL,
        }
        with pytest.raises(TokenValidationError, match="Invalid user ID format"):
            _extract_user_from_claims(claims)


@pytest.mark.integration
class TestGatewayJWTValidation:
    @pytest.mark.asyncio
    async def test_real_middleware_uses_gateway_trust_and_does_not_authorize_org_claim(
        self,
        gateway_signer: GatewayTokenSigner,
        mock_http_client_factory: MockHTTPClientFactory,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.DEBUG)
        gateway_app = FastAPI()
        gateway_app.add_middleware(AuthMiddleware)

        @gateway_app.get("/protected")
        async def protected(request: Request) -> dict[str, Any]:
            user = request.state.user
            return {
                "id": str(user.id),
                "email": user.email,
                "organization_id": str(user.organization_id) if user.organization_id else None,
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
                    "id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
                    "email": VALID_USER_EMAIL,
                    "organization_id": None,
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
        assert all(not hasattr(record, "user_id") and not hasattr(record, "org_id") for record in gateway_auth_events)
        assert app_settings.oathkeeper_jwks_url == gateway_signer.jwks_url

    @pytest.mark.asyncio
    async def test_users_reject_spoofed_identity(
        self,
        app: FastAPI,
        test_user: dict[str, Any],
        session_maker: async_sessionmaker[AsyncSession],
    ) -> None:
        user_id = UUID(str(test_user["id"]))
        original_name = str(test_user["name"])
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as http:
            response = await http.patch(
                f"/users/{user_id}",
                headers={"X-User-ID": str(user_id), "X-Email": str(test_user["email"])},
                json={"name": "Spoofed update"},
            )

        async with session_maker() as session:
            updated_user = await get_user(session, user_id)
        assert updated_user is not None
        assert response.status_code == HTTPStatus.UNAUTHORIZED, (
            f"actual status={response.status_code}; persisted name={updated_user.name!r}"
        )
        assert updated_user.name == original_name

    @pytest.mark.parametrize(
        "settings_overrides",
        [
            pytest.param({}, id="provider-disabled"),
            pytest.param(
                {
                    "auth_provider_type": AuthProviderType.AUTH0,
                    "auth_provider_url": "https://auth0.example.com/",
                    "auth_provider_issuer": "https://auth0.example.com/",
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
    async def test_users_rejects_identity_headers_without_explicit_gateway_trust(
        self,
        app: FastAPI,
        test_settings_factory: Callable[..., Settings],
        settings_overrides: dict[str, object],
    ) -> None:
        app.state.settings = test_settings_factory(**settings_overrides)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            response = await http.get(
                "/users",
                headers={"X-User-ID": VALID_USER_ID, "X-Email": VALID_USER_EMAIL},
            )

        assert response.status_code == HTTPStatus.UNAUTHORIZED

    @pytest.mark.asyncio
    async def test_valid_auth0_token_does_not_trust_identity_headers(
        self,
        app: FastAPI,
        test_user: dict[str, Any],
        session_maker: async_sessionmaker[AsyncSession],
        rsa_key_pair_factory: Callable[[], tuple[rsa.RSAPrivateKey, str]],
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        user_id = UUID(str(test_user["id"]))
        original_name = str(test_user["name"])
        token_subject = uuid4()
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
                "sub": str(token_subject),
                "email": VALID_USER_EMAIL,
                "iss": TEST_ISSUER,
                "exp": FUTURE_TOKEN_CLAIM_EXP,
            },
            private_key,
            algorithm="RS256",
        )

        middleware_app, handled = _middleware_app(configuration)
        app.state.settings = configuration
        remove_auth_middleware(app)
        app.add_middleware(AuthMiddleware, configuration=configuration)

        probe = await _get_protected(middleware_app, token)
        assert probe.status_code == HTTPStatus.OK
        assert handled == [str(token_subject)]

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            response = await http.patch(
                f"/users/{user_id}",
                headers={
                    "Authorization": f"Bearer {token}",
                    "X-User-ID": str(user_id),
                    "X-Email": str(test_user["email"]),
                },
                json={"name": "Spoofed update"},
            )

        async with session_maker() as session:
            updated_user = await get_user(session, user_id)
        assert response.status_code == HTTPStatus.UNAUTHORIZED
        assert updated_user is not None
        assert updated_user.name == original_name

    @pytest.mark.asyncio
    async def test_gateway_header_trust_is_isolated_per_application(
        self,
        session_maker: async_sessionmaker[AsyncSession],
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        untrusted_app, _ = _header_identity_middleware_app(session_maker, test_settings_factory())
        trusted_app, _ = _header_identity_middleware_app(
            session_maker,
            test_settings_factory(trust_gateway_identity_headers=True),
        )
        headers = {"X-User-ID": VALID_USER_ID, "X-Email": VALID_USER_EMAIL}

        async with (
            AsyncClient(transport=ASGITransport(app=untrusted_app), base_url="http://test") as untrusted,
            AsyncClient(transport=ASGITransport(app=trusted_app), base_url="http://test") as trusted,
        ):
            denied_before = await untrusted.get("/ping", headers=headers)
            accepted = await trusted.get("/ping", headers=headers)
            denied_after = await untrusted.get("/ping", headers=headers)

        assert denied_before.status_code == HTTPStatus.UNAUTHORIZED
        assert accepted.status_code == HTTPStatus.OK
        assert denied_after.status_code == HTTPStatus.UNAUTHORIZED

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
        with pytest.raises(HTTPException) as unconfigured_error:
            await get_user_from_headers(
                Request({"type": "http", "app": FastAPI()}),
                (user.kratos_identity_id, user.email, organization.id),
                session,
            )
        assert unconfigured_error.value.status_code == HTTPStatus.UNAUTHORIZED

        header_app = FastAPI()
        header_app.state.settings = test_settings_factory(trust_gateway_identity_headers=True)
        request = Request({"type": "http", "app": header_app})
        principal = await get_user_from_headers(
            request,
            (user.kratos_identity_id, user.email, organization.id),
            session,
        )
        assert principal.id == user.id
        assert principal.id != user.kratos_identity_id
        assert any(
            record.message == "organization_selected"
            and getattr(record, "user_id", None) == str(user.id)
            and getattr(record, "source", None) == "X-Selected-Org"
            for record in caplog.records
        )

        with pytest.raises(HTTPException) as error:
            await get_user_from_headers(request, (user.id, user.email, organization.id), session)
        assert error.value.status_code == HTTPStatus.UNAUTHORIZED

    @pytest.mark.asyncio
    async def test_unmapped_identity_is_rejected_only_when_selecting_an_organization(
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

        assert unselected.status_code == HTTPStatus.OK
        assert unselected.json() == {"id": str(unmapped_identity)}
        assert selected.status_code == HTTPStatus.UNAUTHORIZED
        assert selected.json() == {"detail": "Unknown user identity"}


def _header_identity_middleware_app(
    session_maker: async_sessionmaker[AsyncSession],
    configuration: Settings,
) -> tuple[FastAPI, list[str]]:
    handled: list[str] = []
    header_app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    header_app.state.settings = configuration

    async def get_session_override() -> AsyncGenerator[AsyncSession]:
        async with session_maker() as session:
            yield session

    header_app.dependency_overrides[get_session] = get_session_override
    # Starlette executes middleware in reverse add order: auth runs first.
    header_app.add_middleware(TenantIsolationMiddleware)
    header_app.add_middleware(AuthMiddleware)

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

    @header_app.get("/redoc")
    async def redoc_probe() -> dict[str, str]:
        handled.append("redoc")
        return {"status": "ok"}

    return header_app, handled


def _selection_events(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.message == "organization_selected"]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_optional_header_dependency_fails_closed_without_gateway_trust(
    session_maker: async_sessionmaker[AsyncSession],
    test_settings_factory: Callable[..., Settings],
    caplog: pytest.LogCaptureFixture,
) -> None:
    header_app, handled = _header_identity_middleware_app(session_maker, test_settings_factory())
    valid_headers = {"X-User-ID": VALID_USER_ID, "X-Email": VALID_USER_EMAIL}

    async with AsyncClient(transport=ASGITransport(app=header_app), base_url="http://test") as http:
        anonymous = await http.get("/health")
        supplied = await http.get("/health", headers=valid_headers)
        selected = await http.get("/health", headers={**valid_headers, "X-Selected-Org": VALID_ORG_ID})

    assert anonymous.status_code == HTTPStatus.OK
    assert anonymous.json()["id"] is None
    assert supplied.status_code == HTTPStatus.UNAUTHORIZED
    assert selected.status_code == HTTPStatus.UNAUTHORIZED
    assert handled == ["optional"]
    assert _selection_events(caplog) == []


@pytest.mark.integration
@pytest.mark.asyncio
async def test_optional_header_dependency_preserves_strict_credentials(
    session_maker: async_sessionmaker[AsyncSession],
    test_settings_with_auth: Settings,
    test_settings_factory: Callable[..., Settings],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for module in (config_module, auth_module, tenants_module):
        monkeypatch.setattr(module, "settings", test_settings_with_auth)
    header_app, handled = _header_identity_middleware_app(
        session_maker,
        test_settings_factory(
            auth_provider_type=test_settings_with_auth.auth_provider_type,
            auth_provider_url=test_settings_with_auth.auth_provider_url,
            auth_provider_issuer=test_settings_with_auth.auth_provider_issuer,
            trust_gateway_identity_headers=True,
        ),
    )

    identity_id = uuid4()
    valid_headers = {"X-User-ID": str(identity_id), "X-Email": VALID_USER_EMAIL}
    async with AsyncClient(transport=ASGITransport(app=header_app), base_url="http://test") as http:
        anonymous = await http.get("/health")
        missing_required = await http.get("/ping")
        partial_required = await http.get("/ping", headers={"X-User-ID": str(identity_id)})
        empty_required = await http.get(
            "/ping",
            headers={"X-User-ID": "", "X-Email": VALID_USER_EMAIL},
        )
        selector_only = await http.get("/ping", headers={"X-Selected-Org": str(uuid4())})
        partial_optional = await http.get("/health", headers={"X-User-ID": str(identity_id)})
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
        assert response.json()["id"] == str(identity_id)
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

    header_app, _ = _header_identity_middleware_app(
        session_maker,
        test_settings_with_auth.model_copy(
            update={
                "auth_provider_type": AuthProviderType.NONE,
                "trust_gateway_identity_headers": True,
            }
        ),
    )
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
        assert unselected.json()["id"] == str(first_identity)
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

        caplog.clear()
        other_tenant = await http.get(
            "/health",
            headers={**first_headers, "X-Selected-Org": str(second_org.id)},
        )
        assert other_tenant.status_code == HTTPStatus.FORBIDDEN
        assert _selection_events(caplog) == []


GATEWAY_SUBJECT = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
HOUR_AGO_CLAIM = int((datetime.now(UTC) - timedelta(hours=1)).timestamp())


def _middleware_app(configuration: Settings | None = None) -> tuple[FastAPI, list[str]]:
    """Build an app behind the real AuthMiddleware that records handler hits."""
    handled: list[str] = []
    middleware_app = FastAPI()
    if configuration is not None:
        middleware_app.state.settings = configuration
    middleware_app.add_middleware(AuthMiddleware)

    @middleware_app.get("/protected")
    async def protected(request: Request) -> dict[str, str]:
        handled.append(str(request.state.user.id))
        return {"id": str(request.state.user.id)}

    return middleware_app, handled


async def _get_protected(middleware_app: FastAPI, token: str) -> Response:
    async with AsyncClient(transport=ASGITransport(app=middleware_app), base_url="http://test") as http:
        return await http.get("/protected", headers={"Authorization": f"Bearer {token}"})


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
        claims: dict[str, Any],
        headers: dict[str, Any] | None,
    ) -> None:
        middleware_app, handled = _middleware_app()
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
    ) -> None:
        middleware_app, handled = _middleware_app()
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
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(app_settings, "auth_provider_type", AuthProviderType.NONE)
        middleware_app, handled = _middleware_app()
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
        assert handled == [str(GATEWAY_SUBJECT)]

    async def test_provider_behavior_is_retained_without_gateway_settings(
        self,
        mock_http_client_factory: MockHTTPClientFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        for name in ("oathkeeper_jwks_url", "oathkeeper_issuer", "oathkeeper_audience", "jwt_public_key"):
            monkeypatch.setattr(app_settings, name, None)
        monkeypatch.setattr(app_settings, "auth_provider_type", AuthProviderType.ORY)
        monkeypatch.setattr(app_settings, "auth_provider_url", TEST_ISSUER)
        middleware_app, handled = _middleware_app()
        mock_client = mock_http_client_factory(
            post_response={"active": True, "sub": str(GATEWAY_SUBJECT), "email": VALID_USER_EMAIL},
        )

        with patch("fastapi_template.core.auth.http_client", return_value=mock_client):
            response = await _get_protected(middleware_app, "provider-token")

        assert response.status_code == HTTPStatus.OK
        assert handled == [str(GATEWAY_SUBJECT)]
        mock_client.post.assert_awaited_once()
        mock_client.get.assert_not_awaited()
