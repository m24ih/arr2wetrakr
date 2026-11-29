"""Load and validate application configuration."""

import os
from pathlib import Path

from pydantic import AnyHttpUrl, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables or a dotenv file."""

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", hide_input_in_errors=True
    )

    wetrakr_client_id: str = Field(min_length=1)
    wetrakr_client_secret: SecretStr = Field(min_length=1)
    wetrakr_redirect_uri: str = Field(default="urn:ietf:wg:oauth:2.0:oob", min_length=1)
    radarr_url: AnyHttpUrl
    radarr_api_key: SecretStr = Field(min_length=1)
    sonarr_url: AnyHttpUrl
    sonarr_api_key: SecretStr = Field(min_length=1)

    token_path: Path = Field(default_factory=lambda: Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "arr2wetrakr" / "tokens.json")
    digital_source: str | None = None
