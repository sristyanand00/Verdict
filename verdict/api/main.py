"""The Verdict API server.

    uvicorn verdict.api.main:app --port 8000

All routes live under /api (contract: docs/API.md). The frontend never talks
to a model or a database directly; only this server does.

If the frontend has been built (frontend/dist), the server also serves it,
so on demo day one process on one address runs the whole product.
"""

from __future__ import annotations

import json
import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

from verdict.api.auth import RateLimiter, current_user
from verdict.api.deps import tested_trust
from verdict.api.limits import BodyLimitMiddleware
from verdict.api.routes import (
    accounts, admin_stats, arena_run, ask, data, knowledge, models, results, review, saved,
)
from verdict.api.routes.accounts import ensure_admin
from verdict.api.routes.models import models_json
from verdict.api.state import AppState
from verdict.config import REPO_ROOT
from verdict.engine.trust import THRESHOLDS_FILE

DEFAULT_CORS = "http://localhost:5173,http://127.0.0.1:5173"


def _resolve_frontend_dist() -> Path:
    env_dist = os.environ.get("VERDICT_FRONTEND_DIST", "").strip()
    if env_dist:
        return Path(env_dist).expanduser()
    repo_dist = REPO_ROOT / "frontend" / "dist"
    if repo_dist.is_dir():
        return repo_dist
    return Path.cwd() / "frontend" / "dist"


FRONTEND_DIST = _resolve_frontend_dist()


def create_app(app_state: AppState | None = None, frontend_dist: Path | None = FRONTEND_DIST) -> FastAPI:
    state_obj = app_state or AppState.from_env()
    stop_event = threading.Event()
    monitor_thread: threading.Thread | None = None

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        nonlocal monitor_thread
        if app_state is None and os.environ.get("VERDICT_WARM_DATABASES", "on").strip().lower() != "off":
            threading.Thread(target=warm_databases, args=(state_obj,), daemon=True).start()
        if state_obj.monitor_loop_enabled:
            monitor_thread = threading.Thread(
                target=_monitor_loop, args=(state_obj, 60.0, stop_event), daemon=True
            )
            monitor_thread.start()
        try:
            yield
        finally:
            stop_event.set()
            if monitor_thread is not None and monitor_thread.is_alive():
                monitor_thread.join(timeout=2.0)
            state_obj.ask_pool.shutdown(wait=False, cancel_futures=True)

    app = FastAPI(title="Verdict API", version="1.1.0", lifespan=lifespan)
    app.state.verdict = state_obj
    app.state.auth_limiter = RateLimiter(app.state.verdict.auth_rate_per_minute)
    ensure_admin(app.state.verdict)

    origins = [o.strip() for o in os.environ.get("VERDICT_CORS_ORIGINS", DEFAULT_CORS).split(",") if o.strip()]
    app.add_middleware(
        CORSMiddleware, allow_origins=origins, allow_methods=["*"], allow_headers=["*"],
    )
    # Body size limits, checked before any body is read or any login is checked.
    app.add_middleware(BodyLimitMiddleware, state=state_obj)

    # Login, signup and the account pages check the login themselves. Every
    # other /api route needs a logged-in, active account. /api/health and the
    # website files are open.
    app.include_router(accounts.router, prefix="/api")
    for r in (ask, review, knowledge, data, models, results, saved, arena_run, admin_stats):
        app.include_router(r.router, prefix="/api", dependencies=[Depends(current_user)])

    @app.get("/api/health")
    def health(request: Request) -> dict:
        s: AppState = request.app.state.verdict
        try:
            source = json.loads(THRESHOLDS_FILE.read_text(encoding="utf-8")).get("source", "")
        except Exception:
            source = "unreadable"
        # Only the preloaded databases: uploads belong to their users.
        dbs = {d.id: d.available for d in s.preloaded}
        mods = {m["id"]: m["reachable"] for m in models_json(s)}
        return {
            "ok": s.store.ok(),
            "app_db": s.store.ok(),
            "databases": dbs,
            "models": mods,
            "attempts": s.attempts,
            # True until the evaluation step writes measured thresholds.
            "thresholds_placeholder": source.upper().startswith("PLACEHOLDER"),
            "results_ready": s.results_file("results.json") is not None,
        }

    @app.get("/api/tested-trust")
    def public_tested_trust(request: Request) -> dict:
        """The published trust number, for the landing page. Open like /api/health:
        it holds only the measured rate and where it was measured, no user data."""
        return {"tested_trust": tested_trust(request.app.state.verdict)}

    if frontend_dist is not None and (frontend_dist / "index.html").is_file():
        _serve_frontend(app, frontend_dist)
    return app


def _monitor_loop(
    s: AppState, interval_s: float = 60.0, stop_event: threading.Event | None = None
) -> None:
    """Periodically check due scheduled monitors and detect metric anomalies."""
    ev = stop_event or threading.Event()
    while not ev.wait(interval_s):
        try:
            saved.run_due_monitors(s)
        except Exception:
            continue


def warm_databases(s: AppState) -> None:
    """Read every preloaded database file once, in the background.

    The first query on a large database file that is not yet in memory can
    take seconds while the file is read from disk (card_games: about 4 s,
    then 0.15 s). Reading the files once at start keeps the first questions
    inside the per-query time limit.
    """
    for d in s.preloaded:
        if d.engine != "sqlite" or not d.available:
            continue
        try:
            with open(d.path, "rb") as f:
                while f.read(8 * 1024 * 1024):
                    pass
        except OSError:
            continue


def _serve_frontend(app: FastAPI, dist: Path) -> None:
    """Serve the built website, sending unknown paths to index.html so the
    frontend's own routes (/ask, /review, ...) work on reload."""
    root = dist.resolve()

    @app.get("/{path:path}", include_in_schema=False)
    def frontend(path: str):
        if path.startswith("api/"):
            raise HTTPException(404, "Not found")
        f = (root / path).resolve()
        if path and f.is_file() and f.is_relative_to(root):
            return FileResponse(f)
        return FileResponse(root / "index.html")


app = create_app()
