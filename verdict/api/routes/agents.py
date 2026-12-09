"""/api/agents/run: the three-agent pipeline and trust decision on one question.

Admin only: the inspection view of the pipeline (every agent's output, every
check). Analysts get the same pipeline through /api/ask; external agents
through /v1/verify. Every run stores an immutable receipt.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request

from verdict.api.auth import admin_user
from verdict.api.deps import get_database, state
from verdict.api.present import result_json
from verdict.api.schemas import AgentRunRequest
from verdict.api.trustflow import org_of, relationships, run_trust

__all__ = ["relationships", "router"]

router = APIRouter()

AdminUser = Annotated[dict, Depends(admin_user)]


@router.post("/agents/run")
def run_agents(body: AgentRunRequest, request: Request, user: AdminUser) -> dict:
    s = state(request)
    org = org_of(user)
    settings = s.settings()
    db = get_database(s, body.database_id or settings["database_id"], user)
    # The provider sees every org's uploads, but runs agents only on its own
    # org's data: another org's schema must not meet this org's contracts.
    if db.source == "upload" and db.org_id != org:
        raise HTTPException(404, f"Unknown database: {db.id}")
    model = s.model(body.model or settings["model"])
    if model is None:
        raise HTTPException(400, f"Unknown model: {body.model}")
    second = s.model(settings.get("second_model_id") or "") if settings.get("second_model") else None

    run = run_trust(s, user, db, body.question, model, second=second)
    result = run.result
    out = result.to_dict()
    out["receipt_id"] = run.receipt["id"]
    out["approval_status"] = run.receipt["approval_status"]
    # A BLOCK releases no result; anything else returns the rows (REVIEW is a draft).
    out["execution"] = (result_json(result.execution)
                        if result.execution is not None and result.final_decision().decision != "BLOCK" else None)
    return out
