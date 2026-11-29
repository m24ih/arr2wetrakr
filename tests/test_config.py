"""Test configuration loading and the command-line interface."""

import sys

import pytest
from pydantic import ValidationError

from arr2wetrakr.cli import main
from arr2wetrakr.config import Settings


@pytest.fixture
def configured_env(monkeypatch):
    """Provide a complete configuration through environment variables."""
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    for key, value in {
        "WETRAKR_CLIENT_ID": "client",
        "RADARR_URL": "http://localhost:7878",
        "RADARR_API_KEY": "radarr-key",
        "SONARR_URL": "http://localhost:8989",
        "SONARR_API_KEY": "sonarr-key",
    }.items():
        monkeypatch.setenv(key, value)


def test_defaults(configured_env):
    """Use the default redirect URI when none is supplied."""
    settings = Settings(_env_file=None)
    assert settings.wetrakr_redirect_uri == "urn:ietf:wg:oauth:2.0:oob"
    assert settings.has_radarr is True
    assert settings.has_sonarr is True


def test_dotenv_loading(tmp_path, monkeypatch):
    """Load settings from a dotenv file, ignore legacy client secret, and prefer env vars."""
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "WETRAKR_CLIENT_ID=file-client\nWETRAKR_CLIENT_SECRET=legacy-secret\n"
        "RADARR_URL=http://localhost:7878\nRADARR_API_KEY=radarr\n"
        "SONARR_URL=http://localhost:8989\nSONARR_API_KEY=sonarr\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("WETRAKR_CLIENT_ID", "env-client")
    assert Settings(_env_file=dotenv).wetrakr_client_id == "env-client"


def test_missing_required_fields(monkeypatch):
    """Report missing required settings when client_id or both Arrs are absent."""
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_optional_radarr_or_sonarr_only(monkeypatch):
    """Allow configuring only Radarr or only Sonarr, treating empty strings as unset."""
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setenv("WETRAKR_CLIENT_ID", "client")
    monkeypatch.setenv("RADARR_URL", "http://localhost:7878")
    monkeypatch.setenv("RADARR_API_KEY", "radarr-key")
    monkeypatch.setenv("SONARR_URL", "")
    monkeypatch.setenv("SONARR_API_KEY", "")
    radarr_only = Settings(_env_file=None)
    assert radarr_only.has_radarr is True
    assert radarr_only.has_sonarr is False

    monkeypatch.delenv("RADARR_URL", raising=False)
    monkeypatch.delenv("RADARR_API_KEY", raising=False)
    monkeypatch.setenv("SONARR_URL", "http://localhost:8989")
    monkeypatch.setenv("SONARR_API_KEY", "sonarr-key")
    sonarr_only = Settings(_env_file=None)
    assert sonarr_only.has_radarr is False
    assert sonarr_only.has_sonarr is True


def test_half_configured_arr_rejected(monkeypatch):
    """Reject URL without API key or API key without URL."""
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setenv("WETRAKR_CLIENT_ID", "client")
    monkeypatch.setenv("RADARR_URL", "http://localhost:7878")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_default_wetrakr_client_id_fallback(monkeypatch):
    """Use build-time DEFAULT_WETRAKR_CLIENT_ID when WETRAKR_CLIENT_ID is unset."""
    import arr2wetrakr.config as config_mod

    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setattr(config_mod, "DEFAULT_WETRAKR_CLIENT_ID", "embedded-client")
    monkeypatch.setenv("RADARR_URL", "http://localhost:7878")
    monkeypatch.setenv("RADARR_API_KEY", "radarr-key")
    assert Settings(_env_file=None).wetrakr_client_id == "embedded-client"


def test_sync_interval_hours_default_and_validation(configured_env, monkeypatch):
    """Default sync_interval_hours when empty and reject non-positive values."""
    monkeypatch.setenv("SYNC_INTERVAL_HOURS", "")
    assert Settings(_env_file=None).sync_interval_hours == 6.0
    monkeypatch.setenv("SYNC_INTERVAL_HOURS", "0")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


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
