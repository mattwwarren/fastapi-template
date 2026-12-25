"""Test-only Oathkeeper stand-in for generated HTTP and Socket.IO requests.

The driver serves a loopback JWKS and forwards opaque-cookie sessions to the
generated API with the same signed gateway JWT on HTTP and WebSocket traffic.
It never writes credentials to stdout or logs.
"""

import argparse
import asyncio
import json
import os
import signal
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import UUID

import jwt
import jwt.algorithms
from aiohttp import ClientError, ClientSession, ClientTimeout, ClientWebSocketResponse, WSMsgType, web
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from uvicorn import Config, Server

from fastapi_template.core.auth import AuthMiddleware, CurrentUserDep
from fastapi_template.core.config import Settings
from fastapi_template.main import create_app
from fastapi_template.models.membership import Membership, MembershipRole
from fastapi_template.models.organization import Organization
from fastapi_template.models.user import User

KRATOS_USER_A = UUID("e212f2da-2d8c-49c5-a856-0e008fed94c1")
KRATOS_USER_B = UUID("801a623b-9ea8-42df-8062-dd5f850d7941")
APP_USER_A = UUID("df3dd703-59a7-4b44-9e59-53f22a9e39f3")
APP_USER_B = UUID("b0ca8732-87d7-4253-bf06-128b920572e4")
ORG_A = UUID("1472a612-3626-4a42-ae0d-0b9b25bcb97f")
ORG_B = UUID("f11800bf-4482-43c5-b365-122f54d47fd8")
ISSUER = os.environ["OATHKEEPER_ISSUER"]
AUDIENCE = os.environ["OATHKEEPER_AUDIENCE"]
KEY_ID = "stack-contract-gateway-key"
SESSION_COOKIE = "stack_session"
HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "content-length",
        "expect",
        "host",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "sec-websocket-extensions",
        "sec-websocket-key",
        "sec-websocket-protocol",
        "sec-websocket-version",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)


@dataclass(frozen=True)
class GatewayCredential:
    token: str
    user_id: UUID | None = None
    email: str | None = None


def _issue_token(
    private_key: rsa.RSAPrivateKey,
    *,
    subject: UUID,
    email: str,
    organization_id: UUID,
    expired: bool = False,
) -> str:
    now = datetime.now(UTC)
    expiration = now - timedelta(seconds=30) if expired else now + timedelta(minutes=5)
    claims: dict[str, str | int] = {
        "sub": str(subject),
        "email": email,
        "iss": ISSUER,
        "aud": AUDIENCE,
        "iat": int((now - timedelta(minutes=1)).timestamp()),
        "exp": int(expiration.timestamp()),
        "org_id": str(organization_id),
    }
    return jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": KEY_ID})


def _build_gateway_credentials() -> tuple[dict[str, object], dict[str, GatewayCredential]]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key: object = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
    assert isinstance(public_key, dict), "Generated public JWKS key is not an object"
    public_jwk = cast(dict[str, object], public_key)
    public_jwk.update({"kid": KEY_ID, "alg": "RS256", "use": "sig"})
    jwks: dict[str, object] = {"keys": [public_jwk]}

    token_a = _issue_token(
        private_key,
        subject=KRATOS_USER_A,
        email="stack-user-a@example.com",
        organization_id=ORG_A,
    )
    token_b = _issue_token(
        private_key,
        subject=KRATOS_USER_B,
        email="stack-user-b@example.com",
        organization_id=ORG_B,
    )
    mismatched_claim_token = _issue_token(
        private_key,
        subject=KRATOS_USER_A,
        email="stack-user-a@example.com",
        organization_id=ORG_B,
    )
    invalid_claims: dict[str, str | int] = {
        "sub": str(KRATOS_USER_A),
        "email": "stack-user-a@example.com",
        "iss": ISSUER,
        "aud": AUDIENCE,
        "iat": int(datetime.now(UTC).timestamp()),
        "exp": int((datetime.now(UTC) + timedelta(minutes=5)).timestamp()),
        "org_id": str(ORG_A),
    }
    invalid_token = jwt.encode(invalid_claims, other_key, algorithm="RS256", headers={"kid": KEY_ID})
    expired_token = _issue_token(
        private_key,
        subject=KRATOS_USER_A,
        email="stack-user-a@example.com",
        organization_id=ORG_A,
        expired=True,
    )
    sessions = {
        "session-a": GatewayCredential(token_a, KRATOS_USER_A, "stack-user-a@example.com"),
        "session-b": GatewayCredential(token_b, KRATOS_USER_B, "stack-user-b@example.com"),
        "session-mismatch": GatewayCredential(
            mismatched_claim_token,
            KRATOS_USER_A,
            "stack-user-a@example.com",
        ),
        "session-invalid": GatewayCredential(invalid_token),
        "session-expired": GatewayCredential(expired_token),
    }
    return jwks, sessions


async def _seed_database(database_url: str) -> None:
    engine = create_async_engine(database_url)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with session_factory() as session:
            session.add_all(
                [
                    Organization(id=ORG_A, name="Stack Organization A"),
                    Organization(id=ORG_B, name="Stack Organization B"),
                    User(
                        id=APP_USER_A,
                        name="Stack User A",
                        email="stack-user-a@example.com",
                        kratos_identity_id=KRATOS_USER_A,
                    ),
                    User(
                        id=APP_USER_B,
                        name="Stack User B",
                        email="stack-user-b@example.com",
                        kratos_identity_id=KRATOS_USER_B,
                    ),
                ]
            )
            # The models declare no relationships, so the unit of work cannot order
            # these inserts: the rows that memberships reference must exist first.
            await session.flush()
            session.add_all(
                [
                    Membership(user_id=APP_USER_A, organization_id=ORG_A, role=MembershipRole.MEMBER),
                    Membership(user_id=APP_USER_B, organization_id=ORG_B, role=MembershipRole.MEMBER),
                ]
            )
            await session.commit()
    finally:
        await engine.dispose()


def _create_api_app(settings: Settings) -> FastAPI:
    api_app = create_app(settings)
    probe_app = FastAPI()
    # AuthMiddleware on the mounted probe must use the parent lifespan's worker
    # session maker rather than creating an independent database context.
    probe_app.state = api_app.state
    probe_app.add_middleware(AuthMiddleware, configuration=settings)

    @probe_app.get("/principal", include_in_schema=False)
    async def principal(current_user: CurrentUserDep) -> dict[str, str | None]:
        return {
            "id": str(current_user.id),
            "subject": current_user.subject,
            "issuer": current_user.issuer,
            "email": current_user.email,
            "organization_id": (
                str(current_user.organization_id) if current_user.organization_id is not None else None
            ),
        }

    api_app.mount("/__stack", probe_app)
    return api_app


class GatewayProxy:
    """Forward browser requests to the generated API with test gateway identity."""

    def __init__(
        self,
        api_url: str,
        jwks: Mapping[str, object],
        sessions: Mapping[str, GatewayCredential],
    ) -> None:
        self.api_url = api_url.rstrip("/")
        self.jwks = dict(jwks)
        self.sessions = dict(sessions)
        self.client: ClientSession | None = None
        self.app = web.Application()
        self.app.router.add_get("/.well-known/jwks.json", self._jwks_response)
        self.app.router.add_get("/__stack/identity-headers", self._identity_headers_probe)
        self.app.router.add_route("*", "/{tail:.*}", self._proxy)

    async def start(self) -> None:
        self.client = ClientSession(timeout=ClientTimeout(total=60, connect=10), auto_decompress=False)

    async def close(self) -> None:
        if self.client is not None:
            await self.client.close()

    async def _jwks_response(self, request: web.Request) -> web.Response:
        del request
        return web.json_response(self.jwks)

    async def _identity_headers_probe(self, request: web.Request) -> web.Response:
        """Expose only sanitized identity headers to the stack contract test."""
        headers = self._upstream_headers(request, include_http_identity=True)
        normalized = {name.lower(): value for name, value in headers.items()}
        return web.json_response(
            {
                "x_user_id": normalized.get("x-user-id"),
                "x_email": normalized.get("x-email"),
            }
        )

    def _credential(self, request: web.Request) -> GatewayCredential | None:
        session = request.cookies.get(SESSION_COOKIE)
        return self.sessions.get(session) if session is not None else None

    def _upstream_headers(self, request: web.Request, *, include_http_identity: bool) -> dict[str, str]:
        headers = {
            name: value
            for name, value in request.headers.items()
            if name.lower() not in HOP_BY_HOP_HEADERS | {"authorization", "cookie", "x-user-id", "x-email"}
        }
        credential = self._credential(request)
        if credential is not None:
            headers["Authorization"] = f"Bearer {credential.token}"
            if include_http_identity and credential.user_id is not None and credential.email is not None:
                headers["X-User-ID"] = str(credential.user_id)
                headers["X-Email"] = credential.email
        return headers

    async def _proxy(self, request: web.Request) -> web.StreamResponse:
        if request.headers.get("Upgrade", "").lower() == "websocket":
            return await self._proxy_websocket(request)
        if self.client is None:
            return web.Response(status=503, text="test gateway is not ready")
        url = f"{self.api_url}{request.raw_path}"
        try:
            async with self.client.request(
                request.method,
                url,
                headers=self._upstream_headers(
                    request,
                    include_http_identity=request.path == "/users" or request.path.startswith("/users/"),
                ),
                data=await request.read(),
                allow_redirects=False,
            ) as upstream:
                response_headers = {
                    name: value for name, value in upstream.headers.items() if name.lower() not in HOP_BY_HOP_HEADERS
                }
                return web.Response(
                    status=upstream.status,
                    headers=response_headers,
                    body=await upstream.read(),
                )
        except ClientError, OSError:
            return web.Response(status=502, text="test gateway upstream request failed")

    async def _proxy_websocket(self, request: web.Request) -> web.StreamResponse:
        if self.client is None:
            return web.Response(status=503, text="test gateway is not ready")
        try:
            upstream = await self.client.ws_connect(
                f"{self.api_url}{request.raw_path}",
                headers=self._upstream_headers(request, include_http_identity=False),
                autoclose=False,
            )
        except ClientError, OSError:
            return web.Response(status=502, text="test gateway websocket upstream failed")

        downstream = web.WebSocketResponse(autoclose=False)
        await downstream.prepare(request)
        client_task = asyncio.create_task(self._relay_client(downstream, upstream))
        upstream_task = asyncio.create_task(self._relay_upstream(upstream, downstream))
        done, pending = await asyncio.wait(
            (client_task, upstream_task),
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        for task in done | pending:
            with suppress(asyncio.CancelledError):
                await task
        await downstream.close()
        await upstream.close()
        return downstream

    @staticmethod
    async def _relay_client(
        downstream: web.WebSocketResponse,
        upstream: ClientWebSocketResponse,
    ) -> None:
        async for message in downstream:
            if message.type is WSMsgType.TEXT:
                await upstream.send_str(cast(str, message.data))
            elif message.type is WSMsgType.BINARY:
                await upstream.send_bytes(cast(bytes, message.data))
            elif message.type in {WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR}:
                return

    @staticmethod
    async def _relay_upstream(
        upstream: ClientWebSocketResponse,
        downstream: web.WebSocketResponse,
    ) -> None:
        async for message in upstream:
            if message.type is WSMsgType.TEXT:
                await downstream.send_str(cast(str, message.data))
            elif message.type is WSMsgType.BINARY:
                await downstream.send_bytes(cast(bytes, message.data))
            elif message.type in {WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR}:
                return


async def _serve(api_port: int, gateway_port: int) -> None:
    settings = Settings()
    await _seed_database(settings.database_url)
    api_app = _create_api_app(settings)
    jwks, sessions = _build_gateway_credentials()
    gateway = GatewayProxy(f"http://127.0.0.1:{api_port}", jwks, sessions)
    await gateway.start()

    runner = web.AppRunner(gateway.app)
    await runner.setup()
    gateway_site = web.TCPSite(runner, "127.0.0.1", gateway_port)
    await gateway_site.start()

    api_server = Server(Config(api_app, host="127.0.0.1", port=api_port, log_level="critical", access_log=False))
    api_task = asyncio.create_task(api_server.serve())
    shutdown_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, shutdown_event.set)
    loop.add_signal_handler(signal.SIGINT, shutdown_event.set)
    try:
        for _ in range(240):
            if api_task.done():
                await api_task
                message = "Generated API stopped before startup completed"
                raise RuntimeError(message)
            if api_server.started:
                break
            await asyncio.sleep(0.25)
        else:
            message = "Generated API did not complete startup within 60 seconds"
            raise TimeoutError(message)
        print("STACK_GATEWAY_READY", flush=True)
        await shutdown_event.wait()
    finally:
        api_server.should_exit = True
        if not api_task.done():
            await api_task
        await runner.cleanup()
        await gateway.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api-port", type=int, default=8000)
    parser.add_argument("--gateway-port", type=int, default=8001)
    args = parser.parse_args()
    asyncio.run(_serve(args.api_port, args.gateway_port))


if __name__ == "__main__":
    main()
