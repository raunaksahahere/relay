# Upgrading

1. `make backup`, and copy `.env` somewhere private. Do this **before** updating the checkout: a
   newer Compose file may refuse every command until new settings exist.
2. Update the checkout.
3. `make up`. It adds missing settings to `.env` without changing existing ones, runs the
   migrations and replaces the containers.
4. `make doctor`.

After editing `infrastructure/edge`, also `docker compose restart edge`. Without Compose, run
`alembic upgrade head` and then `python -m app.gateway_role` before starting new containers.

## To 0.6.0

- Migrations `0008` and `0009` add three tables and columns of the request log that may be empty. All existing data is kept.
- **Nothing new applies by itself.** No request is answered from a semantic cache until an administrator allows it for an alias and the request asks for it. No key gets the scope `simulate`.
- Teams that exist keep their models. The simulated embedding model `sim-embed-words` comes only with new teams.
- Simulations of requests from before the upgrade lack some facts. The report names them.
- `lowest_latency` with models that are exactly equally fast now follows the order of the policy.
- `RELAY_GATEWAY_ENGINE=python` has neither the semantic cache nor simulations. It ignores `relay.semantic_cache`.

### Going back from 0.6.0

Rehearsed on 2026-12-31 from a real 0.5.0 installation ([record](releases/v0.6.0.md#upgrade-and-rollback)). **First stop sending `relay.semantic_cache`**: 0.5.0 refuses the unknown
parameter with 400. Then restore the backup as [below](#going-back-from-020), or downgrade in place and keep what was written since:

```bash
make backup
docker compose stop edge gateway api worker
docker compose run --rm migrate alembic downgrade 0007   # while 0.6.0 is still checked out
git checkout <previous commit>
make up
```

The downgrade removes simulations, the settings of semantic caches and what the request log says about them. Everything else stays: requests, all charges including those for lookups, keys, budgets and
settings. Answers left in Redis expire within a day and 0.5.0 never reads them. A key with the scope `simulate` keeps working for the rest.

Checking out 0.5.0 without either step does not work: nothing starts. Its *gateway* alone runs on the new schema, as a stopgap.

## To 0.5.0

- Migrations `0005` to `0007` add tables, columns that may be empty and defaults that change nothing. All existing data is kept.
- **Nothing new applies by itself.** No existing key gets a scope, and no request needs a new header until you create a budget that asks for one.
- A key limited to a list of models now stays within it when a request uses a bare model name. If an application relied on the old
  behaviour it gets `403 model_not_allowed`: add the deployments it needs to the key.
- After rotating a key, the old one now spends from the same budgets until it ends.
- `RELAY_PROVIDER_HOST_ALLOWLIST`, if you set your own: add the hosts of Azure OpenAI or Amazon Bedrock to use them. See [configuration](configuration.md).
- `RELAY_GATEWAY_ENGINE=python` has none of the new inference features. Where a control could not be enforced it answers `501 engine_unsupported`.

### Going back from 0.5.0

Rehearsed on 2026-12-29 from a real 0.4.0 installation ([record](releases/v0.5.0.md#upgrade-and-rollback)). Restore the backup as
[below](#going-back-from-020), or downgrade in place and keep what was written since:

```bash
make backup
docker compose stop edge gateway api worker
docker compose run --rm migrate alembic downgrade 0004   # while 0.5.0 is still checked out
git checkout <previous commit>
make up
```

**This cannot be undone without the backup.** The downgrade removes sessions, prompts, experiments, imported usage, guardrails, policy revisions, routing conditions and tool grants. Budgets for
projects and end users are deleted, because the older version would read them as budgets of the whole team, and keys made for a project, an end user
or by another key are **revoked**, because it could not hold them to that.
Upgrading again does not bring them back. Requests, spending and all other keys, budgets and settings stay.

Checking out 0.4.0 without either step does not work: nothing starts. Only the 0.4.0 *gateway* alone runs on the new schema, as a stopgap. It knows none of the
new controls: guardrails and conditions are then **not enforced**, and budgets of projects and end users count as budgets of the whole team. Clients that call `/v1/messages` get 404 from 0.4.0.

## To 0.4.0

- One migration (`0004`) adds five columns to models: images, Responses API, its tools, reasoning efforts and the rule for
  what an image costs. All existing data is kept.
- **Everything new is off for models you already have.** To use it, edit the model under **Providers** and tick **Image input** or
  **Responses API**. New teams, and models you add from now on, start with what is documented for the model.
- `POST /v1/responses` is a new address with the `chat` scope: every key that can chat can use it, with the same models,
  limits and budgets. It needs no change to keys, and embeddings still need their own scope.
- The gateway takes bodies of up to 20 MB if they carry images. If a proxy of your own stands in front, raise its limit too. The
  edge configuration changed; `make up` replaces it, and `docker compose restart edge` applies it if it was already running.
- `RELAY_GATEWAY_ENGINE=python` has neither feature and answers `501 engine_unsupported`.
- While the gateway and API are replaced the edge answers 503. Before 0.4.0 this could last up to 30 seconds longer than the replacement itself, because nginx kept
  the old address after a failed lookup. That is fixed in the new edge configuration.
- **OpenAI requests can be charged more than before.** 0.3.0 did not know that OpenAI bills writing to its prompt cache at 125% of the input price.
  Earlier ledger entries are not changed, so they can be up to 25% of the input cost too low for prompts over 1,024 tokens.

### Going back from 0.4.0

Rehearsed on 2026-12-28 from a real 0.3.0 installation ([record](releases/v0.4.0.md#upgrade-and-rollback)). Restore the backup as
[below](#going-back-from-020), or downgrade in place and keep what was written since:

```bash
make backup
docker compose stop edge gateway api worker
docker compose run --rm migrate alembic downgrade 0003   # while 0.4.0 is still checked out
git checkout <previous commit>
make up
```

| | Keeps | Loses |
| --- | --- | --- |
| Downgrade in place | requests, spending, keys and settings made since the upgrade, also of Responses and image requests | the five new model settings. Upgrading again starts with them off |
| Restore the backup | exactly what was in the backup | everything written since, including spending records and new keys |

Checking out 0.3.0 without either step does not work: its migration job does not know `0004` and nothing starts. Only the 0.3.0 *gateway* alone runs on the new
schema, as a stopgap while 0.4.0 stays checked out for everything else.

Stored provider credentials were checked through the upgrade and the downgrade: they stay readable as long as `RELAY_ENCRYPTION_KEYS` is unchanged. A backup does not contain that setting.

Clients that call `/v1/responses` get 404 from 0.3.0, and images are refused.

## To 0.3.0

- One migration (`0003`) adds presets, discovered models, capability sources and dated prices.
  Providers, keys, models, prices, policies and history are kept. Existing deployments keep their
  behaviour and their names.
- **If you set `RELAY_PROVIDER_HOST_ALLOWLIST` yourself**, it replaces the new default. Add the hosts
  you want to use: `generativelanguage.googleapis.com`, `api.groq.com`, `api.mistral.ai`,
  `api.deepseek.com`, `openrouter.ai`, `api.together.ai`.
- Nothing is discovered, added or switched on by the upgrade. The new providers appear under
  **Add provider**.
- `RELAY_GATEWAY_ENGINE=python` does not serve the new providers.
- The Python client's package is now called `relay-gateway-sdk`. The import is still `relay_sdk`.

### Going back from 0.3.0

Rehearsed on 2026-12-28 ([record](releases/v0.3.0.md#upgrade-and-rollback)). Restore the backup as
[below](#going-back-from-020), or downgrade in place and keep what was written since:

```bash
make backup
docker compose stop edge gateway api worker
docker compose run --rm migrate alembic downgrade 0002   # while 0.3.0 is still checked out
git checkout <previous commit>
make up
```

The downgrade **stops and changes nothing** if there are deployments 0.2.0 does not know. Delete them
in the dashboard first, or let the downgrade delete them with their keys and models:
`alembic -x drop_new_providers=1 downgrade 0002`. Request logs and spending stay. Prices that have
not started yet are removed.

## To 0.2.0

- One migration (`0002`) adds model capabilities and fills them for catalogued models. Existing
  data is kept.
- **Existing API keys cannot create embeddings.** Create a key with the `embeddings` scope.
- Models you added yourself, and Ollama models, start without tool calling. Tick it on the
  Providers page.
- Teams created before the upgrade do not get the new catalogue entries. Add embedding models on
  the Providers page (**Serves: Embeddings**).
- A request using tools or `response_format` that was refused before is now sent to a provider and
  billed.

### Going back from 0.2.0

An older version cannot start on the migrated database: its migration job stops at the unknown
revision and nothing comes up. Rehearsed on 2026-12-28; keep the order.

**Restore the backup** (returns exactly to the moment of the backup; everything written since,
including requests, spend records and new keys, is lost):

```bash
make backup                      # keep what 0.2.0 wrote, in case you need it
git checkout <previous commit>
make build                       # before restoring: restore starts whatever images exist
make restore FILE=backups/<the pre-upgrade dump> CONFIRM=yes
make doctor
```

**Or downgrade in place** (keeps the data written since the upgrade):

```bash
make backup
docker compose stop edge gateway api worker
docker compose run --rm migrate alembic downgrade 0001   # while 0.2.0 is still checked out
git checkout <previous commit>
make up
```

The downgrade drops the model capability settings, including ones you edited; upgrading again
fills in the defaults only. Embedding models stay behind as chat models with a one-token output
limit, so disable or remove them.

## Going back

Check out the previous commit and run `make up`. Where the newer version added a migration, restore
the backup first ([backup and restore](backup-and-restore.md)); downgrading a schema in place is only
tested where this page says so. To move inference back to the Python engine without changing versions, see
[switching engines](deployment.md#switching-engines).
