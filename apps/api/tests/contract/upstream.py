"""A local HTTP server that plays a provider, including the ways providers misbehave."""

import asyncio
import json
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Answer:
    status: int = 200
    body: Any = b""
    headers: dict[str, str] = field(default_factory=dict)
    split: int = 0  # send the body in pieces of this many bytes
    pause: float = 0.0  # between pieces
    then: str = "end"  # "end", "cut" (close without finishing) or "hang"
    before: str = "answer"  # "answer", "hang" or "cut" before sending anything


def sse(*events: Any) -> bytes:
    lines = (e if isinstance(e, str) else json.dumps(e, ensure_ascii=False) for e in events)
    return "".join(f"data: {x}\n\n" for x in lines).encode()


def ndjson(*events: Any) -> bytes:
    return "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events).encode()


class Upstream:
    def __init__(self, answers: Iterable[Answer]) -> None:
        self.answers = list(answers)
        self.requests: list[dict[str, Any]] = []
        self.hung_up = asyncio.Event()  # the gateway closed the connection early
        self.url = ""
        self.connections: set[asyncio.StreamWriter] = set()

    async def hung_up_or_done(self) -> None:
        """Until every connection has ended, from either side."""
        while not self.requests or any(not w.is_closing() for w in self.connections):
            await asyncio.sleep(0.05)

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections.add(writer)
        try:
            while head := await reader.readuntil(b"\r\n\r\n"):
                await self._one(head.decode(), reader, writer)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    async def _one(
        self, head: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        first, *rest = head.strip().split("\r\n")
        headers = {k.lower(): v for k, v in (line.split(": ", 1) for line in rest)}
        body = await reader.readexactly(int(headers.get("content-length", 0)))
        method, path, _ = first.split(" ")
        self.requests.append(
            {"method": method, "path": path, "headers": headers, "body": json.loads(body or b"{}")}
        )
        a = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if a.before == "hang":
            await self._watch(reader)
        if a.before != "answer":
            raise ConnectionError
        payload = a.body if isinstance(a.body, bytes) else json.dumps(a.body).encode()
        extra = "".join(f"{k}: {v}\r\n" for k, v in a.headers.items())
        writer.write(f"HTTP/1.1 {a.status} X\r\ntransfer-encoding: chunked\r\n{extra}\r\n".encode())
        step = a.split or len(payload) or 1
        for i in range(0, len(payload), step):
            piece = payload[i : i + step]
            writer.write(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
            await writer.drain()
            await asyncio.sleep(a.pause)
        if a.then == "hang":
            await self._watch(reader)
        if a.then != "end":
            raise ConnectionError
        writer.write(b"0\r\n\r\n")
        await writer.drain()

    async def _watch(self, reader: asyncio.StreamReader) -> None:
        if not await reader.read(1):
            self.hung_up.set()


@asynccontextmanager
async def upstream(*answers: Answer) -> AsyncIterator[Upstream]:
    fake = Upstream(answers)
    server = await asyncio.start_server(fake.serve, "127.0.0.1", 0)
    fake.url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    try:
        yield fake
    finally:
        server.close()
        for writer in fake.connections:
            writer.close()
