"""Tests for targeted single-item sync without full-library scans."""

from types import SimpleNamespace

from arr2wetrakr.cache import CatalogCache
from arr2wetrakr.journal import Recorder, undo
from arr2wetrakr.planner import _key, _metadata
from arr2wetrakr.targeted import sync_movie, sync_show_episodes


class TargetedClient:
    def __init__(self):
        self.calls = []
        self.posts = []
        self.deleted = 0
        self.copies = {}
        self.episodes = []
        self.movie_tracking = None
        self.show_seasons = [{"number": 1, "episodes": [{"number": 1}, {"number": 2}, {"number": 3}]}]

    def get(self, path, params=None):
        self.calls.append(("GET", path, params))
        assert path not in ("/sync/library/movies", "/sync/library/shows", "/sync/library/episodes")
        if path == "/account/settings":
            return {"id": 99}
        if path == "/account/plan-usage":
            return {"features": [{"key": "library_titles", "used": 0, "limit": 500}]}
        if path.startswith("/media/external/"):
            return {"id": 500, "type": params["type"]}
        if path in ("/sync/library/movies/500", "/sync/library/shows/500"):
            return {"id": 500, "library": {"copies": list(self.copies.values())}}
        if path.startswith("/sync/library/copies/"):
            cid = int(path.rsplit("/", 1)[-1])
            if cid not in self.copies:
                from arr2wetrakr.wetrakr import WeTrakrError
                raise WeTrakrError("not found", 404)
            return self.copies[cid]
        if path == "/movies/500":
            interactions = {"user": {"tracking": {"last": self.movie_tracking}}} if self.movie_tracking else {}
            return {"id": 500, "interactions": interactions}
        if path == "/shows/500":
            return {"seasons": self.show_seasons}
        raise AssertionError(f"Unexpected GET: {path} {params}")

    def pages(self, path, params=None):
        self.calls.append(("PAGES", path, params))
        if path == "/sync/library/episodes":
            assert params and params.get("show_id") == 500
            return iter(self.episodes)
        if path.startswith("/sync/tracking/"):
            return iter([])
        raise AssertionError(f"Unexpected PAGES: {path} {params}")

    def post(self, path, payload):
        self.calls.append(("POST", path, payload))
        self.posts.append((path, payload))
        if path == "/sync/library":
            if "movies" in payload:
                row = payload["movies"][0]
                cid = 77
                self.copies[cid] = {
                    "id": cid,
                    "target": "movie",
                    "media_id": row["id"],
                    "ownership": "owned",
                    "copy_key": row["copy_key"],
                    "metadata": row["metadata"],
                    "collected_at_unknown": True,
                    "updated_at": "2026-11-29T18:00:00Z",
                }
                return {"added": {"movies": 1}, "copies": [{"id": cid, "target": "movie", "media_id": row["id"], "result": "added"}]}
            if "shows" in payload:
                row = payload["shows"][0]
                cid = 88
                if cid not in self.copies:
                    self.copies[cid] = {
                        "id": cid,
                        "target": "show",
                        "media_id": row["id"],
                        "ownership": "owned",
                        "copy_key": row["copy_key"],
                        "metadata": row.get("metadata", {"media_type": "digital"}),
                        "collected_at_unknown": True,
                        "updated_at": "2026-11-29T18:00:00Z",
                    }
                else:
                    self.copies[cid]["updated_at"] = "2026-11-29T18:01:00Z"
                for s in row["seasons"]:
                    for e in s["episodes"]:
                        self.episodes.append({
                            "show": {"id": row["id"]},
                            "season_number": s["number"],
                            "number": e["number"],
                            "library": {"copy_id": cid, "copy_key": row["copy_key"], "ownership": "owned"},
                        })
                return {"added": {"episodes": 1}, "copies": [{"id": cid, "target": "show", "media_id": row["id"], "result": "added" if row.get("new_copy") else "added_items"}]}
        raise AssertionError(f"Unexpected POST: {path}")

    def delete(self, path):
        cid = int(path.rsplit("/", 1)[-1])
        self.copies.pop(cid, None)
        self.deleted += 1
        return {"deleted": {"copies": 1}}


def test_sync_movie_dry_run_apply_and_undo(tmp_path):
    client = TargetedClient()
    settings = SimpleNamespace(digital_source=None)
    cache = CatalogCache(tmp_path / "tokens.json")
    movie = {"id": 1, "tmdbId": 100, "monitored": True, "hasFile": True}
    mfile = {"id": 10, "mediaInfo": {"videoResolution": "1080p"}}

    dry = sync_movie(client, settings, movie, movie_file=mfile, apply=False, catalog_cache=cache)
    assert dry["mode"] == "dry-run"
    assert dry["planned"] == {"library_movies": 1}
    assert client.posts == []

    recorder = Recorder(client, tmp_path / "tokens.json")
    applied = sync_movie(client, settings, movie, movie_file=mfile, apply=True, recorder=recorder, catalog_cache=cache)
    assert applied["requests"] == 1
    assert applied["partial_failure"] is False
    assert applied["run_id"] == recorder.run_id

    again = sync_movie(client, settings, movie, movie_file=mfile, apply=False, catalog_cache=cache)
    assert again["planned"] == {}
    assert again["skipped"] == {"already_owned": 1}

    undone = undo(client, tmp_path / "tokens.json", recorder.run_id, apply=True)
    assert undone["undone"] == 1
    assert client.deleted == 1


def test_sync_movie_monitored_without_file_plans_tracking():
    client = TargetedClient()
    settings = SimpleNamespace(digital_source=None)
    movie = {"id": 2, "tmdbId": 200, "monitored": True, "hasFile": False}

    dry = sync_movie(client, settings, movie, apply=False)
    assert dry["planned"] == {"tracking_movies": 1}

    client.movie_tracking = {"status": "planning", "tracked_at": "2026-11-29T18:00:00Z"}
    skipped = sync_movie(client, settings, movie, apply=False)
    assert skipped["planned"] == {}
    assert skipped["skipped"] == {"already_tracked": 1}


def test_sync_show_episodes_incremental_and_catalog_filter(tmp_path):
    client = TargetedClient()
    settings = SimpleNamespace(digital_source=None)
    show = {"id": 3, "tvdbId": 300, "monitored": True}
    ep_file = {"id": 20, "mediaInfo": {"videoResolution": "1080p"}}
    key = _key("show", {"tvdb": 300}, _metadata(ep_file))
    client.copies[88] = {
        "id": 88,
        "target": "show",
        "media_id": 500,
        "ownership": "owned",
        "copy_key": key,
        "metadata": _metadata(ep_file),
        "collected_at_unknown": True,
        "updated_at": "2026-11-29T18:00:00Z",
    }
    client.episodes = [
        {"show": {"id": 500}, "season_number": 1, "number": 1, "library": {"copy_id": 88, "copy_key": key, "ownership": "owned"}}
    ]
    episodes = [
        {"seasonNumber": 1, "episodeNumber": 1, "episodeFileId": 20, "hasFile": True},
        {"seasonNumber": 1, "episodeNumber": 2, "episodeFileId": 20, "hasFile": True},
        {"seasonNumber": 1, "episodeNumber": 99, "episodeFileId": 20, "hasFile": True},
    ]

    recorder = Recorder(client, tmp_path / "tokens.json")
    result = sync_show_episodes(
        client,
        settings,
        show,
        episodes,
        episode_files=[ep_file],
        apply=True,
        recorder=recorder,
    )
    assert result["planned"] == {"library_show_copies": 1, "library_episodes": 1}
    assert result["skipped"] == {"already_owned": 1, "missing_in_catalog": 1}
    assert result["requests"] == 1
    assert result["partial_failure"] is False
    assert client.posts == [("/sync/library", {"shows": [{"id": 500, "copy_key": key, "seasons": [{"number": 1, "episodes": [{"number": 2}]}]}]})]
