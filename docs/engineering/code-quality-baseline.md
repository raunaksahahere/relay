# Code quality baseline: 0.6.0 (`7619d72`), 2027-01-01

Measured on one 7 GB laptop, before the maintenance pass that precedes 0.7.0. What was found and what is left is in
[technical debt](technical-debt.md).

## Size

| Measure | Value |
| --- | --- |
| Tracked files | 650 |
| Python | 199 files, 42,831 lines |
| Rust | 57 files, 23,097 lines |
| TypeScript and TSX | 138 files, 12,641 lines |
| Markdown | 102 files, 7,270 lines |
| Lua / shell | 206 / 82 lines |
| Generated or binary (benchmark results, lock files, images) | 65 files |
| Direct dependencies: gateway crates / CLI crates / dashboard runtime packages | 36 / 10 / 26 |

Largest source files: `services/gateway.py` 1,679 lines, `gateway/src/schema.rs` 1,133, `api/dashboard/providers.py` 1,131,
`routing.rs` 1,073, `models/tables.py` 1,059.

## Complexity and duplication

| Tool | Result |
| --- | --- |
| jscpd 4 (70 tokens, 8 lines, source only) | 9 clones, 131 lines, 0.22%; mostly the SDK's sync and async pairs |
| radon, cyclomatic grade D or worse | worst: `routing/replay.py` `report` (55), `routing/engine.py` `exclusion` (53), `dashboard/providers.py` `provider_list` (39) |
| ruff `C901, PLR0912, PLR0915, BLE, T20` on `app` (not part of the project's rules) | 26 findings |
| knip 5 | 2 unused packages (`motion`, `@axe-core/playwright`), 43 unused exports, mostly component re-exports |
| `cargo fmt`, `clippy -D warnings`, ruff, mypy strict, tsc, eslint, `npm audit` | clean |

## Tests and coverage

| Suite | Passed | Skipped |
| --- | --- | --- |
| Backend on the Rust engine | 986 | 26 |
| Backend on the Python engine | 532 | 480 |
| Gateway unit | 74 | 2 ignored |
| CLI / Python SDK / dashboard unit | 26 / 28 / 81 | 0 |
| Browser | 43 | 0 |

Backend line and branch coverage on the Python engine: 84%. It does not include the Rust engine, whose coverage was not
measured (no `cargo-llvm-cov`).

## Build

| Measure | Value |
| --- | --- |
| Images: gateway / API / dashboard | 63.6 / 402.3 / 307.2 MB |
| Dashboard build | 32 s, 804 MB peak memory |
| `.next/static`, JavaScript gzipped | 3,047,646 and 854,219 bytes |

Request performance was not measured again here: the committed results are in `benchmarks/results/v0.6.0`.

## After the maintenance pass

| Measure | Before | After |
| --- | --- | --- |
| Backend tests, Rust / Python engine | 986 / 532 | 993 / 539, same skips |
| CLI / SDK / dashboard unit / browser | 26 / 28 / 81 / 43 | 27 / 29 / 84 / 43, the last now with axe |
| Backend coverage, Python engine | 84% | 84% |
| Images, gateway / API / dashboard | 63.6 / 402.3 / 307.2 MB | unchanged |
| JavaScript gzipped | 854,219 bytes | 858,222 bytes (+0.5%) |
| Direct dependencies: gateway crates / dashboard packages | 36 / 26 | 34 / 25 |

The gateway benchmark (`benchmarks/run.py --engine rust`) was run on both commits back to back. The new commit was equal or
better in most rows. The laptop was running another project, and single runs of the same commit differed by up to a factor of
two in the tail, so this shows no visible regression and no improvement.
