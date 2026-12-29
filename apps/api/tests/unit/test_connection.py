"""Where checks may connect, and how each provider's model list is read."""

import json
import socket
from typing import Any

import httpcore
import httpx
import pytest

from app.models import Model
from app.providers import validate
from app.providers.connection import Reader, Target, check, ping
from app.providers.presets import presets
from app.security.outbound import Outbound, guarded_transport
from app.services import capabilities
from tests.unit.test_core import settings

KEY = "disposable-unit-key-01"


def outbound(**values: Any) -> Outbound:
    return Outbound(settings(**values))


@pytest.mark.parametrize(
    ("url", "code"),
    [
        ("https://api.groq.com/openai/v1", None),
        ("http://localhost:11434", None),
        ("http://gpu-box:8000/v1", None),
        ("http://gpu-box:9000/v1", "host_not_allowed"),
        ("http://api.groq.com", "https_required"),
        ("https://models.example/v1", "host_not_allowed"),
        ("https://user:pw@api.groq.com", "invalid_url"),
        ("https://api.groq.com/v1?x=1", "invalid_url"),
        ("http://169.254.169.254", "host_not_allowed"),
        ("http://[fe80::1]", "host_not_allowed"),
        ("http://[::ffff:169.254.169.254]", "host_not_allowed"),
        ("gopher://localhost", "invalid_url"),
        ("https://localhost:99999", "invalid_url"),
        ("https://contoso.openai.azure.com/openai/v1", None),
        ("https://bedrock-runtime.eu-west-1.amazonaws.com/openai/v1", None),
        ("http://contoso.openai.azure.com/openai/v1", "https_required"),
        ("https://openai.azure.com", "host_not_allowed"),
        ("https://a.b.openai.azure.com", "host_not_allowed"),
        ("https://contoso.openai.azure.com.evil.example", "host_not_allowed"),
    ],
)
def test_allowlist(url: str, code: str | None):
    refused = outbound(provider_local_hosts="gpu-box:8000,169.254.169.254").refusal(url)
    assert (refused and refused[0]) == code


@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        ("https://models.example/v1", True),
        ("https://models.example:8443/v1", False),
        ("http://models.example/v1", False),
        ("https://8.8.8.8/v1", False),
        ("https://10.0.0.1/v1", False),
    ],
)
def test_public_endpoints(url: str, allowed: bool):
    assert (outbound(custom_endpoints="public").refusal(url) is None) == allowed


def test_only_the_operators_machines_are_local():
    found = outbound(provider_local_hosts="gpu-box:8000", custom_endpoints="public")
    assert found.is_local("http://gpu-box:8000/v1") and found.is_local("http://localhost:1/v1")
    assert not found.is_local("http://gpu-box:9000") and not found.is_local("https://x.example")
    assert not found.is_local("https://api.openai.com")


@pytest.mark.parametrize(
    "address",
    ["10.0.0.5", "127.0.0.1", "169.254.169.254", "192.168.1.1", "100.64.0.1", "0.0.0.0", "::1",
     "fd00::1", "fe80::1", "::ffff:10.0.0.5", "64:ff9b::a00:5", "2002:a00:5::1", "224.0.0.1"],
)  # fmt: skip
async def test_a_public_name_cannot_lead_inside(monkeypatch, address: str):
    """Addresses are checked for the connection itself, so rebinding a name gains nothing."""
    family = socket.AF_INET6 if ":" in address else socket.AF_INET

    async def answer(*_: Any, **__: Any) -> list[Any]:
        return [(family, socket.SOCK_STREAM, 6, "", (address, 443))]

    monkeypatch.setattr("asyncio.base_events.BaseEventLoop.getaddrinfo", answer)
    policy = outbound(custom_endpoints="public")
    with pytest.raises(httpcore.ConnectError):
        await policy.resolve("rebound.example", 443)
    client = httpx.AsyncClient(transport=guarded_transport(policy, httpx.Limits()))
    with pytest.raises(httpx.ConnectError, match="no address"):
        await client.get("https://rebound.example/v1/models")
    await client.aclose()


ANSWERS: dict[str, dict[str, Any]] = {
    "groq": {"/openai/v1/models": {"data": [
        {"id": "a", "context_window": 131072, "max_completion_tokens": 32768, "active": True},
        {"id": "b", "active": False}]}},
    "together": {"/v1/models": [{"id": "a", "type": "chat", "display_name": "A",
                                 "context_length": 1000}]},
    "vllm": {"/v1/models": {"data": [{"id": "a", "max_model_len": 4096}]}},
    "mistral": {"/v1/models": {"data": [
        {"id": "a", "max_context_length": 1000, "aliases": ["a-latest"],
         "capabilities": {"completion_chat": True, "function_calling": True},
         "deprecation": "2027-01-31T00:00:00Z", "deprecation_replacement_model": "b"},
        {"id": "mistral-embed", "capabilities": {"completion_chat": False}}]}},
    "openrouter": {
        "/api/v1/key": {"data": {"label": "x"}},
        "/api/v1/models": {"data": [
            {"id": "x/a", "name": "A", "context_length": 1000,
             "top_provider": {"max_completion_tokens": 100},
             "supported_parameters": ["tools", "tool_choice", "structured_outputs"],
             "pricing": {"prompt": "0.0000012", "completion": "0.000006",
                         "input_cache_read": "0.00000012"}},
            {"id": "x/varies", "pricing": {"prompt": "-1", "completion": "-1"}}]},
        "/api/v1/embeddings/models": {"data": [{"id": "x/e"}]}},
    "lm-studio": {
        "/v1/models": {"data": [{"id": "a"}, {"id": "e"}]},
        "/api/v0/models": {"data": [{"id": "a", "type": "vlm", "max_context_length": 9000},
                                    {"id": "e", "type": "embeddings"}]}},
    "ollama": {
        "/api/tags": {"models": [{"name": "a:1b"}, {"name": "e"}]},
        "/api/show": {"capabilities": ["completion", "tools"],
                      "model_info": {"llama.context_length": 131072}}},
}  # fmt: skip


def client(handle: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


def target(name: str, key: str | None = KEY, url: str | None = None) -> Target:
    p = presets()[name]
    auth = "bearer" if name in ("vllm", "lm-studio") else p.auth[0]
    base = url or p.base_url or "http://localhost:11434"
    return Target(p, base, auth, key, p.profile.path_prefix)


async def listing(name: str) -> tuple[dict[str, Any], list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = ANSWERS[name].get(request.url.path)
        return httpx.Response(404 if body is None else 200, json=body or {})

    async with client(handle) as http:
        found = await check(http, outbound(), target(name))
    assert found.status == "healthy", found.message
    return {o.id: o for o in found.offers or []}, seen


async def test_model_lists():
    found, _ = await listing("groq")
    assert found["a"].capabilities == {"context_window": 131072, "max_output_tokens": 32768}
    assert found["b"].lifecycle == "unavailable"
    found, _ = await listing("together")
    assert (found["a"].kind, found["a"].name) == ("chat", "A")
    found, _ = await listing("vllm")
    assert found["a"].capabilities == {"context_window": 4096} and found["a"].kind is None
    found, _ = await listing("mistral")
    assert found["a"].lifecycle == "deprecated" and "replaced by b" in found["a"].note
    assert found["a"].aliases == ["a-latest"] and found["mistral-embed"].kind == "embedding"
    found, _ = await listing("lm-studio")
    assert found["a"].capabilities["context_window"] == 9000 and found["e"].kind == "embedding"
    found, _ = await listing("ollama")
    assert found["a:1b"].capabilities["supports_tools"] is True


async def test_openrouter_checks_the_key_first_and_reads_prices():
    found, seen = await listing("openrouter")
    assert seen[0].url.path == "/api/v1/key"  # its model list is public
    assert found["x/a"].prices == {"input": "1.2", "output": "6", "cached_input": "0.12"}
    assert found["x/a"].capabilities["supports_strict"] is True
    assert found["x/a"].capabilities["supports_parallel_tools"] is False
    assert found["x/varies"].prices == {}, "a price that varies is not known"
    assert found["x/e"].kind == "embedding"


async def test_pages_are_followed_to_the_end():
    def gemini(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-goog-api-key"] == KEY and KEY not in str(request.url)
        if "pageToken" in request.url.params:
            row = {"name": "models/e", "supportedGenerationMethods": ["embedContent"]}
            return httpx.Response(200, json={"models": [row]})
        row = {"name": "models/g", "displayName": "G", "inputTokenLimit": 10,
               "outputTokenLimit": 5, "supportedGenerationMethods": ["generateContent"]}  # fmt: skip
        return httpx.Response(200, json={"models": [row], "nextPageToken": "p 2"})

    def claude(request: httpx.Request) -> httpx.Response:
        if "after_id" in request.url.params:
            old = {"id": "old", "lifecycle": "deprecated", "retires_at": "2027-05-01T00:00:00Z"}
            return httpx.Response(200, json={"data": [old], "has_more": False, "last_id": "old"})
        row = {"id": "new", "display_name": "New", "lifecycle": "active", "max_input_tokens": 9,
               "max_tokens": 5, "capabilities": {"structured_outputs": {"supported": True}}}  # fmt: skip
        return httpx.Response(200, json={"data": [row], "has_more": True, "last_id": "new"})

    async with client(gemini) as http:
        found = await check(http, outbound(), target("gemini"))
    assert [(o.id, o.kind) for o in found.offers or []] == [("g", "chat"), ("e", "embedding")]
    async with client(claude) as http:
        new, old = (await check(http, outbound(), target("anthropic"))).offers or []
    assert new.capabilities == {"context_window": 9, "max_output_tokens": 5,
                                "supports_json_schema": True, "supports_strict": True}  # fmt: skip
    assert (old.lifecycle, old.note) == ("deprecated", "Retires on 2027-05-01")


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (401, {"error": {"message": f"bad {KEY}"}}, "invalid_credentials"),
        (400, [{"error": {"message": "x", "details": [{"reason": "API_KEY_INVALID"}]}}],
         "invalid_credentials"),
        (402, {"detail": "no balance"}, "insufficient_permissions"),
        (403, {"message": "forbidden"}, "insufficient_permissions"),
        (404, {}, "unsupported_protocol"),
        (429, {}, "rate_limited"),
        (302, {}, "invalid_response"),
        (500, {}, "unreachable"),
        (200, "just text", "invalid_response"),
        (200, {"data": "nothing"}, "invalid_response"),
        (200, {"data": [{"id": "a", "aliases": 3}, 7]}, "healthy"),
    ],
)  # fmt: skip
async def test_outcomes_are_told_apart(status: int, body: Any, expected: str):
    async with client(lambda _: httpx.Response(status, content=json.dumps(body))) as http:
        found = await check(http, outbound(), target("openai"))
    assert found.status == expected and KEY not in found.message
    # A refused key is a configuration problem and never passes for an outage.
    assert found.up == (expected in ("healthy", "rate_limited", "unsupported_protocol"))


async def test_a_large_answer_is_cut_off():
    async with client(lambda _: httpx.Response(200, content=b"[" * (17 * 1024 * 1024))) as http:
        assert (await check(http, outbound(), target("openai"))).status == "invalid_response"


async def test_the_recurring_check_is_one_request():
    for name in ("openai", "anthropic", "gemini", "openrouter", "ollama"):
        seen = []

        def handle(request: httpx.Request, seen=seen) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={})

        async with client(handle) as http:
            assert (await ping(http, outbound(), target(name))).up
        assert [r.method for r in seen] == ["GET"]


@pytest.mark.parametrize(
    ("name", "base", "expected"),
    [
        ("openai", "https://api.openai.com", "https://api.openai.com/v1/models"),
        ("openai", "https://api.openai.com/v1/", "https://api.openai.com/v1/models"),
        ("groq", "https://api.groq.com/openai/v1", "https://api.groq.com/openai/v1/models"),
        ("deepseek", "https://api.deepseek.com", "https://api.deepseek.com/models"),
        ("vllm", "http://localhost:8000/v1beta", "http://localhost:8000/v1beta/models"),
    ],
)
def test_the_version_is_neither_lost_nor_doubled(name: str, base: str, expected: str):
    reader = Reader(httpx.AsyncClient(), outbound(), target(name, url=base))
    assert reader.url("/models") == expected


def test_capability_precedence():
    claims = {
        "documentation": {"supports_tools": True, "context_window": 100, "supports_stop": False},
        "discovery": {"context_window": 200, "max_output_tokens": 500},
        "admin": {"supports_tools": False},
    }
    values, sources = capabilities.resolve(claims)
    assert values["supports_tools"] is False and sources["supports_tools"]["source"] == "admin"
    assert values["context_window"] == 200 and sources["context_window"]["source"] == "discovery"
    assert values["max_output_tokens"] == 200, "an answer has to fit in the context window"
    assert sources["supports_stop"]["source"] == "documentation"
    # Unknown: plain chat is assumed, anything more is not.
    assert values["supports_streaming"] and not values["supports_json_schema"]
    assert sources["supports_json_schema"] == {"source": "unknown", "at": None}


def test_proposals_respect_better_sources():
    model = Model(
        **dict.fromkeys(capabilities.FLAGS, True), context_window=10, max_output_tokens=5,
        embedding_dimensions=None,
        capability_sources={"supports_tools": {"source": "admin"},
                            "context_window": {"source": "documentation"}},
    )  # fmt: skip
    found = capabilities.proposals(model, {"supports_tools": False, "context_window": 20})
    assert {p["field"]: p["applies"] for p in found} == {
        "supports_tools": False, "context_window": True}  # fmt: skip


def test_presets_state_only_what_is_documented():
    for p in presets().values():
        assert p.category == "custom" or p.setup, p.id
        assert p.base_url or p.endpoints or p.id in ("openai-compatible", "ollama"), p.id
        for m in p.models:
            assert all(price.input > 0 for price in m.prices if m.kind == "chat"), (p.id, m.id)
        if p.models and p.models_from is None:
            assert p.source.startswith("https://"), p.id
    assert not outbound().refusal(presets()["together"].base_url or "")


async def test_azure_checks_the_key_and_lists_nothing():
    """Its list names models that could be deployed, not what this resource has."""
    seen = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, request.headers.get("api-key")))
        return httpx.Response(200, json={"data": [{"id": "gpt-x"}]})

    preset = presets()["azure-openai"]
    to = Target(preset, "https://contoso.openai.azure.com/openai/v1", "api-key", KEY, "/v1")
    async with client(answer) as http:
        found = await check(http, outbound(), to)
    assert (found.status, found.up, found.offers) == ("unlisted", True, None)
    assert [s["state"] for s in found.steps()] == ["passed"] * 4 + ["failed"]
    assert seen == [("/openai/v1/models", KEY)]


def test_the_validation_tool_finds_what_is_missing():
    assert validate.main([]) == 0, "every preset has its tests, pages and hosts"
    draft = {
        "id": "x", "name": "X", "category": "hosted", "protocol": "openai", "auth": ["bearer"],
        "profile": {}, "discovery": {"format": "openai", "path": "/models"}, "setup": "s",
    }  # fmt: skip
    found = " | ".join(validate.problems({**draft, "base_url": "http://api.x.example/v1"}))
    assert "https" in found and "docs and key_url" in found
    found = " | ".join(validate.problems({**draft, "endpoints": ["https://x.*.example/v1"]}))
    assert "exactly one label" in found and "not approved" in found
    assert "looks like an API key" in " ".join(
        validate.problems({**draft, "setup": "use sk-abcdefgh1234"})
    )
    assert list(validate.problems({**draft, "surprise": 1})) == [
        "surprise: Extra inputs are not permitted"
    ]
