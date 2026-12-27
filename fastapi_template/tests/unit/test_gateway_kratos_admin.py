"""Every unusable Kratos answer is an unavailable authority, never an allow."""

from __future__ import annotations

import contextlib
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable
from uuid import UUID

import httpx
import pytest

from fastapi_template import gateway_operator
from fastapi_template.core.config import Settings
from fastapi_template.services import kratos_admin
from fastapi_template.services.gateway_provisioning import GatewayOperationRejectedError
from fastapi_template.services.kratos_admin import KratosAuthorityUnavailableError

IDENTITY = UUID("1e3e4567-e89b-42d3-a456-426614174000")
EMAIL = "person@example.com"
CONFIGURATION = Settings.model_construct(kratos_admin_url="http://kratos.test/", gateway_policy_token="x" * 40)

AdminCall = Callable[[], Awaitable[object]]


def _respond(monkeypatch: pytest.MonkeyPatch, response: httpx.Response) -> list[httpx.Request]:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return response

    @contextlib.asynccontextmanager
    async def client(timeout: float) -> AsyncGenerator[httpx.AsyncClient]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle), timeout=timeout) as selected:
            yield selected

    monkeypatch.setattr(kratos_admin, "http_client", client)
    return seen


def _identity(**overrides: object) -> dict[str, object]:
    return {
        "id": str(IDENTITY),
        "state": "active",
        "traits": {"email": EMAIL},
        "verifiable_addresses": [{"via": "email", "value": EMAIL, "verified": True}],
        "credentials": {"password": {"identifiers": [EMAIL], "config": {"hashed_password": "h"}}},
    } | overrides


CALLS: dict[str, AdminCall] = {
    "evidence": lambda: kratos_admin.get_identity_evidence(CONFIGURATION, IDENTITY, EMAIL),
    "create": lambda: kratos_admin.create_identity(CONFIGURATION, EMAIL),
    "recovery": lambda: kratos_admin.issue_recovery_code(CONFIGURATION, IDENTITY),
    "state": lambda: kratos_admin.set_identity_state(CONFIGURATION, IDENTITY, "inactive"),
    "sessions": lambda: kratos_admin.revoke_identity_sessions(CONFIGURATION, IDENTITY),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("call", CALLS.values(), ids=CALLS.keys())
async def test_http_failure_is_unavailable(monkeypatch: pytest.MonkeyPatch, call: AdminCall) -> None:
    _respond(monkeypatch, httpx.Response(500))
    with pytest.raises(KratosAuthorityUnavailableError):
        await call()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "payload"),
    [
        ("evidence", []),
        ("evidence", _identity(id="not-a-uuid")),
        ("evidence", _identity(id=None)),
        ("evidence", _identity(traits={"email": "other@example.com"})),
        ("evidence", _identity(traits=None)),
        ("create", []),
        ("create", {"id": "not-a-uuid"}),
        ("recovery", []),
        ("recovery", {"recovery_code": ""}),
    ],
)
async def test_malformed_answer_is_unavailable(monkeypatch: pytest.MonkeyPatch, name: str, payload: object) -> None:
    _respond(monkeypatch, httpx.Response(200, json=payload))
    with pytest.raises(KratosAuthorityUnavailableError):
        await CALLS[name]()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "credentials",
    [
        None,
        {"password": None},
        {"password": {"identifiers": [EMAIL]}},
        {"password": {"identifiers": [EMAIL], "config": {}}},
        {"password": {"identifiers": [EMAIL], "config": {"hashed_password": ""}}},
    ],
)
async def test_password_identifiers_alone_are_not_a_password(
    monkeypatch: pytest.MonkeyPatch, credentials: object
) -> None:
    seen = _respond(monkeypatch, httpx.Response(200, json=_identity(credentials=credentials)))

    evidence = await kratos_admin.get_identity_evidence(CONFIGURATION, IDENTITY, EMAIL)

    assert not evidence.password_enrolled
    assert seen[0].url.params["include_credential"] == "password"


@pytest.mark.asyncio
async def test_state_change_is_sent_as_json_patch(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _respond(monkeypatch, httpx.Response(200, json=_identity()))

    await kratos_admin.set_identity_state(CONFIGURATION, IDENTITY, "inactive")

    assert seen[0].content == b'[{"op":"replace","path":"/state","value":"inactive"}]'
    assert str(seen[0].url) == f"http://kratos.test/admin/identities/{IDENTITY}"


@pytest.mark.asyncio
async def test_unsupported_state_and_missing_authority_are_refused() -> None:
    with pytest.raises(ValueError, match="unsupported Kratos identity state"):
        await kratos_admin.set_identity_state(CONFIGURATION, IDENTITY, "deleted")
    with pytest.raises(KratosAuthorityUnavailableError, match="not configured"):
        await kratos_admin.create_identity(Settings.model_construct(kratos_admin_url=None), EMAIL)


@pytest.mark.parametrize(
    ("outcome", "code", "output"),
    [
        ({"status": "enrolled"}, 0, '{"status": "enrolled"}'),
        (GatewayOperationRejectedError("no such subject"), 1, "no such subject"),
        (RuntimeError("password=hunter2"), 1, "gateway operator operation failed"),
    ],
)
def test_cli_reports_results_without_leaking_unexpected_errors(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    outcome: object,
    code: int,
    output: str,
) -> None:
    async def run(_args: object) -> object:
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(gateway_operator, "_run", run)
    monkeypatch.setattr(sys, "argv", ["gateway_operator", "enroll", "api"])

    assert gateway_operator.main() == code
    captured = capsys.readouterr()
    assert (captured.out + captured.err).strip() == output
