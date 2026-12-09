"""The org's audit log: GET /api/audit (owners and approvers; the org's own events only)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from verdict.api.auth import require
from verdict.api.deps import state
from verdict.api.trustflow import org_of
from verdict.rbac import READ_AUDIT

router = APIRouter()
Reader = Annotated[dict, Depends(require(READ_AUDIT))]


@router.get("/audit")
def list_audit(
    request: Request, user: Reader, limit: int = Query(100, ge=1, le=1000),
    action: str = Query("", max_length=40, pattern=r"^[a-z.]*$"),
) -> dict:
    """Newest first. ``action``: a prefix such as ``profile.`` or ``connection.``."""
    s = state(request)
    try:
        rows = s.store.list_audit_events(org_of(user), limit, action)
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    keys = ("id", "actor", "action", "target", "detail", "request_id", "at")
    return {"events": [{k: r.get(k) for k in keys} for r in rows]}
