# Usage from other tools

To see what other tools used next to Relay's own numbers, import their export:

```bash
relay import-usage usage.csv --source old-proxy --dry-run     # checks the file, adds nothing
relay import-usage usage.csv --source old-proxy
```

The key needs the scope `import`, which no key has unless you give it. The result is under **Sessions → Imported**, and only there:
it never enters the ledger, budgets, limits or analytics.

## The file

CSV with a header line, or JSONL. Relay's own CSV export of the request log fits as it is.

| Column | |
| --- | --- |
| `id`, or `request_id` | Unique within the source |
| `time`, or `created_at`, `timestamp` | With a time zone, such as `2026-12-01T10:00:00Z` |
| `provider`, `model` | Text |
| `input_tokens`, `output_tokens` | Whole numbers |
| `cost_usd` | Optional. Relay does not guess a missing cost, and says how many records have none |

**Only these columns leave your machine.** Others, such as prompts, are neither sent nor quoted in an error message; the command lists the
names of what it left out. It reads the one file you name and never looks for others.

A record that is there already, by source and ID, is skipped, so a file can be imported again after an interruption. Every import is listed
with its file name, checksum and time. Somebody who may change the configuration can remove it with all its records.
