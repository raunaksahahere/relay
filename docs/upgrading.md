# Upgrading

1. `make backup`, and copy `.env` somewhere private. Do this **before** updating the checkout: a
   newer Compose file may refuse every command until new settings exist.
2. Update the checkout.
3. `make up`. It adds missing settings to `.env` without changing existing ones, runs the
   migrations and replaces the containers.
4. `make doctor`.

After editing `infrastructure/edge`, also `docker compose restart edge`. Without Compose, run
`alembic upgrade head` and then `python -m app.gateway_role` before starting new containers.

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
