#!/usr/bin/env python3
# /// script
# dependencies = ["httpx", "pillow"]
# ///
"""Memory, CPU, latency and limits of image requests, on the public and the Playground endpoint.

Runs against a stack that is already up, with simulated providers. Never point it at one you use:
it makes a team and some thousand requests. Memory is the resident size of the process, read
from /proc 50 times a second, so this needs Linux and the containers on the same machine.

    uv run --script benchmarks/images.py --project <compose project> --api http://localhost:18000 \
        --origin http://localhost:3000 [--seconds 5] [--out file.json]
"""

import argparse
import asyncio
import base64
import collections
import io
import json
import os
import random
import statistics
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import httpx
from PIL import Image

TICK = os.sysconf("SC_CLK_TCK")
MODEL = "openai-sim/sim-gpt-small"


def picture(kind: str, width: int, height: int, *, noise: bool = True) -> bytes:
    pixels = (
        random.Random(1).randbytes(width * height * 3) if noise else b"\xc8" * (width * height * 3)
    )
    out = io.BytesIO()
    image = Image.frombytes("RGB", (width, height), pixels)
    image.save(out, kind, **({"quality": 85} if kind == "JPEG" else {}))
    return out.getvalue()


def url(raw: bytes) -> str:
    kind = "png" if raw.startswith(b"\x89PNG") else "jpeg"
    return f"data:image/{kind};base64,{base64.b64encode(raw).decode()}"


def ask(*urls: str, **extra: object) -> bytes:
    content = [{"type": "input_text", "text": "What is this?"}]
    content += [{"type": "input_image", "image_url": u} for u in urls]
    body = {
        "model": MODEL,
        "input": [{"role": "user", "content": content}],
        "max_output_tokens": 60,
    }
    return json.dumps(body | extra).encode()


class Process:
    """Peak memory and CPU time of a container's main process while a block runs."""

    def __init__(self, project: str, service: str) -> None:
        name = subprocess.check_output(
            ["docker", "ps", "-q", "--filter", f"label=com.docker.compose.project={project}",
             "--filter", f"label=com.docker.compose.service={service}"], text=True).split()  # fmt: skip
        if len(name) != 1:
            raise SystemExit(f"{service}: expected one container, found {len(name)}")
        found = subprocess.check_output(["docker", "inspect", "-f", "{{.State.Pid}}", name[0]])
        self.proc = Path("/proc") / found.decode().strip()

    def mib(self) -> float:
        [line] = [
            x for x in (self.proc / "status").read_text().splitlines() if x.startswith("VmRSS")
        ]
        return int(line.split()[1]) / 1024

    def cpu(self) -> float:
        fields = (self.proc / "stat").read_text().rsplit(")", 1)[1].split()
        return (int(fields[11]) + int(fields[12])) / TICK

    async def watch(self, seen: list[float]) -> None:
        while True:
            seen.append(self.mib())
            await asyncio.sleep(0.02)


async def load(send, gateway: Process, body: bytes, clients: int, seconds: float) -> dict:  # type: ignore[no-untyped-def]
    took: list[float] = []
    codes: collections.Counter = collections.Counter()
    before, cpu, seen = gateway.mib(), gateway.cpu(), [gateway.mib()]
    watcher = asyncio.create_task(gateway.watch(seen))
    end = time.perf_counter() + seconds

    async def client() -> None:
        while time.perf_counter() < end:
            start = time.perf_counter()
            try:
                r = await send(body)
            except httpx.TransportError as error:
                codes[type(error).__name__] += 1  # a refusal must be an answer, so this is a fault
                continue
            codes[str(r.status_code)] += 1
            if r.status_code == 200:
                took.append((time.perf_counter() - start) * 1000)

    start = time.perf_counter()
    await asyncio.gather(*(client() for _ in range(clients)))
    ran = time.perf_counter() - start
    used = gateway.cpu() - cpu
    watcher.cancel()
    await asyncio.sleep(3)
    took.sort()
    return {
        "clients": clients, "body_mb": round(len(body) / 1e6, 2), "answers": dict(codes),
        "per_second": round(len(took) / ran, 1),
        "p50_ms": round(statistics.median(took), 1) if took else None,
        "p95_ms": round(took[int(len(took) * 0.95)], 1) if took else None,
        "cpu_ms_per_request": round(used * 1000 / max(sum(codes.values()), 1), 2),
        "memory_mib": {"before": round(before, 1), "peak": round(max(seen), 1),
                       "after_3s": round(gateway.mib(), 1)},
    }  # fmt: skip


async def left(send, gateway: Process, body: bytes, count: int) -> dict:  # type: ignore[no-untyped-def]
    """Clients that go away half a second after sending."""
    before, seen = gateway.mib(), [gateway.mib()]
    watcher = asyncio.create_task(gateway.watch(seen))
    for _ in range(3):
        tasks = [asyncio.create_task(send(body)) for _ in range(count)]
        await asyncio.sleep(0.5)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    # What they held must be free again at once.
    await asyncio.sleep(0.5)
    again = (await send(body)).status_code
    watcher.cancel()
    await asyncio.sleep(3)
    return {"clients": count, "rounds": 3, "next_request": again,
            "memory_mib": {"before": round(before, 1), "peak": round(max(seen), 1),
                           "after_3s": round(gateway.mib(), 1)}}  # fmt: skip


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--api", required=True)
    parser.add_argument("--origin", default="http://localhost:3000")
    parser.add_argument("--seconds", type=float, default=5)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    gateway = Process(args.project, "gateway")
    http = httpx.AsyncClient(base_url=args.api, timeout=60, headers={"Origin": args.origin},
                             limits=httpx.Limits(max_connections=100))  # fmt: skip
    account = {"email": f"{uuid4().hex[:8]}@example.com", "name": "Benchmark",
               "password": uuid4().hex, "team_name": "images"}  # fmt: skip
    (await http.post("/api/auth/register", json=account)).raise_for_status()
    me = (await http.get("/api/auth/me")).json()
    team = f"/api/teams/{me['teams'][0]['id']}"
    http.headers["X-CSRF-Token"] = me["csrf_token"]
    made = await http.post(f"{team}/keys", json={"name": "images"})
    made.raise_for_status()
    key = {"Authorization": f"Bearer {made.json()['key']}"}
    limits = {"rpm": 1_000_000, "tpm": 1_000_000_000}
    (await http.put(f"{team}/rate-limits", json=limits)).raise_for_status()

    kind = {"Content-Type": "application/json"}
    api = httpx.AsyncClient(base_url=args.api, timeout=60, headers=key | kind,
                            limits=httpx.Limits(max_connections=100))  # fmt: skip
    senders = {
        "public": lambda body: api.post("/v1/responses", content=body),
        "playground": lambda body: http.post(
            f"{team}/playground/responses", content=body, headers=kind
        ),
    }

    small, big = picture("PNG", 290, 230), picture("PNG", 1240, 1000)
    photo = picture("JPEG", 2600, 2000)
    flat = picture("PNG", 5000, 5000, noise=False)
    print(
        {"small PNG": len(small), "large PNG": len(big), "JPEG": len(photo), "flat PNG": len(flat)}
    )
    cases = {
        "text": (ask(), 10),
        "PNG, 200 KB": (ask(url(small)), 10),
        "PNG, 3.7 MB": (ask(url(big)), 10),
        "JPEG, 5.2 megapixels": (ask(url(photo)), 10),
        "PNG, 25 megapixels of one colour": (ask(url(flat)), 10),
        "three PNGs, 11 MB": (ask(*[url(big)] * 3), 10),
        "three PNGs, 11 MB, 30 clients": (ask(*[url(big)] * 3), 30),
        "refused: cut off, 3.7 MB": (ask(url(big[:-100])), 10),
    }
    loads: dict = {}
    for name, (body, clients) in cases.items():
        for where, send in senders.items():
            loads.setdefault(name, {})[where] = r = await load(
                send, gateway, body, clients, args.seconds
            )
            print(
                f"{name:34}{where:11}", {k: v for k, v in r.items() if k != "clients"}, flush=True
            )
    gone = {w: await left(s, gateway, ask(url(big)), 10) for w, s in senders.items()}
    print("clients that leave", gone)

    side = picture("PNG", 8001, 1, noise=False)
    pixels = picture("PNG", 5001, 5000, noise=False)
    over = {
        "one image over 5 MB": [picture("PNG", 1300, 1300)],
        "all images over 14 MB": [big] * 4,
        "11 images": [small] * 11,
        "a side over 8000": [side],
        "over 25 megapixels": [pixels],
        "all over 50 megapixels": [flat] * 3,
    }
    checks = {}
    for name, images in over.items():
        checks[name] = {}
        for where, send in senders.items():
            r = await send(ask(*map(url, images)))
            checks[name][where] = [r.status_code, r.json()["error"]["code"]]
    for name, body in {
        "body over 20 MB": ask("data:image/png;base64," + "A" * 20_100_000),
        "2 MB of text": ask(input="x" * 2_000_000),
        "web address": ask("https://example.com/a.png"),
    }.items():
        checks[name] = {}
        for where, send in senders.items():
            r = await send(body)
            checks[name][where] = [r.status_code, r.json()["error"]["code"]]
    for name, found in checks.items():
        same = "" if found["public"] == found["playground"] else "  DIFFERENT"
        print(f"{name:26}{found['public']}{same or ''} {found['playground'] if same else ''}")
    if args.out:
        report = {"measured_at": datetime.now(UTC).isoformat(timespec="seconds"),
                  "seconds_per_run": args.seconds, "loads": loads, "clients_that_leave": gone,
                  "limits": checks}  # fmt: skip
        args.out.write_text(json.dumps(report, indent=2) + "\n")


asyncio.run(main())
