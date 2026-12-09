"""The Verdict API server.

    uvicorn verdict.api.main:app --port 8000

All routes live under /api (contract: docs/API.md). The frontend never talks
to a model or a database directly; only this server does.

If the frontend has been built (frontend/dist), the server also serves it,
so on demo day one process on one address runs the whole product.
"""

from __future__ import annotations

import hmac
import logging
import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse

from verdict.api.auth import RateLimiter, bearer_token, current_user
from verdict.api.deps import tested_trust
from verdict.api.limits import BodyLimitMiddleware
from verdict.api.logs import install_logging
from verdict.api.observability import METRICS, ObservabilityMiddleware, cors_origins
from verdict.api.readiness import purge_audit_events, readiness, startup_problems
from verdict.api.routes import (
    accounts,
    admin_stats,
    agents,
    arena_run,
    ask,
    audit,
    connections,
    contracts,
    data,
    evaluations,
    knowledge,
    models,
    org,
    profiles,
    receipts,
    results,
    review,
    saved,
    sso,
    verify,
)
from verdict.api.routes.accounts import ensure_admin
from verdict.api.routes.models import models_json
from verdict.api.sso import SsoConfig
from verdict.api.state import AppState
from verdict.config import REPO_ROOT
from verdict.engine.trust import DECISION_RULES_VERSION
from verdict.store.scope import SYSTEM, ScopeMiddleware, use_scope

log = logging.getLogger(__name__)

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
    install_logging()                          # credentials never reach the logs
    state_obj = app_state or AppState.from_env()
    sso_config = SsoConfig.from_env()          # single sign-on providers (verdict/api/sso.py)
    if app_state is None:                      # configured from the environment: refuse a broken setup
        problems = startup_problems(state_obj) + sso_config.problems
        if problems:
            state_obj.store.close()
            raise RuntimeError("Verdict will not start: " + "; ".join(problems))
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
            if app_state is None:      # this app opened the store, so it closes it (the PostgreSQL pool)
                state_obj.store.close()

    app = FastAPI(title="Verdict API", version="1.1.0", lifespan=lifespan)
    app.state.verdict = state_obj
    app.state.auth_limiter = RateLimiter(app.state.verdict.auth_rate_per_minute)
    app.state.sso = sso_config
    ensure_admin(app.state.verdict)

    origins = cors_origins(os.environ.get("VERDICT_CORS_ORIGINS", DEFAULT_CORS))   # refuses "*"
    app.add_middleware(
        CORSMiddleware, allow_origins=origins, allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Request-ID"], expose_headers=["X-Request-ID"],
    )
    # Body size limits, checked before any body is read or any login is checked.
    app.add_middleware(BodyLimitMiddleware, state=state_obj)
    # One tenant-scope holder per request, filled by current_user.
    app.add_middleware(ScopeMiddleware)
    # Outermost: request id, security headers and metrics on every response,
    # including CORS preflights and body-size refusals.
    app.add_middleware(ObservabilityMiddleware)
    _pool_timeout_handler(app)
    _roster_error_handler(app)

    # Login, signup and the account pages check the login themselves. Every
    # other /api route needs a logged-in, active account. /api/health and the
    # website files are open.
    app.include_router(accounts.router, prefix="/api")
    app.include_router(sso.router, prefix="/api")        # the SSO login flow; owner routes check the login
    for r in (ask, review, knowledge, contracts, agents, receipts, org, evaluations, data, models, results, saved,
              arena_run, admin_stats, profiles, audit, connections):
        app.include_router(r.router, prefix="/api", dependencies=[Depends(current_user)])
    # The external verification API: versioned, outside /api, same credentials (login or API key).
    app.include_router(verify.router, dependencies=[Depends(current_user)])

    @app.get("/api/health")
    def health(request: Request) -> dict:
        s: AppState = request.app.state.verdict
        # Only the preloaded databases: uploads belong to their users.
        dbs = {d.id: d.available for d in s.preloaded}
        mods = {m["id"]: m["reachable"] for m in models_json(s)}
        db_ok = s.store.ok()
        return {
            "ok": db_ok,
            "app_db": db_ok,
            "app_db_engine": "postgresql" if s.store.path is None else "sqlite",
            "databases": dbs,
            "models": mods,
            "trust_rules": DECISION_RULES_VERSION,
            "results_ready": s.results_file("results.json") is not None,
        }

    @app.get("/health")
    def liveness(request: Request) -> JSONResponse:
        """For load balancers and uptime checks: the service and its app database.
        No login, no details beyond up or down; 503 when the database is down."""
        db_ok = request.app.state.verdict.store.ok()
        return JSONResponse({"status": "ok" if db_ok else "degraded", "database": "ok" if db_ok else "down",
                             "trust_rules": DECISION_RULES_VERSION}, status_code=200 if db_ok else 503)

    @app.get("/ready")
    def ready(request: Request) -> JSONResponse:
        """For orchestrators: ready to take traffic (database up, migrations applied, a model
        configured, connection secrets readable). Booleans only, no login."""
        ok, checks = readiness(request.app.state.verdict)
        return JSONResponse({"ready": ok, "checks": checks}, status_code=200 if ok else 503)

    metrics_on =os.environ.get("VERDICT_METRICS", "on").strip().lower() not in ("0", "off", "false", "no")
    metrics_token = os.environ.get("VERDICT_METRICS_TOKEN", "").strip()

    @app.get("/metrics", include_in_schema=False)
    def metrics(request: Request) -> PlainTextResponse:
        """Prometheus text format. Counts and timings only: no user, org, question or SQL.
        VERDICT_METRICS=off removes it; VERDICT_METRICS_TOKEN requires that bearer token."""
        if not metrics_on:
            raise HTTPException(404, "Not found")
        if metrics_token:
            sent = bearer_token(request) or ""
            if not hmac.compare_digest(sent.encode(), metrics_token.encode()):
                raise HTTPException(401, "A metrics token is required.")
        return PlainTextResponse(METRICS.render(request.app.state.verdict.store.pool_stats()),
                                 media_type="text/plain; version=0.0.4; charset=utf-8")

    @app.get("/api/tested-trust")
    def public_tested_trust(request: Request) -> dict:
        """The published trust number, for the landing page. Open like /api/health:
        it holds only the measured rate and where it was measured, no user data."""
        return {"tested_trust": tested_trust(request.app.state.verdict)}

    if frontend_dist is not None and (frontend_dist / "index.html").is_file():
        _serve_frontend(app, frontend_dist)
    return app


def _roster_error_handler(app: FastAPI) -> None:
    """An agent configuration that breaks the org's policy: 409 with the reason, never a weaker setup."""
    from verdict.agents.roster import RosterError

    @app.exception_handler(RosterError)
    async def _roster(_request: Request, exc: RosterError) -> JSONResponse:
        return JSONResponse({"detail": f"Agent configuration refused: {exc}. You were not charged."},
                            status_code=409)


def _pool_timeout_handler(app: FastAPI) -> None:
    """No free app-database connection in time: 503 with Retry-After, not 500."""
    try:
        from psycopg_pool import PoolTimeout
    except ImportError:   # SQLite deployments do not install it
        return

    @app.exception_handler(PoolTimeout)
    async def _busy(_request: Request, _exc: PoolTimeout) -> JSONResponse:
        log.warning("app database pool exhausted")
        return JSONResponse({"detail": "The service is busy. Try again in a moment. You were not charged."},
                            status_code=503, headers={"Retry-After": "2"})


def _monitor_loop(
    s: AppState, interval_s: float = 60.0, stop_event: threading.Event | None = None
) -> None:
    """Periodically check due scheduled monitors and detect metric anomalies."""
    ev = stop_event or threading.Event()
    while not ev.wait(interval_s):
        try:
            with use_scope(SYSTEM):   # every org's due monitors, then audit retention
                saved.run_due_monitors(s)
                purge_audit_events(s.store)
        except Exception as e:  # noqa: BLE001  (the scheduler thread must outlive any one sweep)
            # the type only: a driver message can quote row values
            log.warning("monitor sweep failed: %s", type(e).__name__)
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
