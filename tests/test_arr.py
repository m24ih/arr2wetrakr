"""Synthetic tests for full Radarr and Sonarr inventory reads."""

import httpx
import pytest
from pydantic import SecretStr

from arr2wetrakr.arr import InventoryError, check_arr_health, read_inventory
from arr2wetrakr.config import Settings


@pytest.fixture
def settings():
    return Settings(
        wetrakr_client_id="client",
        radarr_url="http://radarr.local:7878/root/", radarr_api_key=SecretStr("r-secret"),
        sonarr_url="http://sonarr.local:8989", sonarr_api_key=SecretStr("s-secret"),
    )


def catalog():
    return {
        ("radarr.local:7878", "/root/api/v3/movie"): [
            {"id": 1, "title": "First", "monitored": True, "hasFile": True},
            {"id": 2, "title": "Wanted", "monitored": True, "hasFile": False},
        ],
        ("radarr.local:7878", "/root/api/v3/moviefile"): [
            {"id": 11, "movieId": 1, "path": "/shared.mkv"},
            {"id": 12, "movieId": 1, "path": "/shared.mkv"},
        ],
        ("sonarr.local:8989", "/api/v3/series"): [
            {"id": 3, "title": "Show", "monitored": True},
        ],
        ("sonarr.local:8989", "/api/v3/episode"): [
            {"id": 31, "seriesId": 3, "episodeFileId": 8, "monitored": True, "hasFile": True},
            {"id": 32, "seriesId": 3, "episodeFileId": 8, "monitored": False, "hasFile": True},
        ],
        ("sonarr.local:8989", "/api/v3/episodefile"): [
            {"id": 8, "seriesId": 3, "path": "/season/shared.mkv"},
        ],
    }


def test_reads_full_inventory_with_isolated_keys_and_keeps_shared_associations(settings):
    data = catalog()
    seen = []

    def respond(request):
        key = (request.url.netloc.decode(), request.url.path)
        params = dict(request.url.params)
        seen.append((key, params, request.headers["X-Api-Key"]))
        payload = data[key]
        if key[1].endswith("moviefile"):
            payload = [item for item in payload if str(item["movieId"]) == params["movieId"]]
        elif key[1].endswith("episode") or key[1].endswith("episodefile"):
            payload = [item for item in payload if str(item["seriesId"]) == params["seriesId"]]
        return httpx.Response(200, json=payload)

    inventory = read_inventory(settings, transport=httpx.MockTransport(respond))

    assert {key for key, _, _ in seen} == set(data)
    assert all(key[0].startswith("radarr") == (api_key == "r-secret")
               for key, _, api_key in seen)
    assert all(params == {"movieId": str(params["movieId"])}
               for key, params, _ in seen if key[1].endswith("moviefile"))
    assert all(params == {"seriesId": "3"} for key, params, _ in seen
               if key[1].endswith("episode") or key[1].endswith("episodefile"))
    assert len(inventory.movies) == 2
    assert inventory.movies[1]["hasFile"] is False
    assert "movieFileId" not in inventory.movies[0]  # two files: no guessed single ID
    assert [episode["seriesId"] for episode in inventory.episodes] == [3, 3]
    assert len(inventory.movie_files) == 2
    assert len(inventory.episode_files) == 1


@pytest.mark.parametrize("bad_payload", [{"not": "a list"}, [None], [{"id": 1}]])
def test_rejects_incomplete_or_invalid_response(settings, bad_payload):
    def respond(request):
        if request.url.path.endswith("/movie"):
            return httpx.Response(200, json=bad_payload)
        return httpx.Response(200, json=[])

    with pytest.raises(InventoryError, match="Radarr movie"):
        read_inventory(settings, transport=httpx.MockTransport(respond))


def test_http_failure_does_not_expose_credentials(settings):
    def respond(request):
        return httpx.Response(500, text="internal failure")

    with pytest.raises(InventoryError) as exc:
        read_inventory(settings, transport=httpx.MockTransport(respond))
    assert "r-secret" not in str(exc.value)
    assert "s-secret" not in str(exc.value)
    assert "internal failure" not in str(exc.value)


def test_does_not_follow_redirects(settings):
    def respond(request):
        return httpx.Response(302, headers={"Location": "http://evil.invalid/"})

    with pytest.raises(InventoryError):
        read_inventory(settings, transport=httpx.MockTransport(respond))


def test_normalizes_missing_or_null_radarr_has_file(settings):
    data = catalog()
    del data[("radarr.local:7878", "/root/api/v3/movie")][0]["hasFile"]
    data[("radarr.local:7878", "/root/api/v3/movie")][0]["movieFileId"] = 11
    data[("radarr.local:7878", "/root/api/v3/movie")][1]["hasFile"] = None

    def respond(request):
        key = (request.url.netloc.decode(), request.url.path)
        payload = data[key]
        params = dict(request.url.params)
        if key[1].endswith("moviefile"):
            payload = [item for item in payload if str(item["movieId"]) == params["movieId"]]
        elif key[1].endswith("episode") or key[1].endswith("episodefile"):
            payload = [item for item in payload if str(item["seriesId"]) == params["seriesId"]]
        return httpx.Response(200, json=payload)

    inventory = read_inventory(settings, transport=httpx.MockTransport(respond))
    assert [movie["hasFile"] for movie in inventory.movies] == [True, False]


def test_rejects_malformed_or_dangling_radarr_file_associations(settings):
    data = catalog()

    def respond(request):
        key = (request.url.netloc.decode(), request.url.path)
        payload = data[key]
        params = dict(request.url.params)
        if key[1].endswith("moviefile"):
            payload = [dict(item, movieId=999) for item in payload
                       if str(item["movieId"]) == params["movieId"]]
        elif key[1].endswith("episode") or key[1].endswith("episodefile"):
            payload = [item for item in payload if str(item["seriesId"]) == params["seriesId"]]
        return httpx.Response(200, json=payload)

    with pytest.raises(InventoryError, match="unknown movie"):
        read_inventory(settings, transport=httpx.MockTransport(respond))


def test_uses_embedded_moviefile_and_skips_known_missing_files(settings):
    requests = []

    def respond(request):
        requests.append((request.url.path, dict(request.url.params)))
        if request.url.path.endswith("/movie"):
            return httpx.Response(200, json=[
                {"id": 1, "monitored": True, "hasFile": False},
                {"id": 2, "monitored": True, "hasFile": True,
                 "movieFile": {"id": 22, "path": "/movie.mkv"}},
            ])
        if request.url.path.endswith("/series"):
            return httpx.Response(200, json=[])
        raise AssertionError(f"Unexpected request: {request.url.path}")

    inventory = read_inventory(settings, transport=httpx.MockTransport(respond))

    assert requests == [
        ("/root/api/v3/movie", {}),
        ("/api/v3/series", {}),
    ]
    assert inventory.movie_files == [{"id": 22, "path": "/movie.mkv", "movieId": 2}]
    assert [movie["hasFile"] for movie in inventory.movies] == [False, True]
    assert inventory.movies[1]["movieFileId"] == 22


def test_sets_movie_file_id_when_fallback_returns_exactly_one_file(settings):
    def respond(request):
        if request.url.path.endswith("/movie"):
            return httpx.Response(200, json=[
                {"id": 1, "monitored": True, "hasFile": True},
            ])
        if request.url.path.endswith("/moviefile"):
            assert dict(request.url.params) == {"movieId": "1"}
            return httpx.Response(200, json=[{"id": 11, "movieId": 1, "path": "/movie.mkv"}])
        if request.url.path.endswith("/series"):
            return httpx.Response(200, json=[])
        raise AssertionError(f"Unexpected request: {request.url.path}")

    inventory = read_inventory(settings, transport=httpx.MockTransport(respond))
    assert inventory.movies[0]["movieFileId"] == 11


def test_keeps_reported_file_state_with_stale_or_zero_file_id(settings):
    def respond(request):
        if request.url.path.endswith("/movie"):
            return httpx.Response(200, json=[
                {"id": 1, "monitored": True, "hasFile": True, "movieFileId": 0},
            ])
        if request.url.path.endswith("/moviefile"):
            assert dict(request.url.params) == {"movieId": "1"}
            return httpx.Response(200, json=[])
        if request.url.path.endswith("/series"):
            return httpx.Response(200, json=[])
        raise AssertionError(f"Unexpected request: {request.url.path}")

    inventory = read_inventory(settings, transport=httpx.MockTransport(respond))
    assert inventory.movies[0]["hasFile"] is True
    assert inventory.movies[0]["movieFileId"] is None
    assert inventory.movie_files == []


def test_retries_transient_503_and_does_not_retry_401(settings, monkeypatch):
    monkeypatch.setattr("arr2wetrakr.arr.time.sleep", lambda _: None)
    calls = []

    def respond(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/movie"):
            if calls.count("/root/api/v3/movie") == 1:
                return httpx.Response(503)
            return httpx.Response(200, json=[])
        if request.url.path.endswith("/series"):
            return httpx.Response(200, json=[])
        raise AssertionError(f"Unexpected request: {request.url.path}")

    inventory = read_inventory(settings, transport=httpx.MockTransport(respond))
    assert inventory.movies == []
    assert calls.count("/root/api/v3/movie") == 2

    unauthorized_calls = 0

    def fail_401(request):
        nonlocal unauthorized_calls
        unauthorized_calls += 1
        return httpx.Response(401)

    with pytest.raises(InventoryError, match="Radarr movie request failed"):
        read_inventory(settings, transport=httpx.MockTransport(fail_401))
    assert unauthorized_calls == 1


def test_read_inventory_single_service():
    radarr_only = Settings(
        _env_file=None,
        wetrakr_client_id="client",
        radarr_url="http://radarr.local:7878",
        radarr_api_key=SecretStr("r-secret"),
    )

    def respond_radarr(request):
        assert request.url.netloc == b"radarr.local:7878"
        if request.url.path.endswith("/movie"):
            return httpx.Response(200, json=[{"id": 1, "monitored": True, "hasFile": False}])
        raise AssertionError(f"Unexpected request: {request.url}")

    inv = read_inventory(radarr_only, transport=httpx.MockTransport(respond_radarr))
    assert len(inv.movies) == 1
    assert inv.series == [] and inv.episodes == [] and inv.episode_files == []

    sonarr_only = Settings(
        _env_file=None,
        wetrakr_client_id="client",
        sonarr_url="http://sonarr.local:8989",
        sonarr_api_key=SecretStr("s-secret"),
    )

    def respond_sonarr(request):
        assert request.url.netloc == b"sonarr.local:8989"
        if request.url.path.endswith("/series"):
            return httpx.Response(200, json=[])
        raise AssertionError(f"Unexpected request: {request.url}")

    inv2 = read_inventory(sonarr_only, transport=httpx.MockTransport(respond_sonarr))
    assert inv2.movies == [] and inv2.movie_files == [] and inv2.series == []


def test_check_arr_health():
    sonarr_only = Settings(
        _env_file=None,
        wetrakr_client_id="client",
        sonarr_url="http://sonarr.local:8989",
        sonarr_api_key=SecretStr("s-secret"),
    )

    def respond(request):
        assert request.url.path == "/api/v3/system/status"
        return httpx.Response(200, json={"version": "4.0.9"})

    health = check_arr_health(sonarr_only, transport=httpx.MockTransport(respond))
    assert health["radarr"] == {"configured": False, "ok": False, "version": None, "error": None}
    assert health["sonarr"] == {"configured": True, "ok": True, "version": "4.0.9", "error": None}

    def fail(request):
        return httpx.Response(503)

    failed = check_arr_health(sonarr_only, transport=httpx.MockTransport(fail))
    assert failed["sonarr"]["configured"] is True
    assert failed["sonarr"]["ok"] is False
    assert failed["sonarr"]["error"] is not None
