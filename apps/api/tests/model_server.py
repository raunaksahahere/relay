"""A small OpenAI-compatible server with fixed answers, for tests and browser runs.

It is a simulation: answers are made from the prompt by rule, not by a model. Only the standard
library is used, so it can run anywhere: `python model_server.py --port 9000 --key secret`.

Behaviour is chosen by the model's name:
    demo-chat, demo-large   answer; both can call tools and follow a JSON schema
    demo-embed              embeddings
    demo-slow               waits before each word
    demo-broken             HTTP 500
    demo-limited            HTTP 429
"""

import argparse
import hashlib
import json
import math
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

MODELS: dict[str, dict[str, Any]] = {
    "demo-chat": {"context_length": 32_768, "type": "chat"},
    "demo-large": {"context_length": 131_072, "type": "chat"},
    "demo-embed": {"context_length": 8192, "type": "embedding"},
    "demo-slow": {"context_length": 32_768, "type": "chat"},
    "demo-broken": {"context_length": 32_768, "type": "chat"},
    "demo-limited": {"context_length": 32_768, "type": "chat"},
}
_ERRORS = {
    "demo-broken": (500, "The model crashed", "server_error"),
    "demo-limited": (429, "Rate limit reached", "rate_limit_exceeded"),
}


def tokens(text: str) -> int:
    return max(1, len(text) // 4)


def sample(schema: dict[str, Any]) -> Any:
    """The smallest value that fits a JSON schema."""
    if "enum" in schema:
        return schema["enum"][0]
    match schema.get("type"):
        case "object":
            return {k: sample(v) for k, v in (schema.get("properties") or {}).items()}
        case "array":
            return [sample(schema.get("items") or {})]
        case "integer" | "number":
            return 1
        case "boolean":
            return True
        case _:
            return "sample"


def vector(text: str, size: int) -> list[float]:
    digest = hashlib.sha256(text.encode()).digest()
    raw = [digest[i % 32] - 127.5 for i in range(size)]
    length = math.sqrt(sum(x * x for x in raw))
    return [x / length for x in raw]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    key: str | None = None
    models = MODELS
    seen: list[tuple[str, dict[str, Any]]]

    def log_message(self, *args: Any) -> None:
        pass

    def _json(self, status: int, body: Any) -> None:
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _error(self, status: int, message: str, code: str) -> None:
        self._json(status, {"error": {"message": message, "type": code, "code": code}})

    def _refused(self) -> bool:
        if self.key and self.headers.get("authorization") != f"Bearer {self.key}":
            self._error(401, "Incorrect API key provided", "invalid_api_key")
            return True
        return False

    def do_GET(self) -> None:
        if self._refused():
            return
        if self.path != "/v1/models":
            return self._error(404, "Unknown path", "not_found")
        rows = [{"id": k, "object": "model", **v} for k, v in self.models.items()]
        self._json(200, {"object": "list", "data": rows})

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))))
        if self._refused():
            return
        self.seen.append((self.path, body))
        name = body.get("model")
        if name not in self.models:
            return self._error(404, f"The model '{name}' does not exist", "model_not_found")
        if name in _ERRORS:
            return self._error(*_ERRORS[name])
        if self.path == "/v1/embeddings":
            return self._embed(body)
        if self.path == "/v1/chat/completions":
            return self._chat(body)
        self._error(404, "Unknown path", "not_found")

    def _embed(self, body: dict[str, Any]) -> None:
        inputs = body["input"] if isinstance(body["input"], list) else [body["input"]]
        size = body.get("dimensions") or 64
        rows = [{"index": i, "embedding": vector(t, size)} for i, t in enumerate(inputs)]
        self._json(200, {"data": rows, "usage": {"prompt_tokens": sum(map(tokens, inputs))}})

    def _answer(self, body: dict[str, Any]) -> tuple[str, dict[str, str] | None]:
        messages = body["messages"]
        last = str(messages[-1].get("content") or "")
        tools = body.get("tools")
        if tools and messages[-1]["role"] == "user":
            wanted = body.get("tool_choice")
            by_name = {t["function"]["name"]: t["function"] for t in tools}
            chosen = wanted["function"]["name"] if isinstance(wanted, dict) else next(iter(by_name))
            arguments = sample(by_name[chosen].get("parameters") or {"type": "object"})
            return "", {"name": chosen, "arguments": json.dumps(arguments)}
        shape = body.get("response_format") or {}
        if shape.get("type") == "json_schema":
            return json.dumps(sample(shape["json_schema"]["schema"])), None
        if shape.get("type") == "json_object":
            return json.dumps({"answer": "sample"}), None
        size = "at length" if body["model"] == "demo-large" else "briefly"
        return f"[simulated {body['model']}] Answering {size}: {last[:200]}", None

    def _chat(self, body: dict[str, Any]) -> None:
        text, call = self._answer(body)
        prompt = sum(tokens(str(m.get("content") or "")) for m in body["messages"])
        words = re.findall(r"\S+\s*", text)
        limit = body.get("max_tokens") or body.get("max_completion_tokens") or len(words)
        finish = "tool_calls" if call else "length" if len(words) > limit else "stop"
        words = words[:limit]
        usage = {"prompt_tokens": prompt, "completion_tokens": len(words) or 8}
        tool = {"id": "call_demo_1", "type": "function", "function": call}
        if not body.get("stream"):
            message = {"role": "assistant", "content": "".join(words) or None}
            if call:
                message["tool_calls"] = [tool]  # type: ignore[assignment]
            choice = {"index": 0, "message": message, "finish_reason": finish}
            return self._json(200, {"choices": [choice], "usage": usage})
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("connection", "close")
        self.end_headers()
        deltas: list[dict[str, Any]] = [{"content": w} for w in words]
        if call:
            deltas = [{"tool_calls": [{"index": 0, **tool}]}]
        try:
            for delta in deltas:
                time.sleep(0.25 if body["model"] == "demo-slow" else 0.01)
                self._event({"choices": [{"index": 0, "delta": delta}]})
            self._event({"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})
            if (body.get("stream_options") or {}).get("include_usage"):
                self._event({"choices": [], "usage": usage})
            self._event("[DONE]")
        except (BrokenPipeError, ConnectionResetError):
            pass  # the client cancelled
        self.close_connection = True

    def _event(self, data: Any) -> None:
        text = data if isinstance(data, str) else json.dumps(data)
        self.wfile.write(f"data: {text}\n\n".encode())
        self.wfile.flush()


def create(
    host: str = "127.0.0.1", port: int = 0, key: str | None = None,
    models: dict[str, dict[str, Any]] | None = None,
) -> ThreadingHTTPServer:  # fmt: skip
    config = {"key": key, "models": dict(MODELS if models is None else models), "seen": []}
    server = ThreadingHTTPServer((host, port), type("Configured", (Handler,), config))
    server.daemon_threads = True
    return server


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9000)
    parser.add_argument("--key")
    args = parser.parse_args()
    create(args.host, args.port, args.key).serve_forever()
