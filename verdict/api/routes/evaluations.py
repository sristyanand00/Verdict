"""/api/evaluations: run the benchmark and keep the results (Model Performance).

    GET  /evaluations/suites           the benchmark suites
    GET  /evaluations                  the org's runs, newest first (summary only)
    GET  /evaluations/{id}             one run with every case
    POST /evaluations/run              approver or owner: {suite, agents: "scripted" | "live", split}

Suites:

* ``shop-v1`` (verdict/eval/benchmark.py): 31 verification cases with a given SQL each.
  "scripted" runs Agents 2 and 3 from fixtures: repeatable and free, it measures the
  deterministic trust engine and how agent evidence is combined. "live" uses the
  configured model as Agents 2 and 3, and reports its tokens.
* ``demo_shop_v1`` (verdict/eval/pipeline_eval.py): the DemoShop exam, ~105 business
  questions with an answer key, through the whole pipeline including Agent 1.
  "scripted" answers with the reference queries (it measures the engine and the
  scoring); "live" uses the org's roster (its active profile, else the deployment's
  agent models). ``split``: "test" (the reported numbers), "dev" or "all". A live run
  of the whole split takes as long as ~70 asks; it runs inside the request.
"""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from verdict.agents.provider import WriterProvider
from verdict.api.auth import current_user, require
from verdict.api.deps import state
from verdict.api.trustflow import org_of
from verdict.eval import pipeline_eval
from verdict.eval.benchmark import CASES, CATEGORIES, SUITE, run_benchmark
from verdict.rbac import RUN_EVALUATIONS

router = APIRouter()

CurrentUser = Annotated[dict, Depends(current_user)]
Runner = Annotated[dict, Depends(require(RUN_EVALUATIONS))]


class RunRequest(BaseModel):
    suite: Literal["shop-v1", "demo_shop_v1"] = SUITE
    agents: Literal["scripted", "live"] = "scripted"
    #: demo_shop_v1 only: which questions run
    split: Literal["test", "dev", "all"] = "test"


def _view(row: dict, with_cases: bool = False) -> dict:
    out = {"id": row["id"], "suite": row["suite"], "created_at": row["created_at"], "user_id": row.get("user_id"),
           "summary": row["summary"]}
    if with_cases:
        out["cases"] = row.get("cases") or []
    return out


@router.get("/evaluations/suites")
def suites(user: CurrentUser) -> list[dict]:
    exam = pipeline_eval.load_questions()
    return [{"id": SUITE, "cases": len(CASES), "categories": list(CATEGORIES)},
            {"id": pipeline_eval.SUITE, "cases": sum(q.split == "test" for q in exam), "items": len(exam),
             "categories": list(pipeline_eval.CATEGORIES), "splits": {sp: sum(q.split == sp for q in exam)
                                                                      for sp in pipeline_eval.SPLITS}}]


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
    if body.suite == pipeline_eval.SUITE:
        return _run_exam(s, user, body)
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


def _run_exam(s, user: dict, body: RunRequest) -> dict:
    """The DemoShop exam (verdict/eval/pipeline_eval.py) on the server's DemoShop file."""
    from verdict.agents.roster import RosterError

    providers = roster = None
    if body.agents == "live":
        try:
            providers, roster = pipeline_eval.live_agents(s, user)
        except (RuntimeError, RosterError) as e:
            raise HTTPException(503, f"No live evaluation: {e}") from None
    try:
        report = pipeline_eval.run_for_server(s, split=body.split, providers=providers, roster=roster)
    except ValueError as e:          # a stale answer key or an invalid exam: never score with it
        raise HTTPException(409, f"The DemoShop exam cannot run: {e}") from None
    return _view(s.store.add_evaluation(user["id"], body.suite, report.api_summary(), report.api_cases()),
                 with_cases=True)
