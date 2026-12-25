"""Tests for core configuration module.

Tests cover:
- JWT algorithm validation (field_validator)
- CORS allowed origins parsing and caching
- Configuration validation (auth, storage, production, OpenTelemetry)
- OpenTelemetry tracing settings
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from pydantic import (
    # COPIER:PROFILE-INTEGRATION-BEGIN
    SecretStr,
    # COPIER:PROFILE-INTEGRATION-END
    ValidationError,
)

from fastapi_template.core.config import ConfigurationError, Settings

# COPIER:PROFILE-DEMO-BEGIN
from fastapi_template.core.storage import StorageProvider

# COPIER:PROFILE-DEMO-END


# COPIER:PROFILE-INTEGRATION-BEGIN
class TestJwtAlgorithmValidator:
    """Tests for JWT algorithm validation."""

    def test_valid_rs256(self, test_settings_factory: Callable[..., Settings]) -> None:
        """RS256 algorithm should be accepted."""
        settings = test_settings_factory(jwt_algorithm="RS256")

        assert settings.jwt_algorithm == "RS256"

    def test_valid_es256(self, test_settings_factory: Callable[..., Settings]) -> None:
        """ES256 (ECDSA) algorithm should be accepted."""
        settings = test_settings_factory(jwt_algorithm="ES256")

        assert settings.jwt_algorithm == "ES256"

    def test_valid_ps256(self, test_settings_factory: Callable[..., Settings]) -> None:
        """PS256 (RSA-PSS) algorithm should be accepted."""
        settings = test_settings_factory(jwt_algorithm="PS256")

        assert settings.jwt_algorithm == "PS256"

    def test_invalid_hs256_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """HS256 (symmetric) algorithm should be rejected."""
        monkeypatch.setenv("JWT_ALGORITHM", "HS256")

        with pytest.raises(ValidationError) as exc_info:
            Settings()

        assert "JWT algorithm" in str(exc_info.value)

    def test_invalid_algorithm_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Arbitrary invalid algorithm should be rejected."""
        monkeypatch.setenv("JWT_ALGORITHM", "INVALID")

        with pytest.raises(ValidationError) as exc_info:
            Settings()

        assert "JWT algorithm" in str(exc_info.value)

    def test_all_valid_rsa_algorithms(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """All RSA algorithm variants should be accepted."""
        rsa_algorithms = ["RS256", "RS384", "RS512"]

        for algo in rsa_algorithms:
            settings = test_settings_factory(jwt_algorithm=algo)
            assert settings.jwt_algorithm == algo

    def test_all_valid_ecdsa_algorithms(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """All ECDSA algorithm variants should be accepted."""
        ecdsa_algorithms = ["ES256", "ES384", "ES512"]

        for algo in ecdsa_algorithms:
            settings = test_settings_factory(jwt_algorithm=algo)
            assert settings.jwt_algorithm == algo

    def test_all_valid_rsapss_algorithms(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """All RSA-PSS algorithm variants should be accepted."""
        rsapss_algorithms = ["PS256", "PS384", "PS512"]

        for algo in rsapss_algorithms:
            settings = test_settings_factory(jwt_algorithm=algo)
            assert settings.jwt_algorithm == algo


# COPIER:PROFILE-INTEGRATION-END


class TestCorsAllowedOrigins:
    """Tests for CORS allowed origins property."""

    def test_default_matches_vite_origin(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """A clean settings environment defaults to the React Vite origin."""
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("CORS_ALLOWED_ORIGINS", raising=False)

        settings = Settings()

        assert settings.cors_allowed_origins == ["http://localhost:5173"]

    def test_environment_override_preserves_comma_separated_origins(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """An explicit environment value can allow several frontend origins."""
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "http://localhost:5173,https://app.example.com")

        settings = Settings()

        assert settings.cors_allowed_origins == ["http://localhost:5173", "https://app.example.com"]

    def test_parses_comma_separated_string(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """Comma-separated string should be parsed into list."""
        settings = test_settings_factory(
            cors_allowed_origins_raw="http://a.com,http://b.com,http://c.com",
        )

        result = settings.cors_allowed_origins

        assert result == ["http://a.com", "http://b.com", "http://c.com"]

    def test_handles_list_input(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """List input should be returned as-is."""
        origins = ["http://a.com", "http://b.com"]
        settings = test_settings_factory(cors_allowed_origins_raw=origins)

        result = settings.cors_allowed_origins

        assert result == origins

    def test_strips_whitespace(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """Whitespace around origins should be stripped."""
        settings = test_settings_factory(
            cors_allowed_origins_raw="  http://a.com  ,  http://b.com  ",
        )

        result = settings.cors_allowed_origins

        assert result == ["http://a.com", "http://b.com"]

    def test_caches_result(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """Parsed result should be cached for performance."""
        settings = test_settings_factory(cors_allowed_origins_raw="http://a.com")

        first = settings.cors_allowed_origins
        second = settings.cors_allowed_origins

        # Same object reference indicates caching
        assert first is second

    def test_empty_entries_filtered(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """Empty entries from trailing commas should be filtered."""
        settings = test_settings_factory(
            cors_allowed_origins_raw="http://a.com,,http://b.com,",
        )

        result = settings.cors_allowed_origins

        assert result == ["http://a.com", "http://b.com"]


class TestRedisConfig:
    """Tests for Redis cache configuration fields."""

    def test_redis_url_defaults_to_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """redis_url must remain str | None with a None default (R3 regression guard)."""
        monkeypatch.delenv("REDIS_URL", raising=False)

        settings = Settings()

        assert settings.redis_url is None

    # COPIER:PROFILE-DEMO-BEGIN
    def test_redis_tunable_defaults(self, test_settings_factory: Callable[..., Settings]) -> None:
        """The six Redis tunables carry the documented defaults."""
        settings = test_settings_factory()

        assert settings.redis_pool_size == 10
        assert settings.redis_pool_timeout == 5
        assert settings.redis_socket_connect_timeout == 5
        assert settings.redis_socket_timeout == 5
        assert settings.redis_default_ttl == 3600
        assert settings.cache_key_prefix == ""

    def test_redis_pool_size_range_enforced(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """redis_pool_size enforces its ge/le bounds."""
        monkeypatch.setenv("REDIS_POOL_SIZE", "0")

        with pytest.raises(ValidationError):
            Settings()

    def test_redis_default_ttl_range_enforced(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """redis_default_ttl enforces its ge/le bounds (min 60s)."""
        monkeypatch.setenv("REDIS_DEFAULT_TTL", "10")

        with pytest.raises(ValidationError):
            Settings()

    def test_no_validate_redis_config_method(self) -> None:
        """PR #5's _validate_redis_config must not be ported (R3 regression guard)."""
        assert not hasattr(Settings, "_validate_redis_config")

    def test_no_redis_enabled_field(self) -> None:
        """redis_enabled must not exist; enablement derives from redis_url (R3)."""
        assert "redis_enabled" not in Settings.model_fields


# COPIER:PROFILE-DEMO-END


class TestValidateConfig:
    """Tests for validate_config method."""

    def test_database_url_defaults_to_psycopg(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """The model and independent test factory defaults use psycopg."""
        assert Settings.model_fields["database_url"].default == "postgresql+psycopg://app:app@localhost:5432/app"
        assert test_settings_factory().database_url == "postgresql+psycopg://app:app@localhost:5432/app_test"

    def test_valid_config_returns_empty_warnings(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """Valid minimal configuration should return empty warnings list."""
        settings = test_settings_factory(
            database_url="postgresql+psycopg://app:app@localhost:5432/app",
        )

        warnings = settings.validate_config()

        assert isinstance(warnings, list)
        assert len(warnings) == 0

    def test_missing_database_url_raises(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """Empty database URL should raise ConfigurationError."""
        settings = test_settings_factory(database_url="")

        with pytest.raises(ConfigurationError) as exc_info:
            settings.validate_config()

        assert "DATABASE_URL" in str(exc_info.value)

    # COPIER:PROFILE-INTEGRATION-BEGIN
    def test_auth_provider_requires_url(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """Auth provider without URL should raise ConfigurationError."""
        settings = test_settings_factory(
            auth_provider_type="ory",
            auth_provider_url=None,
        )

        with pytest.raises(ConfigurationError) as exc_info:
            settings.validate_config()

        assert "AUTH_PROVIDER_URL" in str(exc_info.value)

    def test_auth_provider_requires_issuer(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """Auth provider without issuer should raise ConfigurationError."""
        settings = test_settings_factory(
            auth_provider_type="ory",
            auth_provider_url="https://auth.example.com",
            auth_provider_issuer=None,
        )

        with pytest.raises(ConfigurationError) as exc_info:
            settings.validate_config()

        assert "AUTH_PROVIDER_ISSUER" in str(exc_info.value)

    # COPIER:PROFILE-INTEGRATION-END

    # COPIER:PROFILE-DEMO-BEGIN
    def test_azure_storage_requires_container(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """Azure storage without container should raise ConfigurationError."""
        settings = test_settings_factory(
            storage_provider=StorageProvider.AZURE,
            storage_azure_container=None,
            storage_azure_connection_string="connection-string",
        )

        with pytest.raises(ConfigurationError) as exc_info:
            settings.validate_config()

        assert "STORAGE_AZURE_CONTAINER" in str(exc_info.value)

    def test_azure_storage_requires_connection_string(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """Azure storage without connection string should raise ConfigurationError."""
        settings = test_settings_factory(
            storage_provider=StorageProvider.AZURE,
            storage_azure_container="container",
            storage_azure_connection_string=None,
        )

        with pytest.raises(ConfigurationError) as exc_info:
            settings.validate_config()

        assert "STORAGE_AZURE_CONNECTION_STRING" in str(exc_info.value)

    def test_aws_storage_requires_bucket(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """AWS S3 storage without bucket should raise ConfigurationError."""
        settings = test_settings_factory(
            storage_provider=StorageProvider.AWS_S3,
            storage_aws_bucket=None,
            storage_aws_region="us-east-1",
        )

        with pytest.raises(ConfigurationError) as exc_info:
            settings.validate_config()

        assert "STORAGE_AWS_BUCKET" in str(exc_info.value)

    def test_aws_storage_requires_region(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """AWS S3 storage without region should raise ConfigurationError."""
        settings = test_settings_factory(
            storage_provider=StorageProvider.AWS_S3,
            storage_aws_bucket="bucket",
            storage_aws_region=None,
        )

        with pytest.raises(ConfigurationError) as exc_info:
            settings.validate_config()

        assert "STORAGE_AWS_REGION" in str(exc_info.value)

    def test_gcs_storage_requires_bucket(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """GCS storage without bucket should raise ConfigurationError."""
        settings = test_settings_factory(
            storage_provider=StorageProvider.GCS,
            storage_gcs_bucket=None,
            storage_gcs_project_id="project-id",
        )

        with pytest.raises(ConfigurationError) as exc_info:
            settings.validate_config()

        assert "STORAGE_GCS_BUCKET" in str(exc_info.value)

    def test_gcs_storage_requires_project_id(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """GCS storage without project ID should raise ConfigurationError."""
        settings = test_settings_factory(
            storage_provider=StorageProvider.GCS,
            storage_gcs_bucket="bucket",
            storage_gcs_project_id=None,
        )

        with pytest.raises(ConfigurationError) as exc_info:
            settings.validate_config()

        assert "STORAGE_GCS_PROJECT_ID" in str(exc_info.value)

    # COPIER:PROFILE-DEMO-END

    def test_production_localhost_cors_warning(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """Production with localhost CORS should return warning."""
        settings = test_settings_factory(
            environment="production",
            cors_allowed_origins_raw="http://localhost:3000",
        )

        warnings = settings.validate_config()

        assert any("localhost" in w for w in warnings)

    def test_production_wildcard_cors_warning(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """Production with wildcard CORS should return warning."""
        settings = test_settings_factory(
            environment="production",
            cors_allowed_origins_raw=["*"],
        )

        warnings = settings.validate_config()

        assert any("wildcard" in w.lower() or "localhost" in w.lower() for w in warnings)

    def test_production_sqlalchemy_echo_warning(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """Production with SQLAlchemy echo enabled should return warning."""
        settings = test_settings_factory(
            environment="production",
            cors_allowed_origins_raw="https://example.com",
            sqlalchemy_echo=True,
        )

        warnings = settings.validate_config()

        assert any("SQLALCHEMY_ECHO" in w for w in warnings)

    # COPIER:PROFILE-INTEGRATION-BEGIN
    def test_auth_provider_warns_missing_jwt_public_key(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """Auth provider without JWT public key should return warning."""
        settings = test_settings_factory(
            auth_provider_type="ory",
            auth_provider_url="https://auth.example.com",
            auth_provider_issuer="https://auth.example.com",
            jwt_public_key=None,
        )

        warnings = settings.validate_config()

        assert any("JWT_PUBLIC_KEY" in w for w in warnings)

    def test_cognito_auth_no_jwt_public_key_warning(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """Cognito auth without JWT public key should not warn (uses JWKS)."""
        settings = test_settings_factory(
            auth_provider_type="cognito",
            auth_provider_url="https://cognito.example.com",
            auth_provider_issuer="https://cognito.example.com",
            jwt_public_key=None,
        )

        warnings = settings.validate_config()

        # Cognito uses JWKS, so no warning about missing JWT_PUBLIC_KEY
        assert not any("JWT_PUBLIC_KEY" in w for w in warnings)

    # COPIER:PROFILE-INTEGRATION-END

    def test_otel_enabled_warns_missing_exporter_endpoint(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """OTel enabled without an exporter endpoint should return a warning."""
        settings = test_settings_factory(otel_enabled=True, otel_exporter_endpoint=None)

        warnings = settings.validate_config()

        assert any("OTEL_EXPORTER_OTLP_ENDPOINT" in w for w in warnings)

    def test_otel_enabled_with_endpoint_no_warning(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """OTel enabled with an exporter endpoint should not warn."""
        settings = test_settings_factory(
            otel_enabled=True,
            otel_exporter_endpoint="http://otel-collector:4317",
        )

        warnings = settings.validate_config()

        assert not any("OTEL_EXPORTER_OTLP_ENDPOINT" in w for w in warnings)

    def test_otel_disabled_never_warns(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        """OTel disabled should never trigger the exporter endpoint check."""
        settings = test_settings_factory(otel_enabled=False, otel_exporter_endpoint=None)

        warnings = settings.validate_config()

        assert not any("OTEL_EXPORTER_OTLP_ENDPOINT" in w for w in warnings)


# COPIER:PROFILE-INTEGRATION-BEGIN
class TestProviderAudienceAndKeycloakConfiguration:
    """Provider audience and confidential Keycloak client configuration."""

    def test_aliases_defaults_and_masked_secret(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.chdir(tmp_path)
        for name in (
            "AUTH_PROVIDER_AUDIENCE",
            "KEYCLOAK_CLIENT_ID",
            "KEYCLOAK_CLIENT_SECRET",
            "AUTH_PROVIDER_TYPE",
            "AUTH_PROVIDER_URL",
            "AUTH_PROVIDER_ISSUER",
            "JWT_PUBLIC_KEY",
        ):
            monkeypatch.delenv(name, raising=False)
        defaults = Settings()
        assert defaults.auth_provider_audience is None
        assert defaults.keycloak_client_id is None
        assert defaults.keycloak_client_secret is None

        monkeypatch.setenv("AUTH_PROVIDER_TYPE", "keycloak")
        monkeypatch.setenv("AUTH_PROVIDER_URL", "https://keycloak.example.com/realms/test")
        monkeypatch.setenv("AUTH_PROVIDER_ISSUER", "https://keycloak.example.com/realms/test")
        monkeypatch.setenv("AUTH_PROVIDER_AUDIENCE", "app-client")
        monkeypatch.setenv("JWT_PUBLIC_KEY", "test-public-key")
        monkeypatch.setenv("KEYCLOAK_CLIENT_ID", "api-client")
        monkeypatch.setenv("KEYCLOAK_CLIENT_SECRET", "test-only-secret")
        configured = Settings()
        assert configured.auth_provider_audience == "app-client"
        assert configured.keycloak_client_id == "api-client"
        assert configured.keycloak_client_secret == SecretStr("test-only-secret")
        assert "test-only-secret" not in repr(configured.keycloak_client_secret)

    @pytest.mark.parametrize(
        ("provider", "audience", "public_key", "error"),
        [
            ("ory", "   ", "test-key", "AUTH_PROVIDER_AUDIENCE"),
            ("auth0", "api-client", None, "JWT_PUBLIC_KEY"),
            ("cognito", "api-client", None, None),
            ("none", " ", None, None),
        ],
    )
    def test_audience_verification_requirements(
        self,
        provider: str,
        audience: str,
        public_key: str | None,
        error: str | None,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        settings = test_settings_factory(
            auth_provider_type=provider,
            auth_provider_url="https://provider.example.com",
            auth_provider_issuer="https://provider.example.com/",
            auth_provider_audience=audience,
            jwt_public_key=public_key,
        )
        if error is None:
            settings.validate_config()
        else:
            with pytest.raises(ConfigurationError, match=error):
                settings.validate_config()

    @pytest.mark.parametrize(
        "case",
        [
            (None, None, None, "https://keycloak.example.com/realms/test", "KEYCLOAK_CLIENT_ID"),
            (None, "api-client", SecretStr("test-only-secret"), "https://keycloak.example.com/realms/test", None),
            ("test-key", None, None, "https://keycloak.example.com/realms/test", None),
            ("test-key", "api-client", None, "https://keycloak.example.com/realms/test", "KEYCLOAK_CLIENT_SECRET"),
            (
                "test-key",
                " ",
                SecretStr("test-only-secret"),
                "https://keycloak.example.com/realms/test",
                "KEYCLOAK_CLIENT_ID",
            ),
            (
                "test-key",
                "api-client",
                SecretStr(" "),
                "https://keycloak.example.com/realms/test",
                "KEYCLOAK_CLIENT_SECRET",
            ),
            (
                "test-key",
                "api-client",
                SecretStr("test-only-secret"),
                "http://keycloak.example.com/realms/test",
                "AUTH_PROVIDER_URL must use HTTPS",
            ),
        ],
    )
    def test_keycloak_credential_requirements(
        self,
        case: tuple[str | None, str | None, SecretStr | None, str, str | None],
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        public_key, client_id, client_secret, url, error = case
        settings = test_settings_factory(
            auth_provider_type="keycloak",
            auth_provider_url=url,
            auth_provider_issuer=url,
            jwt_public_key=public_key,
            keycloak_client_id=client_id,
            keycloak_client_secret=client_secret,
        )
        if error is None:
            settings.validate_config()
        else:
            with pytest.raises(ConfigurationError) as error_info:
                settings.validate_config()
            assert error in str(error_info.value)
            assert "test-only-secret" not in str(error_info.value)


# COPIER:PROFILE-INTEGRATION-END


class TestOtelConfig:
    """Tests for OpenTelemetry tracing configuration fields."""

    def test_otel_enabled_defaults_to_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """otel_enabled defaults to False when OTEL_ENABLED is unset."""
        monkeypatch.delenv("OTEL_ENABLED", raising=False)

        settings = Settings()

        assert settings.otel_enabled is False

    def test_otel_exporter_endpoint_defaults_to_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """otel_exporter_endpoint defaults to None when unset."""
        monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)

        settings = Settings()

        assert settings.otel_exporter_endpoint is None

    def test_otel_settings_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Both OTel settings are read from their environment variable aliases."""
        monkeypatch.setenv("OTEL_ENABLED", "true")
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://otel-collector:4317")

        settings = Settings()

        assert settings.otel_enabled is True
        assert settings.otel_exporter_endpoint == "http://otel-collector:4317"

    def test_otel_settings_from_factory(self, test_settings_factory: Callable[..., Settings]) -> None:
        """Both OTel settings are overridable through the test settings factory."""
        settings = test_settings_factory(
            otel_enabled=True,
            otel_exporter_endpoint="http://otel-collector:4317",
        )

        assert settings.otel_enabled is True
        assert settings.otel_exporter_endpoint == "http://otel-collector:4317"

    def test_otel_enabled_rejects_non_bool(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """otel_enabled is a typed bool and rejects non-coercible values."""
        monkeypatch.setenv("OTEL_ENABLED", "not-a-bool")

        with pytest.raises(ValidationError):
            Settings()


# COPIER:PROFILE-INTEGRATION-BEGIN
class TestGatewayIdentityHeaderTrust:
    def test_gateway_identity_headers_default_to_untrusted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("TRUST_GATEWAY_IDENTITY_HEADERS", raising=False)
        assert Settings().trust_gateway_identity_headers is False

    @pytest.mark.parametrize("enabled", [False, True])
    def test_gateway_identity_header_trust_is_explicit_and_independent(
        self,
        test_settings_factory: Callable[..., Settings],
        enabled: bool,
    ) -> None:
        settings = test_settings_factory(
            trust_gateway_identity_headers=enabled,
            auth_provider_type="none",
            auth_provider_url=None,
            auth_provider_issuer=None,
            oathkeeper_jwks_url=None,
            oathkeeper_issuer=None,
            oathkeeper_audience=None,
            jwt_algorithm="RS256",
            jwt_public_key=None,
        )
        assert settings.trust_gateway_identity_headers is enabled
        assert settings.auth_provider_type == "none"
        assert settings.oathkeeper_issuer is None

    def test_invalid_gateway_identity_header_trust_is_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TRUST_GATEWAY_IDENTITY_HEADERS", "not-a-bool")
        with pytest.raises(ValidationError):
            Settings()


# COPIER:PROFILE-INTEGRATION-END
# COPIER:PROFILE-DEMO-BEGIN
class TestOathkeeperGatewayConfig:
    def test_gateway_trust_can_be_absent_or_complete_without_provider_fields(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        absent = test_settings_factory()
        assert absent.validate_config() == []

        complete = test_settings_factory(
            oathkeeper_jwks_url="https://oathkeeper.example/.well-known/jwks.json",
            oathkeeper_issuer="https://oathkeeper.example/",
            oathkeeper_audience="fastapi-template",
        )
        assert complete.validate_config() == []

    @pytest.mark.parametrize(
        "settings_overrides",
        [
            {"oathkeeper_jwks_url": "", "oathkeeper_issuer": "", "oathkeeper_audience": ""},
            {"oathkeeper_jwks_url": "https://oathkeeper.example/jwks.json"},
            {"oathkeeper_issuer": "https://oathkeeper.example/", "oathkeeper_audience": "fastapi-template"},
        ],
    )
    def test_gateway_trust_rejects_blank_or_partial_groups_even_with_auth_disabled(
        self,
        test_settings_factory: Callable[..., Settings],
        settings_overrides: dict[str, str],
    ) -> None:
        settings = test_settings_factory(**settings_overrides)
        with pytest.raises(ConfigurationError, match="OATHKEEPER_JWKS_URL"):
            settings.validate_config()

    # COPIER:PROFILE-INTEGRATION-BEGIN
    def test_gateway_trust_does_not_replace_provider_configuration(
        self,
        test_settings_factory: Callable[..., Settings],
    ) -> None:
        settings = test_settings_factory(
            auth_provider_type="ory",
            auth_provider_url="https://ory.example/",
            auth_provider_issuer="https://ory.example/",
            oathkeeper_jwks_url="https://oathkeeper.example/jwks.json",
            oathkeeper_issuer="https://oathkeeper.example/",
            oathkeeper_audience="fastapi-template",
        )
        assert settings.auth_provider_type == "ory"
        assert settings.auth_provider_url == "https://ory.example/"
        assert settings.validate_config() == [
            "JWT_PUBLIC_KEY not configured - will use remote validation (slower, more network calls)"
        ]


# COPIER:PROFILE-INTEGRATION-END
# COPIER:PROFILE-DEMO-END
