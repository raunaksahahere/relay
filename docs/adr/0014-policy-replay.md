# 14. Simulations replay decisions, in the gateway

**Status:** accepted for 0.6.0.

**Context.** Teams want to know what another routing policy would cost before they use it. The request log has metadata and no prompts. Sending old requests again is impossible, and
sending new ones costs money.

**Decision.** The worker sends batches of recorded facts to a private endpoint of the gateway, which calls the same function that decides live requests, with a frozen clock, configuration and
signals. The endpoint has no access to Redis or providers. The report keeps observed, replayed and tried results apart, and compares cost only where both policies serve a request.

**Rejected.**
- *A second implementation in Python*: it would drift from the one that matters.
- *Mirroring live traffic*: costs money and sends prompts to providers nobody chose.
- *Correcting the estimate with inverse propensity weights*: that needs randomised choices in the log. Relay's choices are deterministic.

**Consequences.** The gateway records a few more facts per request, never content. Older requests lack them, and the report says so. The result is an estimate: tokens, latency and failures of a model
that did not serve are not known, and quality is not addressed.
