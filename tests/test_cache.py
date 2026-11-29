import json

from arr2wetrakr.cache import ID_TTL, MISSING_TTL, CatalogCache


def test_cache_hit_miss_and_permissions(tmp_path):
    token_path = tmp_path / "private" / "tokens.json"
    clock = [1000.0]
    cache = CatalogCache(token_path, now=lambda: clock[0])

    assert cache.get("movies", "tmdb", "123") == (False, None)
    cache.save()
    assert not cache.path.exists()

    cache.set("movies", "tmdb", "123", 42)
    cache.set("shows", "tvdb", "456", "missing")
    assert cache.get("movies", "tmdb", "123") == (True, 42)
    assert cache.get("shows", "tvdb", "456") == (True, "missing")
    cache.save()

    assert cache.path.exists()
    assert cache.path.stat().st_mode & 0o777 == 0o600
    assert cache.path.parent.stat().st_mode & 0o777 == 0o700

    reloaded = CatalogCache(token_path, now=lambda: clock[0])
    assert reloaded.get("movies", "tmdb", "123") == (True, 42)
    assert reloaded.get("shows", "tvdb", "456") == (True, "missing")


def test_cache_ttl_expiry(tmp_path):
    token_path = tmp_path / "tokens.json"
    clock = [10_000.0]
    cache = CatalogCache(token_path, now=lambda: clock[0])
    cache.set("movies", "tmdb", "1", 99)
    cache.set("movies", "tmdb", "2", "missing")
    cache.save()

    clock[0] = 10_000.0 + MISSING_TTL - 1
    assert CatalogCache(token_path, now=lambda: clock[0]).get("movies", "tmdb", "2") == (True, "missing")

    clock[0] = 10_000.0 + MISSING_TTL
    reloaded = CatalogCache(token_path, now=lambda: clock[0])
    assert reloaded.get("movies", "tmdb", "2") == (False, None)
    assert reloaded.get("movies", "tmdb", "1") == (True, 99)

    clock[0] = 10_000.0 + ID_TTL - 1
    assert reloaded.get("movies", "tmdb", "1") == (True, 99)

    clock[0] = 10_000.0 + ID_TTL
    assert reloaded.get("movies", "tmdb", "1") == (False, None)
    assert CatalogCache(token_path, now=lambda: clock[0]).get("movies", "tmdb", "1") == (False, None)


def test_cache_never_persists_none_or_invalid_values(tmp_path):
    token_path = tmp_path / "tokens.json"
    cache = CatalogCache(token_path, now=lambda: 100.0)
    for bad in (None, 0, -5, True, "other"):
        cache.set("movies", "tmdb", "1", bad)
    cache.save()
    assert not cache.path.exists()
    assert cache.get("movies", "tmdb", "1") == (False, None)


def test_cache_corrupt_json_and_malformed_entries_recover(tmp_path):
    token_path = tmp_path / "tokens.json"
    cache_path = CatalogCache(token_path).path
    cache_path.write_text("{not valid json", encoding="utf-8")

    recovered = CatalogCache(token_path, now=lambda: 100.0)
    assert recovered.get("movies", "tmdb", "1") == (False, None)

    cache_path.write_text(json.dumps({"version": 2, "entries": {"movies:tmdb:1": {"value": 1, "ts": 100.0}}}), encoding="utf-8")
    assert CatalogCache(token_path, now=lambda: 100.0).get("movies", "tmdb", "1") == (False, None)

    cache_path.write_text(json.dumps({
        "version": 1,
        "entries": {
            "movies:tmdb:good": {"value": 7, "ts": 100.0},
            "movies:tmdb:bool_val": {"value": True, "ts": 100.0},
            "movies:tmdb:bool_ts": {"value": 8, "ts": True},
            "movies:tmdb:neg": {"value": -1, "ts": 100.0},
            "movies:tmdb:bad_str": {"value": "nope", "ts": 100.0},
            "movies:tmdb:not_dict": 123,
        },
    }), encoding="utf-8")
    pruned = CatalogCache(token_path, now=lambda: 100.0)
    assert pruned.get("movies", "tmdb", "good") == (True, 7)
    assert pruned.get("movies", "tmdb", "bool_val") == (False, None)
    assert pruned.get("movies", "tmdb", "bool_ts") == (False, None)
    assert pruned.get("movies", "tmdb", "neg") == (False, None)
    assert pruned.get("movies", "tmdb", "bad_str") == (False, None)
    assert pruned.get("movies", "tmdb", "not_dict") == (False, None)


def test_cache_refresh_ignores_existing_entries(tmp_path):
    token_path = tmp_path / "tokens.json"
    cache = CatalogCache(token_path, now=lambda: 100.0)
    cache.set("movies", "tmdb", "1", 55)
    cache.save()

    refreshed = CatalogCache(token_path, refresh=True, now=lambda: 200.0)
    assert refreshed.get("movies", "tmdb", "1") == (False, None)
    refreshed.set("movies", "tmdb", "2", 66)
    refreshed.save()

    reloaded = CatalogCache(token_path, now=lambda: 200.0)
    assert reloaded.get("movies", "tmdb", "1") == (False, None)
    assert reloaded.get("movies", "tmdb", "2") == (True, 66)


def test_cache_show_episodes_ttl_and_persistence(tmp_path):
    token_path = tmp_path / "tokens.json"
    clock = [5000.0]
    cache = CatalogCache(token_path, now=lambda: clock[0])
    assert cache.get_show_episodes(1392626) == (False, None)

    cache.set_show_episodes(1392626, {(6, 1), (6, 2), (6, 24)})
    assert cache.get_show_episodes(1392626) == (True, {(6, 1), (6, 2), (6, 24)})
    cache.save()

    reloaded = CatalogCache(token_path, now=lambda: clock[0] + MISSING_TTL - 1)
    assert reloaded.get_show_episodes(1392626) == (True, {(6, 1), (6, 2), (6, 24)})

    expired = CatalogCache(token_path, now=lambda: clock[0] + MISSING_TTL)
    assert expired.get_show_episodes(1392626) == (False, None)


def test_cache_stats(tmp_path):
    cache = CatalogCache(tmp_path / "tokens.json", now=lambda: 100.0)
    assert cache.stats() == {"total": 0, "ids": 0, "missing": 0, "show_episodes": 0}
    cache.set("movies", "tmdb", "1", 10)
    cache.set("movies", "tmdb", "2", "missing")
    cache.set_show_episodes(5, {(1, 1)})
    assert cache.stats() == {"total": 3, "ids": 1, "missing": 1, "show_episodes": 1}
