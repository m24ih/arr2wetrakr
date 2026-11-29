"""Per-account Radarr and Sonarr connection profile storage."""

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from arr2wetrakr.config import Settings


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".profiles-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(data, out, sort_keys=True)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


class ProfileStore:
    """Stores Radarr/Sonarr credentials per WeTrakr account ID beside token_path."""

    def __init__(self, token_path: Path):
        self.path = Path(str(token_path) + ".profiles.json")

    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"version": 1, "accounts": {}}
        if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("accounts"), dict):
            return {"version": 1, "accounts": {}}
        return data

    def get(self, key: str) -> dict[str, Any] | None:
        entry = self._load()["accounts"].get(str(key))
        return dict(entry) if isinstance(entry, dict) else None

    def set(self, key: str, profile: dict[str, Any]) -> None:
        data = self._load()
        data["accounts"][str(key)] = dict(profile)
        _write_json(self.path, data)

    def delete(self, key: str) -> None:
        data = self._load()
        if str(key) in data["accounts"]:
            del data["accounts"][str(key)]
            _write_json(self.path, data)


def build_settings_with_overrides(
    base: Settings,
    *,
    radarr_url: str | None = None,
    radarr_api_key: str | None = None,
    sonarr_url: str | None = None,
    sonarr_api_key: str | None = None,
    digital_source: str | None = None,
    require_arr: bool = False,
) -> Settings:
    """Construct a validated Settings instance with explicit Arr overrides."""
    return Settings(
        _env_file=None,
        wetrakr_client_id=base.wetrakr_client_id,
        wetrakr_redirect_uri=base.wetrakr_redirect_uri,
        radarr_url=radarr_url,
        radarr_api_key=SecretStr(radarr_api_key) if radarr_api_key else None,
        sonarr_url=sonarr_url,
        sonarr_api_key=SecretStr(sonarr_api_key) if sonarr_api_key else None,
        token_path=base.token_path,
        digital_source=digital_source,
        sync_interval_hours=base.sync_interval_hours,
        web_host=base.web_host,
        web_port=base.web_port,
        web_auth_username=base.web_auth_username,
        web_auth_password=base.web_auth_password,
        webhook_secret=base.webhook_secret,
        webhook_debounce_seconds=base.webhook_debounce_seconds,
        require_arr=require_arr,
    )


def resolve_settings(base: Settings, store: ProfileStore, account_id: int | None) -> tuple[Settings, str]:
    """Return effective Settings and source ('profile' or 'env') for the active account."""
    profile = store.get(str(account_id)) if account_id is not None else store.get("default")
    if profile is None:
        return (base, "env")
    return (
        build_settings_with_overrides(
            base,
            radarr_url=profile.get("radarr_url"),
            radarr_api_key=profile.get("radarr_api_key"),
            sonarr_url=profile.get("sonarr_url"),
            sonarr_api_key=profile.get("sonarr_api_key"),
            digital_source=profile.get("digital_source"),
            require_arr=False,
        ),
        "profile",
    )


def safe_config_view(settings: Settings, source: str, account_id: int | None) -> dict[str, Any]:
    """Return a secret-free representation of the active Arr configuration."""
    return {
        "radarr_url": str(settings.radarr_url).rstrip("/") if settings.radarr_url else "",
        "radarr_has_key": settings.has_radarr,
        "sonarr_url": str(settings.sonarr_url).rstrip("/") if settings.sonarr_url else "",
        "sonarr_has_key": settings.has_sonarr,
        "digital_source": settings.digital_source or "",
        "source": source,
        "account_id": account_id,
    }
