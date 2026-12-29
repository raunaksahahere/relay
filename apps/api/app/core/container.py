"""Wires the application's long-lived objects once per process."""

import httpx
from redis.asyncio import Redis

from app.caching.response_cache import ResponseCache
from app.core.config import Settings
from app.core.db import Database
from app.core.redis import create_redis
from app.core.tasks import TaskRegistry
from app.observability.events import EventBus
from app.providers.registry import ProviderRegistry
from app.rate_limiting.limiter import RateLimiter
from app.repositories.config import ConfigStore
from app.resilience.breaker import CircuitBreaker
from app.resilience.concurrency import ConcurrencyLimiter
from app.resilience.retry import RetryBudget
from app.routing.signals import SignalStore
from app.security.crypto import Secrets
from app.security.outbound import Outbound
from app.services.gateway import Gateway
from app.services.inference import InferenceClient
from app.services.tools import ToolServers


class Container:
    def __init__(
        self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self.settings = settings
        self.db = Database(settings)
        self.redis: Redis = create_redis(settings)
        self.secrets = Secrets(settings)
        self.tasks = TaskRegistry()
        # Live feeds hold a connection while they wait, so they get a pool of their own.
        self.feed_redis: Redis = create_redis(settings, connections=500)
        self.events = EventBus(self.redis, self.feed_redis)
        self.registry = ProviderRegistry(self.redis, Outbound(settings), transport)
        self.configs = ConfigStore(self.db)
        self.limiter = RateLimiter(self.redis)
        self.breaker = CircuitBreaker(self.redis)
        self.concurrency = ConcurrencyLimiter(self.redis)
        self.signals = SignalStore(
            self.redis, settings.stats_stale_seconds, settings.health_stale_seconds
        )
        self.cache = ResponseCache(self.redis)
        self.gateway = Gateway(
            settings=settings,
            database=self.db,
            configs=self.configs,
            registry=self.registry,
            secrets=self.secrets,
            limiter=self.limiter,
            breaker=self.breaker,
            concurrency=self.concurrency,
            signals=self.signals,
            retry_budget=RetryBudget(
                self.redis, settings.retry_budget_ratio, settings.retry_budget_burst
            ),
            cache=self.cache,
            events=self.events,
            tasks=self.tasks,
        )

        # Set when the Rust gateway runs inference. The Python pipeline above then only serves
        # as the rollback engine.
        self.inference = InferenceClient(settings) if settings.gateway_engine == "rust" else None

        self.tools = ToolServers(settings.tool_servers, settings.documents_enabled)

    def start(self) -> None:
        self.events.start()

    async def close(self) -> None:
        await self.tasks.drain()
        if self.inference is not None:
            await self.inference.close()
        await self.tools.close()
        await self.events.stop()
        await self.registry.close()
        await self.redis.aclose()
        await self.feed_redis.aclose()
        await self.db.close()
