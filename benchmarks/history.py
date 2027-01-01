#!/usr/bin/env python3
"""How simulations and reports get slower as a team's history grows.

One isolated stack of this checkout. A few thousand real requests to simulated providers are
copied under new IDs, in order of time as they would have come, over the last 29 days until the team has as many as asked for.

    python3 benchmarks/history.py [--sizes 50000 200000 500000]

Writes results/<version>/history.json.
"""

import argparse
import base64
import json
import os
import secrets
import statistics
from datetime import UTC, datetime

import compare
import insights
import run
from compare import HERE, version_of

COPY = """
create temp table made as
  select gen_random_uuid() as id, r.id as old,
  now() - random() * interval '29 days' as at
  from (select id, row_number() over (order by id) n from {t} where team_id = '{team}'
        and status = 'success' order by id limit 2000) r
  join generate_series(0, {more} - 1) g on g % 2000 + 1 = r.n;
insert into gateway_requests select (jsonb_populate_record(r, jsonb_build_object(
  'id', m.id, 'created_at', m.at))).* from made m join gateway_requests r on r.id = m.old order by m.at;
insert into usage_ledger select (jsonb_populate_record(l, jsonb_build_object(
  'id', gen_random_uuid(), 'request_id', m.id, 'created_at', m.at))).*
  from made m join usage_ledger l on l.request_id = m.old order by m.at;
analyze gateway_requests; analyze usage_ledger;
"""
REPORTS = ("/api/client/costs?range=30d&by=model", "/api/client/costs?range=30d&by=session",
           "/api/client/forecast", "/api/client/semantic-caches?days=30")  # fmt: skip


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", type=int, nargs="+", default=[50_000, 200_000, 500_000])
    args = parser.parse_args()
    os.environ |= {
        "BENCH_DIR": str(HERE), "BENCH_PASSWORD": secrets.token_hex(16),
        "BENCH_SECRET": secrets.token_hex(32),
        "BENCH_FERNET": base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(),
        "BENCH_INTERNAL": secrets.token_hex(32), "BENCH_GATEWAY_PASSWORD": secrets.token_hex(16),
        "BENCH_WORKERS": "1", "BENCH_COMMIT": "off",
    }  # fmt: skip
    run.engine = "rust"
    v = compare.Version("new", HERE.parent)
    v.setup = "insights"
    found = []
    try:
        v.start()
        run.sh([*v.compose, "exec", "-d", "api", "python", "-m", "app.workers.main"])
        compare.measure(v, "requests to copy", insights.CASES["no cache"][0], 6)
        team, key = v.keys["plain"]["team"], v.keys["simulate"]["key"]
        count = f"select count(*) from gateway_requests where team_id = '{team}'"
        for size in args.sizes:
            run.sql(COPY.format(t="gateway_requests", team=team, more=size - int(run.sql(count)[0])))
            sims = [insights.simulate(v, key, days=30) for _ in range(3)]
            pages = {p: statistics.median(insights.call(v, key, "GET", p)["ms"] for _ in range(3))
                     for p in REPORTS}  # fmt: skip
            found.append({"requests": int(run.sql(count)[0]), "simulations": sims, "reports_ms": pages})
            print(json.dumps(found[-1]), flush=True)
    finally:
        v.stop()
    out = {
        "measured_at": datetime.now(UTC).isoformat(timespec="seconds"), "machine": run.machine(),
        "note": "Copies of requests to simulated providers; PostgreSQL did not wait for the disk",
        "sizes": found,
    }  # fmt: skip
    file = HERE / "results" / version_of(HERE.parent) / "history.json"
    file.write_text(json.dumps(out, indent=1) + "\n")


if __name__ == "__main__":
    main()
