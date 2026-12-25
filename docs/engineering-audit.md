# Engineering audit

Audit of `master` at `9e3ff81` (the hybrid Rust, Python and TypeScript system), 2026-12-25.
What has been verified, and how, is in [production-readiness.md](production-readiness.md).

## Method

The test suites, lint and type checks and a release build as a baseline; every page opened in a
browser at desktop and phone width; axe (WCAG 2.2 AA rules) on every page in both themes; overflow
at 320 to 1920 px; `npm audit`, `pip-audit`, `cargo audit`; query plans on a disposable database
with 300,000 requests; a reading of the gateway's request, budget and settlement paths, the Python
settlement and worker, authentication and the outbound URL checks.

The migration claims hold: the Rust gateway serves `/v1`, the Playground, the Lab and the routing
preview, and `/v1` keeps answering with the Python API stopped. The baseline was green: 338 backend
tests on Rust, 281 on Python, 14 Rust unit, 31 web, 14 SDK.

## Findings

P0 is data loss, unauthorised access, billing corruption or broken core function. **None found.**
That is the result of this review, not a proof of absence.

| ID | Sev | Finding | State |
| --- | --- | --- | --- |
| A1 | P1 | `RELAY_ENVIRONMENT=production` accepts `RELAY_DEMO_MODE=true`, which lets anyone sign in | fixed |
| A2 | P1 | The gateway takes any number of requests at once, so a burst is bounded only by memory | fixed: `RELAY_GATEWAY_MAX_IN_FLIGHT` |
| A3 | P1 | With open registration, a stranger can create a team, point a local provider at `host.docker.internal:<port>` and learn what listens there | mitigated: startup warning and documentation |
| A4 | P1 | A request with no budget whose gateway dies mid-call is marked `orphaned` but has no ledger entry, although the provider may have billed it | documented limitation |
| A5 | P1 | No tooling to back up or restore, and none to diagnose a broken install | fixed: `make backup`, `restore`, `doctor` |
| A6 | P2 | Three WCAG violations: links in text told apart by colour alone, unnamed weight sliders, invalid definition list in the routing preview | fixed; axe reports nothing on 17 pages |
| A7 | P2 | Every dashboard page scrolls sideways by 5 px at 320 px | fixed |
| A8 | P2 | The request list and export load routing, timeline and stored prompts that they never return | fixed |
| A9 | P2 | The reconciler counts and charges the request row even if another settlement got there first | fixed |
| A10 | P2 | The observability stack cannot be left out | fixed |
| A11 | P2 | No contributing guide, security policy, changelog or issue templates | fixed |
| A12 | P2 | Rust dependencies are not scanned in CI | fixed; the CI step has not run yet |
| A13 | P2 | Sidebar cannot be collapsed; the landing page has no self-hosting section and hides its GitHub link unless configured | fixed |
| A15 | P2 | The overview said "No budget" until something had been spent in the current period (found while checking screenshots) | fixed |
| A14 | P3 | `chrono` is marked unmaintained (RUSTSEC-2026-0543). It is used throughout; no fixed version exists | accepted |

## Checked and left alone

- **Money.** Integer microdollars; one conditional `UPDATE` reserves; the ledger is unique per
  attempt; budget rows lock in id order; no transaction is open during a provider call.
- **Tenancy.** One dependency resolves membership; non-members get 404.
- **Panics.** The `expect` calls on request paths guard invariants (poisoned locks that no code can
  poison, constant patterns).
- **Indexes.** The newest-first list takes 0.7 ms and every dashboard query uses an index. Totals
  over 30 days take 320 ms for 60,000 requests, which grows with the rows kept; retention bounds it.
  No index was added.
- **Visual design.** The dashboard is consistent in both themes and at phone width. It gets targeted
  fixes, not a redesign.
