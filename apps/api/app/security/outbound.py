"""Allowlist for provider base URLs, so a tenant cannot aim the gateway at internal hosts."""

from urllib.parse import urlsplit

from app.core.config import Settings
from app.core.errors import bad_request

_OFFICIAL = {"openai": "https://api.openai.com", "anthropic": "https://api.anthropic.com"}


def default_base_url(kind: str, settings: Settings) -> str | None:
    if kind == "ollama":
        return settings.ollama_base_url
    return _OFFICIAL.get(kind)


def validate_base_url(url: str, kind: str, settings: Settings) -> str:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.username or parts.password or parts.query or parts.fragment:
        raise bad_request(
            "Base URL must not contain credentials, a query or a fragment", param="base_url"
        )
    if host not in settings.provider_hosts:
        raise bad_request(
            f"Host '{host}' is not on the provider allowlist (RELAY_PROVIDER_HOST_ALLOWLIST)",
            code="host_not_allowed",
            param="base_url",
        )
    # Vendor credentials must never travel in clear text to a remote host.
    local = host in {"localhost", "127.0.0.1", "host.docker.internal", "ollama"}
    if parts.scheme != "https" and not (parts.scheme == "http" and local):
        raise bad_request("Base URL must use https", param="base_url")
    if kind == "ollama" and parts.path not in ("", "/"):
        raise bad_request("Ollama base URL must not contain a path", param="base_url")
    return url.rstrip("/")
