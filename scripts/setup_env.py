#!/usr/bin/env python3
"""Creates .env from .env.example with freshly generated secrets.

An existing .env keeps every value it has. Settings that a newer version added are appended.

Standard library only, so it runs before anything is installed.
"""

import argparse
import base64
import os
import re
import secrets
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GENERATED = {
    "POSTGRES_PASSWORD": lambda: secrets.token_hex(24),
    "GRAFANA_ADMIN_PASSWORD": lambda: secrets.token_urlsafe(18),
    "RELAY_SECRET_KEY": lambda: secrets.token_urlsafe(48),
    "RELAY_SESSION_SECRET": lambda: secrets.token_urlsafe(48),
    "RELAY_INTERNAL_KEY": lambda: secrets.token_urlsafe(48),
    "RELAY_GATEWAY_DB_PASSWORD": lambda: secrets.token_hex(24),
    "RELAY_ENCRYPTION_KEYS": lambda: base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(),
}


def set_value(text: str, name: str, value: str) -> str:
    text, count = re.subn(rf"(?m)^{name}=.*$", lambda _: f"{name}={value}", text)
    if not count:
        raise SystemExit(f"{name} is missing from the env file")
    return text


# Added after the first release, so an existing .env may lack them. The original secrets are
# not in this list: inventing a new one would lock the user out of their own data.
ADDED_LATER = ("RELAY_SESSION_SECRET", "RELAY_INTERNAL_KEY", "RELAY_GATEWAY_DB_PASSWORD")


def add_missing(text: str) -> tuple[str, list[str]]:
    added = [n for n in ADDED_LATER if not re.search(rf"(?m)^{n}=.+$", text)]
    for name in added:
        if re.search(rf"(?m)^{name}=$", text):
            text = set_value(text, name, GENERATED[name]())
        else:
            text = f"{text.rstrip()}\n{name}={GENERATED[name]()}\n"
    # Observability became optional. An install that had it keeps it.
    if not re.search(r"(?m)^COMPOSE_PROFILES=", text):
        text = f"{text.rstrip()}\nCOMPOSE_PROFILES=observability\n"
        added.append("COMPOSE_PROFILES")
    return text, added


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--demo", action="store_true", help="turn demo mode on")
    demo = parser.parse_args().demo
    target = ROOT / ".env"
    if target.exists():
        text, added = add_missing(target.read_text())
        if added:
            target.write_text(text)
            print(f"Added to the existing .env: {', '.join(added)}")
        if demo and "RELAY_DEMO_MODE=true" not in text:
            if "RELAY_ENVIRONMENT=production" in text:
                raise SystemExit("Refusing to turn on demo mode in a production .env")
            target.write_text(set_value(text, "RELAY_DEMO_MODE", "true"))
            print("Turned on RELAY_DEMO_MODE in the existing .env")
        return
    text = (ROOT / ".env.example").read_text()
    for name, make in GENERATED.items():
        text = set_value(text, name, make())
    if demo:
        text = set_value(text, "RELAY_DEMO_MODE", "true")
    with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(text)
    print("Created .env with new secrets")


if __name__ == "__main__":
    main()
