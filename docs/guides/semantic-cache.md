# Semantic cache

The [response cache](../configuration.md) gives a stored answer to an *identical* request. The semantic cache gives one to a *similar* question:
"What is the process for resetting the password of a shop account?" gets the answer to "How do I reset the password of a shop account?".

It can be wrong. Two questions can look alike and ask for different things, and a wrong answer from a cache looks like any other answer. So it is off
until an administrator allows it for an alias **and** a request asks for it, it covers one narrow kind of request, and when in doubt it does not answer.
Use it for public, unchanging questions such as an FAQ. It needs the Rust gateway.

## Turn it on

1. **Settings > Cache > Semantic cache > Allow for an alias**. Choose the embedding model. Every eligible question is also sent there, so choose a provider you
   would send the questions to anyway, or a local model.
2. It starts in **observe** mode: Relay looks for a match, records it, and sends the request to a model as always. No answer changes.
3. Clients opt in, request by request:

   ```json
   {"model": "relay/faq", "temperature": 0, "messages": [{"role": "user", "content": "How do I get a refund?"}],
    "relay": {"semantic_cache": true}}
   ```

   Python SDK: `client.chat("relay/faq", messages, temperature=0, semantic_cache=True)`. `"cache": "use"` is about identical requests and is no consent to this.
4. Compare matches with the fresh answers in the request logs, then choose **Serve answers**. The dialog says how much evidence there is.
   With no wrong match among *n*, the true rate can still be up to about 3/*n*: at least 100 checked matches are needed to claim less than 3%.

A response says what happened in `x-relay-semantic-cache`: `hit`, `would_hit` (observing), `miss`, `abstain`, `bypass` or `skipped`. `x-relay-cache` stays
about the exact cache. A hit has its own request ID and is recorded as served from the cache, not as generated.

## What is eligible

Chat Completions with one user message in plain English, system or developer messages in front of it, `temperature` 0, no streaming. Not eligible: tools, structured
output, images, sessions, prompt experiments, requests in which a guardrail found something, the Responses, Messages and Embeddings APIs, questions that
mention the present ("today", "latest"), the person who asks ("my order") or something outside the question ("the previous one"), other languages, links, code, and long
numbers. `"cache": "bypass"` wins over everything. What is not eligible is not embedded and costs nothing extra.

## When it answers

After the exact cache had nothing, Relay embeds the question and compares it with at most 128 stored ones. All of this has to hold:

- **Similarity** (cosine) of at least the threshold, 0.95 by default. The right value depends on the model.
- **The same decisive words in the same order**: numbers, units, dates, currencies, names, negations, opposites such as *enable* and *disable*, question words such as *when* and
  *why*, and your **protected terms**.
- **The same subject words in the same order**, apart from plurals and a clause that was moved to the front. *Can* and *must*, *is* and *was*, *get* and *need* count too. This default can be turned off. Then only the similarity tells ibuprofen from aspirin.
- **No rival**: no stored question that is about as close has another answer.
- **The model that wrote the answer** could be chosen for this request right now: enabled, permitted, healthy.

Answers are shared within one API key by default; at most between all keys of a team that have the same rights. Always kept apart: teams, end users, projects named by a header, the exact
system text, prompt versions, `max_tokens`, stop sequences, the strategy, the embedding model and its dimensions, and every version of the team's configuration. So a change
to a policy, model, price, guardrail or budget, and the revocation of a key, leave an empty cache behind.

Only complete answers that ended normally and passed the guardrails are stored: one that `max_tokens` cut off is not, a common reason for never seeing a hit. They are kept for an hour by default and a day at most.

## How often it is wrong

### With a real model

Measured on 2027-01-01 with `nomic-embed-text` (768 dimensions, digest `0a109f422b47`, no task prefix) on Ollama 0.33.2, through the gateway:
`make test-live EMBED=nomic-embed-text`. The model takes 323 MB and ran on the laptop's graphics processor; embedding one question took 20 ms (median; P95 22 ms).

The pairs are in [`benchmarks/semantic`](../../benchmarks/semantic): 98 paraphrases and 210 pairs that look alike and need different answers (negation, numbers, dates, names, places, currencies, units,
versions, people, permissions, word order).

![Similarity of the pairs, wrong matches and paraphrases found by threshold](../../benchmarks/results/semantic/nomic-embed-text.svg)

| At threshold 0.95 | Wrong matches of 210 | Paraphrases found of 98 | Right among matches |
| --- | ---: | ---: | ---: |
| Similarity alone (Relay never does this) | 47 | 59 | 56% |
| Decisive words agree | 27 | 35 | 56% |
| Subject words agree too (default) | **0** | 25 | 100% |

- **No threshold makes similarity safe.** "Can a cat scare a dog?" and "Can a dog scare a cat?" score 0.99, more than most paraphrases. At 0.99, similarity alone still made 8 mistakes and found 9 paraphrases.
- With the default rules there was no wrong match at any threshold from 0.70 to 0.99, nor among 66,749 other combinations of the questions. A threshold of 0.85 finds 31 paraphrases instead of 25. The default stays at 0.95: this is one
  model and one set of questions, and the threshold is what is left when the words fail.
- **Do not turn off the subject words** for anything where a wrong answer matters.

**These are not error rates to expect.** The authors of the rules wrote the questions, and the rules were changed because of them:

| Pairs, in the order they were written | Rules when first scored | Wrong at 0.95 |
| --- | --- | ---: |
| 39 for calibration | first version | 0 |
| 100 held out | first version | 1 (word order) |
| 36 written to test word order, tense, *can* and *must*, and the like | first version | 20 |
| the same 36 | second version, which keeps word order and such words | 0 |
| 35 aimed at what the second version ignores | second version | 2 |
| all 210 | third version, now in use | 0 |

No fresh pair has tested the third version. Even if these 210 had been fresh, no mistake among them would allow a true rate of 1.4%. Other models, other languages and other subjects were not measured. So observe your own traffic, and look at matches
before serving them.

### Without a model

`cargo test semantic_evaluation -- --nocapture` in `apps/gateway` scores 62 further pairs ([`semantic.json`](../../apps/gateway/tests/fixtures/semantic.json)) with two **simulated** embeddings: one that counts words, and one that finds everything alike, so that only
the rules stand between a question and a wrong answer. With the defaults both make 0 mistakes in 26 held-out pairs. Without the subject words, the second makes 6. It runs with every build and says nothing about a real model.

## What it costs

Embedding a question is a billable call. It is attempt 0 of the request in the ledger, reserved against the same budgets and counted against the same limits, whether or not something is
found. If it is too slow or fails, the request goes on without it; a lookup that may have been billed is charged at the most it can have cost and marked *unknown*.
If a budget has no room for the lookup, it is skipped.

The settings page and `relay cache` show the **net**: what stored answers had cost to generate, minus all lookups. In observe mode it is always negative. It is an estimate, because nobody knows what
a new answer would have cost. Charges that the request log no longer explains are left out.

## What is stored, and how to remove it

In Redis, until it expires: the answer, the embedding, a keyed digest of the decisive words, the model, token counts and cost, and the IDs of the key, project and end user (as a digest).
**Not the question.** But an answer can repeat it, and an embedding can partly be turned back into text, so treat the store as sensitive. It is not encrypted by Relay beyond what protects Redis.
None of it is in logs, traces or metrics.

- **Remove answers** empties one cache. The API also removes the answers of one key, project or end user:
  `POST /api/teams/{team}/semantic-caches/{id}/purge` with `api_key_id`, `project` or `end_user`. A request that is being answered at that moment can still store its answer.
- **Stop all** turns every cache of the team off from the next request on and empties them. `RELAY_SEMANTIC_CACHE=false` does so for the whole installation.
- All teams share 32 MiB (`RELAY_SEMANTIC_CACHE_MAX_BYTES`). When it is full, nothing new is stored: budgets and limits live in the same Redis and must not run out of memory.
