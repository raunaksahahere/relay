"""Images against a real local Ollama vision model. Free, and nothing is downloaded: pull it first.

RELAY_TEST_ENGINE=rust RELAY_LIVE_VISION_MODEL=qwen3-vl:2b uv run pytest tests/live -q -s -k vision

The images are generated: a red circle (a), a blue square (b), the letters KV73 (c). The questions
do not say what is on them, so a right answer needs the image. Two things are told apart: that the
image arrived, which the provider's token count and different answers show, and what a small model
makes of it.

Some models think although they are told not to, qwen3-vl:2b among them. What they think counts as
output, so a small limit can leave an answer without text, with or without Relay.
"""

import base64
import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.conftest import Tenant, eventually, only_rust

MODEL = os.environ.get("RELAY_LIVE_VISION_MODEL", "")
URL = os.environ.get("RELAY_LIVE_OLLAMA_URL", "http://127.0.0.1:11434")
pytestmark = [
    pytest.mark.skipif(not MODEL, reason="RELAY_LIVE_VISION_MODEL is not set"),
    only_rust,
]
IMAGES = Path(__file__).parent / "images"
QUESTION = "What single shape is shown, and what color is it? Answer in one short sentence."
SEEN = {"a": ("red", ("circle",)), "b": ("blue", ("square", "rectangle"))}


def url(name: str) -> str:
    kind = "png" if name.endswith("png") else "jpeg"
    data = base64.b64encode((IMAGES / name).read_bytes()).decode()
    return f"data:image/{kind};base64,{data}"


async def connect(t: Tenant, *, price: str = "0", **changes: Any) -> dict[str, Any]:
    path = f"/providers/{t.providers['ollama']['id']}"
    settings = {"base_url": URL, "enabled": True, "timeout_ms": 240_000}
    await t.call("PATCH", path, json=settings)
    await t.call("POST", f"{path}/discover")
    listed = await t.call("GET", f"{path}/available-models?search={MODEL}")
    assert MODEL in {m["id"] for m in listed["models"]}, "pull the model first"
    model = {
        "upstream_id": MODEL, "context_window": 8192, "max_output_tokens": 1024,
        "price": {"input_usd_per_mtok": price, "output_usd_per_mtok": price},
        "supports_vision": True, **changes,
    }  # fmt: skip
    created = await t.call("POST", f"{path}/models", 201, json=model)
    await t.load_providers()
    return created


async def ask(
    t: Tenant, api: str, images: list[str], *, stream: bool = False, question: str = QUESTION
) -> tuple[str, int]:
    """The answer's text and the input tokens the provider counted."""
    common = {"model": f"ollama/{MODEL}", "stream": stream, "temperature": 0}
    if api == "chat":
        parts = [{"type": "image_url", "image_url": {"url": url(i)}} for i in images]
        content = [{"type": "text", "text": question}, *parts]
        body = {"messages": [{"role": "user", "content": content}], "max_tokens": 500}
        body |= {"stream_options": {"include_usage": True}} if stream else {}
        path = "/v1/chat/completions"
    else:
        parts = [{"type": "input_image", "image_url": url(i)} for i in images]
        content = [{"type": "input_text", "text": question}, *parts]
        body = {"input": [{"role": "user", "content": content}], "max_output_tokens": 500}
        path = "/v1/responses"
    headers = {"Authorization": f"Bearer {t.key}"}
    r = await t.http.post(path, json={**common, **body}, headers=headers, timeout=300)
    assert r.status_code == 200, r.text
    assert r.headers["x-relay-provider"] == "ollama"
    if not stream:
        found = r.json()
    else:
        events = [json.loads(x[6:]) for x in r.text.splitlines() if x.startswith("data: {")]
        found = events[-1]
        if api == "chat":
            choices = [c for e in events for c in e["choices"]]
            text = "".join(c["delta"].get("content") or "" for c in choices)
            return text, found["usage"]["prompt_tokens"]
        assert found["type"] == "response.completed", found
        found = found["response"]
    if api == "chat":
        return found["choices"][0]["message"]["content"], found["usage"]["prompt_tokens"]
    return found["output"][0]["content"][0]["text"], found["usage"]["input_tokens"]


async def test_every_way_in_delivers_the_image(tenant: Tenant):
    await connect(tenant)
    _, without = await ask(tenant, "chat", [], question=QUESTION)
    wrong = []
    for api in ("chat", "responses"):
        for stream in (False, True):
            for kind in ("png", "jpg"):
                answers = {}
                for name, (color, shapes) in SEEN.items():
                    text, tokens = await ask(tenant, api, [f"{name}.{kind}"], stream=stream)
                    print(f"\n{api} stream={stream} {name}.{kind}: {tokens} tokens, {text[:120]!r}")
                    assert tokens > without + 50  # the provider counted the image
                    answers[name] = text
                    if color not in text.lower() or not any(s in text.lower() for s in shapes):
                        wrong.append((api, stream, name, kind, text))
                assert answers["a"] != answers["b"]  # only the image differed
    assert not wrong  # what the model saw


async def test_two_images_and_their_order(tenant: Tenant):
    await connect(tenant)
    question = "Name the color of the first image, then of the second image. Only two words."
    _, one = await ask(tenant, "responses", ["a.png"])
    first, two = await ask(tenant, "responses", ["a.png", "b.png"], question=question)
    second, _ = await ask(tenant, "chat", ["b.png", "a.png"], question=question)
    print(f"\na then b: {first!r}; b then a: {second!r}; {one} and {two} tokens")
    assert two > one + 50  # both arrived
    assert (first.lower().split(), second.lower().split()) == (["red", "blue"], ["blue", "red"])
    text, _ = await ask(tenant, "chat", ["c.png"], question="What is written? Only the text.")
    print("text in the image:", repr(text))


async def test_the_model_is_chosen_for_images_and_no_other(tenant: Tenant):
    """Text-only models are left out, also as a fallback, and nothing goes to a hosted provider."""
    await connect(tenant)
    await tenant.policy(models=["sim-llama", MODEL], strategy="priority", deadline_ms=240_000,
                        attempt_timeout_ms=200_000)  # fmt: skip
    body = {"input": [{"role": "user", "content": [
        {"type": "input_text", "text": QUESTION},
        {"type": "input_image", "image_url": url("a.png")}]}], "max_output_tokens": 500}  # fmt: skip
    headers = {"Authorization": f"Bearer {tenant.key}"}

    async def send(**extra: Any) -> httpx.Response:
        return await tenant.http.post(
            "/v1/responses", json={"model": "relay/auto", **body, **extra}, headers=headers
        )

    r = await send()
    assert r.status_code == 200, r.text
    detail = await tenant.request(r)
    assert [a["provider"] for a in detail["attempts"]] == ["ollama"]
    await tenant.policy(models=["sim-llama"], strategy="priority")
    r = await send()
    assert (r.status_code, r.json()["error"]["code"]) == (400, "no_compatible_model")
    # A client that asks for a format Ollama cannot keep in order is told so.
    turned = [{"role": "user", "content": body["input"][0]["content"][::-1]}]
    r = await send(model=f"ollama/{MODEL}", input=turned)
    assert r.status_code == 400
    assert "incompatible_features" in r.text


async def test_budget_and_cancellation(tenant: Tenant, gateway: str):
    """With a made-up price of $1,000 per million tokens. Nothing is really spent."""
    rule = {"method": "fixed", "tokens": 2000}
    await connect(tenant, price="1000", image_rule=rule)
    limit = {"name": "daily", "period": "daily", "limit_usd": "9"}
    budget = await tenant.call("POST", "/budgets", 201, json=limit)
    body = {"model": f"ollama/{MODEL}", "max_output_tokens": 500, "input": [
        {"role": "user", "content": [{"type": "input_text", "text": QUESTION},
                                     {"type": "input_image", "image_url": url("a.png")}]}]}  # fmt: skip
    headers = {"Authorization": f"Bearer {tenant.key}"}
    r = await tenant.http.post("/v1/responses", json=body, headers=headers)
    assert r.status_code == 200, r.text
    usage = r.json()["usage"]
    (entry,) = (await tenant.request(r))["ledger"]
    print("\nreserved", entry["estimated_micro"], "charged", entry["cost_micro"], usage)
    assert entry["cost_micro"] == (usage["input_tokens"] + usage["output_tokens"]) * 1000
    assert entry["estimated_micro"] >= 2_500_000 and entry["cost_status"] == "metered"
    assert entry["cost_micro"] <= entry["estimated_micro"]

    # A client that leaves is charged for what it got, and the reservation is given back.
    async with httpx.AsyncClient(base_url=gateway, headers=headers, timeout=200) as http:
        long = {**body, "stream": True, "max_output_tokens": 1000}
        long["input"][0]["content"][0]["text"] = "Describe this image in detail."
        async with http.stream("POST", "/v1/responses", json=long) as streamed:
            assert streamed.status_code == 200, await streamed.aread()
            async for line in streamed.aiter_lines():
                if "output_text.delta" in line:
                    break

    async def left() -> dict[str, Any]:
        return await tenant.request(streamed)

    gone = await eventually(left, lambda d: d["status"] != "in_progress")
    assert (gone["status"], gone["error_code"]) == ("cancelled", "client_disconnected")
    (after,) = await tenant.call("GET", "/budgets")
    print("charged for the part received", gone["ledger"][0]["cost_micro"])
    assert after["reserved_micro"] == 0
    assert after["spent_micro"] == entry["cost_micro"] + gone["ledger"][0]["cost_micro"]

    # Refused before anything is sent: the refusal has no attempt.
    path = f"/budgets/{budget['id']}"
    await tenant.call("PATCH", path, json={"limit_usd": "0.01"})
    r = await tenant.http.post("/v1/responses", json=body, headers=headers)
    assert r.json()["error"]["code"] == "budget_exceeded", r.text
    assert (await tenant.request(r))["attempts"] == []
