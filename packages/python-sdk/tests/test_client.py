import json
from decimal import Decimal

import httpx
import pytest

from relay_sdk import (
    APIConnectionError,
    APIError,
    AsyncRelay,
    AuthenticationError,
    BudgetExceededError,
    ProviderError,
    RateLimitError,
    Relay,
    RelayError,
    StreamInterruptedError,
)

HI = [{"role": "user", "content": "Hi"}]
META = {
    "request_id": "r1", "provider": "openai-sim", "model": "sim-gpt-small", "attempts": 2,
    "fallback_count": 1, "cache": "miss", "cost_usd": "0.000123", "cost_status": "metered",
    "latency_ms": 12.5, "ttft_ms": None,
}  # fmt: skip
USAGE = {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}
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
