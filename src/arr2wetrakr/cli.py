"""Conservative command-line synchronization."""

import argparse
import fcntl
import json
import os
import sys
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path

from pydantic import ValidationError

from arr2wetrakr.arr import InventoryError, read_inventory
from arr2wetrakr.cache import CatalogCache
from arr2wetrakr.config import Settings
from arr2wetrakr.journal import Recorder, undo
from arr2wetrakr.planner import plan_sync
from arr2wetrakr.wetrakr import WeTrakr, WeTrakrError


@contextmanager
def _lock(token_path):
    path = Path(str(token_path) + ".lock")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _ids(row):
    return {k: str(v).lower() for k, v in (row.get("ids") or {}).items()
            if k in ("tmdb", "tvdb", "imdb") and v}


def _new_titles(plan, existing):
    """Count distinct new titles, failing closed on unresolvable identities."""
    if not any(plan.library.values()):
        return 0
    known = {kind: [_ids(row) for row in existing[kind]] for kind in ("movies", "shows")}
    if any(not _ids(row) and not (type(row.get("id")) is int and row["id"] > 0) for rows in existing.values() for row in rows):
        raise WeTrakrError("Cannot safely determine library quota")
    known_canonical = {kind: {r.get("id") for r in existing[kind] if type(r.get("id")) is int and r["id"] > 0} for kind in ("movies", "shows")}
    count = 0
    for kind in ("movies", "shows"):
        for row in plan.library[kind]:
            ids = _ids(row)
            if not ids:
                raise WeTrakrError("Cannot safely determine library quota")
            if type(row.get("id")) is int and row["id"] in known_canonical[kind]:
                continue
            matches = [old for old in known[kind] if any(old.get(k) == v for k, v in ids.items() if k in old)]
            if any(any(old[k] != ids[k] for k in old.keys() & ids.keys()) for old in matches):
                raise WeTrakrError("Cannot safely determine library quota")
            if not matches:
                count += 1
                known[kind].append(ids)
                if type(row.get("id")) is int:
                    known_canonical[kind].add(row["id"])
    return count


def _quota(usage, new_titles):
    if not new_titles:
        return
    features = usage.get("features") if isinstance(usage, dict) else None
    matches = [f for f in features or [] if isinstance(f, dict) and f.get("key") == "library_titles"]
    if len(matches) != 1:
        raise WeTrakrError("Cannot safely determine library quota")
    used, limit = matches[0].get("used"), matches[0].get("limit")
    if type(used) is not int or type(limit) is not int or used < 0 or limit < 0:
        raise WeTrakrError("Cannot safely determine library quota")
    if used + new_titles > limit:
        raise WeTrakrError("Library title quota would be exceeded")


def _failures(response):
    if not isinstance(response, dict):
        raise WeTrakrError("Invalid write response; outcome unknown")
    def has_values(value):
        if isinstance(value, dict):
            return any(has_values(v) for v in value.values())
        if isinstance(value, list):
            return bool(value)
        return bool(value)
    if any(has_values(response.get(key)) for key in ("not_found", "notFound", "errored")):
        return True
    if not any(isinstance(response.get(k), dict) for k in ("added", "updated", "existing")):
        raise WeTrakrError("Invalid write response; outcome unknown")
    return False


def _items(mapping):
    # Split large shows by explicit episodes; never send a whole-season shorthand.
    for kind in ("movies", "shows"):
        for row in mapping[kind]:
            if kind == "movies" or "seasons" not in row:
                yield kind, row
                continue
            episodes = [(season["number"], ep) for season in row["seasons"] for ep in season["episodes"]]
            for start in range(0, len(episodes), 100):
                chunk = episodes[start:start + 100]
                seasons = []
                for number, ep in chunk:
                    if not seasons or seasons[-1]["number"] != number:
                        seasons.append({"number": number, "episodes": []})
                    seasons[-1]["episodes"].append(ep)
                yield kind, {**row, "seasons": seasons}


def _canonical_filter(client, plan, tracking, owned_movies, owned_episodes, all_episodes, catalog_cache=None, cache_stats=None):
    """Resolve write candidates and protect canonical target identities."""
    cache = {}

    def resolve(row, kind):
        resolved = set()
        failed = False
        for source, external_id in _ids(row).items():
            key = (kind, source, external_id)
            if key not in cache:
                valid = (source in ("tmdb", "tvdb") and external_id.isdigit() and int(external_id) > 0) or (source == "imdb" and external_id.startswith("tt") and external_id[2:].isdigit())
                if not valid:
                    value = None
                elif catalog_cache is not None and (cached := catalog_cache.get(kind, source, external_id))[0]:
                    value = cached[1]
                    if cache_stats is not None:
                        cache_stats["hits"] = cache_stats.get("hits", 0) + 1
                else:
                    if catalog_cache is not None and cache_stats is not None:
                        cache_stats["misses"] = cache_stats.get("misses", 0) + 1
                    try:
                        result = client.get(f"/media/external/{source}/{external_id}", {"type": kind[:-1]})
                    except WeTrakrError as exc:
                        if exc.status == 404:
                            value = "missing"
                        elif exc.status in (400, 409):
                            value = None
                        else:
                            raise
                    else:
                        value = result.get("id") if isinstance(result, dict) and result.get("type") == kind[:-1] and type(result.get("id")) is int and result["id"] > 0 else None
                    if catalog_cache is not None:
                        catalog_cache.set(kind, source, external_id, value)
                cache[key] = value
            if cache[key] is None:
                failed = True
            elif cache[key] != "missing":
                resolved.add(cache[key])
        return next(iter(resolved)) if not failed and len(resolved) == 1 else None

    skipped = {"tracking": 0, "library_movies": 0, "library_episodes": 0}
    for kind in ("movies", "shows"):
        protected = {row["id"] for row in tracking[kind]}
        selected = []
        for row in plan.tracking[kind]:
            canonical = resolve(row, kind)
            if canonical is None or canonical in protected:
                skipped["tracking"] += 1
                continue
            protected.add(canonical)
            selected.append({"id": canonical, "status": row["status"]})
        plan.tracking[kind] = selected
        plan.counts["tracking_" + kind] = len(selected)

    protected = set()
    for row in owned_movies:
        media = row.get("movie", row)
        if not isinstance(media, dict) or type(media.get("id")) is not int or media["id"] <= 0:
            raise WeTrakrError("Library response lacks valid movie identity")
        protected.add(media["id"])
    selected = []
    for row in plan.library["movies"]:
        canonical = resolve(row, "movies")
        if canonical is None or canonical in protected:
            skipped["library_movies"] += 1
            continue
        protected.add(canonical)
        selected.append({**row, "id": canonical})
    plan.library["movies"] = selected
    plan.counts["library_movies"] = len(selected)

    # A canonical parent and exact episode numbers are required for safe deduplication.
    owned = set()
    copy_keys = {}
    if plan.library["shows"]:
        for row in all_episodes:
            episode = row.get("episode", row)
            show = row.get("show") or (episode.get("show") if isinstance(episode, dict) else None)
            if not isinstance(episode, dict) or not isinstance(show, dict) or type(show.get("id")) is not int or show["id"] <= 0:
                raise WeTrakrError("Library episode response lacks valid show identity")
            library = row.get("library") or episode.get("library") or {}
            if not isinstance(library, dict):
                raise WeTrakrError("Invalid Library episode response")
            if library.get("copy_key"):
                copy_keys.setdefault(library["copy_key"], []).append((show["id"], library.get("ownership")))
        for row in owned_episodes:
            episode = row.get("episode", row)
            show = row.get("show") or (episode.get("show") if isinstance(episode, dict) else None)
            if not isinstance(episode, dict) or not isinstance(show, dict) or type(show.get("id")) is not int or show["id"] <= 0 or type(episode.get("season_number")) is not int or type(episode.get("number")) is not int:
                raise WeTrakrError("Library episode response lacks valid episode identity")
            owned.add((show["id"], episode["season_number"], episode["number"]))
    episode_catalog = {}

    def show_episodes(canonical):
        if canonical in episode_catalog:
            return episode_catalog[canonical]
        if catalog_cache is not None:
            hit, cached = catalog_cache.get_show_episodes(canonical)
            if hit:
                if cache_stats is not None:
                    cache_stats["hits"] += 1
                episode_catalog[canonical] = cached
                return cached
        if cache_stats is not None:
            cache_stats["misses"] += 1
        try:
            detail = client.get(f"/shows/{canonical}", {"append": "seasons,episodes"})
        except WeTrakrError as exc:
            if exc.status == 404:
                episode_catalog[canonical] = None
                return None
            raise
        if not isinstance(detail, dict) or not isinstance(detail.get("seasons"), list):
            episode_catalog[canonical] = None
            return None
        valid = set()
        for season in detail["seasons"]:
            if not isinstance(season, dict) or type(season.get("number")) is not int:
                continue
            eps = season.get("episodes")
            if not isinstance(eps, list):
                continue
            for ep in eps:
                if isinstance(ep, dict) and type(ep.get("number")) is int:
                    valid.add((season["number"], ep["number"]))
        if catalog_cache is not None:
            catalog_cache.set_show_episodes(canonical, valid)
        episode_catalog[canonical] = valid
        return valid

    selected_shows = []
    for row in plan.library["shows"]:
        canonical = resolve(row, "shows")
        count = sum(len(season["episodes"]) for season in row["seasons"])
        existing_key = copy_keys.get(row.get("copy_key"), [])
        managed_owned = (
            bool(existing_key)
            and str(row.get("copy_key", "")).startswith("arr2wetrakr:")
            and all(parent == canonical and ownership == "owned" for parent, ownership in existing_key)
        )
        if canonical is None or (existing_key and not managed_owned):
            skipped["library_episodes"] += count
            continue
        valid_eps = show_episodes(canonical)
        seasons = []
        for season in row["seasons"]:
            remaining = []
            for episode in season["episodes"]:
                identity = (canonical, season["number"], episode["number"])
                if identity in owned or (valid_eps is not None and (season["number"], episode["number"]) not in valid_eps):
                    skipped["library_episodes"] += 1
                else:
                    remaining.append(episode)
                    owned.add(identity)
            if remaining:
                seasons.append({**season, "episodes": remaining})
        if seasons:
            if managed_owned:
                selected_shows.append({"id": canonical, "copy_key": row["copy_key"], "seasons": seasons})
            else:
                selected_shows.append({**row, "id": canonical, "seasons": seasons})
    plan.library["shows"] = selected_shows
    plan.counts["library_show_copies"] = len(selected_shows)
    plan.counts["library_episodes"] = sum(len(season["episodes"]) for row in selected_shows for season in row["seasons"])
    return skipped


def _sync(client, settings, apply=False, limit=None, recorder=None, refresh_cache=False):
    inventory = read_inventory(settings)
    existing = {kind: list(client.pages("/sync/library/" + kind, {"ownership": "all", "extended": "metadata", "limit": 100})) for kind in ("movies", "shows")}
    owned_movies = list(client.pages("/sync/library/movies", {"ownership": "owned", "extended": "metadata", "limit": 100}))
    episodes = list(client.pages("/sync/library/episodes", {"ownership": "owned", "limit": 100}))
    all_episodes = list(client.pages("/sync/library/episodes", {"ownership": "all", "limit": 100}))
    tracking = {kind: [] for kind in ("movies", "shows")}
    statuses = {
        "movies": ("planning", "watched", "dropped", "playing"),
        "shows": ("planning", "watching", "waiting", "watched", "dropped", "hold"),
    }
    for kind, values in statuses.items():
        for status in values:
            for row in client.pages(f"/sync/tracking/{status}/{kind}", {"compact": "true", "limit": 1000}):
                media = row.get(kind[:-1], row)
                if not isinstance(media, dict) or media.get("type", row.get("type")) != kind[:-1] or type(media.get("id")) is not int or media["id"] <= 0:
                    raise WeTrakrError("Tracking response lacks valid title identity")
                tracking[kind].append(media)
    plan = plan_sync(inventory, owned_movies, episodes, tracking["movies"], tracking["shows"], digital_source=settings.digital_source, library_all_movies=existing["movies"], library_all_episodes=all_episodes)
    token_path = getattr(settings, "token_path", None)
    catalog_cache = CatalogCache(token_path, refresh=refresh_cache) if token_path else None
    cache_stats = {"hits": 0, "misses": 0}
    try:
        skipped = _canonical_filter(client, plan, tracking, owned_movies, episodes, all_episodes, catalog_cache=catalog_cache, cache_stats=cache_stats)
    finally:
        if catalog_cache is not None:
            catalog_cache.save()
    summary = {"mode": "apply" if apply else "dry-run", "planned": plan.counts, "notes": len(plan.notes), "requests": 0, "partial_failure": False, "skipped": skipped, "cache": cache_stats}
    new_titles = _new_titles(plan, existing)
    usage = client.get("/account/plan-usage") if any(plan.library.values()) or any(plan.tracking.values()) else {}
    features = usage.get("features", []) if isinstance(usage, dict) else []
    quotas = [f for f in features if isinstance(f, dict) and f.get("key") == "library_titles"]
    summary["quota"] = {"new_titles": new_titles}
    if len(quotas) == 1:
        summary["quota"].update({k: quotas[0].get(k) for k in ("used", "limit") if type(quotas[0].get(k)) is int})
    if not apply:
        return summary
    library_items = list(_items(plan.library))
    tracking_items = list(_items(plan.tracking))
    # A pilot alternates among the four behaviors before taking a second item.
    if limit is not None:
        groups = [
            [("library", kind, row) for kind, row in library_items if kind == "movies"],
            [("library", kind, row) for kind, row in library_items if kind == "shows"],
            [("tracking", kind, row) for kind, row in tracking_items if kind == "movies"],
            [("tracking", kind, row) for kind, row in tracking_items if kind == "shows"],
        ]
        combined = []
        while any(groups) and len(combined) < limit:
            for group in groups:
                if group and len(combined) < limit:
                    combined.append(group.pop(0))
    else:
        combined = [("library", kind, row) for kind, row in library_items]
        combined += [("tracking", kind, row) for kind, row in tracking_items]
    selected = {"movies": [], "shows": []}
    for target, kind, row in combined:
        if target == "library":
            selected[kind].append(row)
    selected_plan = type("SelectedPlan", (), {"library": selected})()
    new_titles = _new_titles(selected_plan, existing)
    if new_titles:
        _quota(usage, new_titles)
    # Bound both title count and serialized bytes. Pilot writes remain individual.
    batches = []
    for target, kind, row in combined:
        if target == "library" and "id" in row:
            row = {key: value for key, value in row.items() if key != "ids"}
        cost = 1 + sum(1 + len(season["episodes"]) for season in row.get("seasons", []))
        if cost > 200:
            raise WeTrakrError("Planned item exceeds batch limit")
        duplicate_key = bool(batches and target == "library" and kind == "shows" and row.get("copy_key") and any(item.get("copy_key") == row["copy_key"] for item in batches[-1][1]["shows"]))
        if recorder is not None or limit is not None or not batches or batches[-1][0] != target or duplicate_key:
            batches.append((target, {"movies": [], "shows": []}, 0))
        batch_target, payload, size = batches[-1]
        payload[kind].append(row)
        if size + cost > 200 or len(json.dumps(payload).encode()) > 200_000:
            payload[kind].pop()
            if not payload["movies"] and not payload["shows"]:
                raise WeTrakrError("Planned item exceeds batch limit")
            payload = {"movies": [], "shows": [], kind: [row]}
            if len(json.dumps(payload).encode()) > 200_000:
                raise WeTrakrError("Planned item exceeds batch limit")
            batches.append((target, payload, cost))
        else:
            batches[-1] = (batch_target, payload, size + cost)
    if recorder is not None and batches:
        summary["run_id"] = recorder.run_id
        print(f"Sync run ID: {recorder.run_id}", file=sys.stderr, flush=True)
    for target, payload, _ in batches:
        payload = {key: value for key, value in payload.items() if value}
        if target == "tracking":
            payload["allow_rewatch"] = False
        entries = recorder.before(target, payload) if recorder else None
        response = client.post("/sync/" + target, payload)
        summary["requests"] += 1
        failed = _failures(response)
        if recorder:
            verified = recorder.after(entries, response, not failed)
            if not verified:
                failed = True
                summary["journal_incomplete"] = True
        if failed:
            summary["partial_failure"] = True
            break
    if recorder:
        recorder.finish(not summary["partial_failure"])
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync Sonarr and Radarr to WeTrakr.")
    parser.add_argument("--version", action="version", version=version("arr2wetrakr"))
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("check-config", help="Validate configuration without connecting.")
    subparsers.add_parser("login", help="Authorize this device with WeTrakr.")
    sync = subparsers.add_parser("sync", help="Preview or apply the synchronization.")
    sync.add_argument("--apply", action="store_true", help="Write the planned changes.")
    sync.add_argument("--limit", type=int, help="Maximum number of write requests for a pilot run.")
    sync.add_argument("--json", action="store_true", help="Print a machine-readable summary.")
    sync.add_argument("--refresh-cache", action="store_true", help="Ignore cached catalog ID mappings and refresh them.")
    undo_parser = subparsers.add_parser("undo", help="Preview or undo a recorded sync run.")
    undo_parser.add_argument("run_id")
    undo_parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if args.command == "sync" and args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    try:
        settings = Settings()
        if args.command == "check-config":
            print("Configuration is valid.")
            return 0
        with _lock(settings.token_path), WeTrakr(settings, settings.token_path) as client:
            if args.command == "login":
                client.login(lambda url, code: print(f"Open {url} and enter code {code}", flush=True))
                print("Login complete.")
                return 0
            if args.command == "undo":
                result = undo(client, settings.token_path, args.run_id, args.apply)
                print(json.dumps(result, sort_keys=True))
                return 0
            recorder = Recorder(client, settings.token_path) if args.apply else None
            result = _sync(client, settings, args.apply, args.limit, recorder, refresh_cache=args.refresh_cache)
        if args.json:
            print(json.dumps(result, sort_keys=True))
        else:
            print(f"{result['mode']}: {json.dumps(result['planned'], sort_keys=True)}; requests={result['requests']}; partial_failure={result['partial_failure']}; notes={result['notes']}; quota={json.dumps(result['quota'], sort_keys=True)}; skipped={json.dumps(result['skipped'], sort_keys=True)}; cache={json.dumps(result['cache'], sort_keys=True)}; journal_incomplete={result.get('journal_incomplete', False)}")
        return int(result["partial_failure"])
    except ValidationError:
        parser.exit(1, "Invalid configuration. Check required settings.\n")
    except (InventoryError, WeTrakrError) as exc:
        print(f"{exc}. A write may have partially succeeded; run a new dry-run before retrying.", file=sys.stderr)
        return 1
    except OSError:
        print("Local storage error. A write may have partially succeeded; run a new dry-run before retrying.", file=sys.stderr)
        return 1
