"""/api/knowledge: meanings, approved examples and known numbers."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request

from verdict.api.auth import admin_user, current_user
from verdict.api.deps import get_database, require_knowledge_write, run_sql, state
from verdict.api.present import json_rows, result_json
from verdict.api.schemas import NewMeaningRequest
from verdict.engine.knowledge import same_answer
from verdict.engine.profiler import profile_database
from verdict.engine.semantic import discover_metrics

router = APIRouter()


@router.get("/knowledge/suggestions")
def suggest_metrics(database_id: str, request: Request, user: dict = Depends(current_user)) -> list[dict]:
    """Propose canonical domain metrics and join hints from the profiled database schema."""
    s = state(request)
    db = get_database(s, database_id, user)
    if db.engine != "sqlite":
        return []
    prof = profile_database(db.path)
    existing = s.store.knowledge(db.id).get("meanings", [])
    return discover_metrics(prof, existing_meanings=existing)


@router.get("/knowledge")
def get_knowledge(database_id: str, request: Request, user: dict = Depends(current_user)) -> dict:
    s = state(request)
    if s.database(database_id, user) is None:
        raise HTTPException(404, f"Unknown database: {database_id}")
    return s.store.knowledge(database_id)


@router.post("/knowledge/meanings")
def add_meaning(body: NewMeaningRequest, request: Request, user: dict = Depends(current_user)) -> dict:
    s = state(request)
    db = s.database(body.database_id, user)
    if db is None:
        raise HTTPException(404, f"Unknown database: {body.database_id}")
    require_knowledge_write(db, user)
    return s.store.add_meaning(body.database_id, body.term, body.definition, body.sql_hint)


@router.delete("/knowledge/{kind}/{item_id}")
def delete(kind: str, item_id: str, request: Request, _: dict = Depends(admin_user)) -> dict:
    """Knowledge is shared by everyone on a database, so only the provider deletes it."""
    try:
        deleted = state(request).store.delete_knowledge(kind, item_id)
    except ValueError:
        raise HTTPException(400, "kind must be meanings, examples or known") from None
    if not deleted:
        raise HTTPException(404, f"Not found: {kind}/{item_id}")
    return {"ok": True}


@router.post("/knowledge/known/{item_id}/recheck")
def recheck(item_id: str, request: Request, user: dict = Depends(current_user)) -> dict:
    """Run a known number's SQL again and say whether the answer changed."""
    s = state(request)
    k = s.store.get_known_number(item_id)
    # One answer for "no such id" and "not yours", so ids cannot be probed.
    db = s.database(k["database_id"], user) if k is not None else None
    if k is None or db is None:
        raise HTTPException(404, f"Unknown known number: {item_id}")
    r = run_sql(get_database(s, db.id, user), k["sql"])
    unchanged = r.ok and same_answer(r, k["columns"], k["value"], k["sql"])
    s.store.mark_known_checked(item_id, unchanged)
    return {
        "ok": unchanged,
        "changed": r.ok and not unchanged,
        "saved_value": k["value"],
        "value_now": json_rows(r.rows) if r.ok else None,
        "result": result_json(r),
    }
