# Semantic cache (experimental)

> **Experimental, and off by default.** Observe before you serve.
> - How much it finds depends on your questions. Its cautious rules may find little or nothing.
> - No wrong match was seen with the default rules in a [frozen test](#how-often-it-is-wrong). That does not prove that there will be none.
> - That test used one embedding model, and its labels were generated and reviewed by no person.
> - Lookups can cost more than they save.

The [response cache](../configuration.md) gives a stored answer to an *identical* request. The semantic cache gives one to a *similar* question:
"What is the process for resetting the password of a shop account?" gets the answer to "How do I reset the password of a shop account?".

**It finds little.** With a real embedding model it matched none of 161 paraphrases written for a separate test, and none of 250 questions that only look alike ([results](#how-often-it-is-wrong)).
It is a cautious addition to the exact cache for questions that are repeated nearly word for word, not a way to recognise meaning.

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
   Without the subject words compared, it cannot be chosen. With no wrong match among *n*, the true rate can still be up to about 3/*n*: at least 100 checked matches are needed to claim less than 3%.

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
- **The same subject words in the same order**, apart from plurals and a clause that was moved to the front. *Can* and *must*, *is* and *was*, *get* and *need* count too. For observing, this can be turned off, to see what it declines. For serving it cannot: then only the similarity would tell ibuprofen from aspirin.
- **No rival**: no stored question that is about as close has another answer.
- **The model that wrote the answer** could be chosen for this request right now: enabled, permitted, healthy.

Answers are shared within one API key by default; at most between all keys of a team that have the same rights. Always kept apart: teams, end users, projects named by a header, the exact
system text, prompt versions, `max_tokens`, stop sequences, the strategy, the embedding model and its dimensions, and every version of the team's configuration. So a change
to a policy, model, price, guardrail or budget, and the revocation of a key, leave an empty cache behind.

Only complete answers that ended normally and passed the guardrails are stored: one that `max_tokens` cut off is not, a common reason for never seeing a hit. They are kept for an hour by default and a day at most.

## How often it is wrong

### With a real model

Measured on 2027-01-01 with `nomic-embed-text` (768 dimensions, digest `0a109f422b47`, no task prefix) on Ollama 0.33.2, through the gateway:
`make test-live EMBED=nomic-embed-text`. The model takes 323 MB and ran on the laptop's graphics processor; embedding one question took 21 ms (median; P95 23 ms).

**The test that counts** used 411 pairs that a language model wrote, told to read neither the rules nor the earlier pairs: 161 paraphrases and 250 pairs that look alike and need different
answers. The pairs, the rules and the settings were [frozen](../../benchmarks/semantic/FROZEN.md) before anything was scored, and the matching rules were not changed because of the result. What changed is that serving without the subject words is no longer possible.
The writer did know from commit titles that word order, tense and *can* or *must* are compared. So this is a separate test, not an independent one.

![Similarity of the fresh pairs, wrong matches and paraphrases found by threshold](../../benchmarks/results/semantic/nomic-embed-text.svg)

| At threshold 0.95 | Right (TP) | Wrong (FP) | Paraphrases missed (FN) | Rightly not matched (TN) | Precision | Recall | False positives |
| --- | ---: | ---: | ---: | ---: | --- | --- | --- |
| Similarity alone (Relay never does this) | 18 | 60 | 143 | 190 | 23% (15 to 34%) | 11% (7 to 17%) | 24% (19 to 30%) |
| Decisive words agree (observing only) | 3 | 15 | 158 | 235 | 17% (6 to 39%) | 2% (1 to 5%) | 6% (4 to 10%) |
| Subject words agree too (default, and always when serving) | **0** | **0** | 161 | 250 | not defined | **0%** (0 to 2.3%) | **0%** (0 to 1.5%) |

In brackets: 95% intervals, which would be right for independent pairs. Pairs by one writer are not, so the truth is less certain. F1 is 0.15, 0.03 and 0.

What this means:

- **The default made no mistake, and was no use either.** It found none of the 161 paraphrases, at any threshold from 0.70 up. 78 pairs were close enough at 0.95, and it declined all of them. It recognises a question that is
  repeated with other small words ("How can I …" for "How do I …", *please*, plurals, a clause moved to the front), and nothing that says it in other words: *automobile* for *car* is another subject to it.
- **No threshold helps.** Different questions were on average *closer* than paraphrases: "Do wolves hunt bears?" and "Do bears hunt wolves?" score 0.985. At 0.99, similarity alone made 10 mistakes and found nothing.
- **Comparing fewer words is not an option**: 15 of 18 matches were wrong, among them who may report whom, who is liable, and what was allowed then or is now. So Relay serves only with the subject words compared. Without them it only observes.
- Expect few hits, unless your users repeat themselves almost word for word. **Observe first.** If little matches, turn it off: every lookup costs money and time. The settings page and the recommendations say when it costs more than it finds.

All 411 results are in [`fresh.json`](../../benchmarks/results/semantic/fresh.json) and the file next to it. Of the 411, 14 were not eligible, and count as not matched. The set keeps some pairs whose label one can argue about (a vague question against one
reading of it); without that kind the default still has 0 of both. Among 403,769 other combinations of all questions the default matched none wrongly at 0.95.

**Earlier pairs, and why they looked better.** The rules were developed on 308 pairs by the same authors, where the default found 25 of 98 paraphrases and made no mistake in 210. Those numbers describe the authors:

| Pairs, in the order they were written | Rules when first scored | Wrong at 0.95 |
| --- | --- | ---: |
| 39 for calibration | first version | 0 |
| 100 held out | first version | 1 (word order) |
| 36 written to test word order, tense, *can* and *must*, and the like | first version | 20 |
| 35 aimed at what the second version ignores | second version | 2 |
| all 210 | third version, now in use | 0 |
| **250 fresh ones, written separately** | third version | **0** |

Other models, other languages and real traffic were not measured, and no person reviewed the labels.

### Without a model

`cargo test semantic_evaluation -- --nocapture` in `apps/gateway` scores 62 further pairs ([`semantic.json`](../../apps/gateway/tests/fixtures/semantic.json)) with two **simulated** embeddings: one that counts words, and one that finds everything alike, so that only
the rules stand between a question and a wrong answer. With the defaults both make 0 mistakes in 26 held-out pairs. Without the subject words, the second makes 6. It runs with every build and says nothing about a real model.

## What it costs

Embedding a question is a billable call. It is attempt 0 of the request in the ledger, reserved against the same budgets and counted against the same limits, whether or not something is
found. If it is too slow or fails, the request goes on without it; a lookup that may have been billed is charged at the most it can have cost and marked *unknown*.
If a budget has no room for the lookup, it is skipped.

The settings page and `relay cache` show the **net**: what stored answers had cost to generate, minus all lookups. In observe mode it is always negative. It is an estimate, because nobody knows what
a new answer would have cost. Charges that the request log no longer explains are left out.

### When it pays

Two conditions, and the share of lookups that find something (*h*) has to meet both:

- **Money**: *h* × what an answer costs > what a lookup costs. An amount is rounded up to a millionth of a dollar. The prices are examples, not those of a provider:

| Example | One answer | One lookup | Pays from |
| --- | ---: | ---: | ---: |
| Short answer, small model: 20 tokens in, 100 out, at $0.15 and $0.6; embedding $0.02 per million | $0.000063 | $0.000001 | 1.6% found |
| Usual answer, middle model: 20 tokens in, 300 out, at $1 and $5; embedding $0.02 per million | $0.001520 | $0.000001 | 0.07% found |
| Long answer, large model: 20 tokens in, 1000 out, at $5 and $25; embedding $0.13 per million | $0.025100 | $0.000003 | 0.01% found |
| One word, small model, dearer embedding: 20 tokens in, 2 out, at $0.05 and $0.4; embedding $0.18 per million | $0.000002 | $0.000004 | never |
| Local model that costs nothing, paid embedding: 20 tokens in, 300 out, at $0 and $0; embedding $0.02 per million | $0.000000 | $0.000001 | never |

- **Time**: a hit saves the answer's time, a miss adds the embedding's. Measured with simulated providers at 50 clients; the share that has to be found before the average request gets faster:

| Answer takes | Embedding 5 ms | 20 ms | 50 ms |
| --- | ---: | ---: | ---: |
| 50 ms | 21% | 47% | never |
| 250 ms | from the first | 2% | 14% |
| 500 ms | from the first | from the first | 5% |
| 1000 ms | from the first | 1% | 3% |

"From the first": a lookup added less than the measurement can tell.

One line of that measurement, answers of 500 ms and embeddings of 20 ms. **The prices are simulated**, amounts are per 1,000 requests:

| Asked before | Found | Requests/s | Mean ms | Hit P50 | Miss P50 | CPU ms/request | Saved | Lookups | Net |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| no cache | 0% | 93 | 534 | – | – | 1.6 | $0.000 | $0.000 | $0.000 |
| 0% | 0% | 89 | 555 | – | 552 | 2.5 | $0.000 | $0.001 | -$0.001 |
| 10% | 8% | 96 | 517 | 46 | 558 | 2.5 | $0.006 | $0.001 | $0.005 |
| 25% | 19% | 108 | 448 | 34 | 540 | 2.4 | $0.014 | $0.001 | $0.013 |
| 50% | 42% | 147 | 328 | 32 | 536 | 2.4 | $0.032 | $0.001 | $0.031 |
| 75% | 71% | 259 | 177 | 29 | 533 | 2.0 | $0.053 | $0.001 | $0.052 |
| 90% | 87% | 461 | 97 | 29 | 533 | 1.7 | $0.065 | $0.001 | $0.064 |

- A lookup adds about 0.9 ms of CPU to a request. The gateway's memory stayed under 28 MiB.
- It makes things **worse** when little is found, when answers take about as long as embeddings, or when the answering model is local or costs next to nothing.
- The shares are easy to reach on paper and hard in practice: in the test [above](#how-often-it-is-wrong), separately written paraphrases were found in 0 of 161 cases. Only repeated questions count, and identical ones are better served by the exact cache, which needs no lookup.

`benchmarks/economics.py` repeats it, each of the 84 cells once for 3 seconds ([all of them](../../benchmarks/results/v0.6.0/economics.json)).

## What is stored, and how to remove it

In Redis, until it expires: the answer, the embedding, a keyed digest of the decisive words, the model, token counts and cost, and the IDs of the key, project and end user (as a digest).
**Not the question.** But an answer can repeat it, and an embedding can partly be turned back into text, so treat the store as sensitive. It is not encrypted by Relay beyond what protects Redis.
None of it is in logs, traces or metrics.

- **Remove answers** empties one cache. The API also removes the answers of one key, project or end user:
  `POST /api/teams/{team}/semantic-caches/{id}/purge` with `api_key_id`, `project` or `end_user`. [What that guarantees](#what-a-removal-guarantees).
- **Stop all** turns every cache of the team off from the next request on and empties them. `RELAY_SEMANTIC_CACHE=false` does so for the whole installation.
- All teams share 32 MiB (`RELAY_SEMANTIC_CACHE_MAX_BYTES`). When it is full, nothing new is stored: budgets and limits live in the same Redis and must not run out of memory.

### What a removal guarantees

Once a removal has answered with success, whether of everything, of one key, project or end user, by turning a cache off, by **Stop all** or by deleting it:

- **What it covers is gone, and no request that arrived before brings it back**, on any gateway: not one that was still being uploaded, embedded or answered. Those requests get their answers as always; only storing is refused
  (`relay_semantic_cache_stored_total{result="outdated"}`).
- Requests that arrive afterwards fill the cache normally.
- Answers of others stay. But an answer to *anyone* that was being written for this cache at that moment is not stored either, which costs at most one more miss each.
- If the removal fails, for example because Redis is away, it says so and has to be repeated. It can be.

How: each cache has a mark in Redis, the time of its last removal. A removal moves the mark first and then deletes. A gateway notes the mark when it looks for an answer, accepts it only if the request arrived later, and the script that stores an answer
checks in the same step that the mark is still that one. The mark is kept for 30 days after the last removal. If it is missing, because it expired or Redis lost its data, the next answer is refused and a new mark is made, so a lost mark never brings anything back.

Two limits. Redis writes to disk once a second, so if it crashes within a second of a removal, it can come back with the answers of before: repeat the removal. And the time is that of the Redis server: a clock that is set forward in the
moment between a request's arrival and its lookup can make that request look newer than it is.

## Later

Finding more without more mistakes is an evaluation task for v0.8.0: other embedding models, labels reviewed by people, and real questions. The rules are not loosened before that.
