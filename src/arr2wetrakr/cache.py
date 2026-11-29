"""Persistent local cache for WeTrakr canonical media ID lookups."""

import json
import math
import os
import tempfile
import time
from pathlib import Path

ID_TTL = 30 * 86400
MISSING_TTL = 86400


def _valid_value(value):
    return (type(value) is int and value > 0) or value == "missing"


def _valid_ts(ts):
    return isinstance(ts, (int, float)) and not isinstance(ts, bool) and math.isfinite(ts)


def _ttl(value):
    return MISSING_TTL if value == "missing" else ID_TTL


def _write(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".catalog-cache-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(data, out, sort_keys=True)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


class CatalogCache:
    """Durable, TTL-bounded cache for external ID -> canonical WeTrakr ID mappings."""

    def __init__(self, token_path, *, refresh=False, now=time.time):
        self.path = Path(str(token_path) + ".catalog-cache.json")
        self._now = now
        self._entries = {}
        self._dirty = False
        if not refresh:
            self._load()

    def _load(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict) or data.get("version") != 1:
            return
        entries = data.get("entries")
        if not isinstance(entries, dict):
            return
        current = float(self._now())
        for key, entry in entries.items():
            if not isinstance(key, str) or not isinstance(entry, dict):
                continue
            value = entry.get("value")
            ts = entry.get("ts")
            if not _valid_value(value) or not _valid_ts(ts):
                continue
            if current - ts >= _ttl(value):
                continue
            self._entries[key] = {"value": value, "ts": float(ts)}

    @staticmethod
    def _key(kind, source, external_id):
        return f"{kind}:{source}:{external_id}"

    def get(self, kind, source, external_id):
        key = self._key(kind, source, external_id)
        entry = self._entries.get(key)
        if entry is None:
            return (False, None)
        value = entry["value"]
        if float(self._now()) - entry["ts"] >= _ttl(value):
            del self._entries[key]
            return (False, None)
        return (True, value)

    def set(self, kind, source, external_id, value):
        if not _valid_value(value):
            return
        self._entries[self._key(kind, source, external_id)] = {
            "value": value,
            "ts": float(self._now()),
        }
        self._dirty = True

    def save(self):
        if not self._dirty:
            return
        _write(self.path, {"version": 1, "entries": self._entries})
        self._dirty = False
