from __future__ import annotations

from typing import Any

import httpx


class RelayError(Exception):
    """Base class of everything this package raises."""


class APIConnectionError(RelayError):
    """Relay could not be reached, or did not answer in time."""


class APIError(RelayError):
    """Relay answered with an error."""

    def __init__(
        self,
        message: str,
        *,
        status: int,
        code: str | None = None,
        param: str | None = None,
        request_id: str | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.param = param
        self.request_id = request_id
        self.retry_after = retry_after


class AuthenticationError(APIError):
    """401: the key is missing, unknown, expired or revoked."""


class BudgetExceededError(APIError):
    """402: the highest possible cost does not fit in a budget. Not charged."""


class PermissionDeniedError(APIError):
    """403: the key may not do this."""


class RateLimitError(APIError):
    """429: a limit is used up. `retry_after` says when to try again, if waiting helps."""


class ProviderError(APIError):
    """5xx: no provider could answer."""


class StreamInterruptedError(APIError):
    """The answer broke off. `partial` is the text received before that."""

    def __init__(self, message: str, *, partial: str, **kwargs: Any) -> None:
        super().__init__(message, **kwargs)
        self.partial = partial


_BY_STATUS: dict[int, type[APIError]] = {
    401: AuthenticationError,
    402: BudgetExceededError,
    403: PermissionDeniedError,
    429: RateLimitError,
}


def error_from(response: httpx.Response) -> APIError:
    try:
        error = response.json()["error"]
        message = str(error["message"])
    except (ValueError, KeyError, TypeError):
        error, message = {}, f"HTTP {response.status_code}"
    status = response.status_code
    kind = _BY_STATUS.get(status, ProviderError if status >= 500 else APIError)
    try:
        retry_after = float(response.headers["Retry-After"])
    except (KeyError, ValueError):
        retry_after = None
    return kind(
        message,
        status=status,
        code=error.get("code"),
        param=error.get("param"),
        request_id=response.headers.get("X-Relay-Request-Id") or error.get("request_id"),
        retry_after=retry_after,
    )
