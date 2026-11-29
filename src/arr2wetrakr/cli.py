"""Conservative command-line synchronization."""

import argparse
import fcntl
import json
import os
import signal
import sys
import threading
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path

from pydantic import ValidationError

from arr2wetrakr.arr import InventoryError, check_arr_health, read_inventory
from arr2wetrakr.cache import CatalogCache
from arr2wetrakr.config import Settings
from arr2wetrakr.journal import Recorder, list_runs, undo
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


def _progress_item_name(kind, row, planned_names):
    ids = tuple(sorted(_ids(row).items()))
    return planned_names.get((kind, ids)) or f"{kind} transfer"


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


def _canonical_filter(client, plan, tracking, owned_movies, owned_episodes, all_episodes, catalog_cache=None, cache_stats=None, on_progress=None):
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

    details = getattr(plan, "details", None)
    if not isinstance(details, dict):
        details = {"planned": [], "skipped": [], "skip_reasons": {}}
    skip_reasons = dict(details.get("skip_reasons") or {})
    skipped_items = list(details.get("skipped") or [])
    planned_items = list(details.get("planned") or [])
    planned_lookup = {}
    for entry in planned_items:
        key = (entry.get("target"), entry.get("kind"), entry.get("copy_key") or tuple(sorted((entry.get("ids") or {}).items())))
        planned_lookup[key] = entry

    def record_canonical_skip(reason, *, kind, ids=None, count=1, season=None, episode=None, title=None, year=None, poster_url=None):
        skip_reasons[reason] = skip_reasons.get(reason, 0) + count
        item = {"reason": reason, "kind": kind}
        if title:
            item["title"] = title
        if year is not None:
            item["year"] = year
        if ids:
            item["ids"] = ids
        if season is not None:
            item["season"] = season
        if episode is not None:
            item["episode"] = episode
        if count > 1:
            item["count"] = count
        if poster_url:
            item["poster_url"] = poster_url
        skipped_items.append(item)

    def find_meta(target, kind, row):
        lookup_key = (target, kind[:-1], row.get("copy_key") or tuple(sorted(_ids(row).items())))
        entry = planned_lookup.get(lookup_key)
        if not entry:
            return (None, None, None)
        return (entry.get("title"), entry.get("year"), entry.get("poster_url"))

    surviving_planned = []
    skipped = {"tracking": 0, "library_movies": 0, "library_episodes": 0}
    for kind in ("movies", "shows"):
        protected = {row["id"] for row in tracking[kind]}
        selected = []
        for row in plan.tracking[kind]:
            if on_progress:
                title, year, _ = find_meta("tracking", kind, row)
                on_progress("checking", f"{title} ({year})" if title and year else title or f"Unknown {kind[:-1]}")
            canonical = resolve(row, kind)
            if canonical is None or canonical in protected:
                skipped["tracking"] += 1
                reason = "not_in_catalog" if canonical is None else "already_tracked"
                title, year, poster_url = find_meta("tracking", kind, row)
                record_canonical_skip(reason, kind=f"tracking_{kind[:-1]}", ids=_ids(row), title=title, year=year, poster_url=poster_url)
                continue
            protected.add(canonical)
            selected.append({"id": canonical, "status": row["status"]})
            lookup_key = ("tracking", kind[:-1], tuple(sorted(_ids(row).items())))
            if lookup_key in planned_lookup:
                surviving_planned.append(planned_lookup[lookup_key])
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
        if on_progress:
            title, year, _ = find_meta("library", "movies", row)
            on_progress("checking", f"{title} ({year})" if title and year else title or "Unknown movie")
        canonical = resolve(row, "movies")
        if canonical is None or canonical in protected:
            skipped["library_movies"] += 1
            reason = "not_in_catalog" if canonical is None else "already_owned"
            title, year, poster_url = find_meta("library", "movies", row)
            record_canonical_skip(reason, kind="movie", ids=_ids(row), title=title, year=year, poster_url=poster_url)
            continue
        protected.add(canonical)
        selected.append({**row, "id": canonical})
        lookup_key = ("library", "movie", row.get("copy_key") or tuple(sorted(_ids(row).items())))
        if lookup_key in planned_lookup:
            surviving_planned.append(planned_lookup[lookup_key])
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
        if on_progress:
            title, year, _ = find_meta("library", "shows", row)
            on_progress("checking", f"{title} ({year})" if title and year else title or "Unknown series")
        canonical = resolve(row, "shows")
        count = sum(len(season["episodes"]) for season in row["seasons"])
        title, year, poster_url = find_meta("library", "shows", row)
        existing_key = copy_keys.get(row.get("copy_key"), [])
        managed_owned = (
            bool(existing_key)
            and str(row.get("copy_key", "")).startswith("arr2wetrakr:")
            and all(parent == canonical and ownership == "owned" for parent, ownership in existing_key)
        )
        if canonical is None or (existing_key and not managed_owned):
            skipped["library_episodes"] += count
            reason = "not_in_catalog" if canonical is None else "unmanaged_copy_key"
            record_canonical_skip(reason, kind="show", ids=_ids(row), count=count, title=title, year=year, poster_url=poster_url)
            continue
        valid_eps = show_episodes(canonical)
        seasons = []
        for season in row["seasons"]:
            remaining = []
            for episode in season["episodes"]:
                identity = (canonical, season["number"], episode["number"])
                if identity in owned:
                    skipped["library_episodes"] += 1
                    record_canonical_skip("already_owned", kind="episode", ids=_ids(row), season=season["number"], episode=episode["number"], title=title, year=year, poster_url=poster_url)
                elif valid_eps is not None and (season["number"], episode["number"]) not in valid_eps:
                    skipped["library_episodes"] += 1
                    record_canonical_skip("missing_in_catalog", kind="episode", ids=_ids(row), season=season["number"], episode=episode["number"], title=title, year=year, poster_url=poster_url)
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
            lookup_key = ("library", "show", row.get("copy_key") or tuple(sorted(_ids(row).items())))
            if lookup_key in planned_lookup:
                updated_entry = dict(planned_lookup[lookup_key])
                updated_entry["episodes"] = sum(len(s["episodes"]) for s in seasons)
                surviving_planned.append(updated_entry)
    plan.library["shows"] = selected_shows
    plan.counts["library_show_copies"] = len(selected_shows)
    plan.counts["library_episodes"] = sum(len(season["episodes"]) for row in selected_shows for season in row["seasons"])
    plan.details = {
        "planned": surviving_planned,
        "skipped": skipped_items,
        "skip_reasons": skip_reasons,
    }
    return skipped


def _sync(client, settings, apply=False, limit=None, recorder=None, refresh_cache=False, verbose=False, on_progress=None):
    inventory = read_inventory(settings, on_progress=on_progress) if on_progress else read_inventory(settings)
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
    plan_args = {"digital_source": settings.digital_source, "library_all_movies": existing["movies"], "library_all_episodes": all_episodes}
    if on_progress:
        plan_args["on_progress"] = on_progress
    plan = plan_sync(inventory, owned_movies, episodes, tracking["movies"], tracking["shows"], **plan_args)
    token_path = getattr(settings, "token_path", None)
    catalog_cache = CatalogCache(token_path, refresh=refresh_cache) if token_path else None
    cache_stats = {"hits": 0, "misses": 0}
    try:
        skipped = _canonical_filter(client, plan, tracking, owned_movies, episodes, all_episodes, catalog_cache=catalog_cache, cache_stats=cache_stats, on_progress=on_progress)
    finally:
        if catalog_cache is not None:
            catalog_cache.save()
    details = getattr(plan, "details", None) or {"planned": [], "skipped": [], "skip_reasons": {}}
    summary = {
        "mode": "apply" if apply else "dry-run",
        "planned": plan.counts,
        "notes": len(plan.notes),
        "requests": 0,
        "partial_failure": False,
        "skipped": skipped,
        "skip_reasons": details.get("skip_reasons", {}),
        "cache": cache_stats,
    }
    if verbose:
        summary["details"] = {
            "planned": details.get("planned", []),
            "skipped": details.get("skipped", []),
        }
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
    planned_names = {
        (entry.get("kind"), tuple(sorted((key, str(value).lower()) for key, value in (entry.get("ids") or {}).items()))):
            (f"{entry['title']} ({entry['year']})" if entry.get("title") and entry.get("year") else entry.get("title"))
        for entry in details.get("planned", [])
    }
    for target, payload, _ in batches:
        if on_progress:
            kind = "movie" if payload.get("movies") else "show"
            rows = payload.get("movies") or payload.get("shows") or []
            names = [_progress_item_name(kind, row, planned_names) for row in rows]
            on_progress("transferring", ", ".join(names))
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


def _format_kv(mapping):
    if not mapping:
        return "none"
    return ", ".join(f"{k}={mapping[k]}" for k in sorted(mapping))


def _format_item_label(item):
    title = item.get("title") or "Unknown"
    year = item.get("year")
    label = f"{title} ({year})" if year else str(title)
    if "season" in item and "episode" in item:
        label += f" S{item['season']:02d}E{item['episode']:02d}"
    elif "episodes" in item:
        label += f" ({item['episodes']} ep)"
    elif item.get("count", 1) > 1:
        label += f" ({item['count']} items)"
    ids = item.get("ids") or {}
    if ids:
        id_str = ", ".join(f"{k}:{ids[k]}" for k in sorted(ids))
        label += f" [{id_str}]"
    return label


def _print_sync_summary(result, *, verbose=False):
    lines = [
        f"Mode: {result['mode']}",
        f"Planned: {_format_kv(result['planned'])}",
    ]
    skip_line = f"Skipped: {_format_kv(result['skipped'])}"
    if result.get("skip_reasons"):
        skip_line += f" ({_format_kv(result['skip_reasons'])})"
    lines.append(skip_line)
    quota = result.get("quota") or {}
    quota_str = f"new_titles={quota.get('new_titles', 0)}"
    if "used" in quota and "limit" in quota:
        quota_str += f" (used={quota['used']}/{quota['limit']})"
    lines.append(f"Quota: {quota_str}")
    lines.append(f"Cache: {_format_kv(result.get('cache') or {})}")
    if result.get("requests") or result.get("partial_failure") or result.get("journal_incomplete"):
        lines.append(
            f"Requests: {result['requests']} | partial_failure={result['partial_failure']} | journal_incomplete={result.get('journal_incomplete', False)}"
        )
    if result.get("run_id"):
        lines.append(f"Run ID: {result['run_id']}")
    if verbose and "details" in result:
        planned = result["details"].get("planned") or []
        skipped = result["details"].get("skipped") or []
        lines.append(f"Planned items ({len(planned)}):")
        for item in planned:
            lines.append(f"  + [{item.get('target')}/{item.get('kind')}] {_format_item_label(item)}")
        lines.append(f"Skipped items ({len(skipped)}):")
        for item in skipped:
            lines.append(f"  - [{item.get('reason')}] {_format_item_label(item)}")
    print("\n".join(lines))


def _collect_local_status(settings):
    arr_health = check_arr_health(settings)
    cache_stats = CatalogCache(settings.token_path).stats()
    runs = list_runs(settings.token_path)
    return {
        "arr": arr_health,
        "cache": cache_stats,
        "latest_run": runs[0] if runs else None,
    }


def _unavailable_wetrakr_status(connected, exc=None):
    return {
        "logged_in": connected,
        "connected": connected,
        "rate_limited": exc is not None and exc.status == 429,
        "ok": False,
        "account": None,
        "quota": None,
        "error": str(exc) if exc is not None else "Not logged in",
    }


def _collect_wetrakr_status(client, account):
    usage = client.get("/account/plan-usage")
    features = usage.get("features", []) if isinstance(usage, dict) else []
    quotas = [f for f in features if isinstance(f, dict) and f.get("key") == "library_titles"]
    quota_info = None
    if len(quotas) == 1:
        quota_info = {
            k: quotas[0].get(k)
            for k in ("used", "limit")
            if type(quotas[0].get(k)) is int
        }
    info = account.get("info") if isinstance(account, dict) and isinstance(account.get("info"), dict) else {}
    images = account.get("images") if isinstance(account, dict) and isinstance(account.get("images"), dict) else {}
    avatar = images.get("avatar") if isinstance(images.get("avatar"), str) else None
    avatar_url = None
    if avatar:
        if avatar.startswith(("https://", "http://")):
            avatar_url = avatar
        elif "/" not in avatar and "\\" not in avatar and ".." not in avatar:
            avatar_url = f"https://api.wetrakr.com/uploads/avatars/{avatar}"
    return {
        "logged_in": True,
        "connected": True,
        "rate_limited": False,
        "ok": True,
        "account": {
            "id": account.get("id") if isinstance(account, dict) else None,
            "username": info.get("username") or (account.get("username") if isinstance(account, dict) else None),
            "display_name": info.get("display_name"),
            "plan": account.get("plan") if isinstance(account, dict) else None,
            "avatar_url": avatar_url,
        },
        "quota": quota_info,
        "error": None,
    }


def _collect_status(client, settings):
    data = _collect_local_status(settings)
    connected = bool(client.token)
    try:
        if connected:
            account = client.get("/account/settings")
            data["wetrakr"] = _collect_wetrakr_status(client, account)
        else:
            data["wetrakr"] = _unavailable_wetrakr_status(connected)
    except WeTrakrError as exc:
        data["wetrakr"] = _unavailable_wetrakr_status(connected, exc)
    return data


def _print_status(status):
    for name in ("radarr", "sonarr"):
        svc = status["arr"][name]
        if not svc["configured"]:
            print(f"{name.capitalize()}: not configured")
        elif svc["ok"]:
            ver = f" v{svc['version']}" if svc.get("version") else ""
            print(f"{name.capitalize()}: ok{ver}")
        else:
            print(f"{name.capitalize()}: error ({svc.get('error')})")
    wt = status["wetrakr"]
    if not wt["logged_in"]:
        print("WeTrakr: not logged in")
    elif wt["ok"]:
        acct = wt.get("account") or {}
        who = acct.get("username") or acct.get("id") or "connected"
        quota = wt.get("quota") or {}
        qstr = f" | library_titles={quota['used']}/{quota['limit']}" if "used" in quota and "limit" in quota else ""
        print(f"WeTrakr: ok ({who}){qstr}")
    else:
        print(f"WeTrakr: error ({wt.get('error')})")
    print(f"Cache: {_format_kv(status['cache'])}")
    latest = status.get("latest_run")
    if latest:
        print(
            f"Latest run: {latest['run_id']} | status={latest['status']} | created={latest['created_at']} | actions={latest['total_actions']} (ready={latest['ready']}, undone={latest['undone']})"
        )
    else:
        print("Latest run: none")


def _print_runs(runs):
    if not runs:
        print("No recorded sync runs found.")
        return
    for run in runs:
        print(
            f"{run['run_id']}  {run['created_at']}  status={run['status']}  actions={run['total_actions']} (ready={run['ready']}, undone={run['undone']}, pending={run['pending']})"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync Sonarr and Radarr to WeTrakr.")
    parser.add_argument("--version", action="version", version=version("arr2wetrakr"))
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("check-config", help="Validate configuration without connecting.")
    subparsers.add_parser("login", help="Authorize this device with WeTrakr.")
    status_parser = subparsers.add_parser("status", help="Show Arr connectivity, WeTrakr auth/quota, cache, and latest run.")
    status_parser.add_argument("--json", action="store_true", help="Print machine-readable status.")
    runs_parser = subparsers.add_parser("runs", help="List recorded sync runs from the local journal.")
    runs_parser.add_argument("--json", action="store_true", help="Print machine-readable run list.")
    runs_parser.add_argument("--limit", type=int, help="Maximum number of runs to display.")
    sync = subparsers.add_parser("sync", help="Preview or apply the synchronization.")
    sync.add_argument("--apply", action="store_true", help="Write the planned changes.")
    sync.add_argument("--limit", type=int, help="Maximum number of write requests for a pilot run.")
    sync.add_argument("--json", action="store_true", help="Print a machine-readable summary.")
    sync.add_argument("--refresh-cache", action="store_true", help="Ignore cached catalog ID mappings and refresh them.")
    sync.add_argument("-v", "--verbose", action="store_true", help="Show planned and skipped items with reasons.")
    undo_parser = subparsers.add_parser("undo", help="Preview or undo a recorded sync run.")
    undo_parser.add_argument("run_id")
    undo_parser.add_argument("--apply", action="store_true")
    daemon_parser = subparsers.add_parser("daemon", help="Run periodic synchronization in the foreground.")
    daemon_parser.add_argument("--interval", type=float, help="Sync interval in hours (defaults to SYNC_INTERVAL_HOURS).")
    daemon_parser.add_argument("--dry-run", action="store_true", help="Run scheduled checks without writing changes.")
    daemon_parser.add_argument("--run-on-start", action="store_true", help="Run one sync immediately before waiting.")
    serve_parser = subparsers.add_parser("serve", help="Start the Web UI, scheduler, and webhook server.")
    serve_parser.add_argument("--host", help="Bind address (defaults to WEB_HOST / 0.0.0.0).")
    serve_parser.add_argument("--port", type=int, help="Port to listen on (defaults to WEB_PORT / 8787).")
    serve_parser.add_argument("--no-scheduler", action="store_true", help="Disable background periodic sync.")
    args = parser.parse_args()
    if args.command in ("sync", "runs") and args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    if args.command == "daemon" and args.interval is not None and args.interval <= 0:
        parser.error("--interval must be positive")
    if args.command == "serve" and args.port is not None and not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    try:
        settings = Settings(require_arr=False) if args.command == "serve" else Settings()
        if args.command == "check-config":
            print("Configuration is valid.")
            return 0
        if args.command == "serve":
            import uvicorn

            from arr2wetrakr.web import create_app

            app = create_app(settings, start_scheduler=not args.no_scheduler)
            uvicorn.run(
                app,
                host=args.host or settings.web_host,
                port=args.port or settings.web_port,
                log_level="info",
            )
            return 0
        if args.command == "daemon":
            from arr2wetrakr.scheduler import SyncScheduler

            interval_hours = args.interval if args.interval is not None else settings.sync_interval_hours
            stop_event = threading.Event()
            for sig in (signal.SIGINT, signal.SIGTERM):
                signal.signal(sig, lambda *_: stop_event.set())
            SyncScheduler(
                settings,
                interval_seconds=interval_hours * 3600.0,
                apply=not args.dry_run,
                run_on_start=args.run_on_start,
                stop_event=stop_event,
            ).run_forever()
            return 0
        if args.command == "runs":
            runs = list_runs(settings.token_path)
            if args.limit is not None:
                runs = runs[: args.limit]
            if args.json:
                print(json.dumps({"runs": runs}, sort_keys=True))
            else:
                _print_runs(runs)
            return 0
        with _lock(settings.token_path), WeTrakr(settings, settings.token_path) as client:
            if args.command == "login":
                client.login(lambda url, code: print(f"Open {url} and enter code {code}", flush=True))
                print("Login complete.")
                return 0
            if args.command == "status":
                status = _collect_status(client, settings)
                if args.json:
                    print(json.dumps(status, sort_keys=True))
                else:
                    _print_status(status)
                return 0
            if args.command == "undo":
                result = undo(client, settings.token_path, args.run_id, args.apply)
                print(json.dumps(result, sort_keys=True))
                return 0
            recorder = Recorder(client, settings.token_path) if args.apply else None
            result = _sync(client, settings, args.apply, args.limit, recorder, refresh_cache=args.refresh_cache, verbose=args.verbose)
        if args.json:
            print(json.dumps(result, sort_keys=True))
        else:
            _print_sync_summary(result, verbose=args.verbose)
        return int(result["partial_failure"])
    except ValidationError:
        parser.exit(1, "Invalid configuration. Check required settings.\n")
    except (InventoryError, WeTrakrError) as exc:
        print(f"{exc}. A write may have partially succeeded; run a new dry-run before retrying.", file=sys.stderr)
        return 1
    except OSError:
        print("Local storage error. A write may have partially succeeded; run a new dry-run before retrying.", file=sys.stderr)
        return 1
