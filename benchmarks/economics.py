#!/usr/bin/env python3
"""When the semantic cache pays, in money and in time.

Every combination of how long embedding takes, how long an answer takes, and which share of the
questions was asked before. Providers and prices are simulated: the times are set, the amounts
come from the made-up prices of the simulated models, and no provider is called.

    python3 benchmarks/economics.py [--seconds 3] [--clients 50]

Writes results/<version>/economics.json.
"""

import argparse
import base64
import json
import os
import secrets
import statistics
from datetime import UTC, datetime

import compare
import run
from compare import HERE, chat, version_of

EMBEDDING = (5, 20, 50)
ANSWER = (50, 250, 500, 1000)
REPEATED = (0, 0.1, 0.25, 0.5, 0.75, 0.9)
WORD = "What does the word VARIES mean?"
BODY = chat("relay/paid", temperature=0, max_tokens=300,
            messages=[{"role": "user", "content": WORD}], relay={})  # fmt: skip
SLOW = """
import asyncio, sys
from uuid import UUID
from app.core.config import get_settings
from app.core.container import Container
from app.providers.mock import Fault
async def main():
    c = Container(get_settings())
    for id_, ms in PAIRS:
        await c.registry.faults.set(UUID(id_), Fault(None, latency_ms=ms))
asyncio.run(main())
"""


def delays(v: compare.Version, embedding: int, answer: int) -> None:
    ids = v.keys["semantic"]["slow"]
    pairs = [(ids["openai"], embedding), (ids["anthropic"], answer)]
    run.sh([*v.compose, "exec", "-T", "api", "python", "-"], f"PAIRS = {pairs!r}\n{SLOW}")


def cell(v: compare.Version, share: float | None, name: str, seconds: int, clients: int) -> dict:
    """`share` None: the same questions without asking for the semantic cache."""
    team = v.keys["semantic"]
    body = BODY if share is None else {**BODY, "relay": {"semantic_cache": True}}
    since = run.sql("select now()")[0]
    out = run.load(name, KEY=team["key"], VUS=clients, DURATION=f"{seconds}s", VARY="VARIES",
                   REPEAT=share or 0, BODY=json.dumps(body, separators=(",", ":")))  # fmt: skip
    if out["limited"] + out["budget"] + out["other"] or not out["ok"]:
        raise SystemExit(f"{name}: {out}")
    mine = f"team_id = '{team['team']}' and created_at >= '{since}'"
    saved, hits = run.sql(
        "select coalesce(sum(semantic_saved_micro) filter (where semantic_status = 'hit'), 0), "
        f"count(*) filter (where semantic_status = 'hit') from gateway_requests where {mine}"
    )
    looked, answers, lookups = run.sql(
        "select coalesce(sum(cost_micro) filter (where attempt_no = 0), 0), "
        "coalesce(sum(cost_micro) filter (where attempt_no > 0), 0), "
        f"count(*) filter (where attempt_no = 0) from usage_ledger where {mine}"
    )
    n = out["ok"]
    ms = {k: round(out[k]["p50"], 1) if out[k] else None
          for k in ("ms", "matched_ms", "unmatched_ms")}  # fmt: skip
    return {
        "requests": n, "requests_per_second": out["rps"],
        "mean_ms": round(out["ms"]["avg"], 1), "p50_ms": ms["ms"],
        "p95_ms": round(out["ms"]["p95"], 1), "hit_p50_ms": ms["matched_ms"],
        "miss_p50_ms": ms["unmatched_ms"], "hit_rate": round(int(hits) / n, 3),
        "cpu_ms_per_request": round(out["cpu_s"] * 1000 / n, 2), "memory_mib": out["memory_peak_mib"],
        "per_1000_requests_usd": {
            "answers_paid": round(int(answers) / n / 1000, 5),
            "gross_saved": round(int(saved) / n / 1000, 5),
            "lookups_paid": round(int(looked) / n / 1000, 5),
            "net_saved": round((int(saved) - int(looked)) / n / 1000, 5),
        },
    }  # fmt: skip


def money_table() -> list[dict]:
    """The share of lookups that has to match to pay for all of them, by arithmetic alone. An
    amount is rounded up to a microdollar, as the ledger does."""
    cases = [
        # question and answer tokens, USD per million tokens: answer in and out, embedding in
        ("short answer, small model", 20, 100, 0.15, 0.60, 0.02),
        ("usual answer, middle model", 20, 300, 1.00, 5.00, 0.02),
        ("long answer, large model", 20, 1000, 5.00, 25.00, 0.13),
        ("one word, small model, dearer embedding", 20, 2, 0.05, 0.40, 0.18),
        ("local model that costs nothing, paid embedding", 20, 300, 0.0, 0.0, 0.02),
    ]
    out = []
    for name, asked, said, price_in, price_out, embedding in cases:
        answer = -(-(asked * price_in + said * price_out) // 1)
        lookup = -(-(asked * embedding) // 1)
        out.append({
            "case": name, "question_tokens": asked, "answer_tokens": said,
            "usd_per_mtok": {"in": price_in, "out": price_out, "embedding": embedding},
            "answer_micro": int(answer), "lookup_micro": int(lookup),
            "break_even_hit_rate": round(lookup / answer, 4) if answer else None,
            "never_pays": not answer or lookup >= answer,
        })  # fmt: skip
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=3)
    parser.add_argument("--clients", type=int, default=50)
    args = parser.parse_args()
    os.environ |= {
        "BENCH_DIR": str(HERE), "BENCH_PASSWORD": secrets.token_hex(16),
        "BENCH_SECRET": secrets.token_hex(32),
        "BENCH_FERNET": base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(),
        "BENCH_INTERNAL": secrets.token_hex(32), "BENCH_GATEWAY_PASSWORD": secrets.token_hex(16),
        "BENCH_WORKERS": "1",
    }  # fmt: skip
    run.engine = "rust"
    v = compare.Version("new", HERE.parent)
    v.setup = "insights"
    found = []
    try:
        v.start()
        cell(v, None, "warm-up (discarded)", 5, args.clients)
        for answer in ANSWER:
            for embedding in EMBEDDING:
                delays(v, embedding, answer)
                # The same questions without the cache, next to those they are compared with.
                for share in (None, *REPEATED):
                    name = f"{answer} {embedding} {'no cache' if share is None else f'{share:.0%}'}"
                    found.append({"answer_ms": answer, "embedding_ms": embedding, "repeated": share,
                                  **cell(v, share, name, args.seconds, args.clients)})  # fmt: skip
    finally:
        v.stop()
    edges = []
    for answer in ANSWER:
        plain = [f["p50_ms"] for f in found if f["answer_ms"] == answer and f["repeated"] is None]
        for embedding in EMBEDDING:
            mine = [f for f in found if (f["answer_ms"], f["embedding_ms"]) == (answer, embedding)]
            hits = [f["hit_p50_ms"] for f in mine if f["hit_p50_ms"] and f["repeated"]]
            misses = [f["miss_p50_ms"] for f in mine if f["miss_p50_ms"]]
            none, hit, miss = (statistics.median(x) for x in (plain, hits, misses))
            # h hits cost h * hit + (1 - h) * miss, which has to stay under what no cache takes.
            edges.append({
                "answer_ms": answer, "embedding_ms": embedding, "no_cache_p50_ms": none,
                "no_cache_range": [min(plain), max(plain)],
                "hit_p50_ms": hit, "hit_range": [min(hits), max(hits)],
                "miss_p50_ms": miss, "miss_range": [min(misses), max(misses)],
                "time_break_even_hit_rate":
                    "never" if hit >= none else round(max(miss - none, 0) / (miss - hit), 3),
            })  # fmt: skip
    out = {
        "measured_at": datetime.now(UTC).isoformat(timespec="seconds"), "machine": run.machine(),
        "seconds_per_cell": args.seconds, "clients": args.clients,
        "note": "SIMULATED providers and prices. Delays are set; each cell ran once. hit_rate is "
                "what happened, repeated what was asked for: an old answer leaves the 128 that are "
                "compared when many new ones come in",
        "cells": found, "time_break_even": edges, "money_break_even_by_arithmetic": money_table(),
    }  # fmt: skip
    file = HERE / "results" / version_of(HERE.parent) / "economics.json"
    file.write_text(json.dumps(out, indent=1) + "\n")
    for e in [*edges, *out["money_break_even_by_arithmetic"]]:
        print(e)


if __name__ == "__main__":
    main()
