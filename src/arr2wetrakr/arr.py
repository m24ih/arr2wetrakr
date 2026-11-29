"""Read and validate a complete Radarr and Sonarr library inventory."""

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from arr2wetrakr.config import Settings


class InventoryError(RuntimeError):
    """A safe-to-display error while retrieving an Arr inventory."""


@dataclass(frozen=True)
class Inventory:
    """Raw validated records from both Arr services."""

    movies: list[dict[str, Any]]
    series: list[dict[str, Any]]
    episodes: list[dict[str, Any]]
    movie_files: list[dict[str, Any]]
    episode_files: list[dict[str, Any]]


def _base_url(value: Any) -> str:
    url = str(value).rstrip("/")
    parts = urlsplit(url)
    path = parts.path.rstrip("/")
    return urlunsplit((parts.scheme, parts.netloc, f"{path}/api/v3", "", ""))


def _get_list(client: httpx.Client, service: str, resource: str,
              params: dict[str, int] | None = None) -> list[dict[str, Any]]:
    for attempt in range(1, 4):
        try:
            response = client.get(resource, params=params)
            response.raise_for_status()
            payload = response.json()
            break
        except httpx.TransportError:
            if attempt == 3:
                raise InventoryError(f"{service} {resource} request failed or returned invalid JSON") from None
            time.sleep(0.5 * attempt)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in {429, 500, 502, 503, 504} and attempt < 3:
                time.sleep(0.5 * attempt)
                continue
            raise InventoryError(f"{service} {resource} request failed or returned invalid JSON") from None
        except ValueError:
            raise InventoryError(f"{service} {resource} request failed or returned invalid JSON") from None
    if not isinstance(payload, list) or any(not isinstance(item, dict) for item in payload):
        raise InventoryError(f"{service} {resource} response must be a list of objects")
    return payload


def _validate_records(service: str, resource: str, records: list[dict[str, Any]],
                      required: dict[str, type]) -> None:
    for index, record in enumerate(records):
        for field, expected in required.items():
            value = record.get(field)
            valid = isinstance(value, expected) and not (
                expected is int and isinstance(value, bool)
            )
            if not valid:
                raise InventoryError(
                    f"{service} {resource} item {index} has invalid or missing {field}"
                )


def read_inventory(
    settings: Settings,
    *,
    transport: httpx.BaseTransport | None = None,
    on_progress: Callable[[str, str], None] | None = None,
) -> Inventory:
    """Fetch Radarr and/or Sonarr records using isolated service credentials."""
    movies: list[dict[str, Any]] = []
    movie_files: list[dict[str, Any]] = []
    if settings.has_radarr:
        radarr_key = settings.radarr_api_key.get_secret_value()
        with httpx.Client(
            base_url=_base_url(settings.radarr_url),
            headers={"X-Api-Key": radarr_key},
            transport=transport,
            follow_redirects=False,
            trust_env=False,
            timeout=30,
        ) as radarr:
            if on_progress:
                on_progress("checking", "Radarr inventory")
            movies = _get_list(radarr, "Radarr", "movie")
            _validate_records("Radarr", "movie", movies, {"id": int, "monitored": bool})
            lookup_movies = []
            for movie in movies:
                if on_progress:
                    on_progress("checking", str(movie.get("title") or "Unknown movie"))
                declared = movie.get("hasFile")
                if declared is not None and not isinstance(declared, bool):
                    raise InventoryError("Radarr movie has an invalid hasFile value")
                file_id = movie.get("movieFileId")
                if file_id is not None and (not isinstance(file_id, int) or isinstance(file_id, bool)):
                    raise InventoryError("Radarr movie has an invalid movieFileId")
                if file_id == 0:
                    file_id = None
                    movie["movieFileId"] = None
                embedded = movie.get("movieFile")
                if embedded is not None:
                    if declared is False:
                        raise InventoryError("Radarr movie has contradictory hasFile and movieFile")
                    if not isinstance(embedded, dict):
                        raise InventoryError("Radarr movie has an invalid embedded movieFile")
                    if (
                        not isinstance(embedded.get("id"), int)
                        or isinstance(embedded.get("id"), bool)
                        or embedded["id"] <= 0
                    ):
                        raise InventoryError("Radarr embedded movieFile has an invalid or missing id")
                    if "movieId" not in embedded:
                        embedded["movieId"] = movie["id"]
                    if (
                        not isinstance(embedded["movieId"], int)
                        or isinstance(embedded["movieId"], bool)
                        or embedded["movieId"] != movie["id"]
                    ):
                        raise InventoryError("Radarr embedded movieFile references a different movie")
                    if file_id is not None and embedded["id"] != file_id:
                        raise InventoryError("Radarr movie has mismatched movieFileId and movieFile")
                    movie_files.append(embedded)
                    movie["hasFile"] = True
                elif declared is False:
                    if file_id is not None:
                        raise InventoryError("Radarr movie has contradictory hasFile and movieFileId")
                    movie["hasFile"] = False
                else:
                    lookup_movies.append(movie)

            for movie in lookup_movies:
                if on_progress:
                    on_progress("checking", str(movie.get("title") or "Unknown movie"))
                movie_files.extend(
                    _get_list(radarr, "Radarr", "moviefile", {"movieId": movie["id"]})
                )

    series: list[dict[str, Any]] = []
    episodes: list[dict[str, Any]] = []
    episode_files: list[dict[str, Any]] = []
    if settings.has_sonarr:
        sonarr_key = settings.sonarr_api_key.get_secret_value()
        with httpx.Client(
            base_url=_base_url(settings.sonarr_url),
            headers={"X-Api-Key": sonarr_key},
            transport=transport,
            follow_redirects=False,
            trust_env=False,
            timeout=30,
        ) as sonarr:
            if on_progress:
                on_progress("checking", "Sonarr inventory")
            series = _get_list(sonarr, "Sonarr", "series")
            for item in series:
                if on_progress:
                    on_progress("checking", str(item.get("title") or "Unknown series"))
                series_id = item.get("id")
                if not isinstance(series_id, int) or isinstance(series_id, bool):
                    raise InventoryError("Sonarr series response contains an invalid or missing id")
                episodes.extend(_get_list(sonarr, "Sonarr", "episode", {"seriesId": series_id}))
                episode_files.extend(
                    _get_list(sonarr, "Sonarr", "episodefile", {"seriesId": series_id})
                )

    _validate_records("Radarr", "moviefile", movie_files, {"id": int, "movieId": int})
    _validate_records("Sonarr", "series", series, {"id": int, "monitored": bool})
    _validate_records("Sonarr", "episode", episodes,
                      {"id": int, "seriesId": int, "monitored": bool, "hasFile": bool})
    _validate_records("Sonarr", "episodefile", episode_files,
                      {"id": int, "seriesId": int})
    movie_ids = {movie["id"] for movie in movies}
    movie_file_ids: dict[int, int] = {}
    movie_file_counts: dict[int, int] = {}
    movie_file_ids_by_movie: dict[int, list[int]] = {}
    for item in movie_files:
        if item["movieId"] not in movie_ids:
            raise InventoryError("Radarr moviefile references an unknown movie")
        if item["id"] in movie_file_ids:
            raise InventoryError("Radarr moviefile response contains a duplicate id")
        movie_file_ids[item["id"]] = item["movieId"]
        movie_file_counts[item["movieId"]] = movie_file_counts.get(item["movieId"], 0) + 1
        movie_file_ids_by_movie.setdefault(item["movieId"], []).append(item["id"])
    for movie in movies:
        declared = movie.get("hasFile")
        file_id = movie.get("movieFileId")
        associated_file_ids = movie_file_ids_by_movie.get(movie["id"], [])
        if file_id is None and len(associated_file_ids) == 1:
            movie["movieFileId"] = associated_file_ids[0]
        # Some Arr entries retain a stale file ID after the file record disappears.
        # Keep the reported hasFile state for planning, while retaining only real file records.
        actual = (declared is True or movie_file_counts.get(movie["id"], 0) > 0
                  or file_id is not None)
        if declared is not None and declared != actual:
            raise InventoryError("Radarr movie and moviefile associations are incomplete or mismatched")
        movie["hasFile"] = actual

    series_ids = {item["id"] for item in series}
    episode_file_ids: dict[int, int] = {}
    for item in episode_files:
        if item["seriesId"] not in series_ids:
            raise InventoryError("Sonarr episodefile references an unknown series")
        if item["id"] in episode_file_ids:
            raise InventoryError("Sonarr episodefile response contains a duplicate id")
        episode_file_ids[item["id"]] = item["seriesId"]
    for episode in episodes:
        if episode["seriesId"] not in series_ids:
            raise InventoryError("Sonarr episode references an unknown series")
        file_id = episode.get("episodeFileId")
        if file_id is None or file_id == 0:
            if episode["hasFile"]:
                raise InventoryError("Sonarr episode hasFile association is missing")
        elif not isinstance(file_id, int) or isinstance(file_id, bool):
            raise InventoryError("Sonarr episode has an invalid episodeFileId")
        elif episode_file_ids.get(file_id) != episode["seriesId"]:
            raise InventoryError("Sonarr episode references a missing or mismatched episodefile")
    return Inventory(movies, series, episodes, movie_files, episode_files)


def _probe_arr(url: Any, api_key: str, *, transport: httpx.BaseTransport | None = None) -> dict[str, Any]:
    try:
        with httpx.Client(
            base_url=_base_url(url),
            headers={"X-Api-Key": api_key},
            transport=transport,
            follow_redirects=False,
            trust_env=False,
            timeout=10,
        ) as client:
            response = client.get("system/status")
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                return {"configured": True, "ok": False, "version": None, "error": "Invalid status response"}
            version_str = payload.get("version")
            return {
                "configured": True,
                "ok": True,
                "version": str(version_str) if version_str is not None else None,
                "error": None,
            }
    except (httpx.HTTPError, ValueError):
        return {"configured": True, "ok": False, "version": None, "error": "Connection or HTTP failure"}


def check_arr_health(settings: Settings, *, transport: httpx.BaseTransport | None = None) -> dict[str, dict[str, Any]]:
    """Check connectivity and version for configured Radarr and Sonarr instances."""
    result: dict[str, dict[str, Any]] = {}
    for name, configured, url, key in (
        ("radarr", settings.has_radarr, settings.radarr_url, settings.radarr_api_key),
        ("sonarr", settings.has_sonarr, settings.sonarr_url, settings.sonarr_api_key),
    ):
        if not configured or url is None or key is None:
            result[name] = {"configured": False, "ok": False, "version": None, "error": None}
        else:
            result[name] = _probe_arr(url, key.get_secret_value(), transport=transport)
    return result
