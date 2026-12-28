#!/usr/bin/env python3
"""Replaces the API and gateway containers and checks that the edge finds the new ones quickly.

Their addresses change, and they are away long enough for a DNS lookup to fail in between. That is
when nginx used to keep the old address for 30 seconds. The running stack is interrupted for about
half a minute, so use it on a test stack: python scripts/check_replacement.py --yes
"""

import subprocess
import sys
import time
import urllib.error
import urllib.request

ALLOWED = 6.0  # seconds from a healthy container to an answer through the edge
SERVICES = {"api": "/health/live", "gateway": "/health/gateway"}


def compose(*args: str) -> str:
    return subprocess.run(
        ["docker", "compose", *args], check=True, capture_output=True, text=True
    ).stdout


def answers(url: str) -> bool:
    try:
        return urllib.request.urlopen(url, timeout=3).status == 200
    except (urllib.error.URLError, TimeoutError, ConnectionError):
        return False


def main() -> int:
    if sys.argv[1:] != ["--yes"]:
        print(__doc__)
        return 2
    port = compose("port", "edge", "8000").strip().rsplit(":", 1)[1]
    urls = {name: f"http://127.0.0.1:{port}{path}" for name, path in SERVICES.items()}
    assert all(map(answers, urls.values())), "the stack is not up"
    image = compose("images", "-q", "edge").strip()
    edge = compose("ps", "-q", "edge").strip()
    network = subprocess.run(
        ["docker", "inspect", "-f", "{{range $k, $v := .NetworkSettings.Networks}}{{$k}}{{end}}", edge],
        check=True, capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip
    compose("rm", "-sf", *SERVICES)
    # Takes the first address that became free, so that at least one service gets another.
    holder = subprocess.run(
        ["docker", "run", "-d", "--rm", "--network", network, image, "sleep", "120"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip
    try:
        end = time.monotonic() + 8  # requests keep coming, so nginx looks the names up in vain
        while time.monotonic() < end:
            assert not any(map(answers, urls.values()))
            time.sleep(0.2)
        compose("up", "-d", "--no-deps", "--wait", *SERVICES)
        healthy, late = time.monotonic(), dict(urls)
        while late and time.monotonic() - healthy < 60:
            for name in [n for n, url in late.items() if answers(url)]:
                took = time.monotonic() - healthy
                print(f"{name}: reachable {took:.1f} s after it was healthy")
                if took <= ALLOWED:
                    del late[name]
                else:
                    return 1
            time.sleep(0.1)
        return 1 if late else 0
    finally:
        subprocess.run(["docker", "rm", "-f", holder], check=False, capture_output=True)


if __name__ == "__main__":
    sys.exit(main())
