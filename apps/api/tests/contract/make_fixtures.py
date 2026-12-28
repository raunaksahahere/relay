"""Records the Python engine's pure behaviour as fixtures for the Rust unit tests.

    uv run python -m tests.contract.make_fixtures

Keys and tokens here are made up for this file and used nowhere else.
"""

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any
from uuid import UUID

from cryptography.fernet import Fernet, MultiFernet

from app.caching.response_cache import cache_digest
from app.core.config import Settings
from app.core.errors import RelayError
from app.core.money import Price, micro_to_usd
from app.core.tokens import estimate_messages
from app.providers.base import CallContext, ChatMessage, ProviderError, ProviderRequest, ToolCall
from app.providers.mock import Fault, MockAdapter, _answer, _vector
from app.schemas.chat import parse_chat_request
from app.schemas.embeddings import parse_embedding_request
from app.security.crypto import Secrets
from app.security.redaction import redact_text
from app.services.gateway import _cache_message

OUT = Path(__file__).resolve().parents[3] / "gateway" / "tests" / "fixtures"
SECRET = "fixture-secret-key-that-is-long-enough"
OLD, NEW = (Fernet.generate_key().decode() for _ in range(2))
USER = [{"role": "user", "content": "Hi"}]


def request(**extra: Any) -> dict[str, Any]:
    return {"model": "relay/auto", "messages": USER, **extra}


BODIES: list[Any] = [
    request(),
    [], "text", None, 5, {},
    {"model": "relay/auto"}, {"messages": USER},
    request(model=""), request(model=5), request(model=None), request(model="x" * 161),
    request(messages=[]), request(messages="hi"), request(messages={}), request(messages=[5]),
    request(messages=[{}]), request(messages=[{"role": "user"}]),
    request(messages=[{"content": "x"}]),
    request(messages=[{"role": "tool", "content": "x"}]),
    request(messages=[{"role": 5, "content": "x"}]),
    request(messages=[{"role": "user", "content": 5}]),
    request(messages=[{"role": "user", "content": None}]),
    request(messages=[{"role": "user", "content": []}]),
    request(messages=[{"role": "user", "content": ["x"]}]),
    request(messages=[{"role": "user", "content": [{"type": "text", "text": "a"}]}]),
    request(messages=[{"role": "user", "content": [{"type": "text", "text": 5}]}]),
    request(messages=[{"role": "user", "content": [{"type": "text"}]}]),
    request(messages=[{"role": "user", "content": [{"text": "x"}]}]),
    request(messages=[{"role": "user", "content": [{"type": "image_url", "image_url": {}}]}]),
    request(messages=[{"role": "user", "content": "x", "name": "bob"}]),
    request(messages=[{"role": "user", "content": [{"type": "text", "text": "a", "x": 1}]}]),
    request(messages=[{"role": "system", "content": "x"}]),
    request(messages=[{"role": "developer", "content": "x"}, *USER]),
    request(messages=[{"role": "assistant", "content": "x"}]),
    request(messages=USER * 1001),
    request(temperature=3), request(temperature=-1), request(temperature="0.5"),
    request(temperature="warm"), request(temperature=None), request(temperature=True),
    request(temperature=[]), request(temperature=0), request(temperature=2),
    request(max_tokens=0), request(max_tokens=-5), request(max_tokens="10"),
    request(max_tokens="ten"), request(max_tokens=10.0), request(max_tokens=10.5),
    request(max_tokens=True), request(max_tokens=None), request(max_tokens={}),
    request(max_tokens=10**30), request(max_completion_tokens=0),
    request(max_tokens=5, max_completion_tokens=5),
    request(max_tokens=5, max_completion_tokens=6),
    request(stream="true"), request(stream="maybe"), request(stream=1), request(stream=2),
    request(stream=None), request(stream=0.0), request(stream=1.5), request(stream=[]),
    request(stream="OFF"), request(stream="y"),
    request(stream=True, stream_options={"include_usage": True}),
    request(stream=True, stream_options={"include_usage": "no"}),
    request(stream=True, stream_options={"x": 1}), request(stream=True, stream_options=5),
    request(stream_options={"include_usage": True}), request(stream_options={}),
    request(stream_options=None),
    request(stop="END"), request(stop=""), request(stop=["a", "b"]), request(stop=[]),
    request(stop=["a"] * 5), request(stop=[5]), request(stop=5), request(stop=None),
    request(stop=[""]),
    request(n=1), request(n=2), request(n="1"), request(n=None), request(n=1.0), request(n=True),
    request(relay={}), request(relay={"strategy": "priority"}), request(relay={"strategy": "x"}),
    request(relay={"strategy": None}), request(relay={"cache": "use"}),
    request(relay={"cache": "always"}), request(relay={"cache": None}),
    request(relay={"fault": "timeout"}), request(relay=None), request(relay=5),
    request(tools=[]), request(top_p=0.5), request(seed=1, temperature=9),
    request(team_id="x"), request(fault={"mode": "timeout"}),
    request(messages=[], tools=[]), request(messages=[], temperature=9),
    request(logprobs=True),
]  # fmt: skip

FN = {"name": "f"}
TOOL = {"type": "function", "function": FN}
CALL = {"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}
ASKED = {"role": "assistant", "tool_calls": [CALL]}
ANSWER = {"role": "tool", "tool_call_id": "c1", "content": "ok"}
SCHEMA = {"type": "json_schema", "json_schema": {"name": "s", "schema": {"type": "object"}}}


def tools(**function: Any) -> dict[str, Any]:
    return request(tools=[{"type": "function", "function": {**FN, **function}}])


def talk(*messages: Any, **extra: Any) -> dict[str, Any]:
    return request(messages=[*USER, *messages], **extra)


BODIES += [
    request(tools=[TOOL]), request(tools=[TOOL, TOOL]), request(tools=None), request(tools=5),
    request(tools=[5]), request(tools=[{}]), request(tools=[{"type": "code"}]),
    request(tools=[{"type": "function"}]), request(tools=[{"type": "function", "function": 5}]),
    request(tools=[{**TOOL, "x": 1}]), request(tools=[TOOL] * 129),
    tools(name="bad name"), tools(name="a" * 65), tools(name=5), tools(description=5),
    tools(description=None, parameters=None, strict=None),
    tools(description="d", parameters={"type": "object", "default": None}, strict="yes"),
    tools(parameters=[]), tools(strict="maybe"), tools(extra=1),
    request(tools=[{"type": "function", "function": {}}]),
    request(tools=[TOOL], tool_choice="auto"), request(tools=[TOOL], tool_choice="none"),
    request(tools=[TOOL], tool_choice="required"), request(tools=[TOOL], tool_choice="any"),
    request(tools=[TOOL], tool_choice=None), request(tools=[TOOL], tool_choice=5),
    request(tools=[TOOL], tool_choice={"type": "function", "function": {"name": "f"}}),
    request(tools=[TOOL], tool_choice={"type": "function", "function": {"name": "g"}}),
    request(tools=[TOOL], tool_choice={"type": "function"}),
    request(tool_choice="auto"), request(parallel_tool_calls=True),
    request(tools=[TOOL], parallel_tool_calls=False),
    request(tools=[TOOL], parallel_tool_calls="no"),
    request(tools=[TOOL], parallel_tool_calls="x"),
    talk(ASKED, ANSWER, tools=[TOOL]), talk(ASKED, ANSWER),
    talk({**ASKED, "content": None}, ANSWER), talk({**ASKED, "content": "thinking"}, ANSWER),
    talk(ASKED), talk(ANSWER), talk(ASKED, ANSWER, ANSWER), talk(ASKED, *USER, ANSWER),
    talk(ASKED, {**ANSWER, "tool_call_id": "c2"}),
    talk({"role": "assistant"}), talk({"role": "assistant", "content": None}),
    talk({"role": "user", "content": "x", "tool_calls": [CALL]}),
    talk({"role": "user", "content": "x", "tool_call_id": "c1"}),
    talk(ASKED, {"role": "tool", "content": "x"}),
    talk({"role": "assistant", "tool_calls": []}),
    talk({"role": "assistant", "tool_calls": 5}),
    talk({"role": "assistant", "tool_calls": [5]}),
    talk({"role": "assistant", "tool_calls": [{}]}),
    talk({"role": "assistant", "tool_calls": [{**CALL, "id": ""}]}),
    talk({"role": "assistant", "tool_calls": [{**CALL, "id": "i" * 129}]}),
    talk({"role": "assistant", "tool_calls": [{**CALL, "type": "x"}]}),
    talk({"role": "assistant", "tool_calls": [{**CALL, "function": {"name": "f"}}]}),
    talk({"role": "assistant", "tool_calls": [{**CALL, "extra": 1}]}),
    talk(ASKED, {**ANSWER, "content": [{"type": "text", "text": "a"}]}),
    request(response_format={"type": "text"}), request(response_format={"type": "json_object"}),
    request(response_format=SCHEMA), request(response_format=None),
    request(response_format=5), request(response_format={}),
    request(response_format={"type": "xml"}), request(response_format={"type": "text", "x": 1}),
    request(response_format={"type": "json_schema"}),
    request(response_format={"type": "json_schema", "json_schema": 5}),
    request(response_format={"type": "json_schema", "json_schema": {}}),
    request(response_format={"type": "json_schema",
                             "json_schema": {"name": "s", "schema": 5}}),
    request(response_format={"type": "json_schema",
                             "json_schema": {**SCHEMA["json_schema"], "strict": True,
                                             "description": "d"}}),
    request(response_format={"type": "json_schema",
                             "json_schema": {**SCHEMA["json_schema"], "x": 1}}),
]  # fmt: skip

EMBEDDINGS: list[Any] = [
    {"model": "m", "input": "a"}, {"model": "m", "input": ["a", "b"]}, [], {},
    {"model": "m"}, {"input": "a"}, {"model": "", "input": "a"},
    *({"model": "m", "input": v} for v in ("", [], [""], [1], 5, None, ["a"] * 2049)),
    *({"model": "m", "input": "a", **extra} for extra in (
        {"encoding_format": "float"}, {"encoding_format": "base64"}, {"encoding_format": "hex"},
        {"dimensions": 8}, {"dimensions": 0}, {"dimensions": 9000}, {"dimensions": "4"},
        {"dimensions": None}, {"user": "u"}, {"relay": {}}, {"relay": {"strategy": "priority"}},
        {"relay": {"strategy": "x"}}, {"relay": {"cache": "use"}}, {"relay": 5},
    )),
]  # fmt: skip


def embedding_outcome(raw: Any) -> dict[str, Any]:
    try:
        b = parse_embedding_request(raw)
    except RelayError as exc:
        return {"status": exc.status, **exc.body()}
    return {
        "ok": {
            "model": b.model,
            "inputs": b.inputs,
            "base64": b.encoding_format == "base64",
            "dimensions": b.dimensions,
            "strategy": b.relay.strategy,
        }
    }


def outcome(raw: Any) -> dict[str, Any]:
    try:
        b = parse_chat_request(raw)
    except RelayError as exc:
        return {"status": exc.status, **exc.body()}
    return {
        "ok": {
            "model": b.model,
            "messages": [_cache_message(m) for m in b.messages],
            "extras": b.extras(),
            "temperature": b.temperature,
            "output_limit": b.output_limit,
            "stream": b.stream,
            "include_usage": bool(b.stream_options and b.stream_options.include_usage),
            "stop": b.stop_list,
            "strategy": b.relay.strategy,
            "cache": b.relay.cache,
        }
    }


def crypto() -> dict[str, Any]:
    base: dict[str, Any] = {
        "database_url": "postgresql+asyncpg://x/x", "redis_url": "redis://x", "secret_key": SECRET,
        "internal_key": "fixture-internal-key-that-is-long-enough",
    }  # fmt: skip
    old = Secrets(Settings(**base, encryption_keys=OLD))
    new = Secrets(Settings(**base, encryption_keys=f"{NEW},{OLD}"))
    full, lookup, digest = old.new_api_key()
    lookups = [full, "", "relay_sk_", "relay_sk_short_x", "relay_sk_000000000000_", "sk-x",
               "relay_sk_000000000000_a_b"]  # fmt: skip
    assert MultiFernet([Fernet(NEW), Fernet(OLD)]).decrypt(old.encrypt("x").encode()) == b"x"
    return {
        "secret_key": SECRET,
        "encryption_keys": f"{NEW},{OLD}",
        "only_new_key": NEW,
        "api_key": {"full": full, "prefix": lookup, "digest": digest},
        "session_digest_of_same_value": old.digest("session", full),
        "lookups": [[k, Secrets.api_key_lookup(k)] for k in lookups],
        "encrypted_with_old_key": old.encrypt("sk-disposable-old"),
        "encrypted_with_new_key": new.encrypt("sk-disposable-new"),
    }


def money() -> list[dict[str, Any]]:
    prices = [
        Price(1, 100_000, 400_000),
        Price(1, 0, 0),
        Price(2, 1_250_000, 10_000_000, 200_000, 2_500_000, 15_000_000),
        Price(3, 3, 7, 10, None, 9),
    ]
    out = []
    for p in prices:
        for tokens in [(0, 0), (1, 0), (1, 1), (10, 10), (11, 10), (200_001, 5), (12_345, 678)]:
            cost = p.cost(*tokens)
            price = [p.input_micro, p.output_micro, p.long_context_threshold, p.long_input_micro,
                     p.long_output_micro]  # fmt: skip
            out.append({"price": price, "tokens": tokens, "cost": cost, "usd": micro_to_usd(cost)})
    return out


def digests() -> list[dict[str, Any]]:
    cases = [
        {"model": "relay/auto", "messages": [["user", "Hi"]], "temperature": 0.0,
         "max_tokens": 5, "stop": [], "strategy": None},
        {"model": "m/ü", "messages": [["user", 'q"\\ \n\t\x01\x7f é 😀 \u2028']],
         "temperature": 0.7, "max_tokens": 1024, "stop": ["a", "\r"], "strategy": "balanced"},
        {"model": "m", "messages": [["user", ""]], "temperature": None, "max_tokens": 1,
         "stop": [], "strategy": None},
    ]  # fmt: skip
    return [{"version": 7 + i, "request": c, "digest": cache_digest(7 + i, c)}
            for i, c in enumerate(cases)]  # fmt: skip


def tool_mocks() -> list[dict[str, Any]]:
    """The simulated model with tools and formats: what it calls and writes."""
    schema = {
        "type": "object",
        "properties": {
            "s": {"type": "string"},
            "i": {"type": "integer"},
            "n": {"type": ["null", "number"]},
            "b": {"type": "boolean"},
            "a": {"type": "array", "items": {"enum": ["x", "y"]}},
            "o": {"properties": {"c": {"const": 7}}},
            "skipped": {"type": "string"},
        },
        "required": ["s", "i", "n", "b", "a", "o"],
    }
    weather = {"type": "function", "function": {"name": "weather", "parameters": schema}}
    clock = {"type": "function", "function": {"name": "clock"}}
    wanted = {"type": "json_schema", "json_schema": {"name": "r", "schema": schema}}
    ask = ChatMessage("user", "Use clock and weather, naïve 😀")
    call = ToolCall("c1", "clock", '{"zone":"IST"}')
    history = (ask, ChatMessage("assistant", "", (call,)),
               ChatMessage("tool", "  10:00 \n IST ", (), "c1"))  # fmt: skip
    cases: list[dict[str, Any]] = [
        {"tools": (weather, clock)},
        {"tools": (weather, clock), "parallel_tool_calls": False},
        {"tools": (weather, clock), "tool_choice": "none"},
        {"tools": (weather, clock), "tool_choice": {"type": "function",
                                                  "function": {"name": "clock"}}},
        {"tools": (weather,), "messages": history},
        {"tools": (weather,), "messages": history, "tool_choice": "required"},
        {"tools": (weather,), "max_tokens": 2},
        {"response_format": {"type": "json_object"}},
        {"response_format": wanted},
        {"response_format": wanted, "max_tokens": 3},
    ]  # fmt: skip
    out = []
    for case in cases:
        messages = case.get("messages", (ask,))
        req = ProviderRequest(
            "sim-gpt-small", messages, case.get("max_tokens", 300),
            tools=case.get("tools", ()), tool_choice=case.get("tool_choice"),
            parallel_tool_calls=case.get("parallel_tool_calls"),
            response_format=case.get("response_format"),
        )  # fmt: skip
        words, usage, finish, calls = _answer(req, "openai-sim")
        out.append({
            "messages": [asdict(m) for m in messages], "max_tokens": req.max_tokens,
            "tools": list(req.tools), "tool_choice": req.tool_choice,
            "parallel_tool_calls": req.parallel_tool_calls,
            "response_format": req.response_format, "words": words,
            "usage": [usage.input_tokens, usage.output_tokens], "finish": finish,
            "calls": [asdict(c) for c in calls],
        })  # fmt: skip
    vectors = [[_vector("sim-embed", t, n), t, n] for t in ("", "alpha 😀") for n in (1, 16, 70)]
    return [{"chat": out, "vectors": vectors}]


def mocks() -> list[dict[str, Any]]:
    out = []
    ctx_id = UUID(int=1)
    for slug, model in (("openai-sim", "sim-gpt-small"), ("ollama-sim", "sim-llama"), ("x", "y")):
        for text in ("Hello there", "", "  many   spaces \n here " * 9, "naïve 😀 " * 20):
            for limit in (300, 7, 1):
                messages = (ChatMessage("system", "Be brief"), ChatMessage("user", text))
                req = ProviderRequest(model, messages, limit)
                words, usage, finish, _ = _answer(req, slug)
                ctx = CallContext(ctx_id, slug, None, None, 1)
                out.append({
                    "slug": slug, "model": model, "max_tokens": limit,
                    "messages": [[m.role, m.content] for m in messages],
                    "words": words, "usage": [usage.input_tokens, usage.output_tokens],
                    "finish": finish,
                    "latency_ms": MockAdapter._latency(req, ctx, Fault()) * 1000,
                })  # fmt: skip
    return out


def main() -> None:
    texts = ["", "a", "ab", "naïve 😀", "x" * 1001]
    redactions = [
        "key sk-abcdef123456 bad", "Bearer abc.def-1 x", "relay_sk_000000000000_zz",
        "postgres://u:pw@host/db", "Incorrect API key provided: sk-proj-****abcd.", "nothing here",
        "bad url data:image/png;base64,iVBORw0KGgo= at input.0", "echo " + "QUJD" * 40 + "= end",
        "w" * 119,
    ]  # fmt: skip
    files = {
        "validation.json": [{"body": b, "expect": outcome(b)} for b in BODIES],
        "crypto.json": crypto(),
        "money.json": money(),
        "tokens.json": [{"messages": texts[:n], "estimate": estimate_messages(texts[:n])}
                        for n in range(len(texts) + 1)],
        "cache.json": digests(),
        "mock.json": mocks(),
        "mock_tools.json": tool_mocks(),
        "embeddings.json": [{"body": b, "expect": embedding_outcome(b)} for b in EMBEDDINGS],
        "redaction.json": [{"in": t, "out": redact_text(t)} for t in redactions],
    }  # fmt: skip
    for name, data in files.items():
        (OUT / name).write_text(json.dumps(data, indent=1) + "\n")
    assert isinstance(ProviderError, type)


if __name__ == "__main__":
    main()
