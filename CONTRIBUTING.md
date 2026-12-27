# Contributing

## Set up

Docker, Python 3.12 with [uv](https://docs.astral.sh/uv/), Node 24 and Rust 1.98.

```bash
make setup          # .env with new secrets, and dependencies
make test-services  # throwaway PostgreSQL on 55432 and Redis on 56379
make test           # everything except the browser tests
make demo && make test-e2e
```

`make help` lists the rest. None of this needs a provider key.

## Where things are

`apps/gateway` (Rust) serves inference, `apps/api` (FastAPI) is the control plane and owns the
schema, `apps/web` (Next.js) is the dashboard, `packages/python-sdk` the client. Start with
[docs/technology-stack.md](docs/technology-stack.md), which maps each kind of change to its files,
then [docs/architecture.md](docs/architecture.md) and [docs/service-contracts.md](docs/service-contracts.md).

## Rules that are easy to break

- Money is integer microdollars, and `usage_ledger` is the source of every spending figure.
- Every team route takes a `TeamAccess` alias (`Viewer`, `Configurer`, ...) and filters by
  `access.team_id`.
- A change to providers, models, policies, limits or budgets calls `bump_config` in the same
  transaction.
- A behaviour of `/v1` that one engine has, the other has too. The backend suite runs on both
  (`make test-gateway`, `make test-integration`).
- Never log prompts. Metric labels stay bounded: no request, user or key IDs.

## Pull requests

One change per request, with a test that fails without it. Say what you verified and what you did
not. Add a line to [CHANGELOG.md](CHANGELOG.md) when a user or operator would notice.

## Releases

Versions follow [semantic versioning](https://semver.org): a breaking change to `/v1`, to the
configuration or to the upgrade path is a major version. To release, move the changelog's
"Unreleased" entries under the new version, check that CI is green on that commit, and tag it.
