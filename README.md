# arr2wetrakr

A Python project for syncing Sonarr and Radarr libraries to WeTrakr. The current scaffold validates configuration; synchronization is not implemented yet.

## Setup

Install [uv](https://docs.astral.sh/uv/), then run:

```sh
uv sync --extra dev
cp .env.example .env
```

Fill in the WeTrakr client credentials and the URLs and API keys for Radarr and Sonarr in `.env`. Environment variables also work and take precedence over `.env`. Keep `.env` private.

```sh
uv run arr2wetrakr check-config
uv run arr2wetrakr --version
```

## Tests

```sh
.venv/bin/pytest -q
```
