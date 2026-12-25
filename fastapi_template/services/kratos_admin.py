"""Bounded access to the private Kratos administrative API."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from uuid import UUID

import httpx

from fastapi_template.core.config import Settings
from fastapi_template.core.http_client import http_client

KRATOS_HTTP_TIMEOUT_SECONDS = 3.0
RECOVERY_CODE_LIFETIME = timedelta(hours=1)
# Every identity request URL and the log filter below are built from this.
IDENTITIES_PATH = "/admin/identities"
# The identity trait and courier channel are both named for the address.
EMAIL_KEY = "email"
# Keys that several Kratos requests and responses share.
ID_KEY = "id"
TRAITS_KEY = "traits"
VALUE_KEY = "value"
# The credential that proves enrollment, and the login method that goes by its name.
LOGIN_CREDENTIAL = "password"
CODE_CREDENTIAL = "code"
MALFORMED_CREATION_MESSAGE = "Kratos identity creation response is malformed"


class KratosIdentityState(StrEnum):
    """Account states of a Kratos identity."""

    ACTIVE = "active"
    INACTIVE = "inactive"


def _omit_identity_urls(record: logging.LogRecord) -> bool:
    """Drop httpx request lines for identity URLs, which carry the external subject ID."""
    return IDENTITIES_PATH not in record.getMessage()


logging.getLogger("httpx").addFilter(_omit_identity_urls)


class KratosAuthorityUnavailableError(RuntimeError):
    """Kratos did not provide usable authoritative evidence."""


class KratosIdentityEmailMismatchError(KratosAuthorityUnavailableError):
    """Kratos answered, and the identity no longer holds the invited address."""


class KratosIdentityNotFoundError(KratosAuthorityUnavailableError):
    """Kratos answered that no identity has the requested ID."""


KratosAuthorityUnavailable = KratosAuthorityUnavailableError


@dataclass(frozen=True)
class KratosIdentityEvidence:
    """Minimal account evidence required by gateway policy."""

    identity_id: UUID
    active: bool
    email: str
    email_verified: bool
    password_enrolled: bool
    credential_types: frozenset[str] = frozenset()


def _admin_url(configuration: Settings, path: str) -> str:
    base = configuration.kratos_admin_url
    if not base:
        msg = "Kratos admin authority is not configured"
        raise KratosAuthorityUnavailableError(msg)
    return f"{base.rstrip('/')}{path}"


def _identity_evidence(payload: object, expected_id: UUID, expected_email: str | None) -> KratosIdentityEvidence:
    if not isinstance(payload, dict):
        msg = "Kratos identity response is malformed"
        raise KratosAuthorityUnavailableError(msg)
    raw_id = payload.get(ID_KEY)
    try:
        identity_id = UUID(raw_id) if isinstance(raw_id, str) else None
    except ValueError:
        identity_id = None
    if identity_id != expected_id:
        msg = "Kratos identity response did not match the requested identity"
        raise KratosAuthorityUnavailableError(msg)
    state = payload.get("state")
    traits = payload.get(TRAITS_KEY)
    raw_email = traits.get(EMAIL_KEY) if isinstance(traits, dict) else None
    if not isinstance(raw_email, str) or not raw_email.strip():
        msg = "Kratos identity has no email address"
        raise KratosAuthorityUnavailableError(msg)
    email_key = raw_email.strip().casefold()
    if expected_email is not None and email_key != expected_email.strip().casefold():
        msg = "Kratos identity email did not match the invited address"
        raise KratosIdentityEmailMismatchError(msg)
    addresses = payload.get("verifiable_addresses")
    verified = isinstance(addresses, list) and any(
        isinstance(address, dict)
        and address.get("via") == EMAIL_KEY
        and address.get("verified") is True
        and isinstance(address.get(VALUE_KEY), str)
        and address[VALUE_KEY].strip().casefold() == email_key
        for address in addresses
    )
    credentials = payload.get("credentials")
    password = credentials.get(LOGIN_CREDENTIAL) if isinstance(credentials, dict) else None
    # Identifiers exist on passwordless identities too, because the schema derives them
    # from the email trait. Only a stored hash proves that a password was set.
    password_config = password.get("config") if isinstance(password, dict) else None
    hashed_password = password_config.get("hashed_password") if isinstance(password_config, dict) else None
    password_enrolled = isinstance(hashed_password, str) and bool(hashed_password)
    return KratosIdentityEvidence(
        identity_id=expected_id,
        active=state == KratosIdentityState.ACTIVE,
        email=raw_email,
        email_verified=verified,
        password_enrolled=password_enrolled,
        credential_types=frozenset(credentials) if isinstance(credentials, dict) else frozenset(),
    )


async def get_identity_evidence(
    configuration: Settings,
    identity_id: UUID,
    expected_email: str | None,
) -> KratosIdentityEvidence:
    """Fetch one identity by ID; match its email when an expected address is given.

    ``expected_email=None`` is for operator operations that name the identity
    itself or only restrict it. Admission checks must always pass the invited address.
    """
    try:
        async with http_client(timeout=KRATOS_HTTP_TIMEOUT_SECONDS) as client:
            response = await client.get(
                _admin_url(configuration, f"{IDENTITIES_PATH}/{identity_id}"),
                params={"include_credential": LOGIN_CREDENTIAL},
            )
            if response.status_code == httpx.codes.NOT_FOUND:
                msg = "Kratos identity was not found"
                raise KratosIdentityNotFoundError(msg)
            response.raise_for_status()
            payload: object = response.json()
    except (httpx.HTTPError, ValueError) as error:
        msg = "Kratos identity lookup failed"
        raise KratosAuthorityUnavailableError(msg) from error
    return _identity_evidence(payload, identity_id, expected_email)


async def create_identity(configuration: Settings, email: str) -> UUID:
    """Create a passwordless Kratos identity for a private invitation."""
    try:
        async with http_client(timeout=KRATOS_HTTP_TIMEOUT_SECONDS) as client:
            response = await client.post(
                _admin_url(configuration, IDENTITIES_PATH),
                json={"schema_id": "default", TRAITS_KEY: {EMAIL_KEY: email}},
            )
            response.raise_for_status()
            payload = response.json()
    except (httpx.HTTPError, ValueError) as error:
        msg = "Kratos identity creation failed"
        raise KratosAuthorityUnavailableError(msg) from error
    if not isinstance(payload, dict) or not isinstance(payload.get(ID_KEY), str):
        msg = MALFORMED_CREATION_MESSAGE
        raise KratosAuthorityUnavailableError(msg)
    try:
        return UUID(payload[ID_KEY])
    except ValueError as error:
        msg = MALFORMED_CREATION_MESSAGE
        raise KratosAuthorityUnavailableError(msg) from error


async def issue_recovery_code(configuration: Settings, identity_id: UUID) -> dict[str, str]:
    """Issue one explicitly expiring code; caller delivers returned secrets once."""
    try:
        async with http_client(timeout=KRATOS_HTTP_TIMEOUT_SECONDS) as client:
            response = await client.post(
                _admin_url(configuration, "/admin/recovery/code"),
                json={
                    "identity_id": str(identity_id),
                    "expires_in": f"{RECOVERY_CODE_LIFETIME // timedelta(seconds=1)}s",
                },
            )
            response.raise_for_status()
            payload: object = response.json()
    except (httpx.HTTPError, ValueError) as error:
        msg = "Kratos recovery code issuance failed"
        raise KratosAuthorityUnavailableError(msg) from error
    if not isinstance(payload, dict):
        msg = "Kratos recovery response is malformed"
        raise KratosAuthorityUnavailableError(msg)
    result: dict[str, str] = {}
    for key in ("recovery_code", "recovery_link"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            result[key] = value
    if not result:
        msg = "Kratos recovery response contained no deliverable credential"
        raise KratosAuthorityUnavailableError(msg)
    return result


async def set_identity_state(configuration: Settings, identity_id: UUID, state: str) -> None:
    """Set an identity state through Kratos' private admin API."""
    if state not in set(KratosIdentityState):
        msg = "unsupported Kratos identity state"
        raise ValueError(msg)
    try:
        async with http_client(timeout=KRATOS_HTTP_TIMEOUT_SECONDS) as client:
            response = await client.patch(
                _admin_url(configuration, f"{IDENTITIES_PATH}/{identity_id}"),
                json=[{"op": "replace", "path": "/state", VALUE_KEY: state}],
            )
            response.raise_for_status()
    except httpx.HTTPError as error:
        msg = "Kratos identity state update failed"
        raise KratosAuthorityUnavailableError(msg) from error


async def delete_identity(configuration: Settings, identity_id: UUID) -> None:
    """Delete one identity. Callers must first prove it was never enrolled."""
    try:
        async with http_client(timeout=KRATOS_HTTP_TIMEOUT_SECONDS) as client:
            response = await client.delete(_admin_url(configuration, f"{IDENTITIES_PATH}/{identity_id}"))
            response.raise_for_status()
    except httpx.HTTPError as error:
        msg = "Kratos identity deletion failed"
        raise KratosAuthorityUnavailableError(msg) from error


async def revoke_identity_sessions(configuration: Settings, identity_id: UUID) -> None:
    """Invalidate all sessions for an identity using the pinned admin endpoint."""
    try:
        async with http_client(timeout=KRATOS_HTTP_TIMEOUT_SECONDS) as client:
            response = await client.delete(_admin_url(configuration, f"{IDENTITIES_PATH}/{identity_id}/sessions"))
            # Kratos answers 404 when there is no session row to delete, which is the
            # state revocation is after. Callers prove the identity exists first.
            if response.status_code != httpx.codes.NOT_FOUND:
                response.raise_for_status()
    except httpx.HTTPError as error:
        msg = "Kratos session revocation failed"
        raise KratosAuthorityUnavailableError(msg) from error
