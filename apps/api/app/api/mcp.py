"""A read-only MCP server: what an assistant may ask Relay about its team.

Off until a team turns it on, and it needs a key with the `read` scope. It offers tools only and
keeps no session, so every request stands alone. It speaks the revision of 2026-07-28 and the
handshake that older clients begin with. See docs/guides/mcp.md.
"""

import base64
import binascii
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response
from pydantic import Field, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dashboard import client
from app.api.dashboard.client import KeyAccess, Reader
from app.api.deps import ContainerDep, DbDep
from app.api.gateway import read_json
from app.core.container import Container
from app.core.errors import RelayError
from app.models import GatewayRequest, Team
from app.schemas.chat import Strict
from app.services.sessions import Range

router = APIRouter(tags=["mcp"])

CURRENT = "2026-07-28"
OLDER = ("2025-11-25", "2025-06-18", "2025-03-26")
_META = "io.modelcontextprotocol/"
_ABOUT = (
    "Reads spending, budgets, models and request records of one Relay team. Costs are in "
    "microdollars. Prompts and answers are never included."
)


class Nothing(Strict):
    pass


class Spend(Strict):
    range: Range = "24h"
    mine: Annotated[bool, Field(description="Only what the key in use spent")] = False


class Models(Strict):
    callable_only: Annotated[bool, Field(description="Leave out what this key cannot call")] = True


class Requests(Strict):
    limit: Annotated[int, Field(ge=1, le=50)] = 20
    failed_only: bool = False


class OneRequest(Strict):
    request_id: UUID


class OneSession(Strict):
    session_id: Annotated[str, Field(max_length=80)]


@dataclass(frozen=True, slots=True)
class Context:
    access: KeyAccess
    container: Container
    db: AsyncSession


async def _spend(c: Context, a: Spend) -> Any:
    return await client.usage(c.access, c.db, a.range, a.mine)


async def _budgets(c: Context, _: Nothing) -> Any:
    me = await client.me(c.access, c.container, c.db)
    for b in me["budgets"]:
        b["remaining_micro"] = max(0, b["limit_micro"] - b["spent_micro"] - b["reserved_micro"])
    return {"team": me["team"]["name"], "budgets": me["budgets"]}


async def _models(c: Context, a: Models) -> Any:
    found = await client.models(c.access, c.container)
    return {"models": [m for m in found if m["callable"] or not a.callable_only]}


async def _requests(c: Context, a: Requests) -> Any:
    r = GatewayRequest
    query = select(r).where(r.team_id == c.access.team_id, r.status != "in_progress")
    if a.failed_only:
        query = query.where(r.status.not_in(("success", "cancelled")))
    found = await c.db.scalars(query.order_by(r.created_at.desc(), r.id.desc()).limit(a.limit))
    return {"requests": [client.summary(r) for r in found]}


async def _request(c: Context, a: OneRequest) -> Any:
    return await client.request_status(a.request_id, c.access, c.container, c.db)


async def _session(c: Context, a: OneSession) -> Any:
    return await client.session(a.session_id, c.access, c.container, c.db)


@dataclass(frozen=True, slots=True)
class Tool:
    title: str
    description: str
    arguments: type[Strict]
    run: Callable[[Context, Any], Awaitable[Any]]


TOOLS = {
    "get_spend": Tool("Spending", "Requests, tokens and cost by model for a period, from the "
                      "ledger.", Spend, _spend),
    "get_budgets": Tool("Budgets", "Budgets that apply to this key, with what is left of each.",
                        Nothing, _budgets),
    "list_models": Tool("Models", "Models and aliases of the team with prices and context window.",
                        Models, _models),
    "list_requests": Tool("Recent requests", "The latest requests without their content.",
                          Requests, _requests),
    "get_request": Tool("One request", "How one request was routed, tried and charged.",
                        OneRequest, _request),
    "get_session": Tool("One session", "The requests of one session in order, with every change "
                        "of model.", OneSession, _session),
}  # fmt: skip


def _listed() -> list[dict[str, Any]]:
    hints = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True,
             "openWorldHint": False}  # fmt: skip
    return [
        {
            "name": name, "title": t.title, "description": t.description,
            "inputSchema": t.arguments.model_json_schema(), "annotations": hints,
        }
        for name, t in TOOLS.items()
    ]  # fmt: skip


class Refused(Exception):
    def __init__(self, code: int, message: str, status: int = 200, data: Any = None) -> None:
        self.status = status
        self.error = {"code": code, "message": message} | ({"data": data} if data else {})


def _decoded(value: str) -> str:
    """Names that do not fit into a header arrive as =?base64?…?=."""
    if value.startswith("=?base64?") and value.endswith("?="):
        try:
            return base64.b64decode(value[9:-2], validate=True).decode()
        except (binascii.Error, UnicodeDecodeError):
            return ""
    return value


def _is_current(request: Request, method: str, params: dict[str, Any]) -> bool:
    """Whether the call follows the current revision. Checks what that one demands."""
    meta = params.get("_meta")
    named = meta.get(f"{_META}protocolVersion") if isinstance(meta, dict) else None
    header = request.headers.get("mcp-protocol-version")
    if method == "initialize" or (named is None and header in (None, *OLDER)):
        return False
    if header != named:
        raise Refused(-32020, "MCP-Protocol-Version does not match the request", 400)
    if named != CURRENT:
        data = {"supported": [CURRENT, *OLDER], "requested": named}
        raise Refused(-32022, "Unsupported protocol version", 400, data)
    if request.headers.get("mcp-method") != method:
        raise Refused(-32020, "Mcp-Method does not match the request", 400)
    if method == "tools/call" and _decoded(request.headers.get("mcp-name", "")) != params.get(
        "name"
    ):
        raise Refused(-32020, "Mcp-Name does not match the request", 400)
    return True


async def _call(context: Context, params: dict[str, Any]) -> dict[str, Any]:
    tool = TOOLS.get(str(params.get("name")))
    if tool is None:
        raise Refused(-32602, "Unknown tool")
    try:
        found = await tool.run(
            context, tool.arguments.model_validate(params.get("arguments") or {})
        )
    except ValidationError as exc:
        # As a result, not a protocol error, so that the model can correct its call.
        first = exc.errors(include_url=False, include_input=False)[0]
        return _failed(f"{'.'.join(map(str, first['loc']))}: {first['msg']}")
    except RelayError as exc:
        return _failed(exc.message)
    value = jsonable_encoder(found)
    text = json.dumps(value, separators=(",", ":"))
    return {
        "content": [{"type": "text", "text": text}],
        "structuredContent": value,
        "isError": False,
    }


def _failed(why: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": why}], "isError": True}


async def _answer(
    request: Request, method: str, params: dict[str, Any], context: Context
) -> dict[str, Any]:
    current = _is_current(request, method, params)
    server = {"name": "relay", "title": "Relay", "version": request.app.version}
    result: dict[str, Any]
    offers = {"capabilities": {"tools": {}}, "instructions": _ABOUT}
    match method:
        case "initialize" if not current:
            asked = params.get("protocolVersion")
            version = asked if asked in OLDER else OLDER[0]
            return {"protocolVersion": version, "serverInfo": server, **offers}
        case "server/discover":
            result = {"supportedVersions": [CURRENT, *OLDER], **offers}
        case "tools/list":
            result = {"tools": _listed()}
        case "tools/call":
            result = await _call(context, params)
        case "ping" if not current:
            return {}
        case _:
            raise Refused(-32601, "Method not found", 404 if current else 200)
    if current:
        result["resultType"] = "complete"
        result["_meta"] = {f"{_META}serverInfo": server}
        if method != "tools/call":
            result |= {"ttlMs": 300_000, "cacheScope": "public"}
    return result


@router.post("/mcp", response_model=None)
async def mcp(request: Request, access: Reader, container: ContainerDep, db: DbDep) -> Response:
    if not await db.scalar(select(Team.mcp_enabled).where(Team.id == access.team_id)):
        raise RelayError(
            403, "mcp_disabled", "MCP is off. An owner can turn it on under Settings",
            type_="permission_error",
        )  # fmt: skip
    message = await read_json(request)
    reply: dict[str, Any] = {"jsonrpc": "2.0", "id": None}
    try:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            raise Refused(-32600, "Expected one JSON-RPC 2.0 request", 400)
        method, params = message.get("method"), message.get("params", {})
        if "id" not in message:
            return Response(status_code=202)  # notifications ask for nothing here
        if isinstance(message["id"], str | int):
            reply["id"] = message["id"]
        if not isinstance(method, str) or not isinstance(params, dict):
            raise Refused(-32600, "Expected a method and an object of parameters", 400)
        reply["result"] = await _answer(request, method, params, Context(access, container, db))
        return JSONResponse(reply)
    except Refused as exc:
        return JSONResponse({**reply, "error": exc.error}, exc.status)
