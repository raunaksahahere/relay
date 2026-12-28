# Experiments

An experiment sends the same cases through several versions of a [prompt](prompts.md) and several models, before anybody else sees them.

**Prompts → Experiments → New experiment:** choose up to 4 versions and 6 models, and write one case per line:

```json
{"question": "How do I reset my password?"}
{"question": "Can I pay by invoice?"}
```

Relay checks the cases against the variables and shows what it will cost at most. **Nothing is sent until you press Start.**

- **Only the chosen model answers.** There is no fallback and no cached answer. A failure counts as a failure.
- **Budget.** Before each call, its highest estimated cost has to fit into what is left. Otherwise the experiment ends and keeps what it has. The
  team's budgets and limits apply as well; a rate limit makes it wait.
- **Cancel** starts no further call. Those under way finish and are counted.
- **Schema.** With a JSON Schema, each answer is checked. `pattern` and references to other documents are not accepted.
- **Ratings.** Keep the answers to read them and give 1 to 5 stars.
- **Repeat** prepares the same experiment again. Models are not deterministic, so use repetitions to see how much answers vary.

If the worker stops during a call, that call is marked *unknown* and is not sent again, because the provider may have charged for it.

## What is kept

The cases are stored for the time you choose, 1 to 30 days. Answers are stored only if you ask for it, and for the same time. After that the numbers
and ratings remain. Prefer made-up cases to real customer data. The requests are in the request log like all others, as one
[session](sessions.md).

## Reading the numbers

The ranges are 95% intervals. Twenty cases with 18 good answers mean "somewhere between 70% and 97%", which rarely settles which version is better.
