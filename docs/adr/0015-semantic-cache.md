# 15. The semantic cache is narrow, opt-in twice, and pays for its lookups

**Status:** accepted for 0.6.0.

**Context.** Similarity of embeddings does not mean that the same answer is right. Published measurements show nearly the same scores for right and wrong matches, and errors remain at a
threshold of 0.99. A wrong answer is worse than a missed saving.

**Decision.**
- A team allows it per alias, and each request asks for it. It starts by observing.
- Similarity only proposes. Decisive words and, by default, all subject words must agree; two close candidates with different answers mean no answer.
- Isolation comes from a keyed digest over everything that shapes an answer or a right, including the version of the team's configuration. So any change empties the cache, which is simple and
  cannot be forgotten, and costs hits.
- The lookup is attempt 0 of the request. Budgets, limits, circuits, the ledger and the reconciler need no second mechanism.
- Entries live in Redis under a limit in bytes, because Redis runs with `noeviction` and also holds budgets and limits.
- A plain scan of at most 128 entries. No vector database, no new dependency.

**Rejected.** *A second model that judges matches*: another cost, delay and source of errors. *A vector index*: not needed at 128 entries. *Storing the question for display*: Relay keeps no prompts.

**Checked later** with a real embedding model: at 0.95, similarity alone matched 47 of 210 pairs that need different answers, and 8 at 0.99. The first version of the word rules ignored word order, tense and words such as
*can* and *must*, and let through 20 of 36 pairs written to test that. They compare all of it now ([evaluation](../guides/semantic-cache.md#how-often-it-is-wrong)).

**Restricted after a frozen test.** On 411 new pairs the default matched nothing, right or wrong, and without the subject words 15 of 18 matches were wrong. So serving always compares the subject words; only observing can
leave them out. The rules were not loosened to find more.

**Consequences.** Few paraphrases match. Where questions vary a lot the lookups cost more than they save, and the settings page shows it.
