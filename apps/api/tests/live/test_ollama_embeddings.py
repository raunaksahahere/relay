"""A real local embedding model, through the gateway and then through the semantic cache.

RELAY_LIVE_EMBED_MODEL=nomic-embed-text RELAY_TEST_ENGINE=rust uv run pytest tests/live -q -s

`make test-live EMBED=nomic-embed-text` also evaluates the labelled pairs. The texts are made up.
"""

import asyncio
import json
import os
import statistics
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.conftest import Tenant, only_rust
from tests.integration.test_semantic_cache import HEADER, ask, charges, row, shown

MODEL = os.environ.get("RELAY_LIVE_EMBED_MODEL", "")
URL = os.environ.get("RELAY_LIVE_OLLAMA_URL", "http://127.0.0.1:11434")
pytestmark = [
    pytest.mark.skipif(not MODEL, reason="RELAY_LIVE_EMBED_MODEL is not set"),
    only_rust,
]
PAIRS = Path(__file__).parents[4] / "benchmarks" / "semantic"
TEXTS = [
    "The tide rises twice a day.",
    "Bread needs flour, water, salt and time.",
    "A violin has four strings.",
    "Glaciers carve valleys.",
]
USD_PER_MTOK = "10"  # made up, so that a local model has charges to check


@pytest.fixture
async def embedder(ordered: Tenant) -> str:
    """The team with the real model. Everything that generates answers stays simulated."""
    path = f"/providers/{ordered.providers['ollama']['id']}"
    await ordered.call("PATCH", path, json={"base_url": URL, "enabled": True, "timeout_ms": 60_000})
    price = {"input_usd_per_mtok": USD_PER_MTOK, "output_usd_per_mtok": "0"}
    body = {"upstream_id": MODEL, "kind": "embedding", "context_window": 2048,
            "price": price}  # fmt: skip
    made = await ordered.call("POST", f"{path}/models", 201, json=body)
    await ordered.load_providers()
    # Loads the model, so that no test below measures that.
    assert (await embed(ordered, ["warm up"])).status_code == 200
    return str(made["id"])


async def embed(t: Tenant, texts: list[str] | str, **more: Any) -> httpx.Response:
    key = more.pop("key", None) or t.key
    return await t.http.post(
        "/v1/embeddings", headers={"Authorization": f"Bearer {key}"}, timeout=120,
        json={"model": f"ollama/{MODEL}", "input": texts, **more},
    )  # fmt: skip


def vectors(response: httpx.Response) -> list[list[float]]:
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert [d["index"] for d in data] == list(range(len(data)))
    return [d["embedding"] for d in data]


def near(a: list[float], b: list[float]) -> float:
    def length(v: list[float]) -> float:
        return sum(x * x for x in v) ** 0.5

    return sum(x * y for x, y in zip(a, b, strict=True)) / length(a) / length(b)


async def test_real_embeddings_one_and_many(ordered: Tenant, embedder: str) -> None:
    single = await embed(ordered, TEXTS[0])
    [first] = vectors(single)
    assert len(first) == 768 and abs(sum(x * x for x in first) - 1) < 1e-3
    assert single.headers["x-relay-provider"] == "ollama"
    assert single.headers["x-relay-model"] == MODEL
    assert single.json()["model"].endswith(MODEL)

    batch = vectors(await embed(ordered, TEXTS))
    backwards = vectors(await embed(ordered, TEXTS[::-1]))
    alone = [vectors(await embed(ordered, t))[0] for t in TEXTS]
    for i in range(len(TEXTS)):
        assert abs(sum(x * x for x in batch[i]) - 1) < 1e-3
        # Each vector belongs to the text in its place, whatever else was in the request.
        scores = [near(batch[i], other) for other in alone]
        assert scores.index(max(scores)) == i and scores[i] > 0.999, scores
        assert near(batch[i], backwards[-1 - i]) > 0.999


async def test_real_embeddings_are_accounted_for(ordered: Tenant, embedder: str) -> None:
    response = await embed(ordered, TEXTS)
    tokens = response.json()["usage"]["prompt_tokens"]
    assert len(TEXTS) * 3 < tokens < 200
    [charge] = await charges(ordered, response)
    cost = (Decimal(tokens) * Decimal(USD_PER_MTOK)).to_integral_value(ROUND_CEILING)
    assert (charge.input_tokens, charge.output_tokens) == (tokens, 0)
    assert (charge.cost_micro, charge.cost_status) == (cost, "metered")
    assert (charge.provider, charge.model) == ("ollama", MODEL)

    slow = await ordered.new_key(name="slow")
    await ordered.call("PUT", "/rate-limits", json={"api_key_id": slow["id"], "rpm": 2})
    seen = [(await embed(ordered, TEXTS[0], key=slow["key"])).status_code for _ in range(3)]
    assert seen == [200, 200, 429]

    poor = await ordered.new_key(name="poor")
    budget = {"name": "tiny", "period": "daily", "limit_usd": "0.0002", "api_key_id": poor["id"]}
    await ordered.call("POST", "/budgets", 201, json=budget)
    seen = [(await embed(ordered, TEXTS[1], key=poor["key"])).status_code for _ in range(8)]
    assert seen[0] == 200 and seen[-1] == 402
    [found] = [b for b in await ordered.call("GET", "/budgets") if b["name"] == "tiny"]
    assert found["spent_micro"] <= 200 and found["reserved_micro"] == 0


SAME = (
    "How do I return shoes that do not fit?",
    "What are the steps to return shoes that don't fit?",
)
NEAR = "How do I return shoes that do fit?"


async def test_real_embeddings_in_the_semantic_cache(ordered: Tenant, embedder: str) -> None:
    body = {"alias": "relay/auto", "embedding_model_id": embedder, "mode": "observe",
            "threshold": 0.85, "deadline_ms": 5000}  # fmt: skip
    cache = (await ordered.call("POST", "/semantic-caches", 201, json=body))["id"]
    fresh = await ask(ordered, SAME[0])
    assert fresh.headers[HEADER] == "miss", fresh.headers
    observed = await ask(ordered, SAME[0])
    assert observed.headers[HEADER] == "would_hit"
    # Observing: generated and charged as ever, and the lookup on top.
    assert [c.attempt_no for c in await charges(ordered, observed)] == [0, 1]

    change = {"mode": "serve", "confirm": True}
    await ordered.call("PATCH", f"/semantic-caches/{cache}", json=change)
    first = await ask(ordered, SAME[0])
    assert first.headers[HEADER] == "miss"  # changed settings start empty
    again = await ask(ordered, SAME[0])
    assert again.headers[HEADER] == "hit"
    assert again.json()["choices"] == first.json()["choices"]
    [lookup] = await charges(ordered, again)
    assert (lookup.attempt_no, lookup.model, lookup.cost_status) == (0, MODEL, "metered")
    assert (await ask(ordered, "How do I list files in Linux?")).headers[HEADER] == "miss"
    assert (await ask(ordered, "In Linux, how do I list files?")).headers[HEADER] == "hit"
    # Close in every embedding, and the opposite.
    for other in (NEAR, "How do I return shoes that do not fit in 30 days?"):
        refused = await ask(ordered, other)
        assert refused.headers[HEADER] in ("abstain", "miss")
        print("\nrefused", other, (await row(ordered, refused)).semantic_similarity)
    paraphrase = await ask(ordered, SAME[1])
    found = await row(ordered, paraphrase)
    print(
        "paraphrase", paraphrase.headers[HEADER], found.semantic_reason, found.semantic_similarity
    )
    statistics_ = (await shown(ordered))["statistics"]
    assert statistics_["net_micro"] == statistics_["saved_micro"] - statistics_["lookup_micro"]


async def test_vectors_of_the_labelled_pairs(ordered: Tenant, embedder: str) -> None:
    """Fetches what `semantic_quality` in the gateway judges, and how long one lookup takes."""
    target = os.environ.get("RELAY_PAIR_VECTORS")
    if not target:
        pytest.skip("RELAY_PAIR_VECTORS is not set")
    lines = [
        s
        for s in "\n".join(f.read_text() for f in PAIRS.glob("*.txt")).splitlines()
        if s and not s.startswith("#")
    ]
    texts = list(dict.fromkeys(t.strip() for s in lines for t in s.split(" | ")[3:]))
    found: dict[str, list[float]] = {}
    for i in range(0, len(texts), 32):
        part = texts[i : i + 32]
        found |= dict(zip(part, vectors(await embed(ordered, part)), strict=True))
    await asyncio.to_thread(Path(target).write_text, json.dumps(found))
    took = []
    for text in texts[:60]:
        detail = await ordered.request(await embed(ordered, text))
        took.append(detail["attempts"][0]["latency_ms"])
    took.sort()
    print(f"\none question: median {statistics.median(took):.1f} ms, P95 {took[56]:.1f} ms")
