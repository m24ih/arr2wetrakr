"""Lightweight FastAPI Web UI and targeted webhook server for arr2wetrakr."""

import secrets
import threading
import uuid
from contextlib import asynccontextmanager
from importlib.metadata import version
from pathlib import Path
from time import monotonic
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, ValidationError

from arr2wetrakr.arr import InventoryError, check_arr_health
from arr2wetrakr.cache import CatalogCache
from arr2wetrakr.cli import (
    _collect_local_status,
    _collect_wetrakr_status,
    _lock,
    _sync,
    _unavailable_wetrakr_status,
)
from arr2wetrakr.config import Settings
from arr2wetrakr.journal import Recorder, list_runs, undo
from arr2wetrakr.profiles import (
    ProfileStore,
    build_settings_with_overrides,
    resolve_settings,
    safe_config_view,
)
from arr2wetrakr.scheduler import SyncScheduler
from arr2wetrakr.targeted import sync_movie, sync_show_episodes
from arr2wetrakr.wetrakr import WeTrakr, WeTrakrError

STATIC_DIR = Path(__file__).resolve().parent / "static"
_STATUS_TTL = 60
_basic_security = HTTPBasic(auto_error=False)


class SyncRequest(BaseModel):
    apply: bool = False
    limit: int | None = None
    refresh_cache: bool = False
    progress: bool = False


class UndoRequest(BaseModel):
    apply: bool = False


class ArrConfigRequest(BaseModel):
    radarr_url: str = ""
    radarr_api_key: str | None = None
    clear_radarr: bool = False
    sonarr_url: str = ""
    sonarr_api_key: str | None = None
    clear_sonarr: bool = False
    digital_source: str | None = None


class _DeviceLoginManager:
    def __init__(self, settings: Settings, client_factory, on_complete):
        self.settings = settings
        self.client_factory = client_factory
        self.on_complete = on_complete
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
                state, error = "connected", None
            except WeTrakrError as exc:
                error = str(exc)
                state = "expired" if "expired" in error.lower() else "error"
            except (InventoryError, OSError, RuntimeError) as exc:
                state, error = "error", str(exc)
            self.on_complete()
            with self._lock:
                self._state = {
                    "status": state,
                    "user_code": None,
                    "verification_url": None,
                    "error": error,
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
            account_id: int | None = None
            try:
                acct = client.get("/account/settings")
                if isinstance(acct, dict) and type(acct.get("id")) is int and acct["id"] > 0:
                    account_id = acct["id"]
            except WeTrakrError:
                pass
            effective, _ = resolve_settings(self.settings, ProfileStore(self.settings.token_path), account_id)
            cache = CatalogCache(self.settings.token_path)
            recorder = self.recorder_factory(client, self.settings.token_path)
            try:
                return self.sync_show_fn(
                    client,
                    effective,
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
    status_fn=None,
    sync_fn=_sync,
    undo_fn=undo,
    sync_movie_fn=sync_movie,
    sync_show_episodes_fn=sync_show_episodes,
) -> FastAPI:
    """Build the FastAPI Web UI and targeted webhook application."""
    status_lock = threading.Lock()
    cached_status: tuple[float, int | None, dict[str, Any]] | None = None

    def invalidate_status():
        nonlocal cached_status
        with status_lock:
            cached_status = None

    login_manager = _DeviceLoginManager(settings, client_factory, invalidate_status)
    debouncer = _SonarrDebouncer(settings, client_factory, recorder_factory, sync_show_episodes_fn)
    stop_event = threading.Event()
    sync_progress: dict[str, dict[str, Any]] = {}
    sync_progress_lock = threading.Lock()
    max_sync_progress_tasks = 100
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

    store = ProfileStore(settings.token_path)

    def _active_context(client) -> tuple[Settings, str, int | None]:
        account_id: int | None = None
        if client.token:
            try:
                account = client.get("/account/settings")
                if isinstance(account, dict) and type(account.get("id")) is int and account["id"] > 0:
                    account_id = account["id"]
            except WeTrakrError:
                pass
        effective, source = resolve_settings(settings, store, account_id)
        return effective, source, account_id

    def _build_candidate_settings(body: ArrConfigRequest, current: Settings) -> Settings:
        r_url = None if body.clear_radarr else (body.radarr_url.strip() or None)
        if body.clear_radarr or not r_url:
            r_key = None
        elif body.radarr_api_key and body.radarr_api_key.strip():
            r_key = body.radarr_api_key.strip()
        elif current.radarr_api_key:
            r_key = current.radarr_api_key.get_secret_value()
        else:
            r_key = None

        s_url = None if body.clear_sonarr else (body.sonarr_url.strip() or None)
        if body.clear_sonarr or not s_url:
            s_key = None
        elif body.sonarr_api_key and body.sonarr_api_key.strip():
            s_key = body.sonarr_api_key.strip()
        elif current.sonarr_api_key:
            s_key = current.sonarr_api_key.get_secret_value()
        else:
            s_key = None

        digital = body.digital_source.strip() if body.digital_source and body.digital_source.strip() else None
        return build_settings_with_overrides(
            settings,
            radarr_url=r_url,
            radarr_api_key=r_key,
            sonarr_url=s_url,
            sonarr_api_key=s_key,
            digital_source=digital,
            require_arr=False,
        )

    @app.get("/health")
    def health():
        return {"ok": True, "version": version("arr2wetrakr")}

    @app.get("/", response_class=HTMLResponse, dependencies=[Depends(require_web_auth)])
    def index():
        html_path = STATIC_DIR / "index.html"
        return HTMLResponse(html_path.read_text(encoding="utf-8"))

    @app.get("/api/status", dependencies=[Depends(require_web_auth)])
    def api_status():
        nonlocal cached_status
        try:
            with _lock(settings.token_path), status_lock:
                if cached_status is None or monotonic() >= cached_status[0]:
                    with client_factory(settings, settings.token_path) as client:
                        connected = bool(client.token)
                        account_id = None
                        account = None
                        try:
                            if connected:
                                account = client.get("/account/settings")
                                if isinstance(account, dict) and type(account.get("id")) is int and account["id"] > 0:
                                    account_id = account["id"]
                            if status_fn is not None:
                                effective, _ = resolve_settings(settings, store, account_id)
                                snapshot = status_fn(client, effective)
                            else:
                                wt = (_collect_wetrakr_status(client, account) if connected
                                      else _unavailable_wetrakr_status(connected))
                                snapshot = {"wetrakr": wt}
                        except WeTrakrError as exc:
                            if exc.status != 429 and status_fn is not None:
                                raise
                            snapshot = {"wetrakr": _unavailable_wetrakr_status(connected, exc)}
                    cached_status = (monotonic() + _STATUS_TTL, account_id, snapshot)
                _, account_id, snapshot = cached_status
                effective, source = resolve_settings(settings, store, account_id)
            data = dict(snapshot)
            if "arr" not in data:
                data.update(_collect_local_status(effective))
            data["config"] = safe_config_view(effective, source, account_id)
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
        if body.progress:
            task_id = uuid.uuid4().hex
            with sync_progress_lock:
                while len(sync_progress) >= max_sync_progress_tasks:
                    old_id = next((key for key, value in sync_progress.items() if value.get("status") in ("complete", "error")), None)
                    if old_id is None:
                        raise HTTPException(status_code=503, detail="Too many sync tasks are running")
                    sync_progress.pop(old_id)
                sync_progress[task_id] = {"status": "running", "phase": "starting", "name": "Starting sync…"}

            def report(phase: str, name: str) -> None:
                with sync_progress_lock:
                    state = sync_progress.get(task_id)
                    if state is not None:
                        state.update(phase=phase, name=name)

            def run_with_progress() -> None:
                try:
                    with _lock(settings.token_path), client_factory(settings, settings.token_path) as client:
                        invalidate_status()
                        effective, _, _ = _active_context(client)
                        if not effective.has_radarr and not effective.has_sonarr:
                            raise WeTrakrError("Configure Radarr or Sonarr in Connect & Setup first")
                        recorder = recorder_factory(client, settings.token_path) if body.apply else None
                        result = sync_fn(
                            client,
                            effective,
                            apply=body.apply,
                            limit=body.limit,
                            recorder=recorder,
                            refresh_cache=body.refresh_cache,
                            verbose=True,
                            on_progress=report,
                        )
                    with sync_progress_lock:
                        sync_progress[task_id].update(status="complete", phase="complete", name="", result=result)
                except (InventoryError, WeTrakrError, OSError, ValueError, RuntimeError) as exc:
                    with sync_progress_lock:
                        sync_progress[task_id].update(status="error", phase="error", name="", error=str(exc))

            threading.Thread(target=run_with_progress, daemon=True).start()
            return {"task_id": task_id}
        try:
            with _lock(settings.token_path), client_factory(settings, settings.token_path) as client:
                invalidate_status()
                effective, _, _ = _active_context(client)
                if not effective.has_radarr and not effective.has_sonarr:
                    raise HTTPException(status_code=400, detail="Configure Radarr or Sonarr in Connect & Setup first")
                recorder = recorder_factory(client, settings.token_path) if body.apply else None
                return sync_fn(
                    client,
                    effective,
                    apply=body.apply,
                    limit=body.limit,
                    recorder=recorder,
                    refresh_cache=body.refresh_cache,
                    verbose=True,
                )
        except (InventoryError, WeTrakrError, OSError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    @app.get("/api/sync/progress/{task_id}", dependencies=[Depends(require_web_auth)])
    def api_sync_progress(task_id: str):
        with sync_progress_lock:
            state = sync_progress.get(task_id)
            if state is None:
                raise HTTPException(status_code=404, detail="Sync task not found")
            return dict(state)

    @app.get("/api/runs", dependencies=[Depends(require_web_auth)])
    def api_runs():
        return {"runs": list_runs(settings.token_path)}

    @app.post("/api/undo/{run_id}", dependencies=[Depends(require_web_auth)])
    def api_undo(run_id: str, body: UndoRequest):
        try:
            with _lock(settings.token_path), client_factory(settings, settings.token_path) as client:
                invalidate_status()
                return undo_fn(client, settings.token_path, run_id, body.apply)
        except (WeTrakrError, OSError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    @app.post("/api/login/start", dependencies=[Depends(require_web_auth)])
    def api_login_start():
        return login_manager.start()

    @app.get("/api/login/status", dependencies=[Depends(require_web_auth)])
    def api_login_status():
        return login_manager.status()

    @app.post("/api/logout", dependencies=[Depends(require_web_auth)])
    def api_logout():
        try:
            with _lock(settings.token_path), client_factory(settings, settings.token_path) as client:
                client.logout()
                invalidate_status()
            with login_manager._lock:
                login_manager._state = {"status": "idle", "user_code": None, "verification_url": None, "error": None}
            return {"ok": True}
        except (WeTrakrError, OSError) as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from None

    @app.get("/api/config", dependencies=[Depends(require_web_auth)])
    def api_get_config():
        try:
            with _lock(settings.token_path), client_factory(settings, settings.token_path) as client:
                effective, source, account_id = _active_context(client)
                return safe_config_view(effective, source, account_id)
        except (WeTrakrError, OSError) as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from None

    @app.post("/api/config/test", dependencies=[Depends(require_web_auth)])
    def api_test_config(body: ArrConfigRequest):
        try:
            with _lock(settings.token_path), client_factory(settings, settings.token_path) as client:
                effective, _, _ = _active_context(client)
            candidate = _build_candidate_settings(body, effective)
            return {"health": check_arr_health(candidate)}
        except ValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    @app.post("/api/config", dependencies=[Depends(require_web_auth)])
    def api_save_config(body: ArrConfigRequest):
        try:
            with _lock(settings.token_path), client_factory(settings, settings.token_path) as client:
                effective, _, account_id = _active_context(client)
                candidate = _build_candidate_settings(body, effective)
                profile_key = str(account_id) if account_id is not None else "default"
                store.set(
                    profile_key,
                    {
                        "radarr_url": str(candidate.radarr_url).rstrip("/") if candidate.radarr_url else None,
                        "radarr_api_key": candidate.radarr_api_key.get_secret_value() if candidate.radarr_api_key else None,
                        "sonarr_url": str(candidate.sonarr_url).rstrip("/") if candidate.sonarr_url else None,
                        "sonarr_api_key": candidate.sonarr_api_key.get_secret_value() if candidate.sonarr_api_key else None,
                        "digital_source": candidate.digital_source,
                    },
                )
                invalidate_status()
            return {
                "config": safe_config_view(candidate, "profile", account_id),
                "health": check_arr_health(candidate),
            }
        except ValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        except OSError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from None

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
                effective, _, _ = _active_context(client)
                cache = CatalogCache(settings.token_path)
                recorder = recorder_factory(client, settings.token_path)
                try:
                    return sync_movie_fn(
                        client,
                        effective,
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
