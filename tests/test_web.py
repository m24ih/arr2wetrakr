"""Tests for the FastAPI Web UI, Device Login API, and targeted webhooks."""

import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from arr2wetrakr.config import Settings
from arr2wetrakr.planner import plan_sync
from arr2wetrakr.web import create_app
from arr2wetrakr.wetrakr import WeTrakrError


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

    def logout(self):
        self.token = None
        if hasattr(self, "on_logout"):
            self.on_logout()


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


@pytest.mark.parametrize("limited_path", ["/account/settings", "/account/plan-usage"])
def test_status_rate_limit_keeps_dashboard_available(tmp_path, monkeypatch, limited_path):
    paths = []
    message = "WeTrakr rate limit reached (HTTP 429); retry in ~1m 5s."

    class RateLimitedWeTrakr(FakeWeTrakr):
        def get(self, path, params=None):
            paths.append(path)
            if path == limited_path:
                raise WeTrakrError(message, status=429)
            return super().get(path, params)

    monkeypatch.setattr("arr2wetrakr.cli.check_arr_health", lambda _: {"radarr": {}, "sonarr": {}})
    client = TestClient(create_app(_make_settings(tmp_path), client_factory=RateLimitedWeTrakr))

    for _ in range(2):
        response = client.get("/api/status")
        assert response.status_code == 200
        data = response.json()
        assert data["wetrakr"]["connected"] is True
        assert data["wetrakr"]["rate_limited"] is True
        assert data["wetrakr"]["error"] == message
        assert data["config"]["radarr_has_key"] is True
        assert data["scheduler"]["enabled"] is False
        assert data["webhooks"]["secret_enabled"] is False
        assert data["arr"] == {"radarr": {}, "sonarr": {}}
        assert "r-secret" not in response.text
    assert paths == (["/account/settings"] if limited_path == "/account/settings"
                     else ["/account/settings", "/account/plan-usage"])


def test_status_cache_expires_and_is_invalidated_by_sync_and_logout(tmp_path, monkeypatch):
    paths = []
    now = 100
    token_present = True
    health_calls = []

    class CountingWeTrakr(FakeWeTrakr):
        def __init__(self, settings, token_path):
            super().__init__(settings, token_path)
            if not token_present:
                self.token = None

        def get(self, path, params=None):
            paths.append(path)
            return super().get(path, params)

        def logout(self):
            nonlocal token_present
            token_present = False
            super().logout()

    def health(_):
        health_calls.append(True)
        return {"radarr": {}, "sonarr": {}}

    monkeypatch.setattr("arr2wetrakr.cli.check_arr_health", health)
    monkeypatch.setattr("arr2wetrakr.web.monotonic", lambda: now)
    client = TestClient(create_app(
        _make_settings(tmp_path), client_factory=CountingWeTrakr, sync_fn=lambda *a, **kw: {},
    ))
    account_requests = ["/account/settings", "/account/plan-usage"]

    assert client.get("/api/status").json()["wetrakr"]["connected"] is True
    now += 59
    assert client.get("/api/status").status_code == 200
    assert paths == account_requests
    assert len(health_calls) == 2

    now += 1
    assert client.get("/api/status").status_code == 200
    assert paths == account_requests * 2

    assert client.post("/api/sync", json={}).status_code == 200
    paths.clear()  # Exclude the account lookup needed for sync itself.
    assert client.get("/api/status").status_code == 200
    assert paths == account_requests

    assert client.post("/api/logout").status_code == 200
    assert client.get("/api/status").json()["wetrakr"]["connected"] is False
    assert paths == account_requests


def test_device_login_completion_invalidates_status_cache(tmp_path, monkeypatch):
    token_present = False
    finish_login = threading.Event()

    class LoginWeTrakr(FakeWeTrakr):
        def __init__(self, settings, token_path):
            super().__init__(settings, token_path)
            if not token_present:
                self.token = None

        def login(self, notify):
            nonlocal token_present
            notify("https://wetrakr.com/activate", "WTRK-8492")
            if not finish_login.wait(timeout=2):
                raise WeTrakrError("Test login expired")
            token_present = True

    monkeypatch.setattr("arr2wetrakr.cli.check_arr_health", lambda _: {"radarr": {}, "sonarr": {}})
    client = TestClient(create_app(_make_settings(tmp_path), client_factory=LoginWeTrakr))
    assert client.post("/api/login/start").json()["status"] == "pending"
    assert client.get("/api/status").json()["wetrakr"]["connected"] is False

    finish_login.set()
    deadline = time.monotonic() + 2
    while client.get("/api/login/status").json()["status"] == "pending" and time.monotonic() < deadline:
        time.sleep(0.01)
    assert client.get("/api/login/status").json()["status"] == "connected"
    assert client.get("/api/status").json()["wetrakr"]["connected"] is True


def test_sync_progress_reports_current_title_and_result(tmp_path):
    reported = threading.Event()
    continue_sync = threading.Event()

    def progress_sync(client, settings, *, apply=False, limit=None, recorder=None, refresh_cache=False, verbose=False, on_progress=None):
        on_progress("checking", "Arrival (2016)")
        reported.set()
        assert continue_sync.wait(timeout=2)
        on_progress("transferring", "Dune: Part Two (2024)")
        return {"mode": "apply" if apply else "dry-run", "planned": {}, "requests": 1, "partial_failure": False}

    app = create_app(_make_settings(tmp_path), client_factory=FakeWeTrakr, recorder_factory=FakeRecorder, sync_fn=progress_sync)
    client = TestClient(app)
    started = client.post("/api/sync", json={"apply": False, "progress": True}).json()
    assert reported.wait(timeout=2)
    state = client.get(f"/api/sync/progress/{started['task_id']}").json()
    assert state["status"] == "running"
    assert state["phase"] == "checking"
    assert state["name"] == "Arrival (2016)"

    continue_sync.set()
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        state = client.get(f"/api/sync/progress/{started['task_id']}").json()
        if state["status"] == "complete":
            break
        time.sleep(0.01)
    assert state["status"] == "complete"
    assert state["result"]["mode"] == "dry-run"
    assert client.get("/api/sync/progress/unknown").status_code == 404

    def failed_sync(*args, **kwargs):
        raise ValueError("Arr request failed")

    app2 = create_app(_make_settings(tmp_path / "failed"), client_factory=FakeWeTrakr, sync_fn=failed_sync)
    failed_client = TestClient(app2)
    failed_task = failed_client.post("/api/sync", json={"progress": True}).json()["task_id"]
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        failed_state = failed_client.get(f"/api/sync/progress/{failed_task}").json()
        if failed_state["status"] != "running":
            break
        time.sleep(0.01)
    assert failed_state["status"] == "error"
    assert failed_state["error"] == "Arr request failed"
    assert client.get(f"/api/sync/progress/{started['task_id']}").json()["status"] == "complete"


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


def test_logout_and_per_account_arr_profiles(tmp_path, monkeypatch):
    active_account = {"id": 1143, "username": "AccountOne"}
    logged_out = []

    class MultiAccountWeTrakr(FakeWeTrakr):
        def get(self, path, params=None):
            if path == "/account/settings":
                return {
                    "id": active_account["id"],
                    "info": {"username": active_account["username"]},
                    "images": {},
                    "plan": "free",
                }
            return super().get(path, params)

        def logout(self):
            logged_out.append(active_account["id"])
            self.token = None

    monkeypatch.setattr(
        "arr2wetrakr.web.check_arr_health",
        lambda s: {
            "radarr": {"configured": s.has_radarr, "ok": s.has_radarr, "version": "5.10" if s.has_radarr else None, "error": None},
            "sonarr": {"configured": s.has_sonarr, "ok": s.has_sonarr, "version": "4.0.9" if s.has_sonarr else None, "error": None},
        },
    )

    settings = _make_settings(tmp_path, radarr_url=None, radarr_api_key=None, sonarr_url=None, sonarr_api_key=None, require_arr=False)
    app = create_app(settings, client_factory=MultiAccountWeTrakr)
    client = TestClient(app)

    # Save Server A under Account 1
    res1 = client.post("/api/config", json={
        "radarr_url": "http://server-a:7878",
        "radarr_api_key": "key-a",
        "sonarr_url": "",
        "digital_source": "plex",
    })
    assert res1.status_code == 200
    cfg1 = res1.json()["config"]
    assert cfg1["radarr_url"] == "http://server-a:7878"
    assert cfg1["radarr_has_key"] is True
    assert cfg1["source"] == "profile"
    assert "key-a" not in res1.text

    # Test connection without saving
    test_res = client.post("/api/config/test", json={"radarr_url": "http://server-a:7878", "sonarr_url": "http://s:8989", "sonarr_api_key": "k"})
    assert test_res.status_code == 200
    assert test_res.json()["health"]["sonarr"]["ok"] is True

    # Logout and switch to Account 2
    assert client.post("/api/logout").json() == {"ok": True}
    assert logged_out == [1143]

    active_account["id"] = 2222
    active_account["username"] = "AccountTwo"

    # Account 2 has no profile yet -> falls back to empty env
    cfg2_init = client.get("/api/config").json()
    assert cfg2_init["source"] == "env"
    assert cfg2_init["radarr_url"] == ""

    # Save Server B under Account 2
    res2 = client.post("/api/config", json={
        "radarr_url": "http://server-b:7878",
        "radarr_api_key": "key-b",
    })
    assert res2.status_code == 200
    assert res2.json()["config"]["radarr_url"] == "http://server-b:7878"

    # Switch back to Account 1 -> Server A is still remembered
    active_account["id"] = 1143
    cfg1_back = client.get("/api/config").json()
    assert cfg1_back["radarr_url"] == "http://server-a:7878"
    assert cfg1_back["digital_source"] == "plex"
