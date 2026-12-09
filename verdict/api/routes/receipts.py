"""/api/receipts: audit receipts of trust decisions, and approval of REVIEW ones.

    GET  /receipts?approval_status=pending&limit=100
    GET  /receipts/{id}
    POST /receipts/{id}/resolve    {"approve": true|false, "note"?}

Receipts belong to an org. Approvers and owners (and the provider) see all of
the org's receipts; others see their own. Only a REVIEW receipt that is still
pending can be resolved, once, by an approver or owner, and not by the person
who asked when the org has another approver or owner. Receipts are
never edited or deleted otherwise (the database refuses it).
"""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from verdict.api.audit_log import audit
from verdict.api.auth import current_user
from verdict.api.deps import state
from verdict.rbac import RESOLVE_REVIEW, can

router = APIRouter()

CurrentUser = Annotated[dict, Depends(current_user)]


class ResolveRequest(BaseModel):
    approve: bool
    note: str | None = Field(default=None, max_length=2000)


def _org(user: dict) -> str:
    org = user.get("org_id")
    if not org:
        raise HTTPException(403, "Your account is not in an organization.")
    return org


def _sees_org(user: dict) -> bool:
    return can(user, RESOLVE_REVIEW)


def _view(r: dict) -> dict:
    keys = ("id", "user_id", "ask_id", "decision", "approval_status", "approved_by", "approved_at",
            "approval_note", "created_at", "payload_sha256", "payload")
    return {k: r.get(k) for k in keys}


def _own_receipt(s, receipt_id: str, user: dict) -> dict:
    r = s.store.get_receipt(receipt_id, _org(user))
    if r is None or (not _sees_org(user) and r["user_id"] != user["id"]):
        raise HTTPException(404, f"Unknown receipt: {receipt_id}")
    return r


@router.get("/receipts")
def list_receipts(
    request: Request, user: CurrentUser,
    approval_status: Literal["pending", "approved", "rejected", "not_required"] | None = None,
    limit: int = 100,
) -> list[dict]:
    s = state(request)
    rows = s.store.list_receipts(_org(user), max(1, min(limit, 500)),
                                 user_id=None if _sees_org(user) else user["id"], approval_status=approval_status)
    return [_view(r) for r in rows]


@router.get("/receipts/{receipt_id}")
def get_receipt(receipt_id: str, request: Request, user: CurrentUser) -> dict:
    return _view(_own_receipt(state(request), receipt_id, user))


@router.post("/receipts/{receipt_id}/resolve")
def resolve(receipt_id: str, body: ResolveRequest, request: Request, user: CurrentUser) -> dict:
    s = state(request)
    r = _own_receipt(s, receipt_id, user)
    if not can(user, RESOLVE_REVIEW):
        raise HTTPException(403, "Only an approver or owner of your organization can approve or reject a review.")
    if r["user_id"] == user["id"] and s.store.count_org_approvers(_org(user)) > 1:
        raise HTTPException(403, "Another approver or owner of your organization must review your own request.")
    try:
        done = s.store.resolve_receipt(receipt_id, _org(user), user["id"], body.approve, body.note)
    except ValueError as e:
        raise HTTPException(409, str(e)) from None
    if done is None:
        raise HTTPException(404, f"Unknown receipt: {receipt_id}")
    audit(s.store, user, "receipt.approve" if body.approve else "receipt.reject", receipt_id,
          {"receipt_id": receipt_id, "decision": done.get("decision")})
    return _view(done)
