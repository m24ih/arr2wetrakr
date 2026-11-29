# arr2wetrakr

A conservative, one-way Sonarr and Radarr to WeTrakr synchronization CLI. It reads complete inventories and previews Library additions and planning entries before making changes. Existing tracking statuses and owned copies are retained. Season 0 specials follow the same file and monitored rules as other episodes. No deletions or webhooks are performed.

Requires Python 3.12+. From the repository, install with `uv sync --locked` and run commands as `uv run --locked arr2wetrakr ...`. Alternatively, install with `pip install .` and use the `arr2wetrakr` console script directly. Configure the following environment variables (or a local `.env` file):

- `WETRAKR_CLIENT_ID`, `WETRAKR_CLIENT_SECRET`
- `RADARR_URL`, `RADARR_API_KEY`
- `SONARR_URL`, `SONARR_API_KEY`
- Optional: `TOKEN_PATH` (default `$XDG_STATE_HOME/arr2wetrakr/tokens.json`, or `~/.local/state/arr2wetrakr/tokens.json`), `DIGITAL_SOURCE` (a WeTrakr-supported source).

Run `arr2wetrakr check-config` to validate settings without connecting, then `arr2wetrakr login` and follow the device authorization instructions. The token file is private and must persist between runs. On Linux a lock beside it serializes login and synchronization, including token refreshes.

Run `arr2wetrakr sync` for a dry-run summary; `--json` produces an aggregate machine-readable summary. Check the counts before running `arr2wetrakr sync --apply --limit 4` for a small pilot. When candidates exist in each group, the first four requests cover Library movies, Library shows, Planning movies and Planning shows. `--limit` bounds write requests; each pilot request contains at most one title or 100 explicitly selected episodes. Omit the limit for a full apply; journaled writes use one title or at most 100 explicitly selected episodes per request. A failure or partial response stops the run; run a fresh dry-run before trying again. Quota checks use the account's `library_titles` feature and all existing Library ownership types. API and inventory changes between reading and writing remain possible.

For a periodic Linux run, first install dependencies with `uv sync --locked`, complete login, and verify a pilot. For example, after replacing the directory with the actual checkout, this crontab entry runs daily at 03:00:

```cron
0 3 * * * cd /home/melih/Projects/arr2wetrakr && /usr/bin/env uv run --locked arr2wetrakr sync --apply --json
```

Cron needs the same configuration and token location as the interactive login; provide the environment explicitly or use the local configuration file. Review cron's output for failures.

Every applied sync records a private local run journal beside the token store and prints its run ID. Preview a run with `arr2wetrakr undo RUN_ID`; execute the eligible reversals with `arr2wetrakr undo RUN_ID --apply`. The journal is account-bound and records per-item fingerprints (SHA-256 over canonical JSON), exact copy IDs and episode membership. Only verified additions whose current copy or Planning tracking fingerprint and revision still match are eligible. Earlier edits, ambiguous or partial writes, and operations interrupted during undo are skipped; a repeated undo does not replay them. Runs created before journaling cannot be undone by this command. Keep the journal private and persistent along with the token store.

WeTrakr does not document a conditional delete/update, so a concurrent change between the final read and the undo request may still race with undo. Stop other clients and automated syncs while applying an undo. Journal storage or readback errors stop the sync; a pending entry means its write outcome needs manual investigation, not a retry.
