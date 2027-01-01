# Backup and restore

```bash
make backup                                        # backups/relay-<time>.dump
make restore FILE=backups/relay-<time>.dump CONFIRM=yes
```

A dump holds accounts, configuration, the request log, the ledger and encrypted provider
credentials. It does not hold `.env`. **Keep `RELAY_ENCRYPTION_KEYS` and `RELAY_SECRET_KEY`
separately**: without them the stored credentials and API keys are useless.

Restore stops the application and loads the dump into a second database, so the disk needs room for both.
If the load fails, the application is started again on the unchanged database. Otherwise restore **deletes
the current database**, puts the loaded one in its place, flushes Redis (its limits, circuits and holds
describe the old data), migrates and starts the stack. The application is down meanwhile.

Test a restore on another machine or Compose project before you depend on it. Schedule `make backup`
and copy the files off the host; Relay does neither by itself.
