# Technical debt after the audit of 0.6.0

AI-assisted, read-only audits (Rust, Python and database, dashboard, infrastructure, repository) ran on 2027-01-01
against `7619d72`. This is not a human code review. Numbers are in the [baseline](code-quality-baseline.md).
**Checked** means the finding was compared with the code. Everything else is as reported and needs checking before a change.

No P0 was reported. The P1 findings and most P2 findings were fixed in the same pass; the commits say how.

## P1

None open.

## P2

The first three are 0.7.0 priorities in the [roadmap](../roadmap.md).

- Reported. Streamed output has no total size limit in the gateway.
- Reported. The Python engine does not cap metric label values.
- Reported. The API key list is not paged.
- Checked. `restore.sh` is tested in CI against a stand-in for `docker` only; a real restore was tried by hand.
- Checked. The dashboard proxy refuses an oversized body by its `content-length` only; a chunked body is read into memory first. The API has its own limits behind it.
- Checked. The dashboard container logs `ENOENT ... mkdir '/app/.next/cache'` when Next.js tries to cache an image: its file system is read-only there. Pages still load.
- Reported. The dashboard loads CodeMirror and Recharts before they are needed.
- Reported. uv is `0.13.*` in the images and unpinned in CI; `cargo-audit` is compiled on every CI run.
- Reported. Timing-dependent tests remain in `test_providers.py`, `test_lab.py` and `gateway.spec.ts`.
- Reported. `examples/` is neither tested nor linted; `scripts/`, `infrastructure/` and `benchmarks/` are not linted with the project's rules.

## P3

- Reported. A forced drain is recorded as a client disconnect; a semantic lookup's cost is marked `estimated` where other calls are `metered`.
- Checked. A half-open circuit's probe set takes the TTL of the latest probe, which can be shorter than an earlier one's.
- Reported. `RelayDown` does not watch the worker; toolchain versions are declared only in CI and Dockerfiles.
- Reported. Small type and duplication cleanups, needless `export`s, the unused tooltip component.
- Reported. Unreferenced images in `docs/screenshots`.
- Checked. The largest functions (routing replay and exclusion, provider list) are long but tested; split them when next changed.
- Checked. `chrono` is flagged unmaintained (RUSTSEC-2026-0543). No fixed version exists, and `sqlx` uses it too. Review again at 0.7.0.

Purge durability in Redis, cache invalidation that depends on clocks, cost report performance and cancelling long queries are
0.7.0 work, listed in the [roadmap](../roadmap.md).
