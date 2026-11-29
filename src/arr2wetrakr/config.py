"""Load and validate application configuration."""

import os
from pathlib import Path

from pydantic import AnyHttpUrl, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Populated at Docker/CI build time when distributing preconfigured images.
DEFAULT_WETRAKR_CLIENT_ID: str | None = None


class Settings(BaseSettings):
    """Application settings loaded from environment variables or a dotenv file."""

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", hide_input_in_errors=True
    )

    wetrakr_client_id: str | None = Field(default=None)
    wetrakr_redirect_uri: str = Field(default="urn:ietf:wg:oauth:2.0:oob", min_length=1)
    radarr_url: AnyHttpUrl | None = None
    radarr_api_key: SecretStr | None = None
    sonarr_url: AnyHttpUrl | None = None
    sonarr_api_key: SecretStr | None = None

    token_path: Path = Field(
        default_factory=lambda: (
            Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
            / "arr2wetrakr"
            / "tokens.json"
        )
    )
    digital_source: str | None = None
    sync_interval_hours: float = Field(default=6.0, gt=0)
    web_host: str = "0.0.0.0"
    web_port: int = Field(default=8787, ge=1, le=65535)
    web_auth_username: str | None = None
    web_auth_password: SecretStr | None = None
    webhook_secret: SecretStr | None = None
    webhook_debounce_seconds: float = Field(default=30.0, ge=0)
    require_arr: bool = Field(default=True, exclude=True)

    @field_validator("sync_interval_hours", mode="before")
    @classmethod
    def _default_interval_when_empty(cls, value):
        if isinstance(value, str) and not value.strip():
            return 6.0
        return value

    @field_validator("web_port", mode="before")
    @classmethod
    def _default_web_port_when_empty(cls, value):
        if isinstance(value, str) and not value.strip():
            return 8787
        return value

    @field_validator("webhook_debounce_seconds", mode="before")
    @classmethod
    def _default_debounce_when_empty(cls, value):
        if isinstance(value, str) and not value.strip():
            return 30.0
        return value

    @field_validator(
        "wetrakr_client_id",
        "radarr_url",
        "radarr_api_key",
        "sonarr_url",
        "sonarr_api_key",
        "digital_source",
        "web_auth_username",
        "web_auth_password",
        "webhook_secret",
        mode="before",
    )
    @classmethod
    def _empty_str_to_none(cls, value):
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @model_validator(mode="after")
    def _validate_services(self):
        import math

        if not math.isfinite(self.sync_interval_hours) or self.sync_interval_hours <= 0:
            raise ValueError("sync_interval_hours must be a finite positive number")
        client_id = (self.wetrakr_client_id or DEFAULT_WETRAKR_CLIENT_ID or "").strip()
        if not client_id:
            raise ValueError("wetrakr_client_id is required")
        self.wetrakr_client_id = client_id

        radarr_key = self.radarr_api_key.get_secret_value().strip() if self.radarr_api_key else ""
        if bool(self.radarr_url) != bool(radarr_key):
            raise ValueError("Both radarr_url and radarr_api_key must be set together")

        sonarr_key = self.sonarr_api_key.get_secret_value().strip() if self.sonarr_api_key else ""
        if bool(self.sonarr_url) != bool(sonarr_key):
            raise ValueError("Both sonarr_url and sonarr_api_key must be set together")

        if self.require_arr and not self.has_radarr and not self.has_sonarr:
            raise ValueError("At least one of Radarr or Sonarr must be configured")
        return self

    @property
    def has_radarr(self) -> bool:
        """Return True when Radarr URL and API key are both configured."""
        return bool(self.radarr_url and self.radarr_api_key and self.radarr_api_key.get_secret_value().strip())

    @property
    def has_sonarr(self) -> bool:
        """Return True when Sonarr URL and API key are both configured."""
        return bool(self.sonarr_url and self.sonarr_api_key and self.sonarr_api_key.get_secret_value().strip())
