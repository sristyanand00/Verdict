"""/api/evaluations: run the benchmark and keep the results (Model Performance).

    GET  /evaluations/suites           the benchmark suites
    GET  /evaluations                  the org's runs, newest first (summary only)
    GET  /evaluations/{id}             one run with every case
    POST /evaluations/run              approver or owner: {suite, agents: "scripted" | "live"}

"scripted" runs Agents 2 and 3 from fixtures: repeatable and free, it measures
the deterministic trust engine and how agent evidence is combined. "live" uses
the configured model as Agents 2 and 3, and reports its tokens.
"""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from verdict.agents.provider import WriterProvider
from verdict.api.auth import current_user, require
from verdict.api.deps import state
from verdict.api.trustflow import org_of
from verdict.eval.benchmark import CASES, CATEGORIES, SUITE, run_benchmark
from verdict.rbac import RUN_EVALUATIONS

router = APIRouter()

CurrentUser = Annotated[dict, Depends(current_user)]
Runner = Annotated[dict, Depends(require(RUN_EVALUATIONS))]


class RunRequest(BaseModel):
    suite: Literal["shop-v1"] = SUITE
    agents: Literal["scripted", "live"] = "scripted"


def _view(row: dict, with_cases: bool = False) -> dict:
    out = {"id": row["id"], "suite": row["suite"], "created_at": row["created_at"], "user_id": row.get("user_id"),
           "summary": row["summary"]}
    if with_cases:
        out["cases"] = row.get("cases") or []
    return out


@router.get("/evaluations/suites")
def suites(user: CurrentUser) -> list[dict]:
    return [{"id": SUITE, "cases": len(CASES), "categories": list(CATEGORIES)}]


@router.get("/evaluations")
def list_runs(request: Request, user: CurrentUser) -> list[dict]:
    return [_view(r) for r in state(request).store.list_evaluations(org_of(user))]


@router.get("/evaluations/{evaluation_id}")
def get_run(evaluation_id: str, request: Request, user: CurrentUser) -> dict:
    row = state(request).store.get_evaluation(evaluation_id, org_of(user))
    if row is None:
        raise HTTPException(404, f"Unknown evaluation: {evaluation_id}")
    return _view(row, with_cases=True)


@router.post("/evaluations/run")
def run(body: RunRequest, request: Request, user: Runner) -> dict:
    s = state(request)
    org_of(user)
    provider = None
    if body.agents == "live":
        model = s.model(s.settings()["model"])
        if model is None:
            raise HTTPException(503, "No model is configured for a live evaluation.")
        provider = WriterProvider(s.writer_factory(model), name=model.id)
    report = run_benchmark(provider)
    data = report.as_dict()
    summary = {"agents": data["agents"], **data["metrics"]}
    return _view(s.store.add_evaluation(user["id"], body.suite, summary, data["cases"]), with_cases=True)
