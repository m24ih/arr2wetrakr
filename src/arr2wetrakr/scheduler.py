"""Periodic background synchronization scheduler."""

import json
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from arr2wetrakr.arr import InventoryError
from arr2wetrakr.cli import _lock, _sync
from arr2wetrakr.journal import Recorder
from arr2wetrakr.wetrakr import WeTrakr, WeTrakrError


def _utc_iso(dt: datetime | None = None) -> str:
    return (dt or datetime.now(UTC)).isoformat(timespec="seconds")


def _write_heartbeat(token_path: Path) -> None:
    path = Path(str(token_path) + ".heartbeat")
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_text(_utc_iso() + "\n", encoding="utf-8")
    except OSError:
        pass


def run_once(
    settings,
    *,
    apply: bool = True,
    client_factory=WeTrakr,
    recorder_factory=Recorder,
    sync_fn=_sync,
) -> dict[str, Any] | None:
    """Execute one locked synchronization pass, skipping safely if unauthenticated or on transient error."""
    try:
        with _lock(settings.token_path), client_factory(settings, settings.token_path) as client:
            if not client.token:
                print("WeTrakr login required; skipping scheduled sync.", file=sys.stderr, flush=True)
                return None
            recorder = recorder_factory(client, settings.token_path) if apply else None
            summary = sync_fn(client, settings, apply=apply, recorder=recorder)
            print(json.dumps(summary, sort_keys=True), flush=True)
            return summary
    except (InventoryError, WeTrakrError, OSError) as exc:
        print(f"Scheduled sync failed: {exc}", file=sys.stderr, flush=True)
        return None


class SyncScheduler:
    """Loop-based periodic sync runner with clean shutdown and heartbeat tracking."""

    def __init__(
        self,
        settings,
        *,
        interval_seconds: float,
        apply: bool = True,
        run_on_start: bool = False,
        stop_event: threading.Event | None = None,
        runner=run_once,
    ):
        self.settings = settings
        self.interval_seconds = float(interval_seconds)
        self.apply = apply
        self.run_on_start = run_on_start
        self.stop_event = stop_event or threading.Event()
        self.runner = runner
        self.last_run_at: str | None = None
        self.next_run_at: str | None = None
        self.last_result: dict[str, Any] | None = None
        self.last_error: str | None = None

    def _tick(self) -> None:
        self.last_run_at = _utc_iso()
        try:
            result = self.runner(self.settings, apply=self.apply)
            self.last_result = result
            self.last_error = None
        except (InventoryError, WeTrakrError, OSError, RuntimeError) as exc:
            self.last_error = str(exc)
            print(f"Unexpected scheduler error: {exc}", file=sys.stderr, flush=True)
        _write_heartbeat(self.settings.token_path)

    def run_forever(self) -> None:
        _write_heartbeat(self.settings.token_path)
        if self.run_on_start and not self.stop_event.is_set():
            self._tick()
        while not self.stop_event.is_set():
            self.next_run_at = _utc_iso(datetime.now(UTC) + timedelta(seconds=self.interval_seconds))
            if self.stop_event.wait(timeout=self.interval_seconds):
                break
            self._tick()
        self.next_run_at = None
