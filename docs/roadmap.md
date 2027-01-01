# Roadmap

Everything below is **planned**, not built. Dates are not promised. What exists is in the [changelog](../CHANGELOG.md),
and what is proven is in [production readiness](production-readiness.md).

## v0.7.0: production operations and deployment

- Deployment reliability and graceful rolling upgrades
- Automated backups, backup restoration tests and disaster recovery
- Alert delivery, operational diagnostics and runbooks
- Sustained-load testing and resource optimisation
- Cost report performance, and cancelling long database queries
- Redis purge durability and crash recovery; cache invalidation that does not depend on clocks
- Limits on what a streamed answer may take, and on the number of metric label values
- Paging of the API key list
- Verification against hosted providers

## v0.8.0: advanced routing and model evaluation

- Routing optimisation, workload-specific routing and policy experiments
- Model quality evaluation and model selection
- Semantic cache: better recall, fresh independent evaluation datasets, and its economics

The semantic cache stays experimental and off by default until that evaluation says otherwise.

## v0.9.0: stabilisation and compatibility

- API compatibility, performance stabilisation and long-term upgrade tests
- Remaining [technical debt](engineering/technical-debt.md), regression testing and documentation
- Release candidate

## v1.0.0: stable self-hosted release

- Stable API contracts and a defined support and compatibility policy
- Verified deployment and upgrade procedures with operational documentation
- Stated criteria for production readiness
