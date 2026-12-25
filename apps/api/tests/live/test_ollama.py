"""Against a real local Ollama server, which is free. Skipped unless a model is named:

RELAY_LIVE_OLLAMA_MODEL=qwen3:4b uv run pytest tests/live -q -s
"""

import json
import os

import pytest

MODEL = os.environ.get("RELAY_LIVE_OLLAMA_MODEL", "")
URL = os.environ.get("RELAY_LIVE_OLLAMA_URL", "http://127.0.0.1:11434")
pytestmark = pytest.mark.skipif(not MODEL, reason="RELAY_LIVE_OLLAMA_MODEL is not set")
ASK = [{"role": "user", "content": "Reply with one short sentence about bridges."}]


async def test_real_ollama_through_the_whole_gateway(tenant):
    provider = tenant.providers["ollama"]
    path = f"/providers/{provider['id']}"
    await tenant.call("PATCH", path, json={"base_url": URL, "enabled": True, "timeout_ms": 120_000})
    assert (await tenant.call("POST", f"{path}/test"))["ok"]
    assert MODEL in (await tenant.call("GET", f"{path}/available-models"))["models"]
    if MODEL not in {m["upstream_id"] for m in provider["models"]}:
        body = {
            "upstream_id": MODEL,
            "display_name": MODEL,
            "context_window": 8192,
            "max_output_tokens": 1024,
            "price": {"input_usd_per_mtok": "0", "output_usd_per_mtok": "0"},
        }
        await tenant.call("POST", f"{path}/models", 201, json=body)
    await tenant.load_providers()

    # Twice direct, plain and streamed.
    answer = await tenant.chat(f"ollama/{MODEL}", messages=ASK, max_tokens=60)
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["choices"][0]["message"]["content"].strip()
    assert body["usage"]["completion_tokens"] > 0
    assert (body["relay"]["simulated"], body["relay"]["cost_status"]) == (False, "metered")
    print("\nanswer:", body["choices"][0]["message"]["content"][:200], body["usage"])

    streamed = await tenant.chat(f"ollama/{MODEL}", messages=ASK, max_tokens=60, stream=True)
    events = [e[6:] for e in streamed.text.split("\n\n") if e.startswith("data: ")]
    assert events[-1] == "[DONE]"
    text = "".join(
        c["delta"].get("content") or "" for e in events[:-1] for c in json.loads(e)["choices"]
    )
    assert text.strip()

    # And as the fallback of a provider that is down.
    await tenant.policy(models=["sim-gpt-small", MODEL], strategy="priority", deadline_ms=180_000)
    await tenant.fault("openai-sim", "http_503")
    saved = await tenant.chat(messages=ASK, max_tokens=60)
    assert saved.status_code == 200, saved.text
    assert saved.headers["x-relay-provider"] == "ollama"
    assert saved.headers["x-relay-fallback-count"] == "1"
