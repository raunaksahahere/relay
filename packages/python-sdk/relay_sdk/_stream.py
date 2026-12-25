"""Turns the lines of a streamed response into chunks. No I/O, so sync and async share it."""

from __future__ import annotations

import json
from typing import Any

from relay_sdk._errors import StreamInterruptedError
from relay_sdk._types import StreamChunk, build_response


class StreamParser:
    def __init__(self, request_id: str | None) -> None:
        self.request_id = request_id
        self._text: list[str] = []
        self._finish: str | None = None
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
            response = build_response(self._tail, "".join(self._text), self._finish)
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
        text = choice["delta"].get("content")
        if not text:
            return None
        self._text.append(text)
        return StreamChunk(text)

    def finish(self) -> None:
        """A connection that closes without [DONE] must not pass for a complete answer."""
        if not self.done:
            raise self._interrupted("The connection closed before the answer was complete", "eof")
