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
from arr2wetrakr.config import Settings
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
    if any(not ids for rows in known.values() for ids in rows):
        raise WeTrakrError("Cannot safely determine library quota")
    count = 0
    for kind in ("movies", "shows"):
        for row in plan.library[kind]:
            ids = _ids(row)
            if not ids:
                raise WeTrakrError("Cannot safely determine library quota")
            matches = [old for old in known[kind] if any(old.get(k) == v for k, v in ids.items() if k in old)]
            if any(any(old[k] != ids[k] for k in old.keys() & ids.keys()) for old in matches):
                raise WeTrakrError("Cannot safely determine library quota")
            if not matches:
                count += 1
                known[kind].append(ids)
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


def _sync(client, settings, apply=False, limit=None):
    inventory = read_inventory(settings)
    existing = {kind: list(client.pages("/sync/library/" + kind, {"ownership": "all", "extended": "metadata", "limit": 100})) for kind in ("movies", "shows")}
    owned_movies = list(client.pages("/sync/library/movies", {"ownership": "owned", "extended": "metadata", "limit": 100}))
    episodes = list(client.pages("/sync/library/episodes", {"ownership": "owned", "limit": 100}))
    tracking = {kind: [] for kind in ("movies", "shows")}
    statuses = {
        "movies": ("planning", "watched", "dropped", "playing"),
        "shows": ("planning", "watching", "waiting", "watched", "dropped", "hold"),
    }
    for kind, values in statuses.items():
        for status in values:
            for row in client.pages(f"/sync/tracking/{status}/{kind}", {"compact": "true", "limit": 1000}):
                if row.get("type") != kind[:-1] or not _ids(row):
                    raise WeTrakrError("Tracking response lacks valid title identity")
                tracking[kind].append(row)
    plan = plan_sync(inventory, owned_movies, episodes, tracking["movies"], tracking["shows"], digital_source=settings.digital_source)
    summary = {"mode": "apply" if apply else "dry-run", "planned": plan.counts, "notes": len(plan.notes), "requests": 0, "partial_failure": False}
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
        cost = 1 + sum(1 + len(season["episodes"]) for season in row.get("seasons", []))
        if cost > 200:
            raise WeTrakrError("Planned item exceeds batch limit")
        duplicate_key = bool(batches and target == "library" and kind == "shows" and row.get("copy_key") and any(item.get("copy_key") == row["copy_key"] for item in batches[-1][1]["shows"]))
        if limit is not None or not batches or batches[-1][0] != target or duplicate_key:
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
    for target, payload, _ in batches:
        payload = {key: value for key, value in payload.items() if value}
        if target == "tracking":
            payload["allow_rewatch"] = False
        response = client.post("/sync/" + target, payload)
        summary["requests"] += 1
        if _failures(response):
            summary["partial_failure"] = True
            break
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
            result = _sync(client, settings, args.apply, args.limit)
        if args.json:
            print(json.dumps(result, sort_keys=True))
        else:
            print(f"{result['mode']}: {json.dumps(result['planned'], sort_keys=True)}; requests={result['requests']}; partial_failure={result['partial_failure']}; notes={result['notes']}; quota={json.dumps(result['quota'], sort_keys=True)}")
        return int(result["partial_failure"])
    except ValidationError:
        parser.exit(1, "Invalid configuration. Check required settings.\n")
    except (InventoryError, WeTrakrError) as exc:
        print(f"{exc}. A write may have partially succeeded; run a new dry-run before retrying.", file=sys.stderr)
        return 1
    except OSError:
        print("Local storage error. A write may have partially succeeded; run a new dry-run before retrying.", file=sys.stderr)
        return 1
