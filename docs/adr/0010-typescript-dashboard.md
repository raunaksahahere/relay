# 10. A TypeScript dashboard on Next.js

**Status:** accepted; written after the decision, to record what the code does

**Context.** Operators need to configure routing, limits and budgets, read request timelines and
watch live traffic. The API that serves them is separate from the one applications call.

**Decision.** A Next.js and React application in TypeScript. Its server forwards `/api` to the
Python API, so the browser has one origin and the session cookie never crosses sites.

**Alternatives.** Pages rendered by the Python API: one service fewer, but weak for drag and drop,
charts and streaming. A static single-page application behind the edge proxy: no Node server, but
the proxying and the per-request Content Security Policy would have to live elsewhere.

**Consequences.** Interactive screens with type-checked components, at the price of a second
package ecosystem and another service to run.

**Trade-offs and limits.** API types in `apps/web/types/api.ts` are written by hand and can drift
from the handlers. Only tests that use a field catch a rename.
