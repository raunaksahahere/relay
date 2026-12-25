# Upgrading

1. `make backup`, and copy `.env` somewhere private. Do this **before** updating the checkout: a
   newer Compose file may refuse every command until new settings exist.
2. Update the checkout.
3. `make up`. It adds missing settings to `.env` without changing existing ones, runs the
   migrations and replaces the containers.
4. `make doctor`.

After editing `infrastructure/edge`, also `docker compose restart edge`. Without Compose, run
`alembic upgrade head` and then `python -m app.gateway_role` before starting new containers.

## Going back

Check out the previous commit and run `make up`. Where the newer version added a migration, restore
the backup first ([backup and restore](backup-and-restore.md)); downgrading a schema in place is not
tested. To move inference back to the Python engine without changing versions, see
[switching engines](deployment.md#switching-engines).
