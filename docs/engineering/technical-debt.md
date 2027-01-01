# Technical debt: audit of 0.6.0 (`7619d72`), 2027-01-01

Found by AI-assisted, read-only audits (Rust, Python and database, dashboard, infrastructure). This is not a human review. Nothing here is fixed yet.
**Checked** means the finding was compared with the code again. Everything else is as reported and needs checking before a change.
The repository and documentation audit had not reported when this was written.

No P0 was reported by the four audits above.

## P1

- Checked. A key that signs itself out (`api/dashboard/client.py` `sign_out`) does not call `bump_config`, so cached answers it brought in stay servable.
- Checked. Only `rate_limited` rejections are capped before they are stored (`pipeline/finish.rs`, `services/gateway.py`). `docs/security.md` says at most 20 stored rejections a second.
- Checked. Dashboard: `TeamContext` is not keyed by the team, so switching to a cached team can keep page state, such as a routing draft, from another team.
- Reported. One undecryptable credential stops model discovery for all later deployments (`workers/main.py` `refresh_models`); alerts and retention have no per-team isolation either.

## P2

- Checked. `docs/production-readiness.md` says the dashboard has axe checks. No test calls axe; `@axe-core/playwright` is unused.
- Checked. Unused: `motion`; the gateway's `thiserror` and `SharedProviders`; `estimate_cost`, `SemanticStore.bytes_used`, `FAULT_MODES`. `tokio-stream` was reported unused too.
- Checked. The Python SDK sends `User-Agent` 0.5.0.
- Checked. Dashboard: deleting an experiment asks for no confirmation; a finished experiment is polled every 3 s; an invalid `?range=` can throw.
- Reported. Dashboard: failed chart queries stay skeletons; UTC days can show as the day before; the proxy size limit trusts `content-length`; CodeMirror and Recharts load eagerly.
- Reported. Argon2 runs on the event loop; the experiment list aggregates every team's results before filtering; the key list is unbounded.
- Reported. The CLI accepts a 2xx with an unreadable body; streamed output has no total size limit.
- Reported. `scripts/restore.sh` drops the database before it knows the dump restores.
- Reported. Python engine metric labels are uncapped; uv is not pinned in CI; `make lint` and `typecheck` skip Rust; the Rust CI cache key has no toolchain; `cargo-audit` is built on every run.

## P3

Reported: forced drain recorded as client disconnect; semantic lookup cost marked `estimated` where other calls are `metered`; breaker probe TTL can shrink; `RelayDown` ignores the worker;
`dev.sh` and `backup.sh` shell details; CI cancels running `master` runs; toolchains not declared outside CI and Dockerfiles; small type and duplication cleanups; needless `export`s and the unused tooltip component.

## Baseline measured so far

| Measure | Value |
| --- | --- |
| Tracked files | 650 |
| Lines: Python / Rust / TSX + TS | 42,831 / 23,097 / 12,641 |
| Duplication (jscpd, 70 tokens, source only) | 9 clones, 0.22% |
| Dashboard build | 32 s; `.next/static` 3,047,646 bytes, JavaScript 854,219 gzipped |
| Tests, identical tree (`f7e7db1`) | Rust engine 986 + 26 skipped; Python engine 532 + 480; gateway 74; CLI 26; SDK 28; dashboard 81; browser 43 |
