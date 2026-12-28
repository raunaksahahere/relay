"""Turns the lines of a streamed response into chunks. No I/O, so sync and async share it."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from relay_sdk._errors import StreamInterruptedError
from relay_sdk._types import (
    ResponseEvent,
    StreamChunk,
    ToolCall,
    build_response,
    parse_responses,
)


class StreamParser:
    def __init__(self, request_id: str | None) -> None:
        self.request_id = request_id
        self._text: list[str] = []
        self._finish: str | None = None
        self._calls: dict[int, dict[str, Any]] = {}
        self._tail: dict[str, Any] = {}
        self.done = False

    def _interrupted(self, message: str, code: str) -> StreamInterruptedError:
        return StreamInterruptedError(
            message,
            partial="".join(self._text),
            status=200,
            code=code,
            request_id=self.request_id,
        )

    def feed(self, line: str) -> StreamChunk | None:
        if not line.startswith("data:"):
            return None  # comments and blank separators
        data = line[5:].strip()
        if data == "[DONE]":
            self.done = True
            calls = tuple(ToolCall(**self._calls[i]) for i in sorted(self._calls))
            response = build_response(self._tail, "".join(self._text), self._finish, calls)
            return StreamChunk("", response)
        event = json.loads(data)
        if error := event.get("error"):
            raise self._interrupted(error["message"], error["code"])
        for key in ("usage", "relay"):
            if event.get(key):
                self._tail[key] = event[key]
        if not event.get("choices"):
            return None
        choice = event["choices"][0]
        self._finish = choice["finish_reason"] or self._finish
        for piece in choice["delta"].get("tool_calls") or []:
            call = self._calls.setdefault(piece["index"], {"id": "", "name": "", "arguments": ""})
            function = piece.get("function") or {}
            call["id"] = piece.get("id") or call["id"]
            call["name"] = function.get("name") or call["name"]
            if piece.get("extra_content"):
                call["extra_content"] = piece["extra_content"]
            call["arguments"] += function.get("arguments") or ""
        text = choice["delta"].get("content")
        if not text:
            return None
        self._text.append(text)
        return StreamChunk(text)

    def finish(self) -> None:
        """A connection that closes without [DONE] must not pass for a complete answer."""
        if not self.done:
            raise self._interrupted("The connection closed before the answer was complete", "eof")


class ResponseParser:
    """The same for the Responses API, whose streams end with an event instead of [DONE]."""

    def __init__(self, headers: Mapping[str, str]) -> None:
        self._headers = headers
        self._text: list[str] = []
        self.done = False

    def _interrupted(self, message: str, code: str) -> StreamInterruptedError:
        return StreamInterruptedError(
            message,
            partial="".join(self._text),
            status=200,
            code=code,
            request_id=self._headers.get("X-Relay-Request-Id"),
        )

    def feed(self, line: str) -> ResponseEvent | None:
        if not line.startswith("data:"):
            return None  # the event's name is in its data as well
        event = json.loads(line[5:])
        kind = event["type"]
        if kind == "error":
            raise self._interrupted(event["message"], event.get("code") or "error")
        if kind == "response.failed":
            error = event["response"].get("error") or {}
            raise self._interrupted(
                error.get("message") or "The answer failed", error.get("code") or "failed"
            )
        if kind in ("response.completed", "response.incomplete"):
            self.done = True
            return ResponseEvent(
                kind, event, response=parse_responses(event["response"], self._headers)
            )
        text = event["delta"] if kind == "response.output_text.delta" else ""
        if text:
            self._text.append(text)
        return ResponseEvent(kind, event, text)

    def finish(self) -> None:
        if not self.done:
            raise self._interrupted("The connection closed before the answer was complete", "eof")
