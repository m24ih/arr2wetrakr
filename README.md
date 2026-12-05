# arr2wetrakr

Conservative, one-way **Radarr** and **Sonarr** to **WeTrakr** synchronization with a FastAPI Web UI, built-in scheduler, targeted webhooks, persistent catalog cache, and account-bound journaled `undo`.

- **Library & Planning sync:** Owned movie/episode files become `owned / digital` Library copies (with resolution, HDR, audio codec, and channel metadata); monitored items without files become `planning` entries (at show level for Sonarr) without overwriting existing WeTrakr tracking statuses or manual copies.
- **Season 0 specials:** Handled with the same file and monitored rules as regular episodes.
- **Account-bound undo:** Every `--apply` run records an account-scoped local journal so verified additions can be previewed and reversed with `undo RUN_ID`.
- **Rate-limit & quota aware:** Respects WeTrakr GET/write pacing, caches canonical media lookups locally, and stops cleanly on partial responses or HTTP 429 limits.

---

## Screenshots

| Sync Overview | Dry-Run Preview |
| :---: | :---: |
| ![Sync Overview](docs/screenshot-dashboard.png) | ![Dry-Run Preview](docs/screenshot-dry-run.png) |

---

## Quickstart (Docker Compose)

No repository clone or WeTrakr developer key is needed — the prebuilt GHCR image (`ghcr.io/m24ih/arr2wetrakr:latest`) already embeds a default WeTrakr client ID. Users sign in with their own WeTrakr account via Device Flow and use their own 5,000 req/day user quota (you can still set `WETRAKR_CLIENT_ID` to override it with your own app).

1. Create a `compose.yaml` file:

```yaml
services:
  arr2wetrakr:
    image: ghcr.io/m24ih/arr2wetrakr:latest
    container_name: arr2wetrakr
    restart: unless-stopped
    environment:
      - TOKEN_PATH=/data/tokens.json
      - SYNC_INTERVAL_HOURS=6
      # Optional: set here or configure per-account in Connect & Setup
      # - WETRAKR_CLIENT_ID=your_wetrakr_client_id
      # - RADARR_URL=http://radarr:7878
      # - RADARR_API_KEY=your_radarr_api_key
      # - SONARR_URL=http://sonarr:8989
      # - SONARR_API_KEY=your_sonarr_api_key
    ports:
      - "8787:8787"
    volumes:
      - ./data:/data
```

2. Start the container:

```bash
docker compose up -d
```

3. Open `http://localhost:8787`, go to **Connect & Setup**, click **Start Device Login**, and approve the code at `https://wetrakr.com/activate`. Configure Radarr and/or Sonarr there (if not set in `environment`).

4. Run a read-only **Dry-Run** from the Dashboard before clicking **Pilot** or **Apply Sync**.

**Updating:**

```bash
docker compose pull && docker compose up -d
```

**Single-command `docker run` alternative:**

```bash
docker run -d --name arr2wetrakr --restart unless-stopped \
  -p 8787:8787 -v ./data:/data \
  -e TOKEN_PATH=/data/tokens.json \
  ghcr.io/m24ih/arr2wetrakr:latest
```

---

## Local Development (`uv`)

Requires Python 3.12+.

```bash
git clone https://github.com/m24ih/arr2wetrakr.git
cd arr2wetrakr
uv sync --locked --extra dev
cp .env.example .env
uv run --locked arr2wetrakr check-config
uv run --locked arr2wetrakr login
uv run --locked arr2wetrakr sync --json
```

Run tests and linter:

```bash
uv run --locked --extra dev ruff check .
uv run --locked --extra dev pytest -q
```

Start the Web UI + scheduler + webhook server locally:

```bash
uv run --locked arr2wetrakr serve
```

---

## Configuration

Settings are loaded from environment variables or `.env`. At least one of Radarr or Sonarr must be configured (either in `.env` or per-account in the Web UI). WeTrakr Device Flow and token refresh use PKCE/Device Flow without a `client_secret`.

| Variable | Required | Default | Description |
| :--- | :--- | :--- | :--- |
| `WETRAKR_CLIENT_ID` | Source only | Embedded in GHCR | WeTrakr OAuth application client ID (required when running from source; optional override for the prebuilt GHCR image). |
| `WETRAKR_REDIRECT_URI` | No | `urn:ietf:wg:oauth:2.0:oob` | OAuth redirect URI configured on your WeTrakr app. |
| `RADARR_URL` | No | `None` | Radarr base URL (e.g. `http://radarr:7878`). |
| `RADARR_API_KEY` | No | `None` | Radarr API key (`X-Api-Key`). |
| `SONARR_URL` | No | `None` | Sonarr base URL (e.g. `http://sonarr:8989`). |
| `SONARR_API_KEY` | No | `None` | Sonarr API key (`X-Api-Key`). |
| `DIGITAL_SOURCE` | No | `None` | Optional WeTrakr `digital_source` value for Library digital copies. |
| `SYNC_INTERVAL_HOURS` | No | `6` | Background periodic sync interval in hours (`serve` / `daemon`). |
| `TOKEN_PATH` | No | `$XDG_STATE_HOME/arr2wetrakr/tokens.json` | Path to the private token store (cache and run journals live alongside it). |
| `WEB_HOST` | No | `0.0.0.0` | Bind address for `arr2wetrakr serve`. |
| `WEB_PORT` | No | `8787` | Listening port for `arr2wetrakr serve`. |
| `WEB_AUTH_USERNAME` | No | `None` | Optional HTTP Basic Auth username for the Web UI and `/api/*`. |
| `WEB_AUTH_PASSWORD` | No | `None` | Optional HTTP Basic Auth password (both username and password must be set to enable). |
| `WEBHOOK_SECRET` | No | `None` | Optional shared secret for `/webhook/radarr` and `/webhook/sonarr`. |
| `WEBHOOK_DEBOUNCE_SECONDS` | No | `30` | Debounce window (seconds) for batching Sonarr episode download webhooks per show. |

---

## CLI Reference

| Command | Description |
| :--- | :--- |
| `arr2wetrakr check-config` | Validate configuration without making network requests. |
| `arr2wetrakr login` | Authorize this device with WeTrakr via Device Flow. |
| `arr2wetrakr status [--json]` | Show Radarr/Sonarr connectivity, WeTrakr account/quota, cache stats, and latest run. |
| `arr2wetrakr runs [--json]` | List recorded sync runs from the local journal. |
| `arr2wetrakr sync [--apply] [--limit N] [--verbose] [--refresh-cache] [--json]` | Preview (`dry-run` by default) or apply synchronization. |
| `arr2wetrakr undo RUN_ID [--apply] [--json]` | Preview or reverse verified additions from a recorded run. |
| `arr2wetrakr daemon [--interval-hours H]` | Run periodic synchronization in the foreground without the Web UI. |
| `arr2wetrakr serve [--host H] [--port P] [--no-scheduler]` | Start the FastAPI Web UI, periodic scheduler, and webhook endpoints. |

---

## Targeted Webhooks

`arr2wetrakr serve` exposes two targeted endpoints that sync only the newly imported or upgraded item instead of scanning the entire library:

- **Radarr:** `POST /webhook/radarr` (handles `Download`, `Upgrade`, and `Test` events)
- **Sonarr:** `POST /webhook/sonarr` (handles `Download`, `Upgrade`, and `Test` events; batches episodes per show over `WEBHOOK_DEBOUNCE_SECONDS`)

When `WEBHOOK_SECRET` is configured, pass it via either the `X-Webhook-Secret` header or `?secret=<WEBHOOK_SECRET>` query parameter. In Radarr/Sonarr (**Settings → Connect → + → Webhook**), enable **On Import** (`On Download`) and **On Upgrade**.

---

## Safety & Undo

- **Idempotent & non-destructive:** Never deletes WeTrakr library items or overwrites user-managed tracking statuses and manual copies.
- **Journaled undo:** Each applied sync writes a private per-account journal with canonical SHA-256 fingerprints, copy IDs, and episode memberships. `arr2wetrakr undo RUN_ID --apply` only reverses records whose current state still matches the recorded fingerprint and revision.
- **Healthcheck:** `GET /health` returns `{"ok": true, "version": "0.1.0"}` without authentication for container health checks.

## License

[MIT](LICENSE)
