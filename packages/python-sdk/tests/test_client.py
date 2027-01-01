import json
from decimal import Decimal
from importlib.metadata import version

import httpx
import pytest

from relay_sdk import (
    APIConnectionError,
    APIError,
    AsyncRelay,
    AuthenticationError,
    BudgetExceededError,
    Prompt,
    ProviderError,
    RateLimitError,
    Relay,
    RelayError,
    StreamInterruptedError,
)
from relay_sdk._client import _options
from relay_sdk._stream import StreamParser
from relay_sdk._types import parse_response

HI = [{"role": "user", "content": "Hi"}]
META = {
    "request_id": "r1", "provider": "openai-sim", "model": "sim-gpt-small", "attempts": 2,
    "fallback_count": 1, "cache": "miss", "cost_usd": "0.000123", "cost_status": "metered",
    "latency_ms": 12.5, "ttft_ms": None,
}  # fmt: skip
USAGE = {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}
TAIL = {"usage": USAGE, "relay": META}
BODY = {
    "choices": [{"message": {"content": "Hello"}, "finish_reason": "stop"}],
    "usage": USAGE,
    "relay": META,
}


def sse(*events: object, done: bool = True) -> bytes:
    lines = [f"data: {json.dumps(e)}\n\n" for e in events]
    return "".join([*lines, "data: [DONE]\n\n" if done else ""]).encode()


def delta(text: str, finish: str | None = None) -> dict:
    return {"choices": [{"delta": {"content": text}, "finish_reason": finish}]}


FULL = sse(delta("Hel"), delta("lo", "stop"), {"choices": [], "usage": USAGE, "relay": META})


def client(handler) -> Relay:
    return Relay("k", "http://relay/v1/", transport=httpx.MockTransport(handler))


def test_chat_sends_only_what_was_set_and_parses_the_answer():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(url=str(request.url), auth=request.headers["Authorization"])
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=BODY)

    with client(handler) as relay:
        answer = relay.chat("relay/auto", HI, temperature=0, strategy="lowest_cost")
    assert seen["url"] == "http://relay/v1/chat/completions"
    assert seen["auth"] == "Bearer k"
    assert seen["body"] == {
        "model": "relay/auto", "messages": HI, "temperature": 0,
        "relay": {"strategy": "lowest_cost"},
    }  # fmt: skip
    assert answer.content == "Hello"
    assert answer.cost == Decimal("0.000123")
    assert (answer.provider, answer.fallback_count, answer.usage.total_tokens) == (
        "openai-sim", 1, 7,
    )  # fmt: skip


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (400, APIError), (401, AuthenticationError), (402, BudgetExceededError),
        (429, RateLimitError), (502, ProviderError), (504, ProviderError),
    ],
)  # fmt: skip
def test_errors_map_to_types(status, kind):
    def handler(_: httpx.Request) -> httpx.Response:
        error = {"message": "No", "code": "some_code", "param": None}
        headers = {"X-Relay-Request-Id": "r9", "Retry-After": "3"}
        return httpx.Response(status, json={"error": error}, headers=headers)

    with client(handler) as relay, pytest.raises(kind) as info:
        relay.chat("m", HI)
    e = info.value
    assert (e.status, e.code, e.request_id, e.retry_after) == (status, "some_code", "r9", 3.0)


def test_an_error_page_from_a_proxy_is_still_an_api_error():
    with (
        client(lambda _: httpx.Response(502, text="<html>")) as relay,
        pytest.raises(ProviderError, match="HTTP 502"),
    ):
        relay.chat("m", HI)


def test_network_failures_and_missing_key(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    with client(handler) as relay:
        with pytest.raises(APIConnectionError, match="ReadTimeout"):
            relay.chat("m", HI)
        with pytest.raises(APIConnectionError):
            list(relay.stream("m", HI))
    monkeypatch.delenv("RELAY_API_KEY", raising=False)
    with pytest.raises(RelayError, match="RELAY_API_KEY"):
        Relay()


def test_stream_ends_with_the_complete_response():
    with client(lambda _: httpx.Response(200, content=b": ping\n\n" + FULL)) as relay:
        chunks = list(relay.stream("m", HI))
    assert [c.content for c in chunks] == ["Hel", "lo", ""]
    final = chunks[-1].response
    assert final is not None
    assert (final.content, final.finish_reason, final.usage.total_tokens) == ("Hello", "stop", 7)


@pytest.mark.parametrize(
    "tail", [sse({"error": {"message": "cut", "code": "stream_interrupted"}}, done=False), b""]
)
def test_a_cut_stream_raises_and_keeps_the_partial_text(tail):
    content = sse(delta("Hel"), done=False) + tail
    with (
        client(lambda _: httpx.Response(200, content=content)) as relay,
        pytest.raises(StreamInterruptedError) as info,
    ):
        list(relay.stream("m", HI))
    assert info.value.partial == "Hel"


async def test_async_client():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "relay/auto", "owned_by": "relay"}]})
        if json.loads(request.content).get("stream"):
            return httpx.Response(200, content=FULL)
        return httpx.Response(200, json=BODY)

    async with AsyncRelay("k", "http://relay", transport=httpx.MockTransport(handler)) as relay:
        assert (await relay.chat("m", HI)).content == "Hello"
        assert [c.content async for c in relay.stream("m", HI)] == ["Hel", "lo", ""]
        assert [m.id for m in await relay.models()] == ["relay/auto"]


async def test_async_errors():
    transport = httpx.MockTransport(lambda _: httpx.Response(402, json={"error": {"message": "x"}}))
    async with AsyncRelay("k", "http://relay", transport=transport) as relay:
        with pytest.raises(BudgetExceededError):
            await relay.chat("m", HI)
        with pytest.raises(BudgetExceededError):
            _ = [c async for c in relay.stream("m", HI)]


TOOLS = [{"type": "function", "function": {"name": "f"}}]


def test_tool_calls_come_back_and_can_be_returned():
    seen = {}
    call = {"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}
    body = BODY | {
        "choices": [
            {"message": {"content": None, "tool_calls": [call]}, "finish_reason": "tool_calls"}
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return httpx.Response(200, json=body)

    with client(handler) as relay:
        answer = relay.chat("m", HI, tools=TOOLS, tool_choice="required", parallel_tool_calls=False)
    assert seen["tools"] == TOOLS and seen["tool_choice"] == "required"
    assert seen["parallel_tool_calls"] is False and "response_format" not in seen
    assert [(c.id, c.name, c.arguments) for c in answer.tool_calls] == [("c1", "f", "{}")]
    assert answer.content == "" and answer.finish_reason == "tool_calls"
    assert answer.message == {"role": "assistant", "content": None, "tool_calls": [call]}


def test_streamed_tool_calls_are_reassembled():
    def piece(index: int, arguments: str, **named: str) -> dict:
        function = {"arguments": arguments} | ({"name": named["name"]} if named else {})
        call = {"index": index, "function": function} | ({"id": named["id"]} if named else {})
        return {"choices": [{"delta": {"tool_calls": [call]}, "finish_reason": None}]}

    stream = sse(
        piece(0, "", id="a", name="f"),
        piece(1, "{}", id="b", name="g"),
        piece(0, '{"x":'),
        piece(0, "1}"),
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}], "relay": META},
        {"choices": [], "usage": USAGE},
    )
    with client(lambda r: httpx.Response(200, content=stream)) as relay:
        (last,) = list(relay.stream("m", HI, tools=TOOLS))
    assert last.response is not None
    assert [(c.id, c.name, c.arguments) for c in last.response.tool_calls] == [
        ("a", "f", '{"x":1}'),
        ("b", "g", "{}"),
    ]


def test_embeddings():
    seen = {}
    body = {
        "data": [{"embedding": [0.5]}, {"embedding": [1.0]}],
        "usage": {"prompt_tokens": 2, "total_tokens": 2},
        "relay": META,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(path=request.url.path, body=json.loads(request.content))
        return httpx.Response(200, json=body)

    with client(handler) as relay:
        result = relay.embed("m", ["a", "b"], dimensions=1)
    assert seen == {
        "path": "/v1/embeddings",
        "body": {"model": "m", "input": ["a", "b"], "dimensions": 1},
    }
    assert result.embeddings == [[0.5], [1.0]]
    assert result.usage.total_tokens == 2 and result.cost == Decimal("0.000123")


async def test_async_embeddings():
    body = {"data": [], "usage": {"prompt_tokens": 0, "total_tokens": 0}, "relay": META}
    transport = httpx.MockTransport(lambda r: httpx.Response(200, json=body))
    async with AsyncRelay("k", transport=transport) as relay:
        assert (await relay.embed("m", "x")).embeddings == []


def test_what_the_provider_attached_to_a_call_goes_back_with_it():
    signed = {"google": {"thought_signature": "c2lnbmVk"}}
    call = {
        "id": "call_1",
        "type": "function",
        "function": {"name": "f", "arguments": "{}"},
        "extra_content": signed,
    }
    message = {"role": "assistant", "content": None, "tool_calls": [call]}
    whole = parse_response(
        {**TAIL, "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls"}]}
    )
    assert whole.message["tool_calls"] == [call]

    parser = StreamParser("r")
    delta = {"tool_calls": [{"index": 0, **call}]}
    first = {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]}
    parser.feed("data: " + json.dumps(first))
    parser.feed("data: " + json.dumps({**TAIL, "choices": []}))
    last = parser.feed("data: [DONE]")
    assert last and last.response and last.response.message["tool_calls"] == [call]


def test_a_prompt_of_the_team_needs_no_messages():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=BODY)

    prompt: Prompt = {"name": "support", "label": "staging", "variables": {"question": "Why?"}}
    client(handler).chat("relay/auto", prompt=prompt, strategy="priority")
    assert seen == [
        {"model": "relay/auto", "messages": [], "relay": {"strategy": "priority", "prompt": prompt}}
    ]


def test_the_semantic_cache_is_asked_for_by_name_only():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content).get("relay"))
        return httpx.Response(200, json=BODY)

    client(handler).chat("m", HI)
    client(handler).chat("m", HI, cache="use")
    client(handler).chat("m", HI, temperature=0, semantic_cache=True)
    assert seen == [None, {"cache": "use"}, {"semantic_cache": True}]


def test_the_client_says_which_version_it_is():
    agent = _options("rk-test", None, 1.0)["headers"]["User-Agent"]
    assert agent == f"relay-gateway-sdk/{version('relay-gateway-sdk')}"
