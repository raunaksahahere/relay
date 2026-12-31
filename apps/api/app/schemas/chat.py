"""The supported OpenAI-compatible subset. Unknown fields are rejected, never ignored."""

import re
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    model_validator,
)

from app.core.errors import RelayError, bad_request, needs_rust


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TextPart(Strict):
    type: Literal["text"]
    text: str


# The names providers accept for functions and response schemas.
Name = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
CallId = Annotated[str, Field(min_length=1, max_length=128)]


class FunctionCall(Strict):
    name: Name
    arguments: str  # JSON text, passed on as the model wrote it


class ToolCall(Strict):
    id: CallId
    type: Literal["function"]
    function: FunctionCall
    # Gemini's signature travels here (see providers/gemini.rs). Only the Rust gateway uses it;
    # this engine accepts it so that conversations survive a rollback.
    extra_content: dict[str, Any] | None = None


class Message(Strict):
    role: Literal["system", "developer", "user", "assistant", "tool"]
    content: str | Annotated[list[TextPart], Field(min_length=1)] | None = None
    tool_calls: Annotated[list[ToolCall], Field(min_length=1, max_length=128)] | None = None
    tool_call_id: CallId | None = None

    @property
    def text(self) -> str:
        if isinstance(self.content, str):
            return self.content
        return "".join(p.text for p in self.content or [])

    @model_validator(mode="after")
    def _shape(self) -> "Message":
        if self.tool_calls and self.role != "assistant":
            raise ValueError("only assistant messages may carry tool_calls")
        if self.tool_call_id is not None and self.role != "tool":
            raise ValueError("only tool messages may carry tool_call_id")
        if self.role == "tool" and self.tool_call_id is None:
            raise ValueError("tool messages need tool_call_id")
        if self.content is None and not self.tool_calls:
            raise ValueError("content is required")
        return self


class FunctionDefinition(Strict):
    name: Name
    description: str | None = None
    parameters: dict[str, Any] | None = None
    strict: bool | None = None


class Tool(Strict):
    type: Literal["function"]
    function: FunctionDefinition


_NAME = re.compile(r"[a-zA-Z0-9_-]{1,64}")


def _tool_choice(value: Any) -> Any:
    """One message for every wrong shape, identical in both engines."""
    if value is None or value in ("none", "auto", "required"):
        return value
    if isinstance(value, dict) and set(value) == {"type", "function"}:
        named = value["function"]
        if (
            value["type"] == "function"
            and isinstance(named, dict)
            and set(named) == {"name"}
            and isinstance(named["name"], str)
            and _NAME.fullmatch(named["name"])
        ):
            return value
    raise ValueError(
        "must be 'none', 'auto', 'required' or {'type': 'function', 'function': {'name': ...}}"
    )


ToolChoice = Annotated[Any, BeforeValidator(_tool_choice)]


class TextFormat(Strict):
    type: Literal["text"]


class JsonObjectFormat(Strict):
    type: Literal["json_object"]


class JsonSchema(Strict):
    name: Name
    description: str | None = None
    schema_: dict[str, Any] = Field(alias="schema")
    strict: bool | None = None


class JsonSchemaFormat(Strict):
    type: Literal["json_schema"]
    json_schema: JsonSchema


ResponseFormat = Annotated[
    TextFormat | JsonObjectFormat | JsonSchemaFormat, Field(discriminator="type")
]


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
    # Accept an answer to a similar question. Only the Rust gateway has such a cache.
    semantic_cache: bool = False


def _present(model: BaseModel) -> dict[str, Any]:
    fields = type(model).model_fields
    found = {f.alias or name: getattr(model, name) for name, f in fields.items()}
    return {k: v for k, v in found.items() if v is not None}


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
    tools: Annotated[list[Tool], Field(min_length=1, max_length=128)] | None = None
    tool_choice: ToolChoice = None
    parallel_tool_calls: bool | None = None
    response_format: ResponseFormat | None = None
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
        self._check_tools()
        return self

    def _check_tools(self) -> None:
        if not self.tools and (
            self.tool_choice is not None or self.parallel_tool_calls is not None
        ):
            raise ValueError("tool_choice and parallel_tool_calls require tools")
        names = [t.function.name for t in self.tools or []]
        if len(names) != len(set(names)):
            raise ValueError("tool names must be unique")
        chosen = self.tool_choice
        if isinstance(chosen, dict) and chosen["function"]["name"] not in names:
            raise ValueError("tool_choice names a function that is not in tools")
        unanswered: set[str] = set()
        for message in self.messages:
            if message.role == "tool":
                if message.tool_call_id not in unanswered:
                    raise ValueError("a tool message must answer an earlier tool call")
                unanswered.remove(message.tool_call_id)
            elif unanswered:
                raise ValueError(
                    "every tool call needs a tool message before the conversation continues"
                )
            unanswered |= {c.id for c in message.tool_calls or []}
        if unanswered:
            raise ValueError(
                "every tool call needs a tool message before the conversation continues"
            )

    @property
    def output_limit(self) -> int | None:
        return self.max_completion_tokens or self.max_tokens

    @property
    def stop_list(self) -> list[str]:
        return [self.stop] if isinstance(self.stop, str) else (self.stop or [])

    @property
    def offers_tools(self) -> bool:
        """Whether the model may see the tools. tool_choice "none" still needs a model that
        can read an earlier tool exchange."""
        return bool(self.tools) or any(m.tool_calls for m in self.messages)

    @property
    def forces_tool(self) -> bool:
        return self.tool_choice == "required" or isinstance(self.tool_choice, dict)

    @property
    def json_format(self) -> str | None:
        """json_object, json_schema, or None for ordinary text."""
        found = self.response_format
        return None if found is None or found.type == "text" else found.type

    def tool_definitions(self) -> list[dict[str, Any]]:
        """Tools as sent. Built by hand so nulls inside a parameter schema survive."""
        return [{"type": "function", "function": _present(t.function)} for t in self.tools or []]

    def output_format(self) -> dict[str, Any] | None:
        """response_format as sent, or None for ordinary text."""
        found = self.response_format
        if isinstance(found, JsonSchemaFormat):
            return {"type": "json_schema", "json_schema": _present(found.json_schema)}
        return {"type": "json_object"} if isinstance(found, JsonObjectFormat) else None

    def extras(self) -> dict[str, Any]:
        """The optional fields that change an answer: for estimates and cache keys."""
        found = {
            "tools": self.tool_definitions() or None,
            "tool_choice": self.tool_choice,
            "parallel_tool_calls": self.parallel_tool_calls,
            "response_format": self.output_format(),
        }
        return {k: v for k, v in found.items() if v is not None}


def _has_image(raw: Any) -> bool:
    messages = raw.get("messages") if isinstance(raw, dict) else None
    parts = [m.get("content") for m in messages or [] if isinstance(m, dict)]
    return any(
        isinstance(p, dict) and p.get("type") == "image_url"
        for content in parts if isinstance(content, list) for p in content
    )  # fmt: skip


def parse_chat_request(raw: Any) -> ChatCompletionRequest:
    if isinstance(raw, dict) and isinstance(raw.get("messages"), list) and _has_image(raw):
        raise needs_rust("Image input")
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
