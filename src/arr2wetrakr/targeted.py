"""Targeted single-item synchronization for webhooks and incremental updates."""

import json
from typing import Any

from arr2wetrakr.cli import _failures, _quota
from arr2wetrakr.planner import _ids, _key, _metadata
from arr2wetrakr.wetrakr import WeTrakrError


def _resolve_canonical(client, kind: str, ids: dict[str, Any], catalog_cache=None) -> int | None:
    resolved = set()
    failed = False
    for source, raw_id in ids.items():
        external_id = str(raw_id).lower()
        valid = (
            source in ("tmdb", "tvdb") and external_id.isdigit() and int(external_id) > 0
        ) or (source == "imdb" and external_id.startswith("tt") and external_id[2:].isdigit())
        if not valid:
            failed = True
            continue
        if catalog_cache is not None and (cached := catalog_cache.get(kind, source, external_id))[0]:
            value = cached[1]
        else:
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
                value = (
                    result.get("id")
                    if isinstance(result, dict)
                    and result.get("type") == kind[:-1]
                    and type(result.get("id")) is int
                    and result["id"] > 0
                    else None
                )
            if catalog_cache is not None:
                catalog_cache.set(kind, source, external_id, value)
        if value is None:
            failed = True
        elif value != "missing":
            resolved.add(value)
    return next(iter(resolved)) if not failed and len(resolved) == 1 else None


def _show_valid_episodes(client, canonical_id: int, catalog_cache=None) -> set[tuple[int, int]] | None:
    if catalog_cache is not None:
        hit, cached = catalog_cache.get_show_episodes(canonical_id)
        if hit:
            return cached
    try:
        detail = client.get(f"/shows/{canonical_id}", {"append": "seasons,episodes"})
    except WeTrakrError as exc:
        if exc.status == 404:
            return None
        raise
    if not isinstance(detail, dict) or not isinstance(detail.get("seasons"), list):
        return None
    valid: set[tuple[int, int]] = set()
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
        catalog_cache.set_show_episodes(canonical_id, valid)
    return valid


def _execute_writes(client, batches: list[tuple[str, dict[str, Any]]], recorder=None) -> dict[str, Any]:
    summary: dict[str, Any] = {"requests": 0, "partial_failure": False}
    if recorder is not None and batches:
        summary["run_id"] = recorder.run_id
    for target, payload in batches:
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
    if recorder and batches:
        recorder.finish(not summary["partial_failure"])
    return summary


def sync_movie(
    client,
    settings,
    movie: dict[str, Any],
    *,
    movie_file: dict[str, Any] | None = None,
    apply: bool = False,
    recorder=None,
    catalog_cache=None,
) -> dict[str, Any]:
    """Synchronize a single Radarr movie without scanning the full library."""
    ids = _ids(movie)
    if not ids:
        return {"mode": "apply" if apply else "dry-run", "planned": {}, "skipped": {"missing_or_ambiguous_id": 1}, "requests": 0, "partial_failure": False}
    canonical = _resolve_canonical(client, "movies", ids, catalog_cache=catalog_cache)
    if canonical is None:
        return {"mode": "apply" if apply else "dry-run", "planned": {}, "skipped": {"not_in_catalog": 1}, "requests": 0, "partial_failure": False}

    try:
        lib_row = client.get(f"/sync/library/movies/{canonical}")
    except WeTrakrError as exc:
        if exc.status != 404:
            raise
        copies = []
    else:
        copies = (lib_row.get("library") or {}).get("copies") or [] if isinstance(lib_row, dict) else []

    file = movie_file if movie_file is not None else (movie.get("movieFile") if isinstance(movie.get("movieFile"), dict) else None)
    has_file = file is not None or movie.get("hasFile") is True
    if has_file:
        if any(c.get("ownership") == "owned" for c in copies if isinstance(c, dict)):
            return {"mode": "apply" if apply else "dry-run", "planned": {}, "skipped": {"already_owned": 1}, "requests": 0, "partial_failure": False}
        key = _key("movie", ids)
        if any(c.get("copy_key") == key for c in copies if isinstance(c, dict)):
            return {"mode": "apply" if apply else "dry-run", "planned": {}, "skipped": {"copy_key_conflict": 1}, "requests": 0, "partial_failure": False}
        row: dict[str, Any] = {
            "id": canonical,
            "copy_key": key,
            "new_copy": True,
            "ownership": "owned",
            "collected_at": "unknown",
            "metadata": _metadata(file or {}),
        }
        if getattr(settings, "digital_source", None):
            row["digital_source"] = settings.digital_source
        if not apply:
            return {"mode": "dry-run", "planned": {"library_movies": 1}, "skipped": {}, "requests": 0, "partial_failure": False}
        if not copies:
            _quota(client.get("/account/plan-usage"), 1)
        result = _execute_writes(client, [("library", {"movies": [row]})], recorder=recorder)
        return {"mode": "apply", "planned": {"library_movies": 1}, "skipped": {}, **result}

    if movie.get("monitored") is True:
        try:
            detail = client.get(f"/movies/{canonical}", {"extended": "interactions"})
        except WeTrakrError as exc:
            if exc.status == 404:
                return {"mode": "apply" if apply else "dry-run", "planned": {}, "skipped": {"not_in_catalog": 1}, "requests": 0, "partial_failure": False}
            raise
        last = (((detail.get("interactions") or {}).get("user") or {}).get("tracking") or {}).get("last") if isinstance(detail, dict) else None
        if isinstance(last, dict) and last.get("status"):
            return {"mode": "apply" if apply else "dry-run", "planned": {}, "skipped": {"already_tracked": 1}, "requests": 0, "partial_failure": False}
        if not apply:
            return {"mode": "dry-run", "planned": {"tracking_movies": 1}, "skipped": {}, "requests": 0, "partial_failure": False}
        result = _execute_writes(client, [("tracking", {"movies": [{"id": canonical, "status": "planning"}]})], recorder=recorder)
        return {"mode": "apply", "planned": {"tracking_movies": 1}, "skipped": {}, **result}

    return {"mode": "apply" if apply else "dry-run", "planned": {}, "skipped": {}, "requests": 0, "partial_failure": False}


def sync_show_episodes(
    client,
    settings,
    show: dict[str, Any],
    episodes: list[dict[str, Any]],
    *,
    episode_files: list[dict[str, Any]] | None = None,
    apply: bool = False,
    recorder=None,
    catalog_cache=None,
) -> dict[str, Any]:
    """Synchronize specific Sonarr show episodes without scanning the full library."""
    ids = _ids(show)
    if not ids:
        return {"mode": "apply" if apply else "dry-run", "planned": {}, "skipped": {"missing_or_ambiguous_id": 1}, "requests": 0, "partial_failure": False}
    canonical = _resolve_canonical(client, "shows", ids, catalog_cache=catalog_cache)
    if canonical is None:
        return {"mode": "apply" if apply else "dry-run", "planned": {}, "skipped": {"not_in_catalog": 1}, "requests": 0, "partial_failure": False}

    existing_rows = list(client.pages("/sync/library/episodes", {"ownership": "all", "show_id": canonical, "limit": 100}))
    owned: set[tuple[int, int]] = set()
    copy_keys: dict[str, set[Any]] = {}
    for row in existing_rows:
        ep = row.get("episode", row)
        lib = row.get("library") or (ep.get("library") if isinstance(ep, dict) else None) or {}
        if lib.get("copy_key"):
            copy_keys.setdefault(lib["copy_key"], set()).add(lib.get("ownership"))
        if lib.get("ownership") == "owned" and isinstance(ep, dict):
            s_num, e_num = ep.get("season_number"), ep.get("number")
            if type(s_num) is int and type(e_num) is int:
                owned.add((s_num, e_num))

    valid_eps = _show_valid_episodes(client, canonical, catalog_cache=catalog_cache)
    files_by_id = {f["id"]: f for f in (episode_files or []) if isinstance(f, dict) and f.get("id") is not None}
    fallback_file = episode_files[0] if episode_files and len(episode_files) == 1 else None

    skipped: dict[str, int] = {}
    groups: dict[str, list[tuple[int, int]]] = {}
    for episode in episodes:
        season, number = episode.get("seasonNumber"), episode.get("episodeNumber")
        if type(season) is not int or type(number) is not int:
            continue
        file = files_by_id.get(episode.get("episodeFileId")) or (fallback_file if episode.get("hasFile", True) else None)
        if file is None:
            continue
        if (season, number) in owned:
            skipped["already_owned"] = skipped.get("already_owned", 0) + 1
            continue
        if valid_eps is not None and (season, number) not in valid_eps:
            skipped["missing_in_catalog"] = skipped.get("missing_in_catalog", 0) + 1
            continue
        owned.add((season, number))
        sig = json.dumps(_metadata(file), sort_keys=True)
        groups.setdefault(sig, []).append((season, number))

    batches: list[tuple[str, dict[str, Any]]] = []
    planned_copies = 0
    planned_episodes = 0
    for sig, numbers in sorted(groups.items()):
        metadata = json.loads(sig)
        key = _key("show", ids, metadata)
        if key in copy_keys and copy_keys[key] != {"owned"}:
            skipped["copy_key_conflict"] = skipped.get("copy_key_conflict", 0) + len(numbers)
            continue
        planned_copies += 1
        planned_episodes += len(numbers)
        base: dict[str, Any]
        if key in copy_keys:
            base = {"id": canonical, "copy_key": key}
        else:
            base = {
                "id": canonical,
                "copy_key": key,
                "new_copy": True,
                "ownership": "owned",
                "collected_at": "unknown",
                "metadata": metadata,
            }
            if getattr(settings, "digital_source", None):
                base["digital_source"] = settings.digital_source
        sorted_eps = sorted(numbers)
        for start in range(0, len(sorted_eps), 100):
            chunk = sorted_eps[start:start + 100]
            seasons_payload: list[dict[str, Any]] = []
            for s_num, e_num in chunk:
                if not seasons_payload or seasons_payload[-1]["number"] != s_num:
                    seasons_payload.append({"number": s_num, "episodes": []})
                seasons_payload[-1]["episodes"].append({"number": e_num})
            batches.append(("library", {"shows": [{**base, "seasons": seasons_payload}]}))

    planned = {"library_show_copies": planned_copies, "library_episodes": planned_episodes} if planned_episodes else {}
    if not apply or not batches:
        return {"mode": "apply" if apply else "dry-run", "planned": planned, "skipped": skipped, "requests": 0, "partial_failure": False}
    if not existing_rows:
        _quota(client.get("/account/plan-usage"), 1)
    result = _execute_writes(client, batches, recorder=recorder)
    return {"mode": "apply", "planned": planned, "skipped": skipped, **result}
