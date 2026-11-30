"""/api/saved: answers the analyst keeps, and scheduled anomaly monitors.

Asking again is a normal ask (it costs prices.ask). The saved item then
points at the new ask, and ``changed`` / ``anomaly_detected`` report whether
the number shifted significantly from its baseline.
"""

from __future__ import annotations

import logging
from fastapi import APIRouter, Depends, HTTPException, Request

from verdict.api.auth import current_user, is_admin
from verdict.api.deps import get_database, run_sql, state
from verdict.api.present import answer_text
from verdict.api.routes.ask import own_ask_or_404, perform_ask
from verdict.api.schemas import SaveRequest, ScheduleRequest
from verdict.engine.monitor import compute_next_run
from verdict.engine.planner import rerun_saved_investigation
from verdict.engine.profiler import profile_database
from verdict.store.db import now

router = APIRouter()
log = logging.getLogger("verdict.api")


def _owner(user: dict) -> str | None:
    return None if is_admin(user) else user["id"]


def _saved_or_404(s, saved_id: str, user: dict) -> dict:
    item = s.store.get_saved(saved_id, _owner(user))
    if item is None:
        raise HTTPException(404, f"Unknown saved answer: {saved_id}")
    return item


@router.get("/saved")
def list_saved(request: Request, user: dict = Depends(current_user)) -> list[dict]:
    # The provider's Saved page shows their own items, like any analyst's.
    return state(request).store.list_saved(user["id"])


@router.post("/saved")
def save(body: SaveRequest, request: Request, user: dict = Depends(current_user)) -> dict:
    s = state(request)
    a = own_ask_or_404(s, body.ask_id, user)
    return s.store.add_saved(user["id"], a, body.name)


@router.delete("/saved/{saved_id}")
def delete(saved_id: str, request: Request, user: dict = Depends(current_user)) -> dict:
    s = state(request)
    _saved_or_404(s, saved_id, user)
    s.store.delete_saved(saved_id, _owner(user))
    return {"ok": True}


@router.put("/saved/{saved_id}/schedule")
def schedule(
    saved_id: str, body: ScheduleRequest, request: Request, user: dict = Depends(current_user)
) -> dict:
    s = state(request)
    _saved_or_404(s, saved_id, user)
    next_run = compute_next_run(body.cadence)
    return s.store.set_saved_schedule(saved_id, body.cadence, next_run)


@router.post("/saved/{saved_id}/rerun")
def rerun(saved_id: str, request: Request, user: dict = Depends(current_user)) -> dict:
    s = state(request)
    _saved_or_404(s, saved_id, user)
    old = s.store.get_saved(saved_id)
    prev = s.store.get_ask(old["ask_id"]) or {}
    resp = perform_ask(
        s, user, prev.get("question") or old.get("question") or old["name"],
        prev.get("database_id") or old.get("database_id"),
        prev.get("model"), fresh=True,
        mode=old.get("analysis_mode") or prev.get("analysis_mode") or "auto",
    )
    return s.store.update_saved_run(saved_id, resp)


def run_due_monitors(s, user_id: str | None = None) -> dict:
    """Re-execute due scheduled monitors read-only and flag metric anomalies."""
    due = s.store.list_due_saved(user_id=user_id)
    checked: list[dict] = []
    anomalies = 0
    for item in due:
        db_id = item.get("database_id")
        sql = item.get("sql") or ""
        mode = item.get("analysis_mode") or "direct"
        question = item.get("question") or item["name"]
        prev = s.store.get_ask(item["ask_id"]) or {}
        if not db_id or (not sql.strip() and mode != "investigation"):
            db_id = db_id or prev.get("database_id")
            sql = sql or prev.get("sql") or ""
            mode = prev.get("analysis_mode") or mode
        if not db_id or (not sql.strip() and mode != "investigation"):
            continue

        if mode == "investigation" and not s.investigation_enabled:
            continue  # its Python steps would run; the mode is switched off
        try:
            db = get_database(s, db_id)
            if mode == "investigation":
                inv = rerun_saved_investigation(
                    db.path,
                    question,
                    prev.get("steps") or [],
                    profile_database(db.path),
                )
                fake_ask = {
                    "ask_id": item["ask_id"],
                    "sql": inv.primary_sql or sql,
                    # Same rule as a live investigation: never Trusted without agreement.
                    "level": "review" if inv.rows else "reject",
                    "answer_text": inv.answer_text,
                    "analysis_mode": "investigation",
                    "created_at": now(),
                }
            else:
                r = run_sql(db, sql)
                if not r.ok:
                    fake_ask = {
                        "ask_id": item["ask_id"], "sql": sql, "level": "review",
                        "answer_text": None, "analysis_mode": "direct", "created_at": now(),
                    }
                else:
                    fake_ask = {
                        "ask_id": item["ask_id"], "sql": sql, "level": item["level"],
                        "answer_text": answer_text(r.columns, r.rows), "analysis_mode": "direct",
                        "created_at": now(),
                    }
        except Exception as e:
            log.warning("monitor check failed for %s: %s", item["id"], e)
            continue

        updated = s.store.update_saved_run(item["id"], fake_ask)
        if updated:
            checked.append(updated)
            if updated.get("anomaly_detected"):
                anomalies += 1
    return {"checked": len(checked), "anomalies": anomalies, "items": checked}


@router.post("/saved/check-due")
def check_due(request: Request, user: dict = Depends(current_user)) -> dict:
    s = state(request)
    owner = None if is_admin(user) else user["id"]
    return run_due_monitors(s, user_id=owner)
