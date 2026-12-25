import httpx
from redis.asyncio import Redis

from app.providers.anthropic import AnthropicAdapter
from app.providers.base import ProviderAdapter
from app.providers.mock import FaultStore, MockAdapter
from app.providers.ollama import OllamaAdapter
from app.providers.openai import OpenAIAdapter


class ProviderRegistry:
    """Adapters are stateless and share one pooled HTTP client per process."""

    def __init__(self, redis: Redis, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.client = httpx.AsyncClient(
            limits=httpx.Limits(max_connections=500, max_keepalive_connections=100),
            follow_redirects=False,  # a redirect could leave the host allowlist
            trust_env=False,
            headers={"User-Agent": "relay-gateway"},
            transport=transport,
        )
        self.faults = FaultStore(redis)
        self._adapters: dict[str, ProviderAdapter] = {
            "openai": OpenAIAdapter(self.client),
            "anthropic": AnthropicAdapter(self.client),
            "ollama": OllamaAdapter(self.client),
            "mock": MockAdapter(self.faults),
        }

    def get(self, kind: str) -> ProviderAdapter:
        return self._adapters[kind]

    async def close(self) -> None:
        await self.client.aclose()
