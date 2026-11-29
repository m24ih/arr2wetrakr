"""Exercise the CLI orchestration without network access."""
from copy import deepcopy
from types import SimpleNamespace

from arr2wetrakr import cli


def test_progress_item_name_uses_title_match_then_transfer_fallback():
    names = {("movie", (("tmdb", "603"),)): "Dune: Part Two (2024)"}

    assert cli._progress_item_name("movie", {"ids": {"tmdb": 603}}, names) == "Dune: Part Two (2024)"
    assert cli._progress_item_name("show", {"ids": {"tvdb": 81189}}, names) == "show transfer"


class Client:
    def __init__(self, failure=False):
        self.posts = []
        self.failure = failure

    def pages(self, path, params=None):
        return iter([])

    def get(self, path, params=None):
        if path.startswith("/media/external/"):
            return {"id": int(path.rsplit("/", 1)[-1]), "type": params["type"]}
        if path.startswith("/shows/"):
            return {}
        assert path == "/account/plan-usage"
        return {"features": [{"key": "library_titles", "used": 0, "limit": 100}]}

    def post(self, path, payload):
        self.posts.append((path, payload))
        return {"not_found": {"movies": [{}]}} if self.failure else {"added": {"movies": 1}}


def test_dry_run_apply_and_partial(monkeypatch):
    item = {"ids": {"tmdb": 1}}
    plan = SimpleNamespace(library={"movies": [item], "shows": []}, tracking={"movies": [], "shows": []}, counts={"library_movies": 1}, notes=[])
    monkeypatch.setattr(cli, "read_inventory", lambda settings: object())
    monkeypatch.setattr(cli, "plan_sync", lambda *args, **kwargs: deepcopy(plan))
    settings = SimpleNamespace(digital_source=None)
    client = Client()
    assert cli._sync(client, settings)["requests"] == 0
    assert client.posts == []
    assert cli._sync(client, settings, apply=True)["requests"] == 1
    assert client.posts == [("/sync/library", {"movies": [{"id": 1}]})]
    client = Client(failure=True)
    assert cli._sync(client, settings, apply=True)["partial_failure"] is True


def test_sync_stops_when_journal_readback_is_unverified(monkeypatch):
    plan = SimpleNamespace(
        library={"movies": [{"ids": {"tmdb": 1}}, {"ids": {"tmdb": 2}}], "shows": []},
        tracking={"movies": [], "shows": []}, counts={}, notes=[],
    )
    monkeypatch.setattr(cli, "read_inventory", lambda settings: object())
    monkeypatch.setattr(cli, "plan_sync", lambda *args, **kwargs: deepcopy(plan))
    events = []

    class RecordingClient(Client):
        def post(self, path, payload):
            events.append(("post", path, payload))
            return super().post(path, payload)

    class Recorder:
        run_id = "test-run"

        def before(self, target, payload):
            events.append(("before", target, payload))
            return ["entry"]

        def after(self, entries, response, successful):
            events.append(("after", entries, response, successful))
            return False

        def finish(self, success):
            events.append(("finish", success))

    client = RecordingClient()
    result = cli._sync(client, SimpleNamespace(digital_source=None), apply=True, recorder=Recorder())
    assert [event[0] for event in events] == ["before", "post", "after", "finish"]
    assert events[0][1:] == ("library", {"movies": [{"id": 1}]})
    assert events[2][1:] == (["entry"], {"added": {"movies": 1}}, True)
    assert events[3] == ("finish", False)
    assert len(client.posts) == 1
    assert result["requests"] == 1
    assert result["partial_failure"] is True
    assert result["journal_incomplete"] is True
    assert result["run_id"] == "test-run"


def test_quota_allows_existing_title():
    plan = SimpleNamespace(library={"movies": [], "shows": [{"ids": {"tvdb": 12}}]})
    assert cli._new_titles(plan, {"movies": [], "shows": [{"ids": {"tvdb": 12}}]}) == 0
    cli._quota({}, 0)


def test_real_planner_end_to_end_and_repeat(monkeypatch):
    from arr2wetrakr.arr import Inventory

    inventory = Inventory(
        movies=[
            {"id": 1, "tmdbId": 10, "monitored": True, "hasFile": True, "movieFileId": 11},
            {"id": 2, "tmdbId": 20, "monitored": True, "hasFile": False},
        ],
        series=[{"id": 3, "tvdbId": 30, "monitored": True}],
        episodes=[
            {"id": 4, "seriesId": 3, "seasonNumber": 1, "episodeNumber": 1, "hasFile": True, "monitored": True, "episodeFileId": 12},
            {"id": 5, "seriesId": 3, "seasonNumber": 1, "episodeNumber": 2, "hasFile": False, "monitored": True},
        ],
        movie_files=[{"id": 11, "movieId": 1}],
        episode_files=[{"id": 12, "seriesId": 3}],
    )
    monkeypatch.setattr(cli, "read_inventory", lambda settings: inventory)

    class StatefulClient(Client):
        def __init__(self):
            super().__init__()
            self.movies, self.shows, self.episodes = [], [], []
            self.tracking = {"movies": [], "shows": []}

        def pages(self, path, params=None):
            if path == "/sync/library/movies":
                return iter(self.movies)
            if path == "/sync/library/shows":
                return iter(self.shows)
            if path == "/sync/library/episodes":
                return iter(self.episodes)
            if path == "/sync/tracking/planning/movies":
                return iter(self.tracking["movies"])
            if path == "/sync/tracking/planning/shows":
                return iter(self.tracking["shows"])
            return iter([])

        def post(self, path, payload):
            self.posts.append((path, payload))
            if path == "/sync/library":
                self.movies.extend({"ids": {"tmdb": item["id"]}, "id": item["id"]} for item in payload.get("movies", []))
                for show in payload.get("shows", []):
                    self.shows.append({"ids": {"tvdb": show["id"]}, "id": show["id"]})
                    for season in show["seasons"]:
                        for episode in season["episodes"]:
                            self.episodes.append({"show": {"ids": {"tvdb": show["id"]}, "id": show["id"]}, "season_number": season["number"], "number": episode["number"]})
            else:
                assert payload["allow_rewatch"] is False
                for kind, row_type in (("movies", "movie"), ("shows", "show")):
                    self.tracking[kind].extend({"id": row["id"], "type": row_type} for row in payload.get(kind, []))
            return {"added": {}}

    client = StatefulClient()
    settings = SimpleNamespace(digital_source=None)
    dry = cli._sync(client, settings)
    assert dry["planned"] == {"library_movies": 1, "library_show_copies": 1, "library_episodes": 1, "tracking_movies": 1, "tracking_shows": 1}
    assert not client.posts
    applied = cli._sync(client, settings, apply=True)
    assert applied["requests"] == 2
    assert len(client.posts) == 2
    again = cli._sync(client, settings, apply=True)
    assert all(value == 0 for value in again["planned"].values())
    assert again["requests"] == 0


def test_tracking_unknown_identity_fails_closed(monkeypatch):
    import pytest

    monkeypatch.setattr(cli, "read_inventory", lambda settings: object())

    class BadClient(Client):
        def pages(self, path, params=None):
            if path == "/sync/tracking/watched/movies":
                return iter([{"type": "movie"}])
            return iter([])

    with pytest.raises(cli.WeTrakrError, match="identity"):
        cli._sync(BadClient(), SimpleNamespace(digital_source=None))


def test_pilot_covers_four_groups_and_separates_copy_chunks(monkeypatch):
    movie = {"ids": {"tmdb": 1}}
    show = {"ids": {"tvdb": 2}, "copy_key": "key", "seasons": [{"number": 1, "episodes": [{"number": n} for n in range(1, 202)]}]}
    plan = SimpleNamespace(library={"movies": [movie, {"ids": {"tmdb": 3}}], "shows": [show]}, tracking={"movies": [{**movie, "status": "planning"}], "shows": [{"ids": {"tvdb": 2}, "status": "planning"}]}, counts={}, notes=[])
    monkeypatch.setattr(cli, "read_inventory", lambda settings: object())
    monkeypatch.setattr(cli, "plan_sync", lambda *args, **kwargs: deepcopy(plan))
    settings = SimpleNamespace(digital_source=None)
    client = Client()
    cli._sync(client, settings, apply=True, limit=4)
    assert [(path, next(key for key in ("movies", "shows") if key in payload)) for path, payload in client.posts] == [
        ("/sync/library", "movies"), ("/sync/library", "shows"),
        ("/sync/tracking", "movies"), ("/sync/tracking", "shows"),
    ]
    client = Client()
    cli._sync(client, settings, apply=True)
    for path, payload in client.posts:
        if path == "/sync/library":
            keys = [row.get("copy_key") for row in payload.get("shows", [])]
            assert len(keys) == len(set(keys))
    assert sum(len(payload.get("shows", [])) for path, payload in client.posts if path == "/sync/library") == 3


def test_noop_does_not_require_quota(monkeypatch):
    plan = SimpleNamespace(library={"movies": [], "shows": []}, tracking={"movies": [], "shows": []}, counts={}, notes=[])
    monkeypatch.setattr(cli, "read_inventory", lambda settings: object())
    monkeypatch.setattr(cli, "plan_sync", lambda *args, **kwargs: deepcopy(plan))

    class NoQuotaClient(Client):
        def get(self, path, params=None):
            raise AssertionError("no-op must not request quota")

    assert cli._sync(NoQuotaClient(), SimpleNamespace(digital_source=None), apply=True)["requests"] == 0


def test_canonical_protection_and_unresolved_candidates():
    class Resolver(Client):
        def get(self, path, params=None):
            source, value = path.split("/")[-2:]
            if value == "404":
                raise cli.WeTrakrError("missing", 404)
            if value == "bad":
                return {"id": 1, "type": "wrong"}
            return {"id": 7 if source == "tmdb" else 8, "type": params["type"]}

    plan = SimpleNamespace(
        tracking={"movies": [
            {"ids": {"tmdb": 1}, "status": "planning"},
            {"ids": {"tmdb": 404}, "status": "planning"},
            {"ids": {"tmdb": 2, "tvdb": 2}, "status": "planning"},
            {"ids": {"tmdb": "bad"}, "status": "planning"},
        ], "shows": []},
        library={"movies": [{"ids": {"tmdb": 1}}], "shows": []}, counts={},
    )
    skipped = cli._canonical_filter(Resolver(), plan, {"movies": [{"id": 7}], "shows": []}, [{"id": 7}], [], [])
    assert skipped == {"tracking": 4, "library_movies": 1, "library_episodes": 0}
    assert not plan.tracking["movies"] and not plan.library["movies"]


def test_library_episode_canonical_alias_and_copy_key():
    class Resolver(Client):
        def get(self, path, params=None):
            if path.startswith("/shows/"):
                return {}
            if path.endswith("/404"):
                raise cli.WeTrakrError("missing", 404)
            return {"id": 44, "type": params["type"]}

    def show(key, ids):
        return {"ids": ids, "copy_key": key, "seasons": [{"number": 1, "episodes": [{"number": 1}, {"number": 2}]}]}

    plan = SimpleNamespace(
        library={"movies": [], "shows": [show("new", {"tmdb": 3, "tvdb": 404}), show("reserved", {"tmdb": 3})]},
        tracking={"movies": [], "shows": []}, counts={},
    )
    owned = [{"show": {"id": 44, "ids": {"tvdb": 999}}, "season_number": 1, "number": 1}]
    all_rows = owned + [{"show": {"id": 44}, "season_number": 1, "number": 3, "library": {"copy_key": "reserved", "ownership": "wanted"}}]
    result = cli._canonical_filter(Resolver(), plan, {"movies": [], "shows": []}, [], owned, all_rows)
    assert plan.library["shows"][0]["id"] == 44
    assert plan.library["shows"][0]["seasons"] == [{"number": 1, "episodes": [{"number": 2}]}]
    assert plan.counts["library_episodes"] == 1
    assert result["library_episodes"] == 3


def test_quota_matches_canonical_alias():
    plan = SimpleNamespace(library={"movies": [], "shows": [{"id": 44, "ids": {"tmdb": 5}}]})
    assert cli._new_titles(plan, {"movies": [], "shows": [{"id": 44, "ids": {"tvdb": 7}}]}) == 0


def test_incremental_owned_managed_copy_preserves_fields():
    class Resolver(Client):
        def get(self, path, params=None):
            if path.startswith("/shows/"):
                return {}
            return {"id": 44, "type": params["type"]}

    key = "arr2wetrakr:show:tvdb:7:abc"
    plan = SimpleNamespace(
        library={"movies": [], "shows": [{"ids": {"tvdb": 7}, "copy_key": key, "new_copy": True, "metadata": {"media_type": "digital"}, "ownership": "owned", "collected_at": "unknown", "digital_source": "plex", "seasons": [{"number": 1, "episodes": [{"number": 1}, {"number": 2}]}]}]},
        tracking={"movies": [], "shows": []}, counts={},
    )
    owned = [{"show": {"id": 44}, "season_number": 1, "number": 1, "library": {"copy_key": key, "ownership": "owned"}}]
    cli._canonical_filter(Resolver(), plan, {"movies": [], "shows": []}, [], owned, owned)
    assert plan.library["shows"] == [{"id": 44, "copy_key": key, "seasons": [{"number": 1, "episodes": [{"number": 2}]}]}]


def test_sync_catalog_cache_reuses_and_refreshes(monkeypatch, tmp_path):
    plan = SimpleNamespace(
        library={"movies": [{"ids": {"tmdb": 10}}, {"ids": {"tmdb": 404}}], "shows": []},
        tracking={"movies": [], "shows": []},
        counts={"library_movies": 2},
        notes=[],
    )
    monkeypatch.setattr(cli, "read_inventory", lambda settings: object())
    monkeypatch.setattr(cli, "plan_sync", lambda *args, **kwargs: deepcopy(plan))

    external_calls = []

    class CachingClient(Client):
        def get(self, path, params=None):
            if path.startswith("/media/external/"):
                external_calls.append(path)
                if path.endswith("/404"):
                    raise cli.WeTrakrError("missing", 404)
                return {"id": 101, "type": "movie"}
            return super().get(path, params)

    settings = SimpleNamespace(digital_source=None, token_path=tmp_path / "tokens.json")
    first = cli._sync(CachingClient(), settings)
    assert first["cache"]["misses"] == 2
    assert first["cache"]["hits"] == 0
    assert len(external_calls) == 2

    external_calls.clear()
    second = cli._sync(CachingClient(), settings)
    assert second["cache"]["hits"] == 2
    assert second["cache"]["misses"] == 0
    assert external_calls == []

    refreshed = cli._sync(CachingClient(), settings, refresh_cache=True)
    assert refreshed["cache"]["misses"] == 2
    assert refreshed["cache"]["hits"] == 0
    assert len(external_calls) == 2


def test_filters_episodes_missing_from_wetrakr_catalog(tmp_path):
    class ShowCatalogClient(Client):
        def get(self, path, params=None):
            if path == "/shows/7":
                assert params == {"append": "seasons,episodes"}
                return {"seasons": [{"number": 6, "episodes": [{"number": 2}, {"number": 24}]}]}
            return super().get(path, params)

    plan = SimpleNamespace(
        library={"movies": [], "shows": [{"ids": {"tvdb": 7}, "copy_key": "arr2wetrakr:show:tvdb:7:abc", "new_copy": True, "seasons": [{"number": 6, "episodes": [{"number": 2}, {"number": 25}, {"number": 26}]}]}]},
        tracking={"movies": [], "shows": []},
        counts={},
    )
    skipped = cli._canonical_filter(ShowCatalogClient(), plan, {"movies": [], "shows": []}, [], [], [])
    assert skipped["library_episodes"] == 2
    assert plan.library["shows"] == [{"ids": {"tvdb": 7}, "id": 7, "copy_key": "arr2wetrakr:show:tvdb:7:abc", "new_copy": True, "seasons": [{"number": 6, "episodes": [{"number": 2}]}]}]
    assert plan.details["skip_reasons"]["missing_in_catalog"] == 2


def test_sync_verbose_details_and_human_output(monkeypatch, capsys):
    from arr2wetrakr.arr import Inventory

    inventory = Inventory(
        movies=[
            {"id": 1, "title": "Matrix", "year": 1999, "tmdbId": 603, "monitored": True, "hasFile": True, "movieFileId": 10},
            {"id": 2, "title": "Unknown", "year": 2020, "tmdbId": 404, "monitored": True, "hasFile": True, "movieFileId": 11},
        ],
        series=[],
        episodes=[],
        movie_files=[{"id": 10, "movieId": 1}, {"id": 11, "movieId": 2}],
        episode_files=[],
    )
    monkeypatch.setattr(cli, "read_inventory", lambda settings: inventory)

    class VerboseClient(Client):
        def get(self, path, params=None):
            if path == "/media/external/tmdb/404":
                raise cli.WeTrakrError("missing", 404)
            return super().get(path, params)

    settings = SimpleNamespace(digital_source=None)
    result = cli._sync(VerboseClient(), settings, verbose=True)
    assert result["skip_reasons"] == {"not_in_catalog": 1}
    assert len(result["details"]["planned"]) == 1
    assert result["details"]["planned"][0]["title"] == "Matrix"
    assert result["details"]["skipped"][0]["reason"] == "not_in_catalog"

    cli._print_sync_summary(result, verbose=True)
    out = capsys.readouterr().out
    assert "Mode: dry-run" in out
    assert "Matrix (1999)" in out
    assert "[not_in_catalog] Unknown (2020)" in out


def test_status_and_runs_commands(monkeypatch, tmp_path, capsys):
    token_path = tmp_path / "tokens.json"
    monkeypatch.setenv("WETRAKR_CLIENT_ID", "client")
    monkeypatch.setenv("RADARR_URL", "http://radarr.local:7878")
    monkeypatch.setenv("RADARR_API_KEY", "r-key")
    monkeypatch.setenv("SONARR_URL", "")
    monkeypatch.setenv("SONARR_API_KEY", "")
    monkeypatch.setenv("TOKEN_PATH", str(token_path))

    monkeypatch.setattr(cli, "check_arr_health", lambda settings: {
        "radarr": {"configured": True, "ok": True, "version": "5.10", "error": None},
        "sonarr": {"configured": False, "ok": False, "version": None, "error": None},
    })

    class StatusWeTrakr:
        def __init__(self, settings, path):
            self.token = {"access_token": "tok", "refresh_token": "ref"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, path, params=None):
            if path == "/account/settings":
                return {"id": 42, "username": "MelihAK"}
            if path == "/account/plan-usage":
                return {"features": [{"key": "library_titles", "used": 10, "limit": 500}]}
            raise AssertionError(path)

    monkeypatch.setattr(cli, "WeTrakr", StatusWeTrakr)
    monkeypatch.setattr(sys := __import__("sys"), "argv", ["arr2wetrakr", "status"])
    assert cli.main() == 0
    out = capsys.readouterr().out
    assert "Radarr: ok v5.10" in out
    assert "Sonarr: not configured" in out
    assert "WeTrakr: ok (MelihAK) | library_titles=10/500" in out

    monkeypatch.setattr(sys, "argv", ["arr2wetrakr", "runs", "--json"])
    assert cli.main() == 0
    import json
    assert json.loads(capsys.readouterr().out) == {"runs": []}
