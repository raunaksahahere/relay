#!/usr/bin/env python3
"""Checks an installation and says what to do about each problem. Prints no secret values.

Standard library only, so it works when nothing else does.
"""

import json
import re
import shutil
import socket
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REQUIRED = (
    "POSTGRES_PASSWORD", "GRAFANA_ADMIN_PASSWORD", "RELAY_SECRET_KEY", "RELAY_SESSION_SECRET",
    "RELAY_INTERNAL_KEY", "RELAY_GATEWAY_DB_PASSWORD", "RELAY_ENCRYPTION_KEYS",
)  # fmt: skip
PORTS = {"WEB_PORT": (3000, "web"), "API_PORT": (8000, "edge")}
OBSERVABILITY = {
    "GRAFANA_PORT": (3001, "grafana"),
    "PROMETHEUS_PORT": (9090, "prometheus"),
    "JAEGER_PORT": (16686, "jaeger"),
}
failed = False


def report(ok: bool | None, what: str, fix: str = "") -> None:
    global failed
    failed |= ok is False
    mark = {True: "ok  ", False: "FAIL", None: "warn"}[ok]
    print(f"{mark}  {what}" + ("" if ok or not fix else f"\n      {fix}"))


def run(*command: str) -> tuple[bool, str]:
    try:
        done = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return False, ""
    return done.returncode == 0, done.stdout.strip()


def read_env() -> dict[str, str]:
    path = ROOT / ".env"
    if not path.exists():
        return {}
    return dict(re.findall(r"(?m)^([A-Z_]+)=(.*)$", path.read_text()))


def main() -> int:
    report(shutil.which("docker") is not None, "Docker is installed", "Install Docker Engine.")
    if not run("docker", "info")[0]:
        report(False, "Docker daemon is reachable", "Start Docker, or check your permissions.")
        return 1
    report(run("docker", "compose", "version")[0], "Docker Compose v2", "Install the plugin.")

    env = read_env()
    report(bool(env), ".env exists", "Run `make setup`, or `make demo`.")
    if not env:
        return 1
    missing = [name for name in REQUIRED if not env.get(name)]
    report(not missing, "Required secrets are set", f"Missing: {', '.join(missing)}. `make setup`")
    if env.get("RELAY_ENVIRONMENT") == "production":
        report(env.get("RELAY_DEMO_MODE") != "true", "Demo sign-in is off in production")
        report(env.get("RELAY_COOKIE_SECURE") == "true", "Secure cookies in production")
        report(len(env.get("RELAY_METRICS_TOKEN", "")) > 0, "Metrics token set in production")
    if (ROOT / ".env").stat().st_mode & 0o077:
        report(None, ".env is private", "Other users can read it: chmod 600 .env")
    report(run("docker", "compose", "config", "--quiet")[0], "Compose configuration is valid")

    ok, output = run("docker", "compose", "ps", "--all", "--format", "json")
    services = {s["Service"]: s for s in map(json.loads, output.splitlines())} if ok else {}
    ports = dict(PORTS)
    if "observability" in env.get("COMPOSE_PROFILES", ""):
        ports |= OBSERVABILITY
    for name, (default, service) in ports.items():
        port = int(env.get(name) or default)
        if services.get(service, {}).get("State") == "running":
            continue
        with socket.socket() as probe:
            probe.settimeout(1)
            report(probe.connect_ex(("127.0.0.1", port)) != 0, f"Port {port} is free for {service}",
                   f"Something else listens there. Set {name} in .env.")  # fmt: skip

    if not services:
        report(None, "The stack is not running", "`make up` or `make demo`")
        return int(failed)
    for name, service in sorted(services.items()):
        state, health = service["State"], service.get("Health", "")
        if name == "migrate":
            report(service["ExitCode"] == 0, "Migration job succeeded",
                   "`docker compose logs migrate`")  # fmt: skip
            continue
        report(state == "running" and health in ("", "healthy"), f"{name}: {health or state}",
               f"`docker compose logs {name}`")  # fmt: skip

    report(run("docker", "compose", "exec", "-T", "postgres", "pg_isready", "-U", "relay")[0],
           "PostgreSQL accepts connections")  # fmt: skip
    report(run("docker", "compose", "exec", "-T", "redis", "redis-cli", "ping")[1] == "PONG",
           "Redis answers")  # fmt: skip
    ok, current = run("docker", "compose", "exec", "-T", "api", "alembic", "current")
    report(ok and "(head)" in current, "Database is at the newest migration", "`make migrate`")
    url = f"http://127.0.0.1:{env.get('API_PORT') or 8000}/health/ready"
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            ready = response.status == 200
    except OSError:
        ready = False
    report(ready, "The public address answers its readiness check", "`make logs`")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
