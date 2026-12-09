"""POST /v1/verify: the trust engine for any agent or application.

    POST /v1/verify
    Authorization: Bearer <API key or login token>
    {"question": "What was net revenue last quarter?", "database_id": "olist",
     "candidate": {"type": "sql", "content": "SELECT ...", "metric_ids": ["net_revenue"]},
     "mode": "full", "context": {"source": "internal_analytics_agent"}}

The caller's org and role come only from the credential. The body has no org
field, and an unknown field is refused (422), so a client cannot name another
org. The candidate is checked like an answer of Verdict's own analyst: the
org's data policy and approved contracts, the AST, semantic and invariant
checks, a restricted run, and (``mode: "full"``) the independent challenger and
the evidence verifier. ``mode: "deterministic"`` runs no model; the agent checks
are then not required. Every verification stores an immutable receipt.

The response carries the decision and checks, never the query's rows.
"""

from __future__ import annotations

import time
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from verdict.agents.budget import ask_budget
from verdict.agents.pipeline import candidate_plan
from verdict.api.auth import require
from verdict.api.deps import get_database, state
from verdict.api.trustflow import org_of, run_trust
from verdict.rbac import VERIFY
from verdict.store.db import new_id

router = APIRouter()

Verifier = Annotated[dict, Depends(require(VERIFY))]

_ID = r"^[a-z][a-z0-9_]{0,62}$"


class Candidate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["sql"]
    content: str = Field(min_length=1, max_length=20_000)
    metric_ids: list[Annotated[str, Field(pattern=_ID)]] = Field(default_factory=list, max_length=20)


class VerifyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=1, max_length=2000)
    database_id: str = Field(min_length=1, max_length=200)
    candidate: Candidate
    mode: Literal["full", "deterministic"] = "full"
    #: free-form labels for the caller's own records; stored, never used for access
    context: dict[str, str] = Field(default_factory=dict, max_length=10)

    @field_validator("context")
    @classmethod
    def _small(cls, v: dict[str, str]) -> dict[str, str]:
        if any(len(k) > 50 or len(val) > 200 for k, val in v.items()):
            raise ValueError("context keys are at most 50 characters, values at most 200")
        return v


BUSY = "The server is busy with other verifications. Try again in a minute."


def public_detail(check: dict) -> str:
    """A check's detail as /v1/verify returns it: no row values (invariant failures
    name the rule, not the cells) and no raw database errors. The receipt keeps
    the full detail for the org's reviewers."""
    if check["status"] != "failed":
        return check["detail"]
    if check["category"] == "invariant":
        return "the result breaks this approved invariant"
    if check["name"] == "execution_ok":
        return "the query did not run"
    if check["name"] in ("numbers_grounded", "known_numbers"):
        return "the stated numbers do not match the data" if check["name"] == "numbers_grounded" \
            else "the answer contradicts an approved answer"
    return check["detail"]


def summary(decision: str, reasons: list[str], n_checks: int) -> str:
    if decision == "ALLOW":
        return f"All required checks passed ({n_checks} checks)."
    head = "; ".join(reasons[:2]) + (f" (+{len(reasons) - 2} more)" if len(reasons) > 2 else "")
    return ("Blocked: " if decision == "BLOCK" else "Needs review: ") + head


@router.post("/v1/verify")
def verify(body: VerifyRequest, request: Request, user: Verifier) -> dict:
    s = state(request)
    org = org_of(user)
    s.ask_limiter.check(user["id"])
    s.ask_limiter.check(f"org:{org}")           # every key and person of an org share this limit
    db = get_database(s, body.database_id, user)       # 404 unless the caller's org may use it
    if db.source == "upload" and db.org_id != user.get("org_id"):
        raise HTTPException(404, f"Unknown database: {db.id}")
    settings = s.settings()
    model = s.model(settings["model"]) if body.mode == "full" else None
    if body.mode == "full" and model is None:
        raise HTTPException(503, "No model is configured for the full verification; use mode \"deterministic\".")
    second = s.model(settings.get("second_model_id") or "") if settings.get("second_model") else None

    started = time.perf_counter()
    verification_id = new_id("ver")
    # Same capacity rules as Ask: a slot, and a time budget for the agents.
    if not s.ask_slots.acquire(timeout=s.queue_wait_s):
        raise HTTPException(503, BUSY)
    try:
        run = run_trust(
            s, user, db, body.question, model, second=second,
            candidate=candidate_plan(body.candidate.content, body.candidate.metric_ids),
            use_agents=body.mode == "full", budget=ask_budget(s.ask_timeout_s, s.agent_stage_shares),
            extra={"verification_id": verification_id, "mode": body.mode, "context": body.context},
        )
    finally:
        s.ask_slots.release()
    d = run.result.final_decision()
    checks = [{**c.as_dict(), "detail": public_detail(c.as_dict())} for c in d.checks]
    reasons = [f"{c['name']}: {c['detail']}" for c in checks if c["status"] == "failed"] + \
        [f"{n}: not run" for n in d.missing]
    return {
        "verification_id": verification_id,
        "decision": d.decision,
        "summary": summary(d.decision, reasons, len(checks)),
        "reasons": reasons,
        "checks": checks,
        "requires_human_review": d.decision == "REVIEW",
        "receipt_id": run.receipt["id"],
        "mode": body.mode,
        "latency_ms": int((time.perf_counter() - started) * 1000),
    }
