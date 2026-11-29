"""Tests for the periodic background synchronization scheduler."""

import threading
from types import SimpleNamespace

from arr2wetrakr.scheduler import SyncScheduler, run_once
from arr2wetrakr.wetrakr import WeTrakrError


def test_run_once_skips_when_not_logged_in(tmp_path, capsys):
    token_path = tmp_path / "tokens.json"
    settings = SimpleNamespace(token_path=token_path)

    class UnauthClient:
        def __init__(self, settings, path):
            self.token = None

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    called = False

    def sync_fn(*args, **kwargs):
        nonlocal called
        called = True
        return {}

    assert run_once(settings, client_factory=UnauthClient, sync_fn=sync_fn) is None
    assert called is False
    assert "login required" in capsys.readouterr().err


def test_run_once_executes_and_handles_transient_errors(tmp_path, capsys):
    token_path = tmp_path / "tokens.json"
    settings = SimpleNamespace(token_path=token_path)

    class AuthClient:
        def __init__(self, settings, path):
            self.token = {"access_token": "tok", "refresh_token": "ref"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    class FakeRecorder:
        def __init__(self, client, path):
            self.run_id = "r1"

    summary = run_once(
        settings,
        apply=True,
        client_factory=AuthClient,
        recorder_factory=FakeRecorder,
        sync_fn=lambda client, s, apply, recorder: {"mode": "apply", "requests": 1, "run_id": recorder.run_id},
    )
    assert summary == {"mode": "apply", "requests": 1, "run_id": "r1"}

    def failing_sync(*args, **kwargs):
        raise WeTrakrError("temporary outage")

    assert run_once(settings, client_factory=AuthClient, recorder_factory=FakeRecorder, sync_fn=failing_sync) is None
    assert "Scheduled sync failed: temporary outage" in capsys.readouterr().err


def test_scheduler_runs_on_start_writes_heartbeat_and_stops(tmp_path):
    token_path = tmp_path / "tokens.json"
    settings = SimpleNamespace(token_path=token_path)
    stop_event = threading.Event()
    calls = []

    def runner(s, *, apply):
        calls.append(apply)
        stop_event.set()
        return {"ok": True}

    scheduler = SyncScheduler(
        settings,
        interval_seconds=60.0,
        apply=True,
        run_on_start=True,
        stop_event=stop_event,
        runner=runner,
    )
    scheduler.run_forever()

    assert calls == [True]
    assert scheduler.last_result == {"ok": True}
    assert scheduler.last_run_at is not None
    assert scheduler.next_run_at is None
    assert (tmp_path / "tokens.json.heartbeat").exists()
