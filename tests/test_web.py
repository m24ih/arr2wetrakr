"""Tests for the FastAPI Web UI, Device Login API, and targeted webhooks."""

import time
from types import SimpleNamespace

from fastapi.testclient import TestClient
from pydantic import SecretStr

from arr2wetrakr.cli import _collect_status
from arr2wetrakr.config import Settings
from arr2wetrakr.planner import plan_sync
from arr2wetrakr.web import create_app


def _make_settings(tmp_path, **overrides):
    defaults = {
        "_env_file": None,
        "wetrakr_client_id": "client",
        "radarr_url": "http://radarr.local:7878",
        "radarr_api_key": SecretStr("r-secret"),
        "sonarr_url": "http://sonarr.local:8989",
        "sonarr_api_key": SecretStr("s-secret"),
        "token_path": tmp_path / "tokens.json",
        "webhook_debounce_seconds": 0.0,
    }
    defaults.update(overrides)
    return Settings(**defaults)


class FakeWeTrakr:
    def __init__(self, settings, token_path):
        self.token = {"access_token": "tok", "refresh_token": "ref"}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def get(self, path, params=None):
        if path == "/account/settings":
            return {
                "id": 1143,
                "info": {"username": "MelihAK", "display_name": "Melih"},
                "images": {"avatar": "avatar_melih.webp"},
                "plan": "vip",
            }
        if path == "/account/plan-usage":
            return {"features": [{"key": "library_titles", "used": 42, "limit": 500}]}
        raise AssertionError(f"Unexpected GET {path}")

    def login(self, notify):
        notify("https://wetrakr.com/activate", "WTRK-8492")
        time.sleep(0.05)


class FakeRecorder:
    def __init__(self, client, token_path):
        self.run_id = "deadbeef" * 4


def test_health_index_status_and_poster_in_sync(tmp_path, monkeypatch):
    settings = _make_settings(tmp_path)
    monkeypatch.setattr(
        "arr2wetrakr.cli.check_arr_health",
        lambda s: {
            "radarr": {"configured": True, "ok": True, "version": "5.10", "error": None},
            "sonarr": {"configured": True, "ok": True, "version": "4.0.9", "error": None},
        },
    )

    def fake_sync(client, s, *, apply=False, limit=None, recorder=None, refresh_cache=False, verbose=False):
        inv = SimpleNamespace(
            movies=[{
                "id": 1,
                "title": "Dune: Part Two",
                "year": 2024,
                "tmdbId": 693134,
                "monitored": True,
                "hasFile": True,
                "movieFileId": 10,
                "images": [{"coverType": "poster", "remoteUrl": "https://image.tmdb.org/t/p/w500/dune2.jpg"}],
            }],
            series=[],
            episodes=[],
            movie_files=[{"id": 10, "movieId": 1}],
            episode_files=[],
        )
        plan = plan_sync(inv, [], [], [], [])
        return {
            "mode": "dry-run",
            "planned": plan.counts,
            "requests": 0,
            "partial_failure": False,
            "details": plan.details,
        }

    app = create_app(
        settings,
        client_factory=FakeWeTrakr,
        recorder_factory=FakeRecorder,
        status_fn=_collect_status,
        sync_fn=fake_sync,
    )
    client = TestClient(app)

    assert client.get("/health").json()["ok"] is True
    assert "arr2wetrakr" in client.get("/").text

    st = client.get("/api/status").json()
    assert st["wetrakr"]["account"]["username"] == "MelihAK"
    assert st["wetrakr"]["account"]["avatar_url"] == "https://api.wetrakr.com/uploads/avatars/avatar_melih.webp"
    assert st["wetrakr"]["account"]["plan"] == "vip"

    sync_res = client.post("/api/sync", json={"apply": False}).json()
    assert sync_res["details"]["planned"][0]["poster_url"] == "https://image.tmdb.org/t/p/w500/dune2.jpg"

    assert client.get("/api/runs").json() == {"runs": []}


def test_basic_auth_protects_ui_and_api_but_not_health(tmp_path):
    settings = _make_settings(
        tmp_path,
        web_auth_username="admin",
        web_auth_password=SecretStr("secret-pass"),
    )
    app = create_app(settings, client_factory=FakeWeTrakr)
    client = TestClient(app)

    assert client.get("/health").status_code == 200
    assert client.get("/").status_code == 401
    assert client.get("/api/runs").status_code == 401
    assert client.get("/api/runs", auth=("admin", "wrong")).status_code == 401
    assert client.get("/api/runs", auth=("admin", "secret-pass")).status_code == 200


def test_device_login_flow(tmp_path):
    settings = _make_settings(tmp_path)
    app = create_app(settings, client_factory=FakeWeTrakr)
    client = TestClient(app)

    started = client.post("/api/login/start").json()
    assert started["status"] == "pending"
    assert started["user_code"] == "WTRK-8492"
    assert started["verification_url"] == "https://wetrakr.com/activate"

    time.sleep(0.1)
    done = client.get("/api/login/status").json()
    assert done["status"] == "connected"


def test_targeted_webhooks_and_secret(tmp_path):
    movie_calls = []
    show_calls = []

    def fake_sync_movie(client, s, movie, *, movie_file=None, apply=False, recorder=None, catalog_cache=None):
        movie_calls.append((movie.get("tmdbId"), movie_file.get("id") if movie_file else None, apply))
        return {"mode": "apply", "planned": {"library_movies": 1}, "requests": 1, "partial_failure": False}

    def fake_sync_show(client, s, show, episodes, *, episode_files=None, apply=False, recorder=None, catalog_cache=None):
        show_calls.append((show.get("tvdbId"), len(episodes), len(episode_files or []), apply))
        return {"mode": "apply", "planned": {"library_episodes": len(episodes)}, "requests": 1, "partial_failure": False}

    settings = _make_settings(tmp_path, webhook_secret=SecretStr("wh-secret"))
    app = create_app(
        settings,
        client_factory=FakeWeTrakr,
        recorder_factory=FakeRecorder,
        sync_movie_fn=fake_sync_movie,
        sync_show_episodes_fn=fake_sync_show,
    )
    client = TestClient(app)

    assert client.post("/webhook/radarr", json={"eventType": "Test"}).status_code == 401
    assert client.post("/webhook/radarr", headers={"X-Webhook-Secret": "wh-secret"}, json={"eventType": "Test"}).json() == {"ok": True, "event": "Test"}

    r_res = client.post(
        "/webhook/radarr",
        headers={"X-Webhook-Secret": "wh-secret"},
        json={"eventType": "Download", "movie": {"tmdbId": 603}, "movieFile": {"id": 11}},
    )
    assert r_res.status_code == 200
    assert movie_calls == [(603, 11, True)]

    s_res = client.post(
        "/webhook/sonarr?secret=wh-secret",
        json={
            "eventType": "Upgrade",
            "series": {"tvdbId": 81189},
            "episodes": [{"seasonNumber": 1, "episodeNumber": 1, "episodeFileId": 20}],
            "episodeFile": {"id": 20},
        },
    )
    assert s_res.status_code == 200
    assert show_calls == [(81189, 1, 1, True)]
