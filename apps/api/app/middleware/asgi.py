"""Raw ASGI middleware: body limits and security headers, safe for streaming responses."""

import json

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.errors import RelayError


class BodyLimit:
    """Enforces the limit on bytes actually received, not only on Content-Length."""

    def __init__(
        self,
        app: ASGIApp,
        max_bytes: int,
        image_bytes: int | None = None,
        document_bytes: int | None = None,
    ) -> None:
        self.app = app
        self.max_bytes = max_bytes
        self.image_bytes = image_bytes
        self.document_bytes = document_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if self.image_bytes and "/playground/" in scope["path"] and scope["method"] == "POST":
            await self.app(scope, self._counted(receive, self.image_bytes), send)
            return
        if self.document_bytes and scope["path"] == "/api/client/documents":
            await self.app(scope, self._counted(receive, self.document_bytes), send)
            return
        declared = dict(scope["headers"]).get(b"content-length", b"0")
        if declared.isdigit() and int(declared) > self.max_bytes:
            await self._refuse(send)
            return
        chunks: list[bytes] = []
        size = 0
        more = scope["method"] not in ("GET", "HEAD", "OPTIONS")
        while more:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunks.append(message.get("body", b""))
            size += len(chunks[-1])
            if size > self.max_bytes:
                await self._refuse(send)
                return
            more = message.get("more_body", False)
        body, sent = b"".join(chunks), False

        async def replay() -> Message:
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)

    @staticmethod
    def _counted(receive: Receive, limit: int) -> Receive:
        """Passes the body on unread, so that nobody can make the API hold a large one before
        the route has checked who is asking."""
        size = 0

        async def counted() -> Message:
            nonlocal size
            message = await receive()
            size += len(message.get("body", b""))
            if size > limit:
                raise RelayError(
                    413, "request_too_large", f"Request body exceeds {limit} bytes",
                    headers={"Connection": "close"},
                )  # fmt: skip
            return message

        return counted

    async def _refuse(self, send: Send) -> None:
        payload = json.dumps(
            {
                "error": {
                    "message": f"Request body exceeds {self.max_bytes} bytes",
                    "type": "invalid_request_error",
                    "param": None,
                    "code": "request_too_large",
                }
            }
        ).encode()
        headers = [(b"content-type", b"application/json"), (b"connection", b"close")]
        await send({"type": "http.response.start", "status": 413, "headers": headers})
        await send({"type": "http.response.body", "body": payload})


class SecurityHeaders:
    HEADERS = (
        (b"x-content-type-options", b"nosniff"),
        (b"x-frame-options", b"DENY"),
        (b"referrer-policy", b"no-referrer"),
    )

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def wrapped(message: Message) -> None:
            if message["type"] == "http.response.start":
                message["headers"] = [*message.get("headers", []), *self.HEADERS]
            await send(message)

        await self.app(scope, receive, wrapped if scope["type"] == "http" else send)
