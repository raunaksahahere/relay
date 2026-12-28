"""Known providers, read from presets.json. The gateway compiles in the same file.

Protocol, preset and deployment are separate things: the protocol is the wire format, a preset
is the documented defaults of a known provider, and a deployment is a row in `providers`.
"""

import json
from datetime import date
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

Auth = Literal["bearer", "api-key", "x-api-key", "x-goog-api-key", "none"]
Protocol = Literal["openai", "anthropic", "gemini", "ollama", "mock"]

_PATH = Path(__file__).resolve().parent.parent / "presets.json"
# What the Python engine can call. It is the rollback engine for v0.2.0 workloads and refuses
# everything newer, see docs/architecture/provider-adapters.md.
PYTHON_ENGINE_PRESETS = {"openai", "anthropic", "ollama", "mock"}


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Options(_Model):
    """The compatibility settings a team may change on a deployment it runs itself."""

    path_prefix: Literal["", "/v1"] | None = None
    token_limit: Literal["max_tokens", "max_completion_tokens"] | None = None
    stream_usage: bool | None = None
    parallel_tool_calls: bool | None = None
    strict_tools: bool | None = None
    schema_with_stream: bool | None = None
    schema_with_tools: bool | None = None
    forced_choice: Literal["required", "any"] | None = None
    dimensions: Literal["dimensions", "output_dimension"] | None = None


class Profile(_Model):
    """Mirrors `Profile` in src/providers/preset.rs, defaults included."""

    path_prefix: str = "/v1"
    token_limit: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"  # noqa: S105
    stream_usage: bool = False
    parallel_tool_calls: bool = False
    strict_tools: bool = False
    schema_with_stream: bool = True
    schema_with_tools: bool = True
    reasoning: Literal["none", "openai", "deepseek", "openrouter"] = "none"
    tool_call_ids: Literal["any", "alphanumeric9"] = "any"
    tool_result_name: bool = False
    forced_choice: str = "required"
    dimensions: str = "dimensions"
    upstream_routing: bool = False


class Discovery(_Model):
    format: Literal["openai", "anthropic", "gemini", "mistral", "openrouter", "ollama", "lm_studio"]
    path: str
    # For providers whose model list is public: a free request that needs a valid key.
    check_path: str | None = None


class ListPrice(_Model):
    input: Decimal
    output: Decimal
    cached_input: Decimal | None = None
    basis: Literal["list", "maximum"] = "list"
    from_: date | None = None
    until: date | None = None

    model_config = ConfigDict(
        extra="forbid", frozen=True, alias_generator=lambda n: n.rstrip("_"), populate_by_name=True
    )


class KnownModel(_Model):
    """What the provider's documentation says about one model. Absent means not documented."""

    id: str
    name: str
    kind: Literal["chat", "embedding"] = "chat"
    context_window: int | None = None
    max_output_tokens: int | None = None
    embedding_dimensions: int | None = None
    temperature: bool | None = None
    stop: bool | None = None
    tools: bool | None = None
    streaming_tools: bool | None = None
    tool_choice: bool | None = None
    parallel_tools: bool | None = None
    json_mode: bool | None = None
    json_schema: bool | None = None
    strict: bool | None = None
    dimensions: bool | None = None
    prices: tuple[ListPrice, ...] = ()

    def capabilities(self) -> dict[str, bool | int]:
        flags = {
            f"supports_{name}": getattr(self, name)
            for name in (
                "temperature", "stop", "tools", "streaming_tools", "tool_choice",
                "parallel_tools", "json_mode", "json_schema", "strict", "dimensions",
            )
        }  # fmt: skip
        numbers = {
            name: getattr(self, name)
            for name in ("context_window", "max_output_tokens", "embedding_dimensions")
        }
        return {k: v for k, v in {**flags, **numbers}.items() if v is not None}


class Preset(_Model):
    id: str
    name: str
    category: Literal["hosted", "self_hosted", "custom"]
    protocol: Protocol
    auth: tuple[Auth, ...]
    profile: Profile
    discovery: Discovery
    setup: str
    base_url: str | None = None
    local: bool = False
    # Whether a team may change the compatibility profile of its deployment.
    tunable: bool = False
    docs: str | None = None
    key_url: str | None = None
    limitations: tuple[str, ...] = ()
    source: str = ""
    model_defaults: dict[str, bool] = {}
    models: tuple[KnownModel, ...] = ()
    models_from: Literal["catalog"] | None = None

    def known(self, model_id: str) -> KnownModel | None:
        return next((m for m in self.models if m.id == model_id), None)


def _from_catalog(entry: dict[str, Any]) -> KnownModel:
    renamed = {
        "temperature": entry.get("temperature", True), "stop": entry.get("stop", True),
        "tools": entry.get("tools", False), "tool_choice": entry.get("tool_choice", False),
        "json_mode": entry.get("json_mode", False), "json_schema": entry.get("json_schema", False),
    }  # fmt: skip
    chat = entry.get("kind", "chat") == "chat"
    return KnownModel(
        id=entry["id"],
        name=entry["name"],
        kind=entry.get("kind", "chat"),
        context_window=entry["context_window"],
        max_output_tokens=entry["max_output_tokens"],
        streaming_tools=renamed["tools"],
        parallel_tools=renamed["tools"],
        strict=renamed["json_schema"],
        dimensions=None if chat else True,
        prices=(),  # catalog prices have long-context tiers, see provisioning.price_rows
        **renamed,
    )


@lru_cache
def presets() -> dict[str, Preset]:
    raw = json.loads(_PATH.read_text())["presets"]
    catalog = json.loads((_PATH.parent / "catalog.json").read_text())["providers"]
    by_slug = {p["slug"]: p["models"] for p in catalog}
    found = {}
    for entry in raw:
        if entry.get("models_from") == "catalog":
            entry["models"] = [_from_catalog(m).model_dump() for m in by_slug.get(entry["id"], [])]
        found[entry["id"]] = Preset.model_validate(entry)
    return found


@lru_cache
def read_on() -> str:
    return str(json.loads(_PATH.read_text())["read_on"])


def preset_of(kind: str, preset: str | None) -> Preset | None:
    """None for simulated providers, which have no preset."""
    return presets().get(preset or kind)


def auth_of(kind: str, preset: str | None, auth: str | None) -> str:
    if auth:
        return auth
    found = preset_of(kind, preset)
    return found.auth[0] if found else "none"
