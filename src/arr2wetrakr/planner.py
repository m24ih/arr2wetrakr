"""Build a conservative, side-effect-free WeTrakr synchronization plan."""

import hashlib
import json
import re
from dataclasses import dataclass, field


@dataclass
class SyncPlan:
    library: dict
    tracking: dict
    counts: dict
    notes: list[str]
    details: dict = field(default_factory=lambda: {"planned": [], "skipped": [], "skip_reasons": {}})


def _ids(row):
    if not row.get("ids"):
        row = row.get("movie") or row.get("show") or row
    ids = dict(row.get("ids") or {})
    for source, dest in (("tmdbId", "tmdb"), ("tvdbId", "tvdb"), ("imdbId", "imdb")):
        if row.get(source):
            ids[dest] = row[source]
    return {
        k: (int(v) if k != "imdb" and str(v).isdigit() else str(v).lower())
        for k, v in ids.items()
        if k in {"tmdb", "tvdb", "imdb"} and v and str(v) != "0"
    }


def _matches(ids, row):
    other = _ids(row)
    shared = ids.keys() & other.keys()
    return bool(shared) and all(ids[k] == other[k] for k in shared)


def _conflicts(ids, row):
    other = _ids(row)
    shared = ids.keys() & other.keys()
    return (
        bool(shared)
        and any(ids[k] == other[k] for k in shared)
        and any(ids[k] != other[k] for k in shared)
    )


def _metadata(file):
    media = file.get("mediaInfo") or {}
    result = {"media_type": "digital"}
    resolution = str(
        media.get("resolution") or media.get("videoResolution") or ""
    ).lower()
    scan = str(media.get("scanType") or "").lower()
    dimensions = re.fullmatch(r"\s*(\d+)\s*x\s*(\d+)\s*", resolution)
    if dimensions:
        width, height = map(int, dimensions.groups())
        tier = (file.get("quality") or {}).get("quality", {}).get("resolution")
        # A wide crop retains its tier only with full standard width and plausible height.
        widths = {2160: 3840, 1080: 1920, 720: 1280, 576: 720, 480: 720}
        if tier in widths:
            if (
                width == widths[tier]
                and tier * 0.7 <= height <= tier
                and (height == tier or scan in ("progressive", "interlaced"))
            ):
                height = tier
            else:
                height = 0
    else:
        match = re.fullmatch(r"\s*(2160|1080|720|576|480)([pi])?\s*", resolution)
        height = int(match.group(1)) if match else 0
        if match and match.group(2) and not scan:
            scan = {"p": "progressive", "i": "interlaced"}[match.group(2)]
    # Pixel dimensions do not establish scan type; do not guess p or i.
    if height == 2160 and scan != "interlaced":
        result["resolution"] = "uhd_4k"
    elif height in (1080, 720, 576, 480) and scan in ("progressive", "interlaced"):
        value = {1080: "hd_1080", 720: "hd_720", 576: "sd_576", 480: "sd_480"}[height]
        if height != 720 or scan == "progressive":
            result["resolution"] = value + ("p" if scan == "progressive" else "i")
    hdr = str(media.get("videoDynamicRangeType") or "").lower().strip()
    if hdr.startswith("dv") or "dolby vision" in hdr:
        result["hdr"] = "dolby_vision"
    elif "hdr10plus" in hdr.replace(" ", "") or "hdr10+" in hdr.replace(" ", ""):
        result["hdr"] = "hdr10_plus"
    elif "hdr10" in hdr:
        result["hdr"] = "hdr10"
    elif "hlg" in hdr:
        result["hdr"] = "hlg"
    audio = str(media.get("audioCodec") or "").lower().strip()
    audio_map = {
        "truehd atmos": "dolby_atmos",
        "truehd": "dolby_truehd",
        "eac3 atmos": "dolby_digital_plus_atmos",
        "eac3": "dolby_digital_plus",
        "ac3": "dolby_digital",
        "dts-x": "dts_x",
        "dts:x": "dts_x",
        "dts-hd ma": "dts_ma",
        "dts-hd hra": "dts_hr",
        "dts": "dts",
        "flac": "flac",
        "aac": "aac",
        "he-aac": "aac",
        "xhe-aac": "aac",
        "opus": "ogg_opus",
        "mp3": "mp3",
        "mp2": "mp2",
        "pcm": "lpcm",
        "vorbis": "ogg",
        "wma": "wma",
    }
    if audio in audio_map:
        result["audio"] = audio_map[audio]
    channels = str(media.get("audioChannels") or "")
    if channels in {
        "1.0",
        "2.0",
        "2.1",
        "3.0",
        "3.1",
        "4.0",
        "4.1",
        "5.0",
        "5.1",
        "5.1.2",
        "5.1.4",
        "6.1",
        "7.1",
        "7.1.2",
        "7.1.4",
        "9.1",
        "10.1",
    }:
        result["audio_channels"] = channels
    return result


def _key(kind, ids, metadata=None):
    # Stable external identities, independent of local Arr database IDs and paths.
    identity = next(f"{k}:{ids[k]}" for k in ("tmdb", "tvdb", "imdb") if k in ids)
    suffix = (
        ""
        if metadata is None
        else ":"
        + hashlib.sha256(json.dumps(metadata, sort_keys=True).encode()).hexdigest()[:16]
    )
    return f"arr2wetrakr:{kind}:{identity}{suffix}"


def _poster_url(row):
    images = row.get("images")
    if not isinstance(images, list):
        return None
    for img in images:
        if not isinstance(img, dict) or img.get("coverType") != "poster":
            continue
        url = img.get("remoteUrl")
        if isinstance(url, str) and url.startswith(("https://", "http://")):
            return url
    return None


def _copy(ids, key, metadata, digital_source):
    row = {
        "ids": ids,
        "copy_key": key,
        "new_copy": True,
        "ownership": "owned",
        "collected_at": "unknown",
        "metadata": metadata,
    }
    if digital_source:
        row["digital_source"] = digital_source
    return row


def plan_sync(
    inventory,
    library_movies,
    library_episodes,
    tracking_movies,
    tracking_shows,
    *,
    digital_source=None,
    library_all_movies=None,
    library_all_episodes=None,
    on_progress=None,
):
    library = {"movies": [], "shows": []}
    tracking = {"movies": [], "shows": []}
    notes = [
        "Catalog identity and episode numbering require verification before writing.",
        "Existing owned episodes are retained when metadata changes; copies are not updated or removed.",
    ]
    details = {"planned": [], "skipped": [], "skip_reasons": {}}

    def add_skip(reason, *, kind, title=None, year=None, ids=None, count=1, season=None, episode=None, poster_url=None):
        details["skip_reasons"][reason] = details["skip_reasons"].get(reason, 0) + count
        entry = {"reason": reason, "kind": kind}
        if title:
            entry["title"] = title
        if year is not None:
            entry["year"] = year
        if ids:
            entry["ids"] = ids
        if season is not None:
            entry["season"] = season
        if episode is not None:
            entry["episode"] = episode
        if count > 1:
            entry["count"] = count
        if poster_url:
            entry["poster_url"] = poster_url
        details["skipped"].append(entry)

    def add_planned(target, kind, *, title=None, year=None, ids=None, copy_key=None, episodes=None, poster_url=None):
        entry = {"target": target, "kind": kind}
        if title:
            entry["title"] = title
        if year is not None:
            entry["year"] = year
        if ids:
            entry["ids"] = ids
        if copy_key:
            entry["copy_key"] = copy_key
        if episodes is not None:
            entry["episodes"] = episodes
        if poster_url:
            entry["poster_url"] = poster_url
        details["planned"].append(entry)

    def copy_keys(rows):
        keys = {}
        for row in rows:
            library = row.get("library") or {}
            for copy in [library, *(library.get("copies") or [])]:
                if copy.get("copy_key"):
                    keys.setdefault(copy["copy_key"], set()).add(copy.get("ownership"))
        return keys

    movie_keys = copy_keys(
        library_movies if library_all_movies is None else library_all_movies
    )
    episode_keys = copy_keys(
        library_episodes if library_all_episodes is None else library_all_episodes
    )
    movie_files = {f["id"]: f for f in inventory.movie_files if f.get("id") is not None}
    episode_files = {
        f["id"]: f for f in inventory.episode_files if f.get("id") is not None
    }

    def safe(ids, rows):
        matches = [r for r in rows if _matches(ids, r)]
        if any(_conflicts(ids, r) for r in rows) or len(matches) > 1:
            notes.append("Ambiguous external IDs: item skipped.")
            return None
        return matches

    for movie in inventory.movies:
        ids = _ids(movie)
        title = movie.get("title")
        if on_progress:
            on_progress("planning", str(title or "Unknown movie"))
        year = movie.get("year")
        poster = _poster_url(movie)
        if not ids or safe(ids, [m for m in inventory.movies if m is not movie]) != []:
            notes.append("Movie has missing or ambiguous external IDs; skipped.")
            add_skip("missing_or_ambiguous_id", kind="movie", title=title, year=year, ids=ids, poster_url=poster)
            continue
        existing = safe(ids, library_movies)
        tracked = safe(ids, tracking_movies)
        file = movie_files.get(movie.get("movieFileId"))
        if file and existing == []:
            metadata = _metadata(file)
            key = _key("movie", ids)
            if key in movie_keys:
                notes.append(
                    "Existing movie copy key retained; ownership changes require review."
                )
                add_skip("copy_key_conflict", kind="movie", title=title, year=year, ids=ids, poster_url=poster)
            else:
                library["movies"].append(_copy(ids, key, metadata, digital_source))
                add_planned("library", "movie", title=title, year=year, ids=ids, copy_key=key, poster_url=poster)
        elif file and existing:
            # Never mutate any existing copy without knowing its full collector state.
            notes.append(
                "Existing owned movie retained; metadata updates require review."
            )
            add_skip("already_owned", kind="movie", title=title, year=year, ids=ids, poster_url=poster)
        if (
            not file
            and not movie.get("hasFile")
            and movie.get("monitored") is True
            and tracked == []
        ):
            tracking["movies"].append({"ids": ids, "status": "planning"})
            add_planned("tracking", "movie", title=title, year=year, ids=ids, poster_url=poster)

    for show in inventory.series:
        ids = _ids(show)
        title = show.get("title")
        if on_progress:
            on_progress("planning", str(title or "Unknown series"))
        year = show.get("year")
        poster = _poster_url(show)
        if not ids or safe(ids, [s for s in inventory.series if s is not show]) != []:
            notes.append("Show has missing or ambiguous external IDs; skipped.")
            add_skip("missing_or_ambiguous_id", kind="show", title=title, year=year, ids=ids, poster_url=poster)
            continue
        episodes = [
            e for e in inventory.episodes if e.get("seriesId") == show.get("id")
        ]
        target_rows = [
            r
            for r in library_episodes
            if _matches(
                ids, r.get("show") or (r.get("episode") or {}).get("show") or {}
            )
        ]
        if any(
            _conflicts(ids, r.get("show") or (r.get("episode") or {}).get("show") or {})
            for r in library_episodes
        ):
            notes.append("Ambiguous show IDs in library; show skipped.")
            add_skip("ambiguous_library_id", kind="show", title=title, year=year, ids=ids, poster_url=poster)
            continue
        tracked = safe(ids, tracking_shows)
        if (
            show.get("monitored") is True
            and tracked == []
            and any(
                e.get("monitored") is True
                and not e.get("hasFile")
                and not episode_files.get(e.get("episodeFileId"))
                for e in episodes
            )
        ):
            tracking["shows"].append({"ids": ids, "status": "planning"})
            add_planned("tracking", "show", title=title, year=year, ids=ids, poster_url=poster)
        groups = {}
        for episode in episodes:
            file = episode_files.get(episode.get("episodeFileId"))
            season, number = episode.get("seasonNumber"), episode.get("episodeNumber")
            if not file or not isinstance(season, int) or not isinstance(number, int):
                continue
            existing = []
            episode_tvdb = _ids(episode).get("tvdb")
            conflict = False
            for row in target_rows:
                target = row.get("episode") or row
                target_tvdb = _ids(target).get("tvdb")
                same_number = (
                    target.get("season_number") == season
                    and target.get("number") == number
                )
                same_id = episode_tvdb is not None and episode_tvdb == target_tvdb
                if (
                    same_id
                    and target.get("season_number") is not None
                    and target.get("number") is not None
                    and not same_number
                ) or (same_number and episode_tvdb and target_tvdb and not same_id):
                    notes.append(
                        "Episode TVDB ID and numbering conflict; episode skipped."
                    )
                    conflict = True
                    existing.append(row)
                elif same_id or same_number:
                    existing.append(row)
            if existing:
                add_skip(
                    "episode_id_conflict" if conflict else "already_owned",
                    kind="episode",
                    title=title,
                    year=year,
                    ids=ids,
                    season=season,
                    episode=number,
                    poster_url=poster,
                )
                continue
            metadata = _metadata(file)
            signature = json.dumps(metadata, sort_keys=True)
            groups.setdefault(signature, []).append((season, number))
        for signature, numbers in sorted(groups.items()):
            metadata = json.loads(signature)
            key = _key("show", ids, metadata)
            if key in episode_keys and episode_keys[key] != {"owned"}:
                notes.append(
                    "Existing show copy key retained; ownership changes require review."
                )
                add_skip(
                    "copy_key_conflict",
                    kind="show",
                    title=title,
                    year=year,
                    ids=ids,
                    count=len(numbers),
                    poster_url=poster,
                )
                continue
            if key in episode_keys:
                item = {"ids": ids, "copy_key": key}
            else:
                item = _copy(ids, key, metadata, digital_source)
            item["seasons"] = [
                {
                    "number": season,
                    "episodes": [
                        {"number": number}
                        for number in sorted({n for s, n in numbers if s == season})
                    ],
                }
                for season in sorted({s for s, _ in numbers})
            ]
            library["shows"].append(item)
            add_planned(
                "library",
                "show",
                title=title,
                year=year,
                ids=ids,
                copy_key=key,
                episodes=len(numbers),
                poster_url=poster,
            )
    counts = {
        "library_movies": len(library["movies"]),
        "library_show_copies": len(library["shows"]),
        "library_episodes": sum(
            len(s["episodes"]) for show in library["shows"] for s in show["seasons"]
        ),
        "tracking_movies": len(tracking["movies"]),
        "tracking_shows": len(tracking["shows"]),
    }
    return SyncPlan(library, tracking, counts, notes, details)
