"""/api/review: the analyst's review queue.

Every ask that is not Trusted lands here, and so does a Trusted answer the
analyst flags as wrong. Resolving an item:

    approve   the draft SQL is right (or the SQL sent with the request)
    fix       the analyst's edited SQL is right
    reject    it cannot be answered; the note says why

Approve and fix re-run the SQL through the verifier, then save it as an
approved example (used in future prompts and in the conflict check) and,
if asked, as a known number.

Knowledge is shared by every user of a database, so it is only written by
someone allowed to change it (Database.knowledge_editable_by): the provider
on a shared database, the owner on an upload. Anyone else still resolves
their own item; the answer is kept on the item, not added to the knowledge.
"""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Request

from verdict.api.auth import current_user, is_admin
from verdict.api.deps import get_database, require_knowledge_write, run_sql, state
from verdict.api.present import json_rows, result_json
from verdict.api.schemas import KnownNumberIn, MeaningIn, ResolveRequest

router = APIRouter()


def _summary(item: dict) -> dict:
    resp = item.get("response") or {}
    return {
        "review_id": item["id"],
        "ask_id": item["ask_id"],
        "question": item["question"],
        "database_id": item["database_id"],
        "level": item["level"],
        "reasons": resp.get("reasons", []),
        "source": item["source"],          # auto, or flagged by the analyst
        "status": item["status"],          # open, approved, fixed, rejected
        "created_at": item["created_at"],
        "resolved_at": item["resolved_at"],
    }


def _item_view(s, item: dict) -> dict:
    ask = s.store.get_ask(item["ask_id"])
    return {
        "review_id": item["id"],
        "source": item["source"],
        "status": item["status"],
        "final_sql": item["final_sql"],
        "final_columns": item["final_columns"],
        "final_rows": item["final_rows"],
        "note": item["note"],
        "created_at": item["created_at"],
        "resolved_at": item["resolved_at"],
        "ask": ask,
    }


@router.get("/review")
def list_items(
    request: Request, status: str | None = "open", level: str | None = None,
    database_id: str | None = None, user: dict = Depends(current_user),
) -> dict:
    s = state(request)
    owner = None if is_admin(user) else user["id"]
    items = s.store.list_review_items(status or None, level, database_id, owner)
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    by_level = s.store.count_asks_since(today, owner)
    asked = sum(by_level.values())
    return {
        "items": [_summary(i) for i in items],
        "open_counts": s.store.review_counts(owner),     # {"review": 4, "reject": 3}
        "today": {
            "asked": asked,
            "trusted": by_level.get("trusted", 0),
            "review": by_level.get("review", 0),
            "reject": by_level.get("reject", 0),
        },
    }


def _item_or_404(s, item_id: str, user: dict) -> dict:
    """The item, if it belongs to ``user`` (or ``user`` is the provider). 404 otherwise."""
    item = s.store.get_review_item(item_id)
    if item is None or (not is_admin(user) and (
        item.get("user_id") != user["id"] or item.get("org_id") != user.get("org_id")
    )):
        raise HTTPException(404, f"Unknown review item: {item_id}")
    return item


@router.get("/review/{item_id}")
def get_item(item_id: str, request: Request, user: dict = Depends(current_user)) -> dict:
    s = state(request)
    return _item_view(s, _item_or_404(s, item_id, user))


def approve_with_sql(
    s, item: dict, ask: dict, sql: str, status: str, note: str | None,
    meaning: MeaningIn | None, known: KnownNumberIn | None, user: dict | None,
) -> dict:
    """Run ``sql``, save it as the approved answer, and close the item.

    The approved example, known number and meaning are written only if
    ``user`` may change this database's knowledge. Asking to save a meaning
    or a known number without that right is a 403, checked before anything
    changes.
    """
    if item["status"] != "open":
        raise HTTPException(409, f"This item is already {item['status']}.")
    from verdict.api.trustflow import run_permitted_sql

    db = get_database(s, ask["database_id"])
    can_write = db.knowledge_editable_by(user)
    if (meaning is not None or known is not None) and not can_write:
        require_knowledge_write(db, user)
    # Under the caller's data policy, like any SQL a person types.
    r = run_permitted_sql(s, user, db, sql) if user is not None else run_sql(db, sql)
    if not r.ok:
        raise HTTPException(400, {"message": "The SQL did not run.", "result": result_json(r)})

    cols, rows = list(r.columns), json_rows(r.rows, limit=10_000)
    if can_write:
        s.store.add_example(db.id, ask["question"], sql, cols, rows, from_review_id=item["id"])
        if known is not None:
            s.store.add_known_number(db.id, known.name, ask["question"], sql, cols, rows)
        if meaning is not None:
            s.store.add_meaning(db.id, meaning.term, meaning.definition, meaning.sql_hint)
    updated = s.store.resolve_review_item(item["id"], status, sql, cols, rows, note)
    if updated is None:   # deleted meanwhile
        raise HTTPException(404, f"Unknown review item: {item['id']}")
    s.store.add_event(ask["ask_id"], "analyst", status, note)
    return {**_item_view(s, updated), "knowledge_saved": can_write}


@router.post("/review/{item_id}/resolve")
def resolve(
    item_id: str, body: ResolveRequest, request: Request, user: dict = Depends(current_user)
) -> dict:
    s = state(request)
    item = _item_or_404(s, item_id, user)
    ask = s.store.get_ask(item["ask_id"])
    if ask is None:   # the ask was deleted with its database
        raise HTTPException(404, f"Unknown review item: {item_id}")

    if body.action == "reject":
        if item["status"] != "open":
            raise HTTPException(409, f"This item is already {item['status']}.")
        if body.save_meaning is not None:
            require_knowledge_write(get_database(s, ask["database_id"]), user)
            s.store.add_meaning(ask["database_id"], body.save_meaning.term,
                                body.save_meaning.definition, body.save_meaning.sql_hint)
        updated = s.store.resolve_review_item(item_id, "rejected", None, None, None, body.note)
        if updated is None:
            raise HTTPException(404, f"Unknown review item: {item_id}")
        s.store.add_event(item["ask_id"], "analyst", "rejected", body.note)
        return _item_view(s, updated)

    if body.action == "fix":
        if not body.sql or not body.sql.strip():
            raise HTTPException(400, "A fix needs the corrected SQL.")
        sql, status = body.sql, "fixed"
    else:
        sql, status = (body.sql or ask.get("sql") or ""), "approved"
        if not sql.strip():
            raise HTTPException(400, "There is no draft SQL to approve. Send the SQL, or use fix.")
    return approve_with_sql(
        s, item, ask, sql, status, body.note, body.save_meaning, body.save_known_number, user
    )
