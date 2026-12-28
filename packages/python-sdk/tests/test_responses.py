import asyncio
import json

import httpx
import pytest

from relay_sdk import (
    AsyncRelay,
    Relay,
    StreamInterruptedError,
    image_part,
    input_image,
    input_text,
    text_part,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"rest"
HEADERS = {
    "X-Relay-Request-Id": "r1", "X-Relay-Provider": "anthropic-sim", "X-Relay-Model": "m",
    "X-Relay-Upstream-Api": "chat", "X-Relay-Fallback-Count": "1",
}  # fmt: skip
CALL = {"type": "function_call", "call_id": "c1", "name": "add", "arguments": "{}"}
DONE = {
    "status": "completed",
    "output": [
        {"type": "reasoning", "summary": []},
        {"type": "message", "content": [{"type": "output_text", "text": "Hello"}]},
        CALL,
    ],
    "usage": {
        "input_tokens": 3, "output_tokens": 9, "total_tokens": 12,
        "output_tokens_details": {"reasoning_tokens": 5},
    },
}  # fmt: skip


def delta(text: str) -> dict:
    return {"type": "response.output_text.delta", "delta": text}


def sse(*events: dict) -> bytes:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


FULL = sse(
    {"type": "response.created", "response": {}}, delta("Hel"), delta("lo"),
    {"type": "response.completed", "response": DONE},
)  # fmt: skip


def mock(answer: httpx.Response, seen: dict | None = None) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.update(path=request.url.path, body=json.loads(request.content))
        return answer

    return httpx.MockTransport(handler)


def test_respond_sends_only_what_was_set_and_parses_the_answer():
    seen: dict = {}
    answer = httpx.Response(200, json=DONE, headers=HEADERS)
    with Relay("k", "http://relay", transport=mock(answer, seen)) as relay:
        got = relay.respond("relay/auto", "Hi", effort="low", text_format={"type": "json_object"})
    assert seen["path"] == "/v1/responses"
    assert seen["body"] == {
        "model": "relay/auto", "input": "Hi", "store": False,
        "reasoning": {"effort": "low"}, "text": {"format": {"type": "json_object"}},
    }  # fmt: skip
    assert (got.text, got.status, got.provider, got.upstream_api) == (
        "Hello", "completed", "anthropic-sim", "chat",
    )  # fmt: skip
    assert (got.usage.completion_tokens, got.usage.reasoning_tokens) == (9, 5)
    assert (got.request_id, got.fallback_count) == ("r1", 1)
    assert got.tool_calls[0].name == "add" and got.output == DONE["output"]


def test_a_stream_yields_events_and_then_the_answer():
    answer = httpx.Response(200, content=FULL, headers=HEADERS)
    with Relay("k", "http://relay", transport=mock(answer)) as relay:
        events = list(relay.stream_response("m", [{"role": "user", "content": "Hi"}]))
    assert [e.type for e in events][:2] == ["response.created", "response.output_text.delta"]
    assert "".join(e.text for e in events) == "Hello"
    assert events[-1].response and events[-1].response.text == "Hello"


@pytest.mark.parametrize(
    ("end", "code"),
    [
        ([], "eof"),
        ([{"type": "response.failed", "response": {"error": {"code": "x", "message": "m"}}}], "x"),
        ([{"type": "error", "code": "y", "message": "m"}], "y"),
    ],
)
def test_a_broken_stream_is_never_a_complete_answer(end: list[dict], code: str):
    answer = httpx.Response(200, content=sse(delta("Hel"), *end), headers=HEADERS)
    with (
        Relay("k", "http://relay", transport=mock(answer)) as relay,
        pytest.raises(StreamInterruptedError) as caught,
    ):
        list(relay.stream_response("m", "Hi"))
    assert (caught.value.partial, caught.value.code) == ("Hel", code)
    assert caught.value.request_id == "r1"


def test_async_answers_streams_and_cancels():
    class Endless(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            while True:
                yield sse(delta("x"))
                await asyncio.sleep(0)

        async def aclose(self) -> None:
            self.closed = True

    async def run() -> None:
        answer = httpx.Response(200, json=DONE, headers=HEADERS)
        async with AsyncRelay("k", "http://relay", transport=mock(answer)) as relay:
            assert (await relay.respond("m", "Hi")).text == "Hello"
        answer = httpx.Response(200, content=FULL, headers=HEADERS)
        async with AsyncRelay("k", "http://relay", transport=mock(answer)) as relay:
            events = [e async for e in relay.stream_response("m", "Hi")]
            assert events[-1].response is not None
        body = Endless()
        answer = httpx.Response(200, stream=body, headers=HEADERS)
        async with AsyncRelay("k", "http://relay", transport=mock(answer)) as relay:
            stream = relay.stream_response("m", "Hi")
            assert (await anext(stream)).text == "x"
            await stream.aclose()
            assert body.closed, "Relay sees the closed connection and cancels the call"

    asyncio.run(run())


def test_images_become_data_urls():
    url = "data:image/png;base64,iVBORw0KGgpyZXN0"
    assert image_part(PNG) == {"type": "image_url", "image_url": {"url": url}}
    assert input_image(PNG, "low") == {"type": "input_image", "image_url": url, "detail": "low"}
    assert input_image(b"\xff\xd8\xff")["image_url"].startswith("data:image/jpeg")
    assert (text_part("a")["type"], input_text("a")["type"]) == ("text", "input_text")
    with pytest.raises(ValueError, match="PNG and JPEG"):
        input_image(b"GIF89a")
