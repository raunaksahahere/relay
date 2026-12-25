"""Contract tests: recorded wire formats in, normalized results out. No network."""

import json
from uuid import uuid4

import httpx
import pytest

from app.providers.anthropic import AnthropicAdapter
from app.providers.base import CallContext, ChatMessage, ErrorClass, ProviderError, ProviderRequest
from app.providers.ollama import OllamaAdapter
from app.providers.openai import OpenAIAdapter

REQUEST = ProviderRequest(
    "model-x",
    (ChatMessage("system", "Be brief"), ChatMessage("user", "Hi")),
    64,
    stop=("END",),
)
CTX = CallContext(uuid4(), "p", "https://upstream.test", "sk-secret-value", 5)


def adapter(cls, status=200, body=None, headers=None, error=None):
    seen = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if error:
            raise error
        content = body if isinstance(body, str) else json.dumps(body)
        return httpx.Response(status, content=content, headers=headers)

    return cls(httpx.AsyncClient(transport=httpx.MockTransport(handle))), seen


def sent(seen) -> dict:
    return json.loads(seen[0].content)


async def collect(a, req=REQUEST):
    text, finish, usage = "", None, None
    async for e in a.stream(req, CTX):
        text, finish, usage = text + e.text, e.finish_reason or finish, e.usage or usage
    return text, finish, usage


def sse(*events) -> str:
    return "".join(f"data: {e if isinstance(e, str) else json.dumps(e)}\n\n" for e in events)


# --- OpenAI ------------------------------------------------------------------

OPENAI_OK = {
    "id": "chatcmpl-1", "object": "chat.completion", "created": 1, "model": "model-x",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "Hello", "refusal": None},
                 "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 9, "completion_tokens": 12, "total_tokens": 21,
              "completion_tokens_details": {"reasoning_tokens": 7}},
}  # fmt: skip


async def test_openai_chat():
    a, seen = adapter(OpenAIAdapter, body=OPENAI_OK)
    r = await a.chat(REQUEST, CTX)
    assert (r.text, r.finish_reason) == ("Hello", "stop")
    assert (r.usage.input_tokens, r.usage.output_tokens) == (9, 12)
    assert seen[0].url == "https://upstream.test/v1/chat/completions"
    assert seen[0].headers["authorization"] == "Bearer sk-secret-value"
    body = sent(seen)
    assert body["max_completion_tokens"] == 64 and "max_tokens" not in body
    assert body["stop"] == ["END"] and "temperature" not in body


async def test_openai_custom_temperature_turns_reasoning_off():
    a, seen = adapter(OpenAIAdapter, body=OPENAI_OK)
    await a.chat(ProviderRequest("m", REQUEST.messages, 5, temperature=0.2), CTX)
    assert sent(seen)["temperature"] == 0.2 and sent(seen)["reasoning_effort"] == "none"


async def test_openai_stream():
    def chunk(delta, finish=None):
        return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}], "usage": None}

    body = sse(chunk({"role": "assistant", "content": ""}), chunk({"content": "Hel"}),
               chunk({"content": "lo"}), chunk({}, "length"),
               {"choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 2}}, "[DONE]")  # fmt: skip
    a, seen = adapter(OpenAIAdapter, body=body)
    text, finish, usage = await collect(a)
    assert (text, finish, usage.output_tokens) == ("Hello", "length", 2)
    assert sent(seen)["stream_options"] == {"include_usage": True}


@pytest.mark.parametrize(
    ("status", "error", "kind"),
    [
        (401, {"code": "invalid_api_key"}, ErrorClass.INVALID_CREDENTIALS),
        (429, {"code": "rate_limit_exceeded"}, ErrorClass.RATE_LIMITED),
        (429, {"code": "insufficient_quota"}, ErrorClass.INVALID_CREDENTIALS),
        (400, {"code": "context_length_exceeded"}, ErrorClass.INVALID_REQUEST),
        (400, {"code": "unsupported_parameter"}, ErrorClass.UNSUPPORTED),
        (400, {"code": "content_policy_violation"}, ErrorClass.CONTENT_POLICY),
        (404, {"code": "model_not_found"}, ErrorClass.UNSUPPORTED),
        (500, {}, ErrorClass.INTERNAL),
        (503, {}, ErrorClass.UNAVAILABLE),
    ],
)
async def test_openai_errors(status, error, kind):
    a, _ = adapter(OpenAIAdapter, status, {"error": {"message": "nope", **error}})
    with pytest.raises(ProviderError) as e:
        await a.chat(REQUEST, CTX)
    assert e.value.kind == kind and not e.value.may_have_executed


# --- Anthropic ---------------------------------------------------------------

ANTHROPIC_OK = {
    "id": "msg_1", "type": "message", "role": "assistant", "model": "model-x",
    "content": [{"type": "thinking", "thinking": "hidden", "signature": "s"},
                {"type": "text", "text": "Hello"}],
    "stop_reason": "end_turn", "stop_sequence": None,
    "usage": {"input_tokens": 9, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 3,
              "output_tokens": 5},
}  # fmt: skip


async def test_anthropic_chat():
    a, seen = adapter(AnthropicAdapter, body=ANTHROPIC_OK)
    r = await a.chat(REQUEST, CTX)
    assert (r.text, r.finish_reason) == ("Hello", "stop")
    assert (r.usage.input_tokens, r.usage.output_tokens) == (12, 5)
    assert seen[0].headers["x-api-key"] == "sk-secret-value"
    assert seen[0].headers["anthropic-version"] == "2026-10-21"
    body = sent(seen)
    assert body["system"] == "Be brief" and body["max_tokens"] == 64
    assert body["messages"] == [{"role": "user", "content": "Hi"}]
    assert body["stop_sequences"] == ["END"] and "temperature" not in body


async def test_anthropic_stream():
    body = sse(
        {"type": "message_start", "message": {"usage": {"input_tokens": 9, "output_tokens": 1}}},
        {"type": "ping"},
        {"type": "content_block_delta", "index": 0,
         "delta": {"type": "thinking_delta", "thinking": "x"}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Hel"}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "lo"}},
        {"type": "message_delta", "delta": {"stop_reason": "max_tokens"},
         "usage": {"output_tokens": 6}},
        {"type": "message_stop"},
    )  # fmt: skip
    a, _ = adapter(AnthropicAdapter, body=body)
    text, finish, usage = await collect(a)
    assert (text, finish) == ("Hello", "length")
    assert (usage.input_tokens, usage.output_tokens) == (9, 6)


@pytest.mark.parametrize(
    ("status", "type_", "kind"),
    [
        (401, "authentication_error", ErrorClass.INVALID_CREDENTIALS),
        (402, "billing_error", ErrorClass.INVALID_CREDENTIALS),
        (400, "invalid_request_error", ErrorClass.INVALID_REQUEST),
        (404, "not_found_error", ErrorClass.UNSUPPORTED),
        (429, "rate_limit_error", ErrorClass.RATE_LIMITED),
        (500, "api_error", ErrorClass.INTERNAL),
        (504, "timeout_error", ErrorClass.TIMEOUT),
        (529, "overloaded_error", ErrorClass.UNAVAILABLE),
        (529, "something_new", ErrorClass.UNAVAILABLE),
    ],
)
async def test_anthropic_errors(status, type_, kind):
    a, _ = adapter(
        AnthropicAdapter, status, {"type": "error", "error": {"type": type_, "message": "m"}}
    )
    with pytest.raises(ProviderError) as e:
        await a.chat(REQUEST, CTX)
    assert e.value.kind == kind


async def test_anthropic_error_event_inside_a_stream():
    body = sse({"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}})
    a, _ = adapter(AnthropicAdapter, body=body)
    with pytest.raises(ProviderError) as e:
        await collect(a)
    assert e.value.kind == ErrorClass.UNAVAILABLE


# --- Ollama ------------------------------------------------------------------

OLLAMA_OK = {"model": "model-x", "message": {"role": "assistant", "content": "Hello"},
             "done": True, "done_reason": "stop", "prompt_eval_count": 9, "eval_count": 5}  # fmt: skip


async def test_ollama_chat():
    a, seen = adapter(OllamaAdapter, body=OLLAMA_OK)
    r = await a.chat(ProviderRequest("m", REQUEST.messages, 64, temperature=0.5), CTX)
    assert (r.text, r.usage.input_tokens, r.usage.output_tokens) == ("Hello", 9, 5)
    assert sent(seen)["options"] == {"num_predict": 64, "temperature": 0.5}
    assert "authorization" not in seen[0].headers


async def test_ollama_stream():
    lines = [{"message": {"content": "Hel"}, "done": False}, {"message": {"content": "lo"}, "done": False},
             {"message": {"content": ""}, "done": True, "done_reason": "length", "eval_count": 2}]  # fmt: skip
    a, _ = adapter(OllamaAdapter, body="\n".join(map(json.dumps, lines)))
    text, finish, usage = await collect(a)
    assert (text, finish, usage.input_tokens, usage.output_tokens) == ("Hello", "length", 0, 2)


async def test_ollama_missing_model():
    a, _ = adapter(OllamaAdapter, 404, {"error": "model 'x' not found"})
    with pytest.raises(ProviderError) as e:
        await a.chat(REQUEST, CTX)
    assert e.value.kind == ErrorClass.UNSUPPORTED and "not found" in e.value.message


# --- behaviour shared by all HTTP adapters -----------------------------------

ALL = pytest.mark.parametrize("cls", [OpenAIAdapter, AnthropicAdapter, OllamaAdapter])


@ALL
@pytest.mark.parametrize(
    ("error", "kind", "executed"),
    [
        (httpx.ConnectError("x"), ErrorClass.CONNECTION, False),
        (httpx.ConnectTimeout("x"), ErrorClass.CONNECTION, False),
        (httpx.ReadTimeout("x"), ErrorClass.TIMEOUT, True),
        (httpx.RemoteProtocolError("x"), ErrorClass.CONNECTION, True),
    ],
)
async def test_transport_errors_say_whether_the_call_may_have_run(cls, error, kind, executed):
    a, _ = adapter(cls, error=error)
    for call in (a.chat(REQUEST, CTX), collect(a)):
        with pytest.raises(ProviderError) as e:
            await call
        assert (e.value.kind, e.value.may_have_executed) == (kind, executed)


@ALL
async def test_truncated_stream_is_an_error(cls):
    a, _ = adapter(cls, body="")
    with pytest.raises(ProviderError) as e:
        await collect(a)
    assert e.value.may_have_executed


@ALL
async def test_html_error_page(cls):
    a, _ = adapter(cls, 502, "<html>Bad gateway</html>", {"retry-after": "3"})
    with pytest.raises(ProviderError) as e:
        await a.chat(REQUEST, CTX)
    assert e.value.retry_after == 3 and "<html" not in e.value.message


@ALL
async def test_credentials_are_redacted_from_error_text(cls):
    a, _ = adapter(cls, 400, {"error": {"message": "Bad key sk-secret-value-123"},
                              "type": "error"} if cls is not OllamaAdapter else {"error": "sk-secret-value-123"})  # fmt: skip
    with pytest.raises(ProviderError) as e:
        await a.chat(REQUEST, CTX)
    assert "sk-secret" not in e.value.message


@pytest.mark.parametrize(
    ("cls", "path", "body", "models"),
    [
        (OpenAIAdapter, "/v1/models", {"data": [{"id": "b"}, {"id": "a"}]}, ["a", "b"]),
        (AnthropicAdapter, "/v1/models", {"data": [{"id": "a"}]}, ["a"]),
        (OllamaAdapter, "/api/tags", {"models": [{"name": "a:1b"}]}, ["a:1b"]),
    ],
)
async def test_model_listing_and_health_are_free_reads(cls, path, body, models):
    a, seen = adapter(cls, body=body)
    assert await a.list_models(CTX) == models
    assert (await a.health(CTX)).healthy
    assert all(r.method == "GET" for r in seen) and seen[0].url.path == path
