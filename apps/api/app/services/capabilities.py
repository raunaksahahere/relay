"""What each configured model can do, and how Relay knows.

Every fact has a source. When sources disagree, the first in PRECEDENCE wins:

    admin          an administrator set it here
    live           observed in a real request to this deployment
    discovery      the provider's own model list, for this account
    documentation  the provider's published documentation
    fixture        only ever seen against a simulated server
    unknown        nobody knows, so advanced features stay off

Discovery never changes a configured model by itself: it proposes, an administrator accepts,
and values an administrator set are left alone.
"""

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any, Literal, get_args

from app.models import Model
from app.providers.presets import KnownModel, Preset

PRECEDENCE = ("admin", "live", "discovery", "documentation", "fixture", "unknown")

Flag = Literal[
    "supports_streaming", "supports_temperature", "supports_stop", "supports_tools",
    "supports_streaming_tools", "supports_tool_choice", "supports_parallel_tools",
    "supports_json_mode", "supports_json_schema", "supports_strict", "supports_dimensions",
    "supports_vision", "supports_responses", "supports_responses_tools",
]  # fmt: skip
Number = Literal["context_window", "max_output_tokens", "embedding_dimensions"]
Other = Literal["reasoning_efforts", "image_rule"]
Field = Literal[Flag, Number, Other]

FLAGS: tuple[str, ...] = get_args(Flag)
NUMBERS: tuple[str, ...] = get_args(Number)
FIELDS: tuple[str, ...] = FLAGS + NUMBERS + get_args(Other)

# Used when nobody knows. Plain chat is what these protocols are for; the limits are small
# enough for any current model.
_ASSUMED: dict[str, Any] = {
    **dict.fromkeys(FLAGS, False),
    "supports_streaming": True,
    "supports_temperature": True,
    "supports_stop": True,
    "context_window": 8192,
    "max_output_tokens": 4096,
    "embedding_dimensions": None,
    "reasoning_efforts": [],
    "image_rule": None,
}

Facts = dict[str, Any]


def resolve(claims: dict[str, Facts], now: datetime | None = None) -> tuple[Facts, dict[str, Any]]:
    """(values, sources) for a model, from what each source claims about it."""
    at = (now or datetime.now(UTC)).isoformat(timespec="seconds")
    values: Facts = {}
    sources: dict[str, Any] = {}
    for field in FIELDS:
        for source in PRECEDENCE:
            value = claims.get(source, {}).get(field)
            if value is not None:
                values[field], sources[field] = value, {"source": source, "at": at}
                break
        else:
            values[field] = _ASSUMED[field]
            sources[field] = {"source": "unknown", "at": None}
    # An answer cannot be longer than everything the model can hold.
    values["max_output_tokens"] = min(values["max_output_tokens"], values["context_window"])
    return values, sources


def documented(preset: Preset | None, known: KnownModel | None, kind: str = "chat") -> Facts:
    if preset is None:
        return {}
    facts: Facts = {}
    if preset.category != "custom":
        facts["supports_streaming"] = kind == "chat"
    # An embedding model has one switch of its own, a chat model all the others.
    facts |= {
        k: v for k, v in preset.model_defaults.items()
        if (k == "supports_dimensions") == (kind == "embedding")
    }  # fmt: skip
    return facts | (known.capabilities() if known else {})


def stated_by(source: str, fields: Iterable[str]) -> dict[str, Any]:
    at = datetime.now(UTC).isoformat(timespec="seconds")
    return {f: {"source": source, "at": at} for f in fields if f in FIELDS}


def source_of(model: Model, field: str) -> str:
    return str((model.capability_sources.get(field) or {}).get("source", "unknown"))


def mark(model: Model, source: str, fields: Iterable[str]) -> None:
    # A new dict, because a change inside the old one would not be saved.
    model.capability_sources = {**model.capability_sources, **stated_by(source, fields)}


def proposals(model: Model, found: Facts) -> list[dict[str, Any]]:
    """Where a discovery result disagrees with a configured model."""
    out = []
    for field in FIELDS:
        new, current = found.get(field), getattr(model, field)
        if new is None or new == current:
            continue
        source = source_of(model, field)
        outranks = PRECEDENCE.index("discovery") <= PRECEDENCE.index(source)
        out.append(
            {"field": field, "current": current, "proposed": new, "source": source,
             "applies": outranks}
        )  # fmt: skip
    return out
