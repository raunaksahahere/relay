"""A fast, deterministic stand-in for real provider APIs: every answer takes 50 ms.

An ASGI app run by uvicorn from the API image. Speaks the OpenAI, Anthropic, Gemini and Ollama
chat formats and the OpenAI Responses API, and lists as many models as the path asks for: /catalog/1000/v1/models.
"""

import asyncio
import json

DELAY = 0.05
WORDS = [f"word{i} " for i in range(20)]
TEXT = "".join(WORDS)


def dump(x: object) -> bytes:
    return json.dumps(x, separators=(",", ":")).encode()


def sse(*events: object, named: bool = False) -> bytes:
    out = b""
    for e in events:
        if named:
            out += b"event: " + e["type"].encode() + b"\n"  # type: ignore[index]
        out += b"data: " + (e if isinstance(e, bytes) else dump(e)) + b"\n\n"
    return out


USAGE = {"prompt_tokens": 12, "completion_tokens": 20, "total_tokens": 32}
CALL = {"id": "call_1", "type": "function",
        "function": {"name": "weather", "arguments": '{"city":"Delhi"}'}}  # fmt: skip
OPENAI = dump({
    "id": "x", "object": "chat.completion", "model": "bench", "usage": USAGE,
    "choices": [{"index": 0, "message": {"role": "assistant", "content": TEXT},
                 "finish_reason": "stop"}],
})  # fmt: skip
OPENAI_TOOL = dump({
    "id": "x", "object": "chat.completion", "model": "bench", "usage": USAGE,
    "choices": [{"index": 0, "message": {"role": "assistant", "content": None,
                                         "tool_calls": [CALL]}, "finish_reason": "tool_calls"}],
})  # fmt: skip
OPENAI_STREAM = sse(
    *({"choices": [{"index": 0, "delta": {"content": w}, "finish_reason": None}]} for w in WORDS),
    {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
    {"choices": [], "usage": USAGE}, b"[DONE]",
)  # fmt: skip
ANTHROPIC = dump({
    "id": "m", "type": "message", "role": "assistant", "model": "bench",
    "content": [{"type": "text", "text": TEXT}], "stop_reason": "end_turn",
    "usage": {"input_tokens": 12, "output_tokens": 20},
})  # fmt: skip
ANTHROPIC_STREAM = sse(
    {"type": "message_start", "message": {"usage": {"input_tokens": 12, "output_tokens": 1}}},
    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
    *({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": w}}
      for w in WORDS),
    {"type": "content_block_stop", "index": 0},
    {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 20}},
    {"type": "message_stop"}, named=True,
)  # fmt: skip


def response(item: dict, status: str = "completed") -> dict:
    usage = {"input_tokens": 12, "output_tokens": 20, "total_tokens": 32,
             "input_tokens_details": {"cached_tokens": 0},
             "output_tokens_details": {"reasoning_tokens": 0}}  # fmt: skip
    return {"id": "resp_1", "object": "response", "created_at": 1, "model": "bench",
            "status": status, "output": [item] if status == "completed" else [],
            "usage": usage if status == "completed" else None}  # fmt: skip


MESSAGE = {"id": "msg_1", "type": "message", "role": "assistant", "status": "completed",
           "content": [{"type": "output_text", "text": TEXT, "annotations": []}]}  # fmt: skip
FUNCTION = {"id": "fc_1", "type": "function_call", "status": "completed", "call_id": "call_1",
            "name": "weather", "arguments": '{"city":"Delhi"}'}  # fmt: skip
RESPONSE, RESPONSE_TOOL = dump(response(MESSAGE)), dump(response(FUNCTION))
# Relay refuses text that is not JSON when a format was asked for.
SHAPED = {"type": "output_text", "text": dump({"summary": TEXT}).decode(), "annotations": []}
RESPONSE_JSON = dump(response(MESSAGE | {"content": [SHAPED]}))
PLACE = {"item_id": "msg_1", "output_index": 0, "content_index": 0}
RESPONSE_STREAM = sse(
    *(e | {"sequence_number": i} for i, e in enumerate((
        {"type": "response.created", "response": response(MESSAGE, "in_progress")},
        {"type": "response.output_item.added", "output_index": 0,
         "item": MESSAGE | {"status": "in_progress", "content": []}},
        {"type": "response.content_part.added", **PLACE,
         "part": {"type": "output_text", "text": "", "annotations": []}},
        *({"type": "response.output_text.delta", **PLACE, "delta": w} for w in WORDS),
        {"type": "response.output_text.done", **PLACE, "text": TEXT},
        {"type": "response.content_part.done", **PLACE, "part": MESSAGE["content"][0]},
        {"type": "response.output_item.done", "output_index": 0, "item": MESSAGE},
        {"type": "response.completed", "response": response(MESSAGE)},
    ))), named=True,
)  # fmt: skip
GEMINI_USAGE = {"promptTokenCount": 12, "candidatesTokenCount": 20, "totalTokenCount": 32}


def gemini(text: str, finish: str | None = None) -> dict:
    candidate = {"index": 0, "content": {"role": "model", "parts": [{"text": text}]}}
    if finish:
        candidate["finishReason"] = finish
    return {"candidates": [candidate], "usageMetadata": GEMINI_USAGE}


GEMINI = dump(gemini(TEXT, "STOP"))
GEMINI_STREAM = sse(*(gemini(w) for w in WORDS[:-1]), gemini(WORDS[-1], "STOP"))
OLLAMA = dump({"model": "bench", "message": {"role": "assistant", "content": TEXT}, "done": True,
               "done_reason": "stop", "prompt_eval_count": 12, "eval_count": 20})  # fmt: skip


def catalog(size: int) -> bytes:
    rows = [{"id": f"vendor/model-{i:05}", "object": "model", "context_length": 32768,
             "owned_by": "bench"} for i in range(size)]  # fmt: skip
    return dump({"object": "list", "data": rows})


def answer(path: str, body: dict) -> tuple[bytes, bool]:
    stream = bool(body.get("stream"))
    if path.endswith("/chat/completions"):
        if body.get("tools"):
            return OPENAI_TOOL, False
        return (OPENAI_STREAM, True) if stream else (OPENAI, False)
    if path.endswith("/responses"):
        if body.get("tools"):
            return RESPONSE_TOOL, False
        if (body.get("text") or {}).get("format", {}).get("type", "text") != "text":
            return RESPONSE_JSON, False
        return (RESPONSE_STREAM, True) if stream else (RESPONSE, False)
    if path.endswith("/messages"):
        return (ANTHROPIC_STREAM, True) if stream else (ANTHROPIC, False)
    if "generateContent" in path:
        return GEMINI, False
    if "streamGenerateContent" in path:
        return GEMINI_STREAM, True
    return OLLAMA, False


async def app(scope, receive, send) -> None:  # type: ignore[no-untyped-def]
    if scope["type"] != "http":
        return
    path, body, more = scope["path"], b"", True
    while more:
        message = await receive()
        body += message.get("body", b"")
        more = message.get("more_body", False)
    if scope["method"] == "GET":
        size = int(path.split("/")[2]) if path.startswith("/catalog/") else 1
        raw, stream = catalog(size), False
    else:
        await asyncio.sleep(DELAY)
        raw, stream = answer(path, json.loads(body))
    kind = b"text/event-stream" if stream else b"application/json"
    headers = [(b"content-type", kind), (b"content-length", str(len(raw)).encode())]
    await send({"type": "http.response.start", "status": 200, "headers": headers})
    await send({"type": "http.response.body", "body": raw})
