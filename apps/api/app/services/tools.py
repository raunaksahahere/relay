"""Tools the operator approved: MCP servers and a search engine, reached under limits.

Which servers exist is configuration (RELAY_TOOL_SERVERS); nobody can add an address through the
dashboard or a request. What comes back is data from outside and is handed on as such. Relay never
calls a tool because a model asked for it: only a client with the right key does.
"""

import asyncio
import hashlib
import json
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, SecretStr

from app.core.errors import RelayError
from app.security.redaction import redact

MAX_ARGUMENT_BYTES = 64_000
MAX_RESULT_BYTES = 1_000_000
MAX_TOOLS = 200
MAX_DEFINITION_BYTES = 32_000
LIST_SECONDS = 5.0
VERSION = "2025-11-25"
TOOL_NAME = re.compile(r"^[A-Za-z0-9_\-.]{1,128}$")

DOCUMENTS = "relay"  # the ID under which Relay's own document reader is granted


class ToolServer(BaseModel):
    """One entry of RELAY_TOOL_SERVERS."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9\-]{0,39}$")
    kind: Literal["mcp", "searxng"]
    url: HttpUrl
    name: str = Field(default="", max_length=80)
    # Sent as a bearer token.
    token: SecretStr | None = None
    timeout_ms: int = Field(default=20_000, ge=100, le=120_000)


@dataclass(frozen=True, slots=True)
class Definition:
    name: str
    description: str
    input_schema: dict[str, Any]

    @property
    def digest(self) -> str:
        """Changes with anything a model or an administrator would read."""
        text = json.dumps([self.name, self.description, self.input_schema], sort_keys=True)
        return hashlib.sha256(text.encode()).hexdigest()


SEARCH = Definition(
    "web_search",
    "Searches the web and returns titles, addresses and short excerpts. Does not open pages.",
    {
        "type": "object",
        "properties": {
            "query": {"type": "string", "minLength": 1, "maxLength": 400},
            "limit": {"type": "integer", "minimum": 1, "maximum": 10},
        },
        "required": ["query"],
        "additionalProperties": False,
    },
)
EXTRACT = Definition(
    "extract_text",
    "Reads the text of a PDF or text file sent to POST /api/client/documents.",
    {"type": "object", "properties": {}, "additionalProperties": False},
)


@dataclass(frozen=True, slots=True)
class Result:
    content: list[dict[str, Any]]
    is_error: bool
    size: int


def _failed(code: str, message: str, status: int = 502) -> RelayError:
    return RelayError(status, code, message, type_="tool_error")


class ToolServers:
    def __init__(self, servers: list[ToolServer], documents: bool) -> None:
        self.servers = {s.id: s for s in servers}
        self.documents = documents
        # No redirects and no proxy from the environment: only the configured address is reached.
        self.http = httpx.AsyncClient(follow_redirects=False, trust_env=False)

    async def close(self) -> None:
        await self.http.aclose()

    async def definitions(self, server_id: str) -> list[Definition]:
        """What a server offers right now."""
        if server_id == DOCUMENTS and self.documents:
            return [EXTRACT]
        server = self.servers.get(server_id)
        if server is None:
            raise RelayError(404, "tool_not_found", "The operator has not configured this server")
        if server.kind == "searxng":
            return [SEARCH]
        async with _bounded(LIST_SECONDS), Session(self.http, server).open() as mcp:
            return await mcp.tools()

    async def call(self, server_id: str, approved: Definition, arguments: dict[str, Any]) -> Result:
        server = self.servers.get(server_id)
        if server is None:
            raise RelayError(404, "tool_not_found", "The operator has not configured this server")
        async with _bounded(server.timeout_ms / 1000):
            if server.kind == "searxng":
                return await self._search(server, arguments)
            async with Session(self.http, server).open() as mcp:
                # A server could describe a harmless tool, be approved, and then change it.
                now = {d.name: d.digest for d in await mcp.tools()}
                if now.get(approved.name) != approved.digest:
                    raise _failed(
                        "tool_changed",
                        "The tool is not the one that was approved. An administrator has to look "
                        "at it again",
                        409,
                    )
                return await mcp.call(approved.name, arguments)

    async def _search(self, server: ToolServer, arguments: dict[str, Any]) -> Result:
        query, limit = arguments.get("query"), arguments.get("limit", 5)
        if (
            set(arguments) - {"query", "limit"}
            or not isinstance(query, str)
            or not 1 <= len(query.strip()) <= 400
            or type(limit) is not int
            or not 1 <= limit <= 10
        ):
            raise RelayError(400, "invalid_arguments", "Give a query and at most 10 as the limit")
        url = str(server.url).rstrip("/") + "/search"
        params = {"q": query, "format": "json"}
        async with self.http.stream("GET", url, params=params, headers=_auth(server)) as r:
            body = await _read(r)
        found = body.get("results") if isinstance(body, dict) else None
        if not isinstance(found, list):
            raise _failed("tool_failed", "The search engine did not answer with results")
        hits = [
            {
                "title": str(h.get("title") or "")[:300],
                "url": str(h.get("url") or "")[:2000],
                "excerpt": str(h.get("content") or "")[:1000],
            }
            for h in found
            if isinstance(h, dict) and str(h.get("url") or "").startswith(("https://", "http://"))
        ][:limit]
        text = json.dumps(hits, ensure_ascii=False)
        return Result([{"type": "text", "text": text}], False, len(text.encode()))


def _auth(server: ToolServer) -> dict[str, str]:
    token = server.token.get_secret_value() if server.token else ""
    return {"Authorization": f"Bearer {token}"} if token else {}


@asynccontextmanager
async def _bounded(seconds: float) -> AsyncIterator[None]:
    """One time limit for everything, and one kind of error for whatever goes wrong."""
    try:
        async with asyncio.timeout(seconds):
            yield
    except TimeoutError:
        raise _failed("tool_timeout", f"No answer within {seconds:g} s", 504) from None
    except httpx.HTTPError:
        raise _failed("tool_unavailable", "The tool server could not be reached") from None


async def _bytes(response: httpx.Response) -> AsyncIterator[bytes]:
    size = 0
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if size > MAX_RESULT_BYTES:
            raise _failed("tool_result_too_large", f"More than {MAX_RESULT_BYTES} bytes came back")
        yield chunk


async def _read(response: httpx.Response, wanted: int | None = None) -> Any:
    """The JSON of an answer, or in an event stream the message with the wanted ID."""
    if response.status_code >= 300:
        raise _failed("tool_failed", f"The tool server answered with HTTP {response.status_code}")
    data = b""
    try:
        if not response.headers.get("content-type", "").startswith("text/event-stream"):
            async for chunk in _bytes(response):
                data += chunk
            return json.loads(data)
        async for chunk in _bytes(response):
            data += chunk
            *events, data = re.split(rb"\r?\n\r?\n", data)
            for event in events:
                lines = [ln[5:].strip() for ln in event.splitlines() if ln.startswith(b"data:")]
                message = json.loads(b"\n".join(lines)) if any(lines) else {}
                if isinstance(message, dict) and wanted and message.get("id") == wanted:
                    return message
    except ValueError:
        raise _failed("tool_failed", "The tool server's answer could not be read") from None
    raise _failed("tool_failed", "The tool server ended its answer early")


class Session:
    """The few parts of MCP's Streamable HTTP that calling a tool needs."""

    def __init__(self, http: httpx.AsyncClient, server: ToolServer) -> None:
        self.http, self.url = http, str(server.url)
        self.headers = {"Accept": "application/json, text/event-stream", **_auth(server)}
        self.number = 0

    @asynccontextmanager
    async def open(self) -> AsyncIterator["Session"]:
        about = {"name": "relay", "version": "1"}
        # No capabilities: a server cannot ask Relay for files, input or a model's answer.
        hello = await self.ask(
            "initialize", protocolVersion=VERSION, capabilities={}, clientInfo=about
        )
        version = hello.get("protocolVersion")
        self.headers["MCP-Protocol-Version"] = version if isinstance(version, str) else VERSION
        await self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        try:
            yield self
        finally:
            if "Mcp-Session-Id" in self.headers:
                try:
                    async with asyncio.timeout(1):
                        await self.http.delete(self.url, headers=self.headers)
                except (httpx.HTTPError, TimeoutError):
                    pass  # it expires by itself

    async def _post(self, message: dict[str, Any]) -> Any:
        async with self.http.stream("POST", self.url, json=message, headers=self.headers) as r:
            if session := r.headers.get("mcp-session-id"):
                self.headers["Mcp-Session-Id"] = session
            if "id" not in message:
                return None
            return await _read(r, message["id"])

    async def ask(self, method: str, **params: Any) -> dict[str, Any]:
        self.number += 1
        answer = await self._post(
            {"jsonrpc": "2.0", "id": self.number, "method": method, "params": params}
        )
        if isinstance(answer, dict) and isinstance(error := answer.get("error"), dict):
            said = redact(str(error.get("message") or ""))[:300]
            raise _failed("tool_failed", f"The tool server refused: {said}")
        result = answer.get("result") if isinstance(answer, dict) else None
        if not isinstance(result, dict):
            raise _failed("tool_failed", "The tool server's answer could not be read")
        return result

    async def tools(self) -> list[Definition]:
        found: list[Definition] = []
        cursor: dict[str, Any] = {}
        for _ in range(10):
            page = await self.ask("tools/list", **cursor)
            for t in page.get("tools") or []:
                name, schema = str(t.get("name")), t.get("inputSchema")
                tool = Definition(
                    name,
                    str(t.get("description") or ""),
                    schema if isinstance(schema, dict) else {},
                )
                size = len(tool.description) + len(json.dumps(tool.input_schema))
                if TOOL_NAME.match(name) and size <= MAX_DEFINITION_BYTES:
                    found.append(tool)
            if not page.get("nextCursor") or len(found) >= MAX_TOOLS:
                break
            cursor = {"cursor": page["nextCursor"]}
        return found[:MAX_TOOLS]

    async def call(self, name: str, arguments: dict[str, Any]) -> Result:
        answer = await self.ask("tools/call", name=name, arguments=arguments)
        content = []
        for block in answer.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "text":
                content.append({"type": "text", "text": str(block.get("text") or "")})
            else:
                # Pictures, sound and links to resources are named and not passed on.
                kind = block.get("type") if isinstance(block, dict) else None
                content.append({"type": "omitted", "kind": str(kind)[:40]})
        size = sum(len(c.get("text", "").encode()) for c in content)
        return Result(content, answer.get("isError") is True, size)
