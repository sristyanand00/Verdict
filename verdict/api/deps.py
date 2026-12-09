"""Small helpers shared by the routes."""

from __future__ import annotations

import os

from fastapi import HTTPException, Request

from verdict.api.state import AppState, Database
from verdict.verifier.execute import QUERY_TIMEOUT_S
from verdict.verifier.pool import execute_isolated
from verdict.verifier.types import ExecutionResult

#: Per-query limit on tenant connections (warehouses answer in seconds, not milliseconds).
CONNECTION_TIMEOUT_S = float(os.environ.get("VERDICT_CONNECTION_QUERY_TIMEOUT_S", "30"))


def state(request: Request) -> AppState:
    return request.app.state.verdict


def get_database(s: AppState, db_id: str, user: dict | None = None) -> Database:
    """The database, if ``user`` may use it. Another user's upload is 404."""
    db = s.database(db_id, user)
    if db is None:
        raise HTTPException(404, f"Unknown database: {db_id}")
    if not db.available:
        raise HTTPException(409, f"Database file is missing: {db.name}")
    return db


SHARED_KNOWLEDGE_MESSAGE = (
    "This database is shared, so only the provider can change what Verdict knows about it. "
    "Your answer is still saved in your review queue."
)


def require_knowledge_write(db: Database, user: dict | None) -> None:
    """403 unless ``user`` may change the knowledge of ``db`` (see Database.knowledge_editable_by)."""
    if not db.knowledge_editable_by(user):
        raise HTTPException(403, SHARED_KNOWLEDGE_MESSAGE)


def run_sql(db: Database, sql: str, timeout_s: float | None = None) -> ExecutionResult:
    """Every query from the API goes through a read-only path: the isolated SQLite verifier,
    or the engine's connector (which refuses anything but one read-only query first)."""
    from verdict.api.observability import record_db_query

    if db.connector_factory is not None:              # a tenant connection
        try:
            res = db.connector_factory().execute(sql, timeout_s=timeout_s or CONNECTION_TIMEOUT_S)
        except Exception as e:  # noqa: BLE001  (no key, unknown connection, driver missing: an error result)
            from verdict.redact import redact

            res = ExecutionResult(status="error", error=redact(f"{type(e).__name__}: {e}")[:300])
    elif db.engine != "sqlite":
        from verdict.connectors import get_connector

        target = db.dsn or db.path
        res = get_connector(target, engine=db.engine).execute(sql, timeout_s=QUERY_TIMEOUT_S)
    else:
        res = execute_isolated(sql, db.path, QUERY_TIMEOUT_S)
    record_db_query(db.engine, res.status, res.elapsed_ms)
    return res


def tested_trust(s: AppState) -> dict | None:
    """The tested-trust line, from results.json once the evaluation step writes it."""
    results = s.results_file("results.json")
    return results.get("tested_trust") if isinstance(results, dict) else None
