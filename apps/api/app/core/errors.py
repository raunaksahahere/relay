"""One error type and one JSON envelope (OpenAI-compatible) for the whole API."""

from typing import Any


class RelayError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        type_: str = "invalid_request_error",
        param: str | None = None,
        headers: dict[str, str] | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.type = type_
        self.param = param
        self.headers = headers or {}
        self.details = details

    def body(self, request_id: str | None = None) -> dict[str, Any]:
        error: dict[str, Any] = {
            "message": self.message,
            "type": self.type,
            "param": self.param,
            "code": self.code,
        }
        if request_id:
            error["request_id"] = request_id
        if self.details:
            error["details"] = self.details
        return {"error": error}


def not_found(what: str) -> RelayError:
    return RelayError(404, "not_found", f"{what} not found")


def bad_request(
    message: str, *, code: str = "invalid_request", param: str | None = None
) -> RelayError:
    return RelayError(400, code, message, param=param)


def conflict(message: str, code: str = "conflict") -> RelayError:
    return RelayError(409, code, message)


def unavailable(code: str, message: str) -> RelayError:
    return RelayError(503, code, message, type_="service_unavailable", headers={"Retry-After": "1"})


def needs_rust(what: str) -> RelayError:
    return RelayError(
        501, "engine_unsupported",
        f"{what} needs the Rust gateway, but this server runs the Python engine. "
        "Set RELAY_GATEWAY_ENGINE=rust.",
        type_="server_error",
        headers={"X-Should-Retry": "false"},  # the official SDKs repeat other 5xx answers
    )  # fmt: skip
