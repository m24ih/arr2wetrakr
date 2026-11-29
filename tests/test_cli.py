"""Exercise the CLI orchestration without network access."""
from types import SimpleNamespace

from arr2wetrakr import cli


class Client:
    def __init__(self, failure=False):
        self.posts = []
        self.failure = failure

    def pages(self, path, params=None):
        return iter([])

    def get(self, path, params=None):
        assert path == "/account/plan-usage"
        return {"features": [{"key": "library_titles", "used": 0, "limit": 100}]}

    def post(self, path, payload):
        self.posts.append((path, payload))
        return {"not_found": {"movies": [{}]}} if self.failure else {"added": {"movies": 1}}


def test_dry_run_apply_and_partial(monkeypatch):
    item = {"ids": {"tmdb": 1}}
    plan = SimpleNamespace(library={"movies": [item], "shows": []}, tracking={"movies": [], "shows": []}, counts={"library_movies": 1}, notes=[])
    monkeypatch.setattr(cli, "read_inventory", lambda settings: object())
    monkeypatch.setattr(cli, "plan_sync", lambda *args, **kwargs: plan)
    settings = SimpleNamespace(digital_source=None)
    client = Client()
    assert cli._sync(client, settings)["requests"] == 0
    assert client.posts == []
    assert cli._sync(client, settings, apply=True)["requests"] == 1
    assert client.posts == [("/sync/library", {"movies": [item]})]
    client = Client(failure=True)
    assert cli._sync(client, settings, apply=True)["partial_failure"] is True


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
                self.movies.extend({"ids": item["ids"]} for item in payload.get("movies", []))
                for show in payload.get("shows", []):
                    self.shows.append({"ids": show["ids"]})
                    for season in show["seasons"]:
                        for episode in season["episodes"]:
                            self.episodes.append({"show": {"ids": show["ids"]}, "season_number": season["number"], "number": episode["number"]})
            else:
                assert payload["allow_rewatch"] is False
                for kind, row_type in (("movies", "movie"), ("shows", "show")):
                    self.tracking[kind].extend({"ids": row["ids"], "type": row_type} for row in payload.get(kind, []))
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
    plan = SimpleNamespace(library={"movies": [movie, {"ids": {"tmdb": 3}}], "shows": [show]}, tracking={"movies": [movie], "shows": [{"ids": {"tvdb": 2}}]}, counts={}, notes=[])
    monkeypatch.setattr(cli, "read_inventory", lambda settings: object())
    monkeypatch.setattr(cli, "plan_sync", lambda *args, **kwargs: plan)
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
    monkeypatch.setattr(cli, "plan_sync", lambda *args, **kwargs: plan)

    class NoQuotaClient(Client):
        def get(self, path, params=None):
            raise AssertionError("no-op must not request quota")

    assert cli._sync(NoQuotaClient(), SimpleNamespace(digital_source=None), apply=True)["requests"] == 0
