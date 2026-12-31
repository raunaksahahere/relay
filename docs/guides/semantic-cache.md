# Semantic cache

The [response cache](../configuration.md) gives a stored answer to an *identical* request. The semantic cache gives one to a *similar* question:
"What is the process for a refund of shoes?" gets the answer to "How do I get a refund for shoes?".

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
- **The same subject words**, apart from endings such as *-s* and *-ing*. This default can be turned off. Then only the similarity tells ibuprofen from aspirin.
- **No rival**: no stored question that is about as close has another answer.
- **The model that wrote the answer** could be chosen for this request right now: enabled, permitted, healthy.

Answers are shared within one API key by default; at most between all keys of a team that have the same rights. Always kept apart: teams, end users, projects named by a header, the exact
system text, prompt versions, `max_tokens`, stop sequences, the strategy, the embedding model and its dimensions, and every version of the team's configuration. So a change
to a policy, model, price, guardrail or budget, and the revocation of a key, leave an empty cache behind.

Only complete answers that ended normally and passed the guardrails are stored: one that `max_tokens` cut off is not, a common reason for never seeing a hit. They are kept for an hour by default and a day at most.

## How well the rules do

`cargo test semantic_evaluation -- --nocapture` in `apps/gateway` prints this for 62 labelled pairs of questions in
[`semantic.json`](../../apps/gateway/tests/fixtures/semantic.json). **No real embedding model was measured.** *Counts words* is a toy. *All alike* calls every pair identical, so it shows
what the rules do alone, whatever the model. Threshold 0.95, held-out pairs (10 paraphrases, 26 that differ):

| Embedding | Same subject words | Wrong matches | Paraphrases found |
| --- | --- | --- | --- |
| Counts words | Required (default) | 0 of 26 | 1 of 10 |
| Counts words | Not required | 0 of 26 | 1 of 10 |
| All alike | Required (default) | 0 of 26 | 3 of 10 |
| All alike | Not required | **6 of 26** | 7 of 10 |

- With the defaults no pair matched wrongly, and **most paraphrases were missed**. That is the price. The cache pays off only where many people ask nearly the same thing.
- The six wrong matches (*roses* and *tulips*, *nurse* and *doctor*, *ibuprofen* and *aspirin*) are why subject words are compared by default. That default was added after seeing them, so for
  these six the set is no longer held out.
- 62 pairs written by the authors of the rules prove little about your traffic. Observe first.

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
