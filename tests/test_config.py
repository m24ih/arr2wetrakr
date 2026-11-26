"""Test configuration loading and the command-line interface."""

import sys

import pytest
from pydantic import ValidationError

from arr2wetrakr.cli import main
from arr2wetrakr.config import Settings


@pytest.fixture
def configured_env(monkeypatch):
    """Provide a complete configuration through environment variables."""
    for key, value in {
        "WETRAKR_CLIENT_ID": "client",
        "WETRAKR_CLIENT_SECRET": "secret",
        "RADARR_URL": "http://localhost:7878",
        "RADARR_API_KEY": "radarr-key",
        "SONARR_URL": "http://localhost:8989",
        "SONARR_API_KEY": "sonarr-key",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("WETRAKR_REDIRECT_URI", raising=False)


def test_defaults(configured_env):
    """Use the default redirect URI when none is supplied."""
    settings = Settings(_env_file=None)
    assert settings.wetrakr_redirect_uri == "urn:ietf:wg:oauth:2.0:oob"


def test_dotenv_loading(tmp_path, monkeypatch):
    """Load settings from a dotenv file and prefer environment variables."""
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "WETRAKR_CLIENT_ID=file-client\nWETRAKR_CLIENT_SECRET=secret\n"
        "RADARR_URL=http://localhost:7878\nRADARR_API_KEY=radarr\n"
        "SONARR_URL=http://localhost:8989\nSONARR_API_KEY=sonarr\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("WETRAKR_CLIENT_ID", "env-client")
    assert Settings(_env_file=dotenv).wetrakr_client_id == "env-client"


def test_missing_required_fields(monkeypatch):
    """Report missing required settings."""
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    with pytest.raises(ValidationError) as exc:
        Settings(_env_file=None)
    assert {error["loc"][0] for error in exc.value.errors()} == {
        "wetrakr_client_id", "wetrakr_client_secret", "radarr_url",
        "radarr_api_key", "sonarr_url", "sonarr_api_key",
    }


def test_check_config(configured_env, monkeypatch, tmp_path, capsys):
    """Validate a complete configuration using the CLI."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["arr2wetrakr", "check-config"])
    assert main() == 0
    assert "Configuration is valid." in capsys.readouterr().out


def test_check_config_invalid(monkeypatch, tmp_path, capsys):
    """Exit unsuccessfully when configuration is missing."""
    monkeypatch.chdir(tmp_path)
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setattr(sys, "argv", ["arr2wetrakr", "check-config"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 1
    assert "Invalid configuration" in capsys.readouterr().err


def test_version(monkeypatch, capsys):
    """Print the installed package version."""
    monkeypatch.setattr(sys, "argv", ["arr2wetrakr", "--version"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == "0.1.0"
