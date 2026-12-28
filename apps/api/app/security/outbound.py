"""Which addresses provider calls may reach.

The operator decides (environment variables); a team can only pick among what is allowed.
Names on the allowlist may resolve to private addresses, because that is how local model
servers are reached. A `*` in an entry stands for one label of a name ("*.openai.azure.com"), for
providers that give every customer an address; such a name has to lead to the public internet.
Any other host needs RELAY_CUSTOM_ENDPOINTS=public, HTTPS on the standard
port, and addresses on the public internet. Addresses are checked when the connection is made,
so a name cannot change its answer after it was approved. The gateway has the same rules in
src/providers/outbound.rs.
"""

import asyncio
import ipaddress
import re
import socket
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit

import httpcore
import httpx

from app.core.config import Settings
from app.core.errors import bad_request
from app.providers.presets import presets

# Reachable without TLS when they are on the allowlist.
LOCAL = {"localhost", "127.0.0.1", "host.docker.internal", "ollama"}
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_EMBEDDED = [ipaddress.ip_network(n) for n in ("2002::/16", "2001::/32", "64:ff9b:1::/48")]

type Address = ipaddress.IPv4Address | ipaddress.IPv6Address


def _plain(ip: Address) -> Address:
    mapped = ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) else None
    return mapped or ip


def is_public(ip: Address) -> bool:
    ip = _plain(ip)
    if isinstance(ip, ipaddress.IPv6Address) and (
        ip in _NAT64 or any(ip in network for network in _EMBEDDED)
    ):
        return False
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def _address(host: str) -> Address | None:
    try:
        return ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return None


def _matches(pattern: str, host: str, port: int) -> bool:
    """Whether an allowlist entry with a `*` covers this name."""
    name, _, only = pattern.partition(":")
    if only and only != str(port):
        return False
    wanted, given = name.split("."), host.split(".")
    return len(wanted) == len(given) and all(
        w == g or (w == "*" and re.fullmatch(r"[a-z0-9-]+", g))
        for w, g in zip(wanted, given, strict=True)
    )


class Outbound:
    def __init__(self, settings: Settings) -> None:
        self.hosts = {h for h in settings.provider_hosts if "*" not in h}
        self.patterns = settings.provider_hosts - self.hosts
        self.local = settings.local_hosts
        self.public = settings.custom_endpoints == "public"

    def refusal(self, url: str) -> tuple[str, str] | None:
        """(code, reason) if provider calls may not go to this URL."""
        try:
            parts = urlsplit(url)
            host, port = (parts.hostname or "").lower(), parts.port
        except ValueError:
            return "invalid_url", "This is not a valid URL"
        if parts.scheme not in ("http", "https") or not host:
            return "invalid_url", "Base URL must start with https:// or http:// and name a host"
        if parts.username or parts.password or parts.query or parts.fragment:
            return (
                "invalid_url",
                "Base URL must not contain credentials, a query or a fragment",
            )
        address = _address(host)
        if address and _plain(address).is_link_local:
            return "host_not_allowed", "Link-local addresses are never allowed"
        port = port or (443 if parts.scheme == "https" else 80)
        names = {host, f"{host}:{port}"}
        local = bool(names & self.local)
        covered = not address and any(_matches(p, host, port) for p in self.patterns)
        if local or names & self.hosts or covered:
            if parts.scheme == "http" and not (local or host in LOCAL):
                # Vendor credentials must never travel in clear text to a remote host.
                return "https_required", "Base URL must use https"
            return None
        if not self.public:
            return (
                "host_not_allowed",
                f"Host '{host}' is not approved on this Relay. Its operator can add it to "
                "RELAY_PROVIDER_HOST_ALLOWLIST, or to RELAY_PROVIDER_LOCAL_HOSTS for plain http",
            )
        if parts.scheme != "https" or port != 443:
            return "https_required", "Public endpoints must use https on port 443"
        if address:
            return "host_not_allowed", "Public endpoints must be named, not given by IP address"
        return None

    def trusts(self, host: str) -> bool:
        return any(entry.split(":")[0] == host for entry in self.hosts | self.local)

    def is_local(self, url: str) -> bool:
        """Whether the operator vouches for it as one of their own machines."""
        try:
            parts = urlsplit(url)
            host = (parts.hostname or "").lower()
            port = parts.port or (443 if parts.scheme == "https" else 80)
        except ValueError:
            return False
        names = {host, f"{host}:{port}"}
        return bool(names & self.local) or (host in LOCAL and bool(names & self.hosts))

    async def resolve(self, host: str, port: int) -> list[str]:
        """The addresses of a host that may be called."""
        loop = asyncio.get_running_loop()
        try:
            found = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise httpcore.ConnectError("The host name could not be resolved") from exc
        trusted = self.trusts(host.lower())
        allowed = []
        for *_, sockaddr in found:
            address = ipaddress.ip_address(str(sockaddr[0]).split("%")[0])
            if not _plain(address).is_link_local and (trusted or is_public(address)):
                allowed.append(str(address))
        if not allowed:
            raise httpcore.ConnectError("The host has no address that may be called")
        return list(dict.fromkeys(allowed))


class _Backend(httpcore.AsyncNetworkBackend):
    """Connects only to addresses the policy approved, looked up for this very connection."""

    def __init__(self, outbound: Outbound) -> None:
        self.outbound = outbound
        self.inner = httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        failure: Exception | None = None
        for address in await self.outbound.resolve(host, port):
            try:
                return await self.inner.connect_tcp(
                    address, port, timeout, local_address, socket_options
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                failure = exc
        raise failure or httpcore.ConnectError("No address could be reached")

    async def sleep(self, seconds: float) -> None:
        await self.inner.sleep(seconds)


def guarded_transport(outbound: Outbound, limits: httpx.Limits) -> httpx.AsyncHTTPTransport:
    transport = httpx.AsyncHTTPTransport(limits=limits, trust_env=False)
    # httpx offers no parameter for this; test_outbound.py fails if the attribute goes away.
    transport._pool._network_backend = _Backend(outbound)
    return transport


def default_base_url(preset: str, settings: Settings) -> str | None:
    if preset == "ollama":
        return settings.ollama_base_url
    found = presets().get(preset)
    return found.base_url if found else None


def validate_base_url(url: str, preset: str, settings: Settings) -> str:
    if refused := Outbound(settings).refusal(url):
        code, reason = refused
        raise bad_request(reason, code=code, param="base_url")
    found = presets().get(preset)
    kind, endpoints = (found.protocol, found.endpoints) if found else (preset, ())
    if endpoints and not Outbound(settings).is_local(url):
        # A key for one cloud must not end up at another host the operator happens to allow.
        parts = urlsplit(url)
        shapes = [urlsplit(e) for e in endpoints]
        if not any(
            _matches(s.hostname or "", (parts.hostname or "").lower(), 443)
            and parts.port in (None, 443)
            and parts.path.rstrip("/") == s.path
            for s in shapes
        ):
            shown = " or ".join(endpoints)
            raise bad_request(f"The base URL has to look like {shown}", param="base_url")
    if kind in ("ollama", "gemini", "anthropic") and urlsplit(url).path not in ("", "/"):
        raise bad_request("This provider's base URL must not contain a path", param="base_url")
    return url.rstrip("/")
