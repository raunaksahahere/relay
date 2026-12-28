import httpx
from redis.asyncio import Redis

from app.providers.anthropic import AnthropicAdapter
from app.providers.base import ProviderAdapter
from app.providers.mock import FaultStore, MockAdapter
from app.providers.ollama import OllamaAdapter
from app.providers.openai import OpenAIAdapter
from app.security.outbound import Outbound, guarded_transport


class ProviderRegistry:
    """Adapters are stateless and share one pooled HTTP client per process."""

    def __init__(
        self, redis: Redis, outbound: Outbound, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self.outbound = outbound
        limits = httpx.Limits(max_connections=500, max_keepalive_connections=100)
        self.client = httpx.AsyncClient(
            follow_redirects=False,  # a redirect could leave the host allowlist
            trust_env=False,
            headers={"User-Agent": "relay-gateway"},
            transport=transport or guarded_transport(outbound, limits),
        )
        self.faults = FaultStore(redis)
        self.simulator = MockAdapter(self.faults)
        self._adapters: dict[str, ProviderAdapter] = {
            "openai": OpenAIAdapter(self.client),
            "anthropic": AnthropicAdapter(self.client),
            "ollama": OllamaAdapter(self.client),
            "mock": self.simulator,
        }

    def get(self, kind: str) -> ProviderAdapter:
        return self._adapters[kind]

    async def close(self) -> None:
        await self.client.aclose()
