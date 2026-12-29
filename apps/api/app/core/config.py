"""Environment-based configuration. Secrets have no defaults on purpose."""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.services.tools import DOCUMENTS, ToolServer


def _hosts(raw: str) -> set[str]:
    return {h.strip().lower() for h in raw.split(",") if h.strip()}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="RELAY_", env_file=None, extra="ignore")

    environment: Literal["development", "test", "production"] = "development"
    log_level: str = "INFO"

    database_url: str
    redis_url: str
    db_pool_size: int = 10
    db_max_overflow: int = 10

    # Which service runs inference. "python" is the previous engine, kept for one rollback window.
    gateway_engine: Literal["rust", "python"] = "rust"
    gateway_internal_url: str = "http://localhost:8081"
    # Signs the dashboard's requests to the gateway. Shared by those two services only.
    internal_key: str = ""

    # Keys the API-key digests. The gateway has it too.
    secret_key: str = Field(min_length=32)
    # Keys session, CSRF and invitation digests. Never given to the gateway.
    session_secret: str = ""
    # Comma-separated Fernet keys. The first encrypts; all of them decrypt (rotation).
    encryption_keys: str

    web_origin: str = "http://localhost:3000"
    # Base URL that API clients use; shown in code samples.
    public_api_url: str = "http://localhost:8000"
    cors_origins: str = ""
    session_ttl_hours: int = 24 * 7
    session_idle_hours: int = 24
    cookie_secure: bool = False
    trust_forwarded_for: bool = False
    registration_enabled: bool = True
    login_attempts_per_15m: int = 10

    max_body_bytes: int = 1_000_000
    # For Playground requests with images, which only the Rust gateway accepts. It has the same
    # setting and checks the images.
    max_image_body_bytes: int = 20_000_000
    default_max_output_tokens: int = 1024
    max_output_tokens: int = 16_384

    global_rpm: int = 0  # 0 disables the global bucket
    global_tpm: int = 0
    rate_limit_fail_mode: Literal["closed", "open"] = "closed"

    retry_base_ms: int = 100
    retry_cap_ms: int = 2_000
    retry_after_max_ms: int = 2_000
    retry_budget_ratio: float = 0.2
    retry_budget_burst: int = 20
    stream_idle_timeout_ms: int = 30_000
    max_deadline_ms: int = 300_000

    reservation_grace_seconds: int = 60
    health_interval_seconds: int = 30
    health_stale_seconds: int = 120
    stats_stale_seconds: int = 600
    alert_interval_seconds: int = 15

    # Hosts an operator-supplied provider base URL may point to (SSRF guard).
    # Entries are "host" or "host:port". The gateway has the same default.
    provider_host_allowlist: str = (
        "api.openai.com,api.anthropic.com,generativelanguage.googleapis.com,api.groq.com,"
        "api.mistral.ai,api.deepseek.com,openrouter.ai,api.together.ai,"
        "*.openai.azure.com,*.services.ai.azure.com,bedrock-runtime.*.amazonaws.com,"
        "localhost,127.0.0.1,host.docker.internal,ollama"
    )
    # Extra model servers of your own, approved for plain HTTP as well.
    provider_local_hosts: str = ""
    # "public" also lets team administrators use any HTTPS endpoint on the public internet.
    custom_endpoints: Literal["allowlist", "public"] = "allowlist"
    ollama_base_url: str = "http://localhost:11434"
    catalog_path: Path = Path(__file__).resolve().parent.parent / "catalog.json"

    # Tool servers this installation may use, as JSON. None by default. See docs/guides/tools.md.
    tool_servers: list[ToolServer] = []
    # Whether teams can be allowed to have text read out of PDF and text files.
    documents_enabled: bool = False

    mock_providers_enabled: bool = True
    demo_mode: bool = False
    lab_enabled: bool = True

    otel_endpoint: str = ""  # empty disables export
    otel_sample_ratio: float = 1.0
    trace_ui_url: str = ""
    github_url: str = "https://github.com/raunaksahahere/relay"
    metrics_token: str = ""  # when set, /metrics requires it as a bearer token

    @field_validator("encryption_keys")
    @classmethod
    def _check_keys(cls, value: str) -> str:
        from cryptography.fernet import Fernet

        keys = [k.strip() for k in value.split(",") if k.strip()]
        if not keys:
            raise ValueError("RELAY_ENCRYPTION_KEYS must contain at least one Fernet key")
        for key in keys:
            Fernet(key)
        return value

    @field_validator("tool_servers")
    @classmethod
    def _once(cls, value: list[ToolServer]) -> list[ToolServer]:
        ids = [s.id for s in value]
        if len(set(ids)) != len(ids) or DOCUMENTS in ids:
            raise ValueError(f"Each server needs an ID of its own, other than '{DOCUMENTS}'")
        return value

    @model_validator(mode="after")
    def _separate_keys(self) -> "Settings":
        if self.gateway_engine == "rust" and len(self.internal_key) < 32:
            raise ValueError("RELAY_INTERNAL_KEY needs at least 32 characters")
        if self.session_secret and len(self.session_secret) < 32:
            raise ValueError("RELAY_SESSION_SECRET needs at least 32 characters")
        if self.secret_key in (self.internal_key, self.session_secret):
            raise ValueError("RELAY_SECRET_KEY must differ from the other keys")
        return self

    @model_validator(mode="after")
    def _production_guards(self) -> "Settings":
        if self.environment == "production":
            if not self.cookie_secure:
                raise ValueError("RELAY_COOKIE_SECURE must be true in production")
            if not self.metrics_token:
                raise ValueError("RELAY_METRICS_TOKEN is required in production")
            if self.demo_mode:
                raise ValueError("RELAY_DEMO_MODE lets anyone sign in; turn it off in production")
        return self

    @property
    def allowed_origins(self) -> set[str]:
        extra = {o.strip().rstrip("/") for o in self.cors_origins.split(",") if o.strip()}
        return {self.web_origin.rstrip("/"), *extra}

    @property
    def provider_hosts(self) -> set[str]:
        return _hosts(self.provider_host_allowlist)

    @property
    def local_hosts(self) -> set[str]:
        return _hosts(self.provider_local_hosts)


@lru_cache
def get_settings() -> Settings:
    return Settings()
