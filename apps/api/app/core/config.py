"""Environment-based configuration. Secrets have no defaults on purpose."""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="RELAY_", env_file=None, extra="ignore")

    environment: Literal["development", "test", "production"] = "development"
    log_level: str = "INFO"

    database_url: str
    redis_url: str
    db_pool_size: int = 10
    db_max_overflow: int = 10

    # Signs CSRF tokens and keys the API-key/session digests.
    secret_key: str = Field(min_length=32)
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
    provider_host_allowlist: str = (
        "api.openai.com,api.anthropic.com,localhost,127.0.0.1,host.docker.internal,ollama"
    )
    ollama_base_url: str = "http://localhost:11434"
    catalog_path: Path = Path(__file__).resolve().parent.parent / "catalog.json"

    mock_providers_enabled: bool = True
    demo_mode: bool = False
    lab_enabled: bool = True

    otel_endpoint: str = ""  # empty disables export
    otel_sample_ratio: float = 1.0
    trace_ui_url: str = ""
    github_url: str = ""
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

    @model_validator(mode="after")
    def _production_guards(self) -> "Settings":
        if self.environment == "production":
            if not self.cookie_secure:
                raise ValueError("RELAY_COOKIE_SECURE must be true in production")
            if not self.metrics_token:
                raise ValueError("RELAY_METRICS_TOKEN is required in production")
        return self

    @property
    def allowed_origins(self) -> set[str]:
        extra = {o.strip().rstrip("/") for o in self.cors_origins.split(",") if o.strip()}
        return {self.web_origin.rstrip("/"), *extra}

    @property
    def provider_hosts(self) -> set[str]:
        return {h.strip().lower() for h in self.provider_host_allowlist.split(",") if h.strip()}


@lru_cache
def get_settings() -> Settings:
    return Settings()
