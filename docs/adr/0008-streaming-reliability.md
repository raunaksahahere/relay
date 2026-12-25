# 8. No provider switch after the first text

**Status:** accepted

**Context.** A stream can break halfway. Another model could be asked to continue, or to start over.

**Decision.** Relay waits for the first piece of text before it answers. Until then it retries and
falls back as usual. Afterwards a failure ends the stream with an error event and without `[DONE]`.

**Alternatives.** Continuing with another model joins two different answers into one that nobody
wrote. Starting over makes the client discard text it may already have shown. Buffering the whole
answer removes the point of streaming.

**Consequences.** Most provider failures happen before the first token and stay invisible. Later ones
are explicit, and the client decides. What was received is charged as `estimated`. Response headers
arrive only with the first token.
