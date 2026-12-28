# 12. The Python engine after 0.3.0

**Status:** accepted for 0.3.0. To be decided again before the next minor release.

**Context.** The Python engine is a second implementation of `/v1`, kept to roll back from the Rust gateway
([9](0009-rust-gateway.md)). Since 0.3.0 the two are no longer equal: it cannot call nine of the
twelve provider presets. A rollback therefore stops part of the traffic of a team that uses them.

What it costs: about 3,600 lines (`services/gateway.py`, `services/run.py`, `routing/`, the four adapters),
one more suite run per change, and every rule of money and retries written twice. What it gives: a way back
that needs one setting, and a reference that the Rust gateway is compared with field by field.

**Options.**

| Option | For | Against |
| --- | --- | --- |
| Bring it level with Rust | Rollback works for everyone | Doubles the cost of every provider, for an engine that is not the default |
| Freeze it at what 0.2.0 did | Rollback for existing workloads, small cost | The gap grows with each release |
| Remove it | One implementation | No way back while no hosted provider is verified live |

**Decision.** Freeze it. It gets fixes for security, accounting and data that both engines share, and
no new providers or features. It says clearly what it cannot do. It is neither removed nor deprecated in 0.3.0.

**Consequences.** Rolling back a team with new providers means rolling back its policies too, or
restoring 0.2.0 ([switching engines](../deployment.md#switching-engines)). Tests of newer providers are skipped
on this engine. The recommendation for the next decision is removal, once the conditions in
[deployment](../deployment.md#removing-the-python-engine) hold.
