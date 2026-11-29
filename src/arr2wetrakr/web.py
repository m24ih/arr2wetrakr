"""Lightweight FastAPI Web UI and targeted webhook server for arr2wetrakr."""

import secrets
import threading
from contextlib import asynccontextmanager
from importlib.metadata import version
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel

from arr2wetrakr.arr import InventoryError
from arr2wetrakr.cache import CatalogCache
from arr2wetrakr.cli import _collect_status, _lock, _sync
from arr2wetrakr.config import Settings
from arr2wetrakr.journal import Recorder, list_runs, undo
from arr2wetrakr.scheduler import SyncScheduler
from arr2wetrakr.targeted import sync_movie, sync_show_episodes
from arr2wetrakr.wetrakr import WeTrakr, WeTrakrError

STATIC_DIR = Path(__file__).resolve().parent / "static"
_basic_security = HTTPBasic(auto_error=False)


class SyncRequest(BaseModel):
    apply: bool = False
    limit: int | None = None
    refresh_cache: bool = False


class UndoRequest(BaseModel):
    apply: bool = False


class _DeviceLoginManager:
    def __init__(self, settings: Settings, client_factory):
        self.settings = settings
        self.client_factory = client_factory
        self._lock = threading.Lock()
        self._state: dict[str, Any] = {
            "status": "idle",
            "user_code": None,
            "verification_url": None,
            "error": None,
        }
        self._thread: threading.Thread | None = None

    def status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def start(self) -> dict[str, Any]:
        with self._lock:
            if self._state["status"] == "pending" and self._thread and self._thread.is_alive():
                return dict(self._state)
            self._state = {
                "status": "starting",
                "user_code": None,
                "verification_url": None,
                "error": None,
            }

        ready = threading.Event()

        def worker():
            try:
                with self.client_factory(self.settings, self.settings.token_path) as client:
                    def notify(url: str, code: str) -> None:
                        with self._lock:
                            self._state = {
                                "status": "pending",
                                "user_code": code,
                                "verification_url": url,
                                "error": None,
                            }
                        ready.set()

                    client.login(notify)
                with self._lock:
                    self._state = {
                        "status": "connected",
                        "user_code": None,
                        "verification_url": None,
                        "error": None,
                    }
            except WeTrakrError as exc:
                msg = str(exc)
                with self._lock:
                    self._state = {
                        "status": "expired" if "expired" in msg.lower() else "error",
                        "user_code": None,
                        "verification_url": None,
                        "error": msg,
                    }
                ready.set()
            except (InventoryError, OSError, RuntimeError) as exc:
                with self._lock:
                    self._state = {
                        "status": "error",
                        "user_code": None,
                        "verification_url": None,
                        "error": str(exc),
                    }
                ready.set()

        thread = threading.Thread(target=worker, daemon=True)
        with self._lock:
            self._thread = thread
        thread.start()
        ready.wait(timeout=15)
        return self.status()


class _SonarrDebouncer:
    def __init__(self, settings: Settings, client_factory, recorder_factory, sync_show_fn):
        self.settings = settings
        self.client_factory = client_factory
        self.recorder_factory = recorder_factory
        self.sync_show_fn = sync_show_fn
        self._lock = threading.Lock()
        self._pending: dict[str, dict[str, Any]] = {}

    def _run(self, show: dict[str, Any], episodes: list[dict[str, Any]], episode_files: list[dict[str, Any]]) -> dict[str, Any]:
        with _lock(self.settings.token_path), self.client_factory(self.settings, self.settings.token_path) as client:
            if not client.token:
                raise WeTrakrError("WeTrakr login required")
            cache = CatalogCache(self.settings.token_path)
            recorder = self.recorder_factory(client, self.settings.token_path)
            try:
                return self.sync_show_fn(
                    client,
                    self.settings,
                    show,
                    episodes,
                    episode_files=episode_files,
                    apply=True,
                    recorder=recorder,
                    catalog_cache=cache,
                )
            finally:
                cache.save()

    def submit(self, show: dict[str, Any], episodes: list[dict[str, Any]], episode_files: list[dict[str, Any]]) -> dict[str, Any]:
        delay = float(getattr(self.settings, "webhook_debounce_seconds", 30.0))
        if delay <= 0:
            return self._run(show, episodes, episode_files)

        key = str(show.get("tvdbId") or show.get("tmdbId") or show.get("id") or "show")
        with self._lock:
            entry = self._pending.get(key)
            if entry is not None:
                entry["timer"].cancel()
                entry["show"] = show
                entry["episodes"].extend(episodes)
                entry["episode_files"].extend(episode_files)
            else:
                entry = {
                    "show": show,
                    "episodes": list(episodes),
                    "episode_files": list(episode_files),
                }
                self._pending[key] = entry

            def flush():
                with self._lock:
                    item = self._pending.pop(key, None)
                if item is None:
                    return
                try:
                    self._run(item["show"], item["episodes"], item["episode_files"])
                except (InventoryError, WeTrakrError, OSError):
                    pass

            timer = threading.Timer(delay, flush)
            timer.daemon = True
            entry["timer"] = timer
            timer.start()
            total = len(entry["episodes"])
        return {"ok": True, "queued": True, "episodes": total}

    def cancel_all(self) -> None:
        with self._lock:
            for entry in self._pending.values():
                entry["timer"].cancel()
            self._pending.clear()


def create_app(
    settings: Settings,
    *,
    start_scheduler: bool = False,
    client_factory=WeTrakr,
    recorder_factory=Recorder,
    status_fn=_collect_status,
    sync_fn=_sync,
    undo_fn=undo,
    sync_movie_fn=sync_movie,
    sync_show_episodes_fn=sync_show_episodes,
) -> FastAPI:
    """Build the FastAPI Web UI and targeted webhook application."""
    login_manager = _DeviceLoginManager(settings, client_factory)
    debouncer = _SonarrDebouncer(settings, client_factory, recorder_factory, sync_show_episodes_fn)
    stop_event = threading.Event()
    scheduler = SyncScheduler(
        settings,
        interval_seconds=float(getattr(settings, "sync_interval_hours", 6.0)) * 3600.0,
        apply=True,
        run_on_start=False,
        stop_event=stop_event,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        sched_thread = None
        if start_scheduler:
            sched_thread = threading.Thread(target=scheduler.run_forever, daemon=True)
            sched_thread.start()
        try:
            yield
        finally:
            stop_event.set()
            debouncer.cancel_all()
            if sched_thread is not None:
                sched_thread.join(timeout=2)

    app = FastAPI(title="arr2wetrakr", version=version("arr2wetrakr"), lifespan=lifespan)

    def require_web_auth(credentials: Annotated[HTTPBasicCredentials | None, Depends(_basic_security)]) -> None:
        user = getattr(settings, "web_auth_username", None)
        password = getattr(settings, "web_auth_password", None)
        if not user or not password:
            return
        expected_pw = password.get_secret_value()
        if (
            credentials is None
            or not secrets.compare_digest(credentials.username, user)
            or not secrets.compare_digest(credentials.password, expected_pw)
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required",
                headers={"WWW-Authenticate": "Basic"},
            )

    def require_webhook_secret(request: Request) -> None:
        secret = getattr(settings, "webhook_secret", None)
        if not secret:
            return
        expected = secret.get_secret_value()
        provided = request.headers.get("X-Webhook-Secret") or request.query_params.get("secret") or ""
        if not secrets.compare_digest(provided, expected):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid webhook secret")

    @app.get("/health")
    def health():
        return {"ok": True, "version": version("arr2wetrakr")}

    @app.get("/", response_class=HTMLResponse, dependencies=[Depends(require_web_auth)])
    def index():
        html_path = STATIC_DIR / "index.html"
        return HTMLResponse(html_path.read_text(encoding="utf-8"))

    @app.get("/api/status", dependencies=[Depends(require_web_auth)])
    def api_status():
        try:
            with _lock(settings.token_path), client_factory(settings, settings.token_path) as client:
                data = status_fn(client, settings)
        except (WeTrakrError, OSError) as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from None
        data["scheduler"] = {
            "enabled": start_scheduler,
            "interval_hours": getattr(settings, "sync_interval_hours", 6.0),
            "last_run_at": scheduler.last_run_at,
            "next_run_at": scheduler.next_run_at,
        }
        data["webhooks"] = {
            "secret_enabled": bool(getattr(settings, "webhook_secret", None)),
            "debounce_seconds": getattr(settings, "webhook_debounce_seconds", 30.0),
        }
        return data

    @app.post("/api/sync", dependencies=[Depends(require_web_auth)])
    def api_sync(body: SyncRequest):
        if body.limit is not None and body.limit < 1:
            raise HTTPException(status_code=400, detail="limit must be positive")
        try:
            with _lock(settings.token_path), client_factory(settings, settings.token_path) as client:
                recorder = recorder_factory(client, settings.token_path) if body.apply else None
                return sync_fn(
                    client,
                    settings,
                    apply=body.apply,
                    limit=body.limit,
                    recorder=recorder,
                    refresh_cache=body.refresh_cache,
                    verbose=True,
                )
        except (InventoryError, WeTrakrError, OSError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    @app.get("/api/runs", dependencies=[Depends(require_web_auth)])
    def api_runs():
        return {"runs": list_runs(settings.token_path)}

    @app.post("/api/undo/{run_id}", dependencies=[Depends(require_web_auth)])
    def api_undo(run_id: str, body: UndoRequest):
        try:
            with _lock(settings.token_path), client_factory(settings, settings.token_path) as client:
                return undo_fn(client, settings.token_path, run_id, body.apply)
        except (WeTrakrError, OSError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    @app.post("/api/login/start", dependencies=[Depends(require_web_auth)])
    def api_login_start():
        return login_manager.start()

    @app.get("/api/login/status", dependencies=[Depends(require_web_auth)])
    def api_login_status():
        return login_manager.status()

    @app.post("/webhook/radarr", dependencies=[Depends(require_webhook_secret)])
    async def webhook_radarr(request: Request):
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="Invalid JSON payload")
        event_type = payload.get("eventType")
        if event_type == "Test":
            return {"ok": True, "event": "Test"}
        if event_type not in ("Download", "Upgrade"):
            return {"ok": True, "ignored": True, "event": event_type}
        movie = payload.get("movie")
        if not isinstance(movie, dict):
            raise HTTPException(status_code=400, detail="Missing movie object")
        movie_file = payload.get("movieFile") if isinstance(payload.get("movieFile"), dict) else None
        try:
            with _lock(settings.token_path), client_factory(settings, settings.token_path) as client:
                if not client.token:
                    raise HTTPException(status_code=401, detail="WeTrakr login required")
                cache = CatalogCache(settings.token_path)
                recorder = recorder_factory(client, settings.token_path)
                try:
                    return sync_movie_fn(
                        client,
                        settings,
                        movie,
                        movie_file=movie_file,
                        apply=True,
                        recorder=recorder,
                        catalog_cache=cache,
                    )
                finally:
                    cache.save()
        except (InventoryError, WeTrakrError, OSError) as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from None

    @app.post("/webhook/sonarr", dependencies=[Depends(require_webhook_secret)])
    async def webhook_sonarr(request: Request):
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="Invalid JSON payload")
        event_type = payload.get("eventType")
        if event_type == "Test":
            return {"ok": True, "event": "Test"}
        if event_type not in ("Download", "Upgrade"):
            return {"ok": True, "ignored": True, "event": event_type}
        show = payload.get("series")
        episodes = payload.get("episodes")
        if not isinstance(show, dict) or not isinstance(episodes, list):
            raise HTTPException(status_code=400, detail="Missing series or episodes")
        episode_files = []
        if isinstance(payload.get("episodeFile"), dict):
            episode_files.append(payload["episodeFile"])
        if isinstance(payload.get("episodeFiles"), list):
            episode_files.extend(f for f in payload["episodeFiles"] if isinstance(f, dict))
        try:
            return debouncer.submit(show, episodes, episode_files)
        except (InventoryError, WeTrakrError, OSError) as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from None

    return app
