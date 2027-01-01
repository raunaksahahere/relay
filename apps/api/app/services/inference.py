"""Client for the Rust gateway's private endpoint.

With RELAY_GATEWAY_ENGINE=rust, every inference the dashboard starts (Playground, Failover
Lab, routing preview) runs in the Rust gateway. This module only vouches for who is asking.
A request is sent once: nothing here retries it or falls back to the Python engine.
"""

import hashlib
import json
import time
from collections.abc import AsyncGenerator
from typing import Any, Literal
from uuid import UUID, uuid4

import httpx
import jwt

from app.core.config import Settings
from app.core.errors import RelayError, unavailable

Operation = Literal["playground", "lab", "preview"]
Endpoint = Literal["chat", "responses"]

_FORWARDED = ("x-relay-", "x-ratelimit-")
_FORWARDED_EXACT = {"content-type", "retry-after"}


def _down() -> RelayError:
    return unavailable("gateway_unavailable", "The inference gateway is not reachable")


class InferenceClient:
    def __init__(self, settings: Settings) -> None:
        self._key = settings.internal_key
        self._http = httpx.AsyncClient(
            base_url=settings.gateway_internal_url,
            # The gateway enforces deadlines. This only bounds waiting for one that has died.
            timeout=httpx.Timeout(settings.max_deadline_ms / 1000 + 15, connect=5, pool=5),
            limits=httpx.Limits(max_connections=500, max_keepalive_connections=50),
            trust_env=False,
        )

    async def close(self) -> None:
        await self._http.aclose()

    async def ready(self) -> bool:
        """Whether the gateway answers its readiness check, asked over the private address."""
        try:
            return (await self._http.get("/health/ready", timeout=2)).status_code == 200
        except httpx.HTTPError:
            return False

    def _token(self, op: Operation, team_id: UUID, user_id: UUID, body: bytes) -> str:
        now = int(time.time())
        claims = {
            "iss": "relay-api",
            "aud": "relay-gateway",
            "iat": now,
            "exp": now + 30,
            "jti": uuid4().hex,
            "sub": str(user_id),
            "team": str(team_id),
            "op": op,
            "body": hashlib.sha256(body).hexdigest(),
        }
        return jwt.encode(claims, self._key, algorithm="HS256")

    async def _post(
        self,
        path: str,
        op: Operation,
        team_id: UUID,
        user_id: UUID,
        body: bytes,
        session: str | None = None,
    ) -> httpx.Response:
        # Built from scratch: nothing the browser sent, identity headers least of all, is passed on.
        request = self._http.build_request(
            "POST",
            path,
            content=body,
            headers={
                "authorization": f"Bearer {self._token(op, team_id, user_id, body)}",
                "content-type": "application/json",
                **({"x-relay-session-id": session} if session and session.isascii() else {}),
            },
        )
        try:
            response = await self._http.send(request, stream=True)
        except httpx.TransportError as exc:
            raise _down() from exc
        if response.status_code == 401:
            # The two services disagree about the shared key. Passing the 401 on would tell the
            # browser that its session had ended.
            await response.aclose()
            raise RelayError(
                502, "gateway_misconfigured", "The inference gateway refused the dashboard's token",
                type_="server_error",
            )  # fmt: skip
        return response

    async def generate(
        self, endpoint: Endpoint, op: Literal["playground", "lab"], team_id: UUID, user_id: UUID,
        body: bytes, session: str | None = None,
    ) -> httpx.Response:  # fmt: skip
        """An open response. Closing it, or cancelling this call, stops the provider call."""
        return await self._post(f"/internal/v1/{endpoint}", op, team_id, user_id, body, session)

    async def ask(
        self,
        what: Literal[
            "routing/preview",
            "routing/replay",
            "prompts/preview",
            "prompts/split",
            "guardrails/try",
        ],
        team_id: UUID,
        user_id: UUID,
        question: dict[str, Any],
    ) -> Any:
        """Something the gateway works out without sending anything to a provider."""
        body = json.dumps(question).encode()
        response = await self._post(f"/internal/v1/{what}", "preview", team_id, user_id, body)
        content = await read(response)
        if response.status_code != 200:
            raise error_of(response, content)
        return json.loads(content)


async def read(response: httpx.Response) -> bytes:
    try:
        return await response.aread()
    except httpx.TransportError as exc:
        raise _down() from exc
    finally:
        await response.aclose()


async def relay(response: httpx.Response, endpoint: Endpoint) -> AsyncGenerator[bytes]:
    """The gateway's stream as it arrives. Ends with an explicit error if the gateway dies."""
    try:
        async for chunk in response.aiter_raw():
            yield chunk
    except httpx.TransportError:
        error = RelayError(
            502, "stream_interrupted", "The connection to the gateway was lost",
            type_="server_error",
        )  # fmt: skip
        body = error.body(response.headers.get("x-relay-request-id"))
        if endpoint == "responses":
            event = {"type": "error", "param": None, "code": error.code, "message": error.message}
            yield f"\n\nevent: error\ndata: {json.dumps(event)}\n\n".encode()
        else:
            yield f"\n\ndata: {json.dumps(body)}\n\n".encode()
    finally:
        await response.aclose()


def forwarded_headers(response: httpx.Response) -> dict[str, str]:
    return {
        name: value
        for name, value in response.headers.items()
        if name in _FORWARDED_EXACT or name.startswith(_FORWARDED)
    }


def error_of(response: httpx.Response, content: bytes) -> RelayError:
    try:
        error = json.loads(content)["error"]
        return RelayError(
            response.status_code,
            error["code"],
            error["message"],
            type_=error["type"],
            param=error.get("param"),
            headers=forwarded_headers(response),
            details=error.get("details"),
        )
    except (ValueError, KeyError, TypeError):
        return RelayError(502, "gateway_error", "Unexpected answer from the inference gateway")
