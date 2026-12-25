"""The supported OpenAI-compatible subset. Unknown fields are rejected, never ignored."""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.core.errors import RelayError, bad_request


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TextPart(Strict):
    type: Literal["text"]
    text: str


class Message(Strict):
    role: Literal["system", "developer", "user", "assistant"]
    content: str | Annotated[list[TextPart], Field(min_length=1)]

    @property
    def text(self) -> str:
        if isinstance(self.content, str):
            return self.content
        return "".join(p.text for p in self.content)


class StreamOptions(Strict):
    include_usage: bool = False


class RelayOptions(Strict):
    """Relay extension; from the OpenAI SDK, pass it through extra_body."""

    strategy: (
        Literal["priority", "lowest_cost", "lowest_latency", "balanced", "weighted_round_robin"]
        | None
    ) = None
    # default: the team setting, deterministic requests only; use: also when sampling.
    cache: Literal["default", "use", "bypass"] = "default"


class ChatCompletionRequest(Strict):
    model: Annotated[str, Field(min_length=1, max_length=160)]
    messages: Annotated[list[Message], Field(min_length=1, max_length=1000)]
    temperature: Annotated[float, Field(ge=0, le=2, allow_inf_nan=False)] | None = None
    max_tokens: Annotated[int, Field(gt=0)] | None = None
    max_completion_tokens: Annotated[int, Field(gt=0)] | None = None
    stream: bool = False
    stream_options: StreamOptions | None = None
    stop: Annotated[str, Field(min_length=1)] | Annotated[list[str], Field(max_length=4)] | None = (
        None
    )
    n: Literal[1] | None = None
    relay: RelayOptions = RelayOptions()

    @model_validator(mode="after")
    def _consistent(self) -> "ChatCompletionRequest":
        if self.stream_options and not self.stream:
            raise ValueError("stream_options requires stream=true")
        if (
            self.max_tokens is not None
            and self.max_completion_tokens is not None
            and self.max_tokens != self.max_completion_tokens
        ):
            raise ValueError("max_tokens and max_completion_tokens disagree; send only one")
        if not any(m.role in ("user", "assistant") for m in self.messages):
            raise ValueError("messages must contain at least one user message")
        return self

    @property
    def output_limit(self) -> int | None:
        return self.max_completion_tokens or self.max_tokens

    @property
    def stop_list(self) -> list[str]:
        return [self.stop] if isinstance(self.stop, str) else (self.stop or [])


def parse_chat_request(raw: Any) -> ChatCompletionRequest:
    try:
        return ChatCompletionRequest.model_validate(raw)
    except ValidationError as exc:
        raise validation_error(exc) from None


def validation_error(exc: ValidationError) -> RelayError:
    # Report an unsupported field first: it explains more than a follow-on type error.
    errors = sorted(exc.errors(), key=lambda e: e["type"] != "extra_forbidden")
    err = errors[0]
    param = ".".join(str(p) for p in err["loc"] if not str(p).startswith(("list[", "constrained")))
    if err["type"] == "extra_forbidden":
        return bad_request(
            f"Unsupported parameter: '{param}'. Relay rejects parameters it does not support "
            "instead of ignoring them.",
            code="unsupported_parameter",
            param=param,
        )
    message = err["msg"].removeprefix("Value error, ")
    return bad_request(f"{param}: {message}" if param else message, param=param or None)
