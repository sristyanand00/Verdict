"""The three-agent pipeline for one question, ending in a trust decision.

    result = asyncio.run(run_pipeline(ctx, Providers.same(provider), execute))
    result.decision.decision        # "ALLOW", "REVIEW" or "BLOCK"

Order (the order is the design):

1. Agent 1 (primary analyst) and Agent 2 step 1 (independent challenger) run
   at the same time. Agent 2's step takes only the context: its function has
   no parameter through which Agent 1's plan could reach it, and its prompt
   is built before the plan exists.
2. Agent 2's reading is frozen and its SHA-256 recorded; only then is it
   compared with Agent 1's plan (Agent 2 step 2).
3. The deterministic trust engine on the plan's SQL (verdict/trust/engine.py):
   policy (read-only, permitted tables and columns, joins, bounds), semantics
   against the approved contracts, then, only if nothing blocked, the
   restricted run and the contracts' invariants.
4. Agent 3 (evidence verifier) judges the answer against the query, the
   approved contracts, the review, the checks and the returned rows.
5. Checks on Agent 3's report: the numbers it states appear in the data, and it
   does not call an answer supported while a check failed.
6. ``decide`` (verdict/engine/trust.py) over every check: ALLOW / REVIEW / BLOCK.

Agent outputs become checks like any other evidence; they can hold a decision
at REVIEW, never lift it to ALLOW alone. Each agent call has a deadline and a
cancel event: on timeout the call is cancelled, not left running. A failing
agent is recorded and the pipeline goes on as far as it can.

Cancellation: ``run_pipeline(..., cancel=event)`` takes the ask's own cancel
event (set when the client goes away or the ask's outer deadline passes). Every
agent call in flight sees it within ``CANCEL_POLL_S`` (its own cancel event is
set, so the provider stops waiting), no later stage starts, and the result is
marked ``cancelled``. A cancelled run is not a verdict: callers must not charge,
cache or receipt it (verdict/api/trustflow.py raises ``Cancelled``).

Time: with a ``Budget`` (verdict/agents/budget.py) each stage (1: analyst and
challenger view, 2: review, 4: verifier) gets its share of the time still left,
so a fast stage leaves more for the later ones. Without one, every call gets
``agent_timeout_s``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any, TypeVar

from pydantic import BaseModel

from verdict.agents.budget import Budget, Stage
from verdict.agents.context import AgentContext
from verdict.agents.prompts import (
    EVIDENCE_ROWS,
    Prompt,
    analyst_prompt,
    challenger_review_prompt,
    challenger_view_prompt,
    verifier_prompt,
)
from verdict.agents.provider import Provider, RetryingProvider, StructuredOutputError, structured
from verdict.agents.schemas import (
    AnalystPlan,
    ChallengerReview,
    ChallengerView,
    VerifierReport,
)
from verdict.engine.trust import (
    Check,
    TrustDecision,
    decide,
    failed,
    passed,
    required_checks,
)
from verdict.redact import redact
from verdict.trust.engine import Evaluation, assess, run_assessed
from verdict.trust.execute import ExecutionRefused
from verdict.verifier.types import ExecutionResult

T = TypeVar("T", bound=BaseModel)
Executor = Callable[[str], ExecutionResult]

DEFAULT_AGENT_TIMEOUT_S = 120.0
#: How often an agent call in flight checks the ask's cancel event, in seconds.
CANCEL_POLL_S = 0.05
#: The error of an agent call stopped because the whole ask was cancelled.
CANCELLED = "cancelled"
#: Extra tries per agent call after a transient provider failure (VERDICT_AGENT_RETRIES).
TRANSIENT_RETRIES = int(os.environ.get("VERDICT_AGENT_RETRIES", "1"))

#: Agent and evidence checks that must pass, besides the engine's, for ALLOW.
AGENT_REQUIRED = ("analyst_plan", "approved_metrics", "challenger_view", "challenger_review",
                  "verifier_supported", "numbers_grounded", "verifier_consistent")


@dataclass(frozen=True)
class Providers:
    """One provider per role. Different vendors for Agent 2 reduce shared blind spots.
    Give each role its own instance when a provider keeps state (a chat session)."""

    analyst: Provider
    challenger: Provider
    verifier: Provider

    @classmethod
    def same(cls, p: Provider) -> Providers:
        """One stateless provider for every role (tests, simple setups)."""
        return cls(p, p, p)


@dataclass(frozen=True)
class AgentCall:
    agent: str
    prompt_version: str
    provider: str
    prompt_sha256: str
    attempts: int
    ok: bool
    error: str | None
    started_at: float          # time.monotonic(), for ordering
    finished_at: float
    #: sha256 of the validated output (JSON), binding the receipt to what the agent said
    output_sha256: str | None = None
    #: extra tries after transient provider failures (rate limit, 5xx, dropped connection)
    transient_retries: int = 0


@dataclass
class PipelineResult:
    plan: AnalystPlan | None = None
    challenger_view: ChallengerView | None = None
    challenger_view_sha256: str | None = None
    challenger_review: ChallengerReview | None = None
    evaluation: Evaluation | None = None
    verifier: VerifierReport | None = None
    checks: list[Check] = field(default_factory=list)
    calls: list[AgentCall] = field(default_factory=list)
    decision: TrustDecision | None = None
    dropped_contracts: list[str] = field(default_factory=list)
    #: the ask's cancel event was set: later stages did not run, and this is not a verdict
    cancelled: bool = False

    @property
    def execution(self) -> ExecutionResult | None:
        return self.evaluation.execution if self.evaluation else None

    @property
    def needs_review(self) -> bool:
        return self.decision is None or self.decision.decision != "ALLOW"

    @property
    def reasons(self) -> list[str]:
        return list(self.decision.reasons) if self.decision else ["no decision"]

    def check(self, name: str) -> Check | None:
        return next((c for c in self.checks if c.name == name), None)

    def final_decision(self) -> TrustDecision:
        """The decision. run_pipeline always sets it before it returns."""
        if self.decision is None:
            raise RuntimeError("the pipeline has not decided yet")
        return self.decision

    def call(self, agent: str) -> AgentCall | None:
        return next((c for c in self.calls if c.agent == agent), None)

    def to_dict(self) -> dict[str, Any]:
        def dump(m):
            return m.model_dump() if m is not None else None
        return {
            "decision": self.decision.decision if self.decision else None,
            "reasons": self.reasons,
            "plan": dump(self.plan),
            "challenger_view": dump(self.challenger_view),
            "challenger_view_sha256": self.challenger_view_sha256,
            "challenger_review": dump(self.challenger_review),
            "checks": [c.as_dict() for c in self.checks],
            "execution": evidence(self.execution) if self.execution else None,
            "verifier": dump(self.verifier),
            "calls": [asdict(c) for c in self.calls],
            "dropped_contracts": self.dropped_contracts,
        }


# -- one agent call ------------------------------------------------------------------

def _ask(prompt: Prompt, provider: Provider, model: type[T], deadline: float | None = None,
         cancel: threading.Event | None = None) -> tuple[T | None, AgentCall]:
    started = time.monotonic()
    value, attempts, error = None, 0, None
    retrying = RetryingProvider(provider, retries=TRANSIENT_RETRIES)
    try:
        out = structured(retrying, prompt.text, model, deadline=deadline, cancel_event=cancel)
        value, attempts = out.value, out.attempts
    except StructuredOutputError as e:
        attempts, error = 2, redact(f"invalid output: {'; '.join(e.problems[:3])}")[:300]
    except Exception as e:  # noqa: BLE001  (a failing agent is recorded; the pipeline goes on)
        # The error reaches the answer and the receipt: never an endpoint key or password.
        error = redact(f"{e.__class__.__name__}: {e}")[:300]
        if deadline is not None and time.monotonic() >= deadline:
            # The provider gave up because the stage ran out of time (a socket timeout racing
            # the stage's own): a timeout, not an unreachable model.
            error = redact(f"timed out ({e.__class__.__name__}: {e})")[:300]
    call = AgentCall(prompt.role, prompt.version, provider.name,
                     hashlib.sha256(prompt.text.encode()).hexdigest(), attempts, value is not None, error,
                     started, time.monotonic(),
                     output_sha256=hashlib.sha256(value.model_dump_json().encode()).hexdigest() if value else None,
                     transient_retries=retrying.retries)
    return value, call


def run_analyst(ctx: AgentContext, provider: Provider, deadline: float | None = None,
                cancel: threading.Event | None = None) -> tuple[AnalystPlan | None, AgentCall]:
    return _ask(analyst_prompt(ctx), provider, AnalystPlan, deadline, cancel)


def run_challenger_view(ctx: AgentContext, provider: Provider, deadline: float | None = None,
                        cancel: threading.Event | None = None) -> tuple[ChallengerView | None, AgentCall]:
    """Agent 2, step 1. Takes the context only (see the module docstring)."""
    return _ask(challenger_view_prompt(ctx), provider, ChallengerView, deadline, cancel)


class Cancelled(Exception):
    """The ask was cancelled (client gone, outer deadline passed) before a verdict.
    ``calls``: the agent calls made up to then, for metrics and the audit record."""

    def __init__(self, calls: Sequence[AgentCall] = ()):
        super().__init__("the ask was cancelled")
        self.calls = list(calls)


async def _bounded(fn: Callable, timeout_s: float, role: str, provider: Provider, *args: Any,
                   stop: threading.Event | None = None):
    """Run an agent call in a thread with a deadline; on timeout, or when ``stop`` (the
    whole ask's cancel event) is set, cancel it: its own cancel event is set, so the
    provider stops waiting instead of running on, and the pipeline does not wait for it."""
    cancel = threading.Event()
    started = time.monotonic()
    if stop is not None and stop.is_set():
        return None, AgentCall(role, "", provider.name, "", 0, False, CANCELLED, started, started)
    deadline = started + timeout_s
    task = asyncio.ensure_future(asyncio.to_thread(fn, *args, deadline, cancel))
    stopped = False
    while not task.done():
        left = deadline - time.monotonic()
        if left <= 0:
            break
        await asyncio.wait({task}, timeout=min(left, CANCEL_POLL_S) if stop is not None else left)
        if stop is not None and stop.is_set() and not task.done():
            stopped = True
            break
    if task.done():
        return task.result()
    cancel.set()          # the provider stops at its next check instead of running on
    now = time.monotonic()
    error = CANCELLED if stopped else f"timed out after {timeout_s:g}s"
    return None, AgentCall(role, "", provider.name, "", 0, False, error, now, now)


# -- agent evidence as checks --------------------------------------------------------------

def agent_checks(ctx: AgentContext, res: PipelineResult) -> list[Check]:
    out: list[Check] = []
    plan = res.plan
    a = res.call("primary_analyst") or res.call("external_candidate")
    if plan is None:
        out.append(failed("analyst_plan", "agent", f"no valid plan ({a.error if a else 'not run'})"))
    elif plan.needs_clarification:
        out.append(failed("analyst_plan", "agent", f"asks for clarification: {plan.clarification_question}"))
    else:
        out.append(passed("analyst_plan", "agent"))
        unknown = sorted(set(plan.metric_ids) - ctx.metric_ids)
        out.append(failed("approved_metrics", "agent", f"no approved contract: {', '.join(unknown)}")
                   if unknown else passed("approved_metrics", "agent"))
    v = res.call("independent_challenger")
    if v is not None or res.challenger_view is not None:
        out.append(passed("challenger_view", "agent") if res.challenger_view is not None
                   else failed("challenger_view", "agent", f"no independent reading ({v.error if v else 'not run'})"))
    review = res.challenger_review
    if review is not None:
        problems = ([] if review.same_question else ["reads the question differently"]) + \
            [f"{f.kind}: {f.detail}" for f in review.findings if f.severity == "critical"]
        out.append(failed("challenger_review", "agent", "; ".join(problems)) if problems
                   else passed("challenger_review", "agent"))
    elif (r := res.call("independent_challenger_review")) is not None:
        out.append(failed("challenger_review", "agent", f"no review ({r.error})"))
    if res.verifier is not None:
        rep = res.verifier
        problems = ([] if rep.supported else ["finds the answer unsupported"]) + \
            (["asks for human review"] if rep.needs_human_review else []) + \
            [f"{i.kind}: {i.detail}" for i in rep.issues]
        out.append(failed("verifier_supported", "agent", "; ".join(problems)) if problems
                   else passed("verifier_supported", "agent"))
    elif (v := res.call("evidence_verifier")) is not None:
        out.append(failed("verifier_supported", "agent", f"no report ({v.error})"))
    return out


def verifier_checks(ctx: AgentContext, report: VerifierReport, execution: ExecutionResult,
                    checks: list[Check]) -> list[Check]:
    """Code checks on Agent 3: its numbers are in the data; it agrees with the failed checks."""
    missing = ungrounded_numbers(report.answer_summary, execution, ctx.question)
    out = [failed("numbers_grounded", "evidence", f"not in the data: {', '.join(missing)}") if missing
           else passed("numbers_grounded", "evidence")]
    bad = [c.name for c in [*checks, *out] if c.status == "failed"]
    out.append(failed("verifier_consistent", "evidence", f"says supported although these failed: {', '.join(bad)}")
               if report.supported and bad else passed("verifier_consistent", "evidence"))
    return out


# -- the pipeline ------------------------------------------------------------------------

def candidate_plan(sql: str, metric_ids: Sequence[str] = ()) -> AnalystPlan:
    """An external agent's candidate SQL in Agent 1's place (``/v1/verify``)."""
    return AnalystPlan.model_validate_json(json.dumps({
        "interpretation": "Candidate submitted for verification", "metric_ids": list(metric_ids),
        "dimensions": [], "assumptions": [], "sql": sql, "needs_clarification": False,
    }))


async def _no_agent(*_: Any) -> tuple[None, None]:
    return None, None


async def run_pipeline(
    ctx: AgentContext, providers: Providers | None, execute: Executor, *,
    candidate: AnalystPlan | None = None, use_agents: bool = True,
    agent_timeout_s: float = DEFAULT_AGENT_TIMEOUT_S, budget: Budget | None = None,
    result_checks: Callable[[ExecutionResult, str], list[Check]] | None = None,
    extra_checks: Sequence[Check] = (),
    cancel: threading.Event | None = None,
) -> PipelineResult:
    """``candidate``: verify this plan instead of asking Agent 1 (Agent 2 still reads
    the question independently, and never sees the candidate before its own
    reading). ``use_agents=False``: deterministic checks only, no model calls;
    the agent checks are then not required, and the receipt says so.
    ``result_checks(result, sql)``: more checks on a successful result, run before Agent 3.
    ``extra_checks``: checks decided before the run (e.g. agent independence), counted in the decision.
    ``budget``: time per stage (see verdict/agents/budget.py); without it every agent call
    gets ``agent_timeout_s``.
    ``cancel``: the ask's cancel event (see the module docstring)."""
    if ctx.trust is None:
        raise ValueError("the context has no trust inputs; build it with build_context")
    if providers is None and (use_agents or candidate is None):
        raise ValueError("providers are needed when agents are used or there is no candidate")
    res = PipelineResult(dropped_contracts=list(ctx.dropped_contracts))

    def timeout(stage: Stage) -> float:
        return budget.stage(stage) if budget is not None else agent_timeout_s

    # 1. Agent 1 (or the candidate) and Agent 2's independent reading, at the same time.
    # (providers is set whenever candidate is None or use_agents: checked above)
    stage1_s = timeout("stage1")
    first = (_bounded(run_analyst, stage1_s, "primary_analyst", providers.analyst, ctx, providers.analyst,
                      stop=cancel)
             if candidate is None and providers is not None else _no_agent())
    second = (_bounded(run_challenger_view, stage1_s, "independent_challenger", providers.challenger,
                       ctx, providers.challenger, stop=cancel)
              if use_agents and providers is not None else _no_agent())
    (plan, a_call), (view, v_call) = await asyncio.gather(first, second)
    if candidate is not None:
        now = time.monotonic()
        plan = candidate
        a_call = AgentCall("external_candidate", "", "client", hashlib.sha256(candidate.sql.encode()).hexdigest(),
                           1, True, None, now, now)
    res.plan, res.challenger_view = plan, view
    res.calls += [c for c in (a_call, v_call) if c is not None]

    def cancelled() -> bool:
        res.cancelled = res.cancelled or (cancel is not None and cancel.is_set())
        return res.cancelled

    # 2. Freeze Agent 2's reading, then compare.
    if view is not None:
        res.challenger_view_sha256 = hashlib.sha256(view.model_dump_json().encode()).hexdigest()
    if view is not None and plan is not None and providers is not None and not cancelled():
        prompt = challenger_review_prompt(ctx, view, plan)
        res.challenger_review, r_call = await _bounded(
            _ask, timeout("review"), prompt.role, providers.challenger, prompt, providers.challenger,
            ChallengerReview, stop=cancel)
        res.calls.append(r_call)

    # 3. The trust engine: policy and semantics, then (if nothing blocked) the run and invariants.
    engine_checks: list[Check] = []
    if plan is not None and not plan.needs_clarification and not cancelled():
        ev = assess(plan.sql, ctx.trust, plan.metric_ids)
        try:
            ev = await asyncio.to_thread(run_assessed, ev, ctx.trust, execute)
        except ExecutionRefused as e:
            ev.checks.append(failed("execution_ok", "execution", f"refused: {e}", "block"))
        if result_checks is not None and ev.execution is not None and ev.execution.ok:
            ev.checks += result_checks(ev.execution, plan.sql)     # e.g. conflicts with approved answers
        res.evaluation = ev
        engine_checks = list(ev.checks)

    # 4-5. Agent 3 on the evidence, then code checks on Agent 3.
    evidence_checks: list[Check] = []
    if use_agents and providers is not None and plan is not None and res.execution is not None \
            and not cancelled():
        prompt = verifier_prompt(ctx, plan, res.challenger_review, [c.as_dict() for c in engine_checks],
                                 evidence(res.execution))
        res.verifier, f_call = await _bounded(
            _ask, timeout("verifier"), prompt.role, providers.verifier, prompt, providers.verifier, VerifierReport,
            stop=cancel)
        res.calls.append(f_call)
        if res.verifier is not None:
            evidence_checks = verifier_checks(ctx, res.verifier, res.execution, engine_checks)

    cancelled()
    # 6. The decision over every check (a cancelled run fails closed: its missing checks hold it at REVIEW).
    res.checks = engine_checks + agent_checks(ctx, res) + evidence_checks + list(extra_checks)
    uses_metrics = bool(res.evaluation and res.evaluation.uses_metrics)
    required = AGENT_REQUIRED if use_agents else ("analyst_plan", "approved_metrics")
    # Checks the engine can decide for this query (the grain check, when the tables'
    # keys are known) must run for ALLOW, like the fixed ones.
    if res.evaluation is not None:
        required = (*required, *res.evaluation.required_extra)
    res.decision = decide(res.checks, required_checks(uses_metrics, required))
    return res


# -- evidence for Agent 3 -------------------------------------------------------------------

def evidence(r: ExecutionResult) -> dict:
    """The query result as the verifier sees it (first EVIDENCE_ROWS rows)."""
    return {"status": r.status, "columns": list(r.columns),
            "rows": [list(row) for row in r.rows[:EVIDENCE_ROWS]], "row_count": len(r.rows),
            "truncated": r.truncated or len(r.rows) > EVIDENCE_ROWS, "error": r.error}


#: Anything that looks like a number: 1234, 1,234, 12.5, -3, 45%, and also 1,2.
_NUMBER = re.compile(r"(?<![\w.])-?\d[\d,]*(?:\.\d+)?%?")
#: A number that can be read one way only: commas, if any, group by three.
_WELL_FORMED = re.compile(r"-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?%?")


def _numbers(text: str) -> list[str]:
    return [m.group(0).rstrip(",") for m in _NUMBER.finditer(text)]


def _as_float(v: Any) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str) and not _WELL_FORMED.fullmatch(v.strip()):
        return None
    try:
        return float(str(v).replace(",", "").rstrip("%"))
    except ValueError:
        return None


def ungrounded_numbers(summary: str, r: ExecutionResult, question: str) -> list[str]:
    """Numbers in ``summary`` that are not in the rows the verifier was shown, the
    row count or the question, compared at the precision the summary writes them
    with: "1,235" matches 1234.5 (within half a unit), "90.1" does not match
    82.5, and "45%" matches 45 or 0.45. Numbers inside text values (a date's
    year) count as shown."""
    known: list[float] = []
    for row in r.rows[:EVIDENCE_ROWS]:
        for cell in row:
            x = _as_float(cell)
            # a number, or the numbers inside a text value such as a date
            known += [x] if x is not None else [y for y in map(_as_float, _numbers(str(cell))) if y is not None]
    known += [float(len(r.rows))] + [x for x in map(_as_float, _numbers(question)) if x is not None]
    missing = []
    for tok in _numbers(summary):
        x = _as_float(tok)
        if x is None:                 # "1,2": 1.2 or 12? It cannot be checked, so it is not grounded
            missing.append(tok)
            continue
        digits = tok.rstrip("%")
        decimals = len(digits.split(".")[1]) if "." in digits else 0
        half_unit = 0.5 * 10 ** -decimals + 1e-9
        found = any(abs(k - x) <= half_unit for k in known)
        if tok.endswith("%"):                      # 45% may be stored as 0.45
            found = found or any(abs(k * 100 - x) <= half_unit for k in known)
        if not found:
            missing.append(tok)
    return missing
