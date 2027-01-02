"""Runtime configuration sourced from environment variables."""

from __future__ import annotations

# COPIER:PROFILE-ORY-BEGIN
import ipaddress
import re

# COPIER:PROFILE-ORY-END
# COPIER:PROFILE-INTEGRATION-BEGIN
# This comment keeps the blank line above in generated projects; do not remove it.
from enum import StrEnum

# COPIER:PROFILE-INTEGRATION-END
from typing import TYPE_CHECKING

# COPIER:PROFILE-ORY-BEGIN
from urllib.parse import urlsplit

# COPIER:PROFILE-ORY-END
from pydantic import (
    Field,
    PrivateAttr,
    # COPIER:PROFILE-INTEGRATION-BEGIN
    SecretStr,
    field_validator,
    # COPIER:PROFILE-INTEGRATION-END
)
from pydantic_settings import BaseSettings, SettingsConfigDict

# COPIER:PROFILE-DEMO-BEGIN
from fastapi_template.core.storage import StorageProvider

# COPIER:PROFILE-DEMO-END
if TYPE_CHECKING:
    from starlette.requests import Request

# AUTH_PROVIDER_TYPE value that selects no authentication provider.
AUTH_PROVIDER_NONE = "none"
# COPIER:PROFILE-ORY-BEGIN
MIN_GATEWAY_POLICY_TOKEN_LENGTH = 32
MIN_GATEWAY_POLICY_TOKEN_DISTINCT_CHARACTERS = 8
MIN_KRATOS_REGISTRATION_TOKEN_LENGTH = 32
MIN_KRATOS_REGISTRATION_TOKEN_DISTINCT_CHARACTERS = 8
KRATOS_REGISTRATION_CREDENTIAL_PLACEHOLDER = "__KRATOS_REGISTRATION_TOKEN__"
KRATOS_ADMIN_URL_SCHEMES = frozenset({"http", "https"})
WEAK_GATEWAY_POLICY_TOKENS = {"changeme", "change-me", "replace-me", "secret", "token", "development"}
MAX_KRATOS_HOSTNAME_LENGTH = 253
MAX_KRATOS_URL_PORT = 65535
MAX_CONTROL_CHARACTER_CODEPOINT = 32
DELETE_CHARACTER_CODEPOINT = 127


def _valid_kratos_hostname(hostname: str) -> bool:
    """Accept DNS names and IP literals without accepting malformed origins."""
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        dns_host = hostname[:-1] if hostname.endswith(".") else hostname
        if not dns_host or len(dns_host) > MAX_KRATOS_HOSTNAME_LENGTH:
            return False
        label_pattern = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
        return all(re.fullmatch(label_pattern, label) is not None for label in dns_host.split("."))
    else:
        return True


# COPIER:PROFILE-ORY-END


# COPIER:PROFILE-INTEGRATION-BEGIN
class AuthProviderType(StrEnum):
    """Supported authentication provider types."""

    NONE = AUTH_PROVIDER_NONE
    ORY = "ory"
    AUTH0 = "auth0"
    KEYCLOAK = "keycloak"
    COGNITO = "cognito"


# COPIER:PROFILE-INTEGRATION-END


class ConfigurationError(ValueError):
    """Raised when configuration validation fails.

    Inherits from ValueError for semantic clarity - this represents
    invalid configuration values. The exception message contains
    details about which settings are missing or invalid.

    This exception is raised during application startup if required
    configuration is missing or invalid, allowing for fail-fast behavior.

    Example:
        try:
            settings.validate()
        except ConfigurationError as e:
            logger.error("Configuration validation failed: %s", e)
            raise SystemExit(1)
    """


# COPIER:PROFILE-STANDALONE-BEGIN
class _SharedWorkspaceSettings(BaseSettings):
    """Accept the provider key that every pre-profile ``.env`` carries."""

    # This profile ships no provider code, so any other value fails startup.
    auth_provider_type: str = Field(
        default=AUTH_PROVIDER_NONE, alias="AUTH_PROVIDER_TYPE", pattern=f"^{AUTH_PROVIDER_NONE}$"
    )


# COPIER:PROFILE-STANDALONE-END
class Settings(
    # COPIER:PROFILE-STANDALONE-BEGIN
    _SharedWorkspaceSettings,
    # COPIER:PROFILE-STANDALONE-END
    BaseSettings,
):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    app_name: str = "fastapi_template"
    environment: str = "local"
    log_level: str = Field(default="debug", alias="LOG_LEVEL")
    database_url: str = Field(
        default="postgresql+psycopg://app:app@localhost:5432/app",
        alias="DATABASE_URL",
    )
    sqlalchemy_echo: bool = Field(default=False, alias="SQLALCHEMY_ECHO")
    enable_metrics: bool = Field(default=True, alias="ENABLE_METRICS")

    # Database pool configuration
    db_pool_size: int = Field(
        default=5,
        ge=1,
        le=100,
        alias="DB_POOL_SIZE",
        description="Maximum number of connections to maintain in the pool",
    )
    db_max_overflow: int = Field(
        default=10,
        ge=0,
        le=100,
        alias="DB_MAX_OVERFLOW",
        description="Maximum number of connections to create beyond pool_size",
    )
    db_pool_timeout: int = Field(
        default=30,
        ge=1,
        alias="DB_POOL_TIMEOUT",
        description="Seconds to wait before giving up on getting a connection from pool",
    )
    db_pool_recycle: int = Field(
        default=3600,
        ge=-1,
        alias="DB_POOL_RECYCLE",
        description="Seconds after which to recycle connections (default: 1 hour, -1 to disable)",
    )
    db_pool_pre_ping: bool = Field(
        default=True,
        alias="DB_POOL_PRE_PING",
        description="Test connections for liveness before using them",
    )
    pagination_page_size: int = 50
    pagination_page_size_max: int = 200
    pagination_page_class: str | None = None
    # COPIER:PROFILE-DEMO-BEGIN
    activity_logging_enabled: bool = Field(
        default=True,
        alias="ACTIVITY_LOGGING_ENABLED",
        description="Enable activity logging for audit trail",
    )
    activity_log_retention_days: int = Field(
        default=90,
        alias="ACTIVITY_LOG_RETENTION_DAYS",
        description="Number of days to retain activity logs before archival",
    )
    max_file_size_bytes: int = Field(
        default=50 * 1024 * 1024,
        alias="MAX_FILE_SIZE_BYTES",
        description="Maximum file size for document uploads in bytes (default: 50MB)",
    )
    # COPIER:PROFILE-DEMO-END
    # COPIER:PROFILE-INTEGRATION-BEGIN
    auth_provider_type: str = Field(
        default=AUTH_PROVIDER_NONE,
        alias="AUTH_PROVIDER_TYPE",
        description="Authentication provider (none, ory, auth0, keycloak, cognito)",
    )
    auth_provider_url: str | None = Field(
        default=None,
        alias="AUTH_PROVIDER_URL",
        description="Base URL for authentication provider (for token introspection)",
    )
    auth_provider_issuer: str | None = Field(
        default=None,
        alias="AUTH_PROVIDER_ISSUER",
        description="Expected token issuer (iss claim) for JWT validation",
    )
    auth_provider_audience: str | None = Field(
        default=None,
        alias="AUTH_PROVIDER_AUDIENCE",
        description="Optional expected audience (aud claim) for direct provider JWT validation",
    )
    keycloak_client_id: str | None = Field(
        default=None,
        alias="KEYCLOAK_CLIENT_ID",
        description="Confidential Keycloak client ID for token introspection",
    )
    keycloak_client_secret: SecretStr | None = Field(
        default=None,
        alias="KEYCLOAK_CLIENT_SECRET",
        description="Confidential Keycloak client secret for token introspection",
    )
    trust_gateway_identity_headers: bool = Field(
        default=False,
        alias="TRUST_GATEWAY_IDENTITY_HEADERS",
        description=(
            "Trust X-User-ID and X-Email only when a secured gateway strips caller-supplied values "
            "and injects verified identity headers"
        ),
    )
    jwt_algorithm: str = Field(
        default="RS256",
        alias="JWT_ALGORITHM",
        description="JWT algorithm for token validation (RS256, HS256, etc.)",
    )
    jwt_public_key: str | None = Field(
        default=None,
        alias="JWT_PUBLIC_KEY",
        description="Public key for JWT validation (PEM format) or path to key file",
    )
    # COPIER:PROFILE-INTEGRATION-END
    redis_url: str | None = Field(
        default=None,
        alias="REDIS_URL",
        description="Redis URL for shared rate limiting and optional profile services",
    )
    # Redis caching tunables (the cache backend shares REDIS_URL above).
    # Cache enablement is derived from redis_url presence, not a separate flag.
    # COPIER:PROFILE-DEMO-BEGIN
    redis_pool_size: int = Field(
        default=10,
        ge=1,
        le=100,
        alias="REDIS_POOL_SIZE",
        description="Maximum number of connections in the Redis cache pool",
    )
    redis_pool_timeout: int = Field(
        default=5,
        ge=1,
        alias="REDIS_POOL_TIMEOUT",
        description="Timeout in seconds for acquiring a connection from the pool",
    )
    # COPIER:PROFILE-DEMO-END
    redis_socket_connect_timeout: int = Field(
        default=5,
        ge=1,
        alias="REDIS_SOCKET_CONNECT_TIMEOUT",
        description="Timeout in seconds for establishing a Redis socket connection",
    )
    redis_socket_timeout: int = Field(
        default=5,
        ge=1,
        alias="REDIS_SOCKET_TIMEOUT",
        description="Timeout in seconds for Redis socket operations",
    )
    # COPIER:PROFILE-DEMO-BEGIN
    redis_default_ttl: int = Field(
        default=3600,
        ge=60,
        le=86400,
        alias="REDIS_DEFAULT_TTL",
        description="Default cache TTL in seconds (1 hour default, max 24 hours)",
    )
    cache_key_prefix: str = Field(
        default="",
        alias="CACHE_KEY_PREFIX",
        description="Cache key prefix for namespace isolation (defaults to app_name when empty)",
    )
    # COPIER:PROFILE-DEMO-END
    # COPIER:PROFILE-INTEGRATION-BEGIN
    socketio_cors_origins: str | None = Field(
        default=None,
        alias="SOCKETIO_CORS_ORIGINS",
        description="Socket.IO CORS origins (comma-separated). Defaults to cors_allowed_origins when not set.",
    )
    # COPIER:PROFILE-INTEGRATION-END
    cors_allowed_origins_raw: str | list[str] = Field(
        default="http://localhost:5173",
        alias="CORS_ALLOWED_ORIGINS",
        description="List of allowed CORS origins (comma-separated string or list)",
    )
    _cors_allowed_origins_cache: list[str] | None = PrivateAttr(default=None)
    # COPIER:PROFILE-DEMO-BEGIN
    enforce_tenant_isolation: bool = Field(
        default=True,
        alias="ENFORCE_TENANT_ISOLATION",
        description=(
            "Enforce tenant isolation for multi-tenant applications. "
            "When True, all endpoints (except public paths) require tenant context. "
            "Disable only for single-tenant deployments or public APIs. "
            "WARNING: Disabling this in a multi-tenant environment creates "
            "severe data leak vulnerabilities."
        ),
    )
    oathkeeper_jwks_url: str | None = Field(
        default=None,
        alias="OATHKEEPER_JWKS_URL",
        description="Public JWKS endpoint used to verify Oathkeeper id_token JWTs",
    )
    oathkeeper_issuer: str | None = Field(
        default=None,
        alias="OATHKEEPER_ISSUER",
        description="Expected issuer for Oathkeeper id_token JWTs",
    )
    oathkeeper_audience: str | None = Field(
        default=None,
        alias="OATHKEEPER_AUDIENCE",
        description="Expected audience for Oathkeeper id_token JWTs",
    )
    # COPIER:PROFILE-ORY-BEGIN
    kratos_admin_url: str | None = Field(default=None, alias="KRATOS_ADMIN_URL")
    gateway_policy_token: str | None = Field(default=None, alias="GATEWAY_POLICY_TOKEN")
    kratos_registration_token: SecretStr | None = Field(default=None, alias="KRATOS_REGISTRATION_TOKEN")
    gateway_audit_reference_key: str | None = Field(
        default=None,
        alias="GATEWAY_AUDIT_REFERENCE_KEY",
        description="Operator-job secret for the keyed hash that identifies a cancelled invitation in audit rows",
    )
    # COPIER:PROFILE-ORY-END
    # COPIER:PUBLIC-BEGIN
    public_single_tenant: bool = Field(
        default=False,
        alias="PUBLIC_SINGLE_TENANT",
        description="Enable the generated shared-actor single-tenant mode",
    )
    # COPIER:PUBLIC-END
    # COPIER:PROFILE-DEMO-END

    # Logging configuration
    request_id_header: str = Field(
        default="x-request-id",
        alias="REQUEST_ID_HEADER",
        description="HTTP header name for request correlation ID",
    )
    include_request_context_in_logs: bool = Field(
        default=True,
        alias="INCLUDE_REQUEST_CONTEXT_IN_LOGS",
        description="Enable automatic request context logging (user_id, org_id, request_id)",
    )

    # OpenTelemetry tracing configuration (requires: pip install .[otel])
    otel_enabled: bool = Field(
        default=False,
        alias="OTEL_ENABLED",
        description="Enable OpenTelemetry distributed tracing (requires the 'otel' extra)",
    )
    otel_exporter_endpoint: str | None = Field(
        default=None,
        alias="OTEL_EXPORTER_OTLP_ENDPOINT",
        description="OTLP gRPC collector endpoint for exported spans (e.g. http://otel-collector:4317)",
    )

    # COPIER:PROFILE-DEMO-BEGIN
    # Storage configuration
    storage_provider: StorageProvider = Field(
        default=StorageProvider.LOCAL,
        alias="STORAGE_PROVIDER",
        description="Storage backend (local, azure, aws_s3, gcs)",
    )
    storage_local_path: str = Field(
        default="./uploads",
        alias="STORAGE_LOCAL_PATH",
        description="Local filesystem storage directory (used when provider=local)",
    )

    # Azure Blob Storage configuration
    storage_azure_container: str | None = Field(
        default=None,
        alias="STORAGE_AZURE_CONTAINER",
        description="Azure Blob Storage container name",
    )
    storage_azure_connection_string: str | None = Field(
        default=None,
        alias="STORAGE_AZURE_CONNECTION_STRING",
        description="Azure Storage account connection string",
    )

    # AWS S3 configuration
    storage_aws_bucket: str | None = Field(
        default=None,
        alias="STORAGE_AWS_BUCKET",
        description="AWS S3 bucket name",
    )
    storage_aws_region: str | None = Field(
        default=None,
        alias="STORAGE_AWS_REGION",
        description="AWS region (e.g., us-east-1, eu-west-1)",
    )

    # Google Cloud Storage configuration
    storage_gcs_bucket: str | None = Field(
        default=None,
        alias="STORAGE_GCS_BUCKET",
        description="Google Cloud Storage bucket name",
    )
    storage_gcs_project_id: str | None = Field(
        default=None,
        alias="STORAGE_GCS_PROJECT_ID",
        description="Google Cloud project ID",
    )
    # COPIER:PROFILE-DEMO-END

    # COPIER:PROFILE-INTEGRATION-BEGIN
    @field_validator("jwt_algorithm")
    @classmethod
    def validate_jwt_algorithm(cls, value: str) -> str:
        """Validate JWT algorithm is secure.

        Only allows asymmetric algorithms (RSA, ECDSA, RSA-PSS) which require
        public/private key pairs. Symmetric algorithms like HS256 are prohibited
        because they require sharing secret keys between services.

        Args:
            value: JWT algorithm name (e.g., "RS256")

        Returns:
            Validated algorithm name

        Raises:
            ValueError: If algorithm is not in allowed list
        """
        allowed_algorithms = [
            "RS256",
            "RS384",
            "RS512",  # RSA with SHA
            "ES256",
            "ES384",
            "ES512",  # ECDSA
            "PS256",
            "PS384",
            "PS512",  # RSA-PSS
        ]
        if value not in allowed_algorithms:
            error_msg = f"JWT algorithm '{value}' not allowed. Must be one of: {', '.join(allowed_algorithms)}"
            raise ValueError(error_msg)
        return value

    # COPIER:PROFILE-INTEGRATION-END

    @property
    def logging_level_name(self) -> str:
        """Return the normalized logging level name used by ``logging.yaml``."""
        return self.log_level.strip().upper()

    @property
    def cors_allowed_origins(self) -> list[str]:
        """Get parsed list of allowed CORS origins.

        Parses comma-separated string from environment variable into list.
        Results are cached to avoid re-parsing on every access.

        Returns:
            List of allowed CORS origins (e.g., ["http://localhost:5173"])

        Examples:
            # From comma-separated string
            Settings(CORS_ALLOWED_ORIGINS="http://localhost:5173,http://localhost:5174")
            .cors_allowed_origins
            # ["http://localhost:5173", "http://localhost:5174"]

            # From list
            Settings(CORS_ALLOWED_ORIGINS=["http://localhost:5173"])
            .cors_allowed_origins
            # ["http://localhost:5173"]
        """
        # Return cached value if available
        if self._cors_allowed_origins_cache is not None:
            return self._cors_allowed_origins_cache

        # Parse raw value (either string or list)
        if isinstance(self.cors_allowed_origins_raw, str):
            parsed = [origin.strip() for origin in self.cors_allowed_origins_raw.split(",") if origin.strip()]
        else:
            parsed = self.cors_allowed_origins_raw

        # Cache the result
        self._cors_allowed_origins_cache = parsed
        return parsed

    # COPIER:PROFILE-INTEGRATION-BEGIN
    def _validate_auth_provider_audience(self, errors: list[str]) -> None:
        """Require an available JWT verifier for configured provider audiences."""
        if self.auth_provider_audience is not None:
            if not self.auth_provider_audience.strip():
                errors.append("AUTH_PROVIDER_AUDIENCE must not be blank")
            elif not self.jwt_public_key and self.auth_provider_type != AuthProviderType.COGNITO:
                errors.append("AUTH_PROVIDER_AUDIENCE requires JWT_PUBLIC_KEY or AUTH_PROVIDER_TYPE=cognito")

    def _validate_keycloak_config(self, errors: list[str]) -> None:
        """Require a complete confidential client for Keycloak introspection."""
        if self.auth_provider_type != AuthProviderType.KEYCLOAK:
            return

        credentials_supplied = self.keycloak_client_id is not None or self.keycloak_client_secret is not None
        client_id_valid = bool(self.keycloak_client_id and self.keycloak_client_id.strip())
        client_secret_value = (
            self.keycloak_client_secret.get_secret_value() if self.keycloak_client_secret is not None else None
        )
        client_secret_valid = bool(client_secret_value and client_secret_value.strip())
        credentials_valid = client_id_valid and client_secret_valid
        if (not self.jwt_public_key or credentials_supplied) and not credentials_valid:
            errors.append("KEYCLOAK_CLIENT_ID and KEYCLOAK_CLIENT_SECRET are required together for introspection")
        if credentials_valid and self.auth_provider_url and not self.auth_provider_url.lower().startswith("https://"):
            errors.append("AUTH_PROVIDER_URL must use HTTPS when Keycloak client credentials are configured")

    def _validate_auth_config(self, errors: list[str], warnings: list[str]) -> None:
        """Validate authentication configuration."""
        if self.auth_provider_type == AUTH_PROVIDER_NONE:
            return

        if not self.auth_provider_url:
            errors.append(f"AUTH_PROVIDER_URL required when AUTH_PROVIDER_TYPE={self.auth_provider_type}")
        if not self.auth_provider_issuer:
            errors.append(f"AUTH_PROVIDER_ISSUER required when AUTH_PROVIDER_TYPE={self.auth_provider_type}")
        self._validate_auth_provider_audience(errors)
        self._validate_keycloak_config(errors)
        # JWT_PUBLIC_KEY is recommended but not required (JWKS fallback exists)
        if not self.jwt_public_key and self.auth_provider_type != AuthProviderType.COGNITO:
            warnings.append("JWT_PUBLIC_KEY not configured - will use remote validation (slower, more network calls)")

    # COPIER:PROFILE-INTEGRATION-END

    # COPIER:PROFILE-DEMO-BEGIN
    def _validate_gateway_trust_config(self, errors: list[str]) -> None:
        """Require all gateway trust settings when any one is configured."""
        values = gateway_trust_values(self)
        if any(value is not None for value in values) and not gateway_trust_configured(self):
            errors.append(
                "OATHKEEPER_JWKS_URL, OATHKEEPER_ISSUER, and OATHKEEPER_AUDIENCE must be configured together"
            )

    # COPIER:PROFILE-ORY-BEGIN
    def _validate_gateway_policy_config(self, errors: list[str]) -> None:
        """Validate Kratos authority and the independent HTTP caller secret."""
        has_url = self.kratos_admin_url is not None
        has_token = self.gateway_policy_token is not None
        if has_token and not has_url:
            errors.append("GATEWAY_POLICY_TOKEN requires KRATOS_ADMIN_URL")
        if has_url and not has_token and not gateway_trust_configured(self):
            errors.append("KRATOS_ADMIN_URL requires GATEWAY_POLICY_TOKEN or complete gateway trust settings")
        if self.kratos_admin_url is not None:
            origin = self.kratos_admin_url
            try:
                parsed = urlsplit(origin)
                port = parsed.port
            except ValueError:
                parsed = None
                port = None
            invalid_origin = parsed is None
            if parsed is not None:
                invalid_origin = (
                    not origin
                    or any(
                        ord(character) <= MAX_CONTROL_CHARACTER_CODEPOINT
                        or ord(character) == DELETE_CHARACTER_CODEPOINT
                        for character in origin
                    )
                    or parsed.scheme not in KRATOS_ADMIN_URL_SCHEMES
                    or not parsed.netloc
                    or parsed.netloc.endswith(":")
                    or parsed.username is not None
                    or parsed.password is not None
                    or not parsed.hostname
                    or not _valid_kratos_hostname(parsed.hostname)
                    or parsed.path not in {"", "/"}
                    or parsed.query != ""
                    or parsed.fragment != ""
                    or "?" in origin
                    or "#" in origin
                    or (port is not None and not 1 <= port <= MAX_KRATOS_URL_PORT)
                )
            if invalid_origin:
                errors.append("KRATOS_ADMIN_URL must be a private HTTP(S) origin without embedded credentials")
        if self.gateway_policy_token is not None:
            token = self.gateway_policy_token
            normalized = token.strip().lower()
            if (
                not token.strip()
                or len(token) < MIN_GATEWAY_POLICY_TOKEN_LENGTH
                or normalized in WEAK_GATEWAY_POLICY_TOKENS
                or len(set(token)) < MIN_GATEWAY_POLICY_TOKEN_DISTINCT_CHARACTERS
            ):
                errors.append("GATEWAY_POLICY_TOKEN must contain at least 32 non-placeholder characters")

    def _validate_kratos_registration_token(self, errors: list[str]) -> None:
        """Validate the independent secret used by Kratos's registration hook."""
        configured_token = self.kratos_registration_token
        if configured_token is None:
            return

        token = configured_token.get_secret_value()
        if (
            len(token) < MIN_KRATOS_REGISTRATION_TOKEN_LENGTH
            or len(set(token)) < MIN_KRATOS_REGISTRATION_TOKEN_DISTINCT_CHARACTERS
            or not token.isascii()
            or any(not (character.isalnum() or character in "._~-") for character in token)
            or token in {KRATOS_REGISTRATION_CREDENTIAL_PLACEHOLDER, self.gateway_policy_token}
        ):
            errors.append("KRATOS_REGISTRATION_TOKEN is invalid")

    # COPIER:PROFILE-ORY-END

    # COPIER:PROFILE-DEMO-END

    # COPIER:PROFILE-DEMO-BEGIN
    def _validate_storage_config(self, errors: list[str]) -> None:
        """Validate storage provider configuration."""
        if self.storage_provider == StorageProvider.AZURE:
            if not self.storage_azure_container:
                errors.append("STORAGE_AZURE_CONTAINER required for Azure storage")
            if not self.storage_azure_connection_string:
                errors.append("STORAGE_AZURE_CONNECTION_STRING required for Azure storage")
        elif self.storage_provider == StorageProvider.AWS_S3:
            if not self.storage_aws_bucket:
                errors.append("STORAGE_AWS_BUCKET required for S3 storage")
            if not self.storage_aws_region:
                errors.append("STORAGE_AWS_REGION required for S3 storage")
        elif self.storage_provider == StorageProvider.GCS:
            if not self.storage_gcs_bucket:
                errors.append("STORAGE_GCS_BUCKET required for GCS storage")
            if not self.storage_gcs_project_id:
                errors.append("STORAGE_GCS_PROJECT_ID required for GCS storage")

    # COPIER:PROFILE-DEMO-END

    def _validate_production_config(self, warnings: list[str]) -> None:
        """Validate production environment configuration."""
        if self.environment != "production":
            return

        cors_str = str(self.cors_allowed_origins)
        if "*" in self.cors_allowed_origins or "http://localhost" in cors_str:
            warnings.append("CORS_ALLOWED_ORIGINS contains localhost or wildcard in production")
        if self.sqlalchemy_echo:
            warnings.append("SQLALCHEMY_ECHO=true in production (verbose SQL logging)")

    def _validate_otel_config(self, warnings: list[str]) -> None:
        """Validate OpenTelemetry tracing configuration."""
        if self.otel_enabled and not self.otel_exporter_endpoint:
            warnings.append(
                "OTEL_ENABLED=true but OTEL_EXPORTER_OTLP_ENDPOINT not set - spans are recorded but not exported"
            )

    def validate_config(self) -> list[str]:
        """Validate configuration for production readiness.

        Checks all required settings are configured correctly based on
        the current deployment configuration. Returns a list of warnings
        or raises ValueError for critical misconfigurations.

        This should be called during application startup to fail fast
        on misconfiguration.

        Returns:
            List of warning messages for non-critical issues

        Raises:
            ConfigurationError: If critical configuration is missing or invalid

        Example:

        .. code-block:: python

            warnings = settings.validate_config()
            for warning in warnings:
                logger.warning("config_warning", extra={"detail": warning})
        """
        errors: list[str] = []
        warnings: list[str] = []

        # Database URL is always required
        if not self.database_url:
            errors.append("DATABASE_URL is required")

        # COPIER:PROFILE-DEMO-BEGIN
        self._validate_gateway_trust_config(errors)
        # COPIER:PROFILE-ORY-BEGIN
        self._validate_gateway_policy_config(errors)
        self._validate_kratos_registration_token(errors)
        # COPIER:PROFILE-ORY-END
        # COPIER:PROFILE-DEMO-END
        # COPIER:PROFILE-INTEGRATION-BEGIN
        self._validate_auth_config(errors, warnings)
        # COPIER:PROFILE-INTEGRATION-END
        # COPIER:PROFILE-DEMO-BEGIN
        self._validate_storage_config(errors)
        # COPIER:PROFILE-DEMO-END
        self._validate_production_config(warnings)
        self._validate_otel_config(warnings)

        if errors:
            error_summary = "; ".join(errors)
            error_msg = f"Configuration errors: {error_summary}"
            raise ConfigurationError(error_msg)

        return warnings


settings = Settings()


# COPIER:PROFILE-DEMO-BEGIN
def gateway_trust_values(configuration: Settings | None = None) -> tuple[str | None, str | None, str | None]:
    """Return gateway trust settings without consulting provider settings."""
    selected = configuration if configuration is not None else settings
    return (selected.oathkeeper_jwks_url, selected.oathkeeper_issuer, selected.oathkeeper_audience)


def gateway_trust_configured(configuration: Settings | None = None) -> bool:
    """Whether every setting needed to trust gateway-issued JWTs is present."""
    return all(isinstance(value, str) and bool(value.strip()) for value in gateway_trust_values(configuration))


# COPIER:PROFILE-DEMO-END


def injected_settings(request: Request, explicit: Settings | None) -> Settings | None:
    """Return the configuration injected into a middleware or its application.

    A middleware's own configuration wins over ``app.state.settings``. Returns
    None when neither holds a ``Settings``, so a standalone application keeps
    using its module default.
    """
    if explicit is not None:
        return explicit
    try:
        application = request.app
    except KeyError:  # Middleware composed around a bare ASGI app has none in scope.
        return None
    state = getattr(application, "state", None)
    candidate = getattr(state, "settings", None)
    return candidate if isinstance(candidate, Settings) else None
