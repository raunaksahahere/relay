# Upgrading

1. `make backup`, and copy `.env` somewhere private. Do this **before** updating the checkout: a
   newer Compose file may refuse every command until new settings exist.
2. Update the checkout.
3. `make up`. It adds missing settings to `.env` without changing existing ones, runs the
   migrations and replaces the containers.
4. `make doctor`.

After editing `infrastructure/edge`, also `docker compose restart edge`. Without Compose, run
`alembic upgrade head` and then `python -m app.gateway_role` before starting new containers.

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
