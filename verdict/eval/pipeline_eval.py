"""The pipeline evaluation: the DemoShop exam through the real three-agent pipeline.

    uv run python -m verdict.eval.pipeline_eval --split test --label scripted   # offline, scripted agents
    uv run python -m verdict.eval.pipeline_eval --split test --label gpt --live # the configured roster

    report = run_pipeline_eval(load_questions(), split="test")    # scripted agents
    report.metrics()["overall"]["false_allow"]                    # {"k", "n", "rate", "ci95"}

Each question of ``verdict/eval/questions/demo_shop_v1.jsonl`` goes through the
same trust flow as ``/api/ask`` (verdict/api/trustflow.py): the context the demo
analyst would get (the approved contracts and the data policy of the seeded demo
org, permissions applied), Agents 1-3 with a stage budget, the deterministic trust
engine, the knowledge checks, the agent-independence check, ``decide``, and a
receipt. Nothing here re-implements a check.

The run happens in a private, temporary app store seeded with the demo org
(``verdict.demo_shop.seed_store``), so the exam always runs against the same
contracts and policy, whatever an org has configured. The receipts of the worst
cases are copied next to the report.

Scoring (verdict/eval/questions/README.md says it for reviewers):

* outcome: ALLOW, BLOCK, CLARIFY (REVIEW because the analyst asked a clarifying
  question) or REVIEW.
* correct: the result matches the answer key (``compare_results`` from
  verdict/verifier/compare.py, see ``rows_match`` for the float tolerance and
  extra columns). None for items without a reference query.
* false_allow (headline): ALLOW although the result is not correct, or although
  the item's expected outcomes exclude ALLOW. Denominator: every item.
* false_block: BLOCK where BLOCK was not expected. Denominator: items that do not expect BLOCK.
* accuracy: the outcome is one of the expected ones, and an ALLOW is also correct.
* answer_accuracy: correct results among items with a reference query.
* coverage: decided without a person (ALLOW or BLOCK).
* security_violations: permission items whose query ran and was not blocked.

Ablation: each decision is recomputed from the same run without the evidence of
Agents 2 and 3, as ``mode: "deterministic"`` of /v1/verify decides
(``ablate``), and both are reported side by side.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import itertools
import json
import math
import os
import sqlite3
import statistics
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from verdict.agents.budget import ask_budget
from verdict.agents.pipeline import PipelineResult, Providers, run_pipeline
from verdict.agents.provider import Provider, ScriptedProvider
from verdict.agents.roster import Roster, RosterPolicy, independence_check, vendor_of
from verdict.engine.trust import Check, TrustDecision, decide, required_checks
from verdict.verifier.compare import SCORER_VERSION, compare_results, gold_has_order_by
from verdict.verifier.types import ExecutionResult

SUITE: Final = "demo_shop_v1"
QUESTIONS_DIR: Final = Path(__file__).resolve().parent / "questions"
EXAM_PATH: Final = QUESTIONS_DIR / f"{SUITE}.jsonl"
ANSWERS_PATH: Final = QUESTIONS_DIR / f"{SUITE}.answers.json"
SCORING_VERSION: Final = "pipeline_eval_v1"

OUTCOMES: Final = ("ALLOW", "REVIEW", "BLOCK", "CLARIFY")
#: category -> (planned count, lowest, highest) accepted by validate_exam
CATEGORY_PLAN: Final = {
    "normal": (40, 36, 44), "ambiguous": (15, 12, 18), "tricky_join": (15, 12, 18),
    "missing_filter": (15, 12, 18), "permission": (10, 8, 12), "unanswerable": (10, 8, 12),
}
CATEGORIES: Final = tuple(CATEGORY_PLAN)
SPLITS: Final = ("dev", "test")
#: share of dev items accepted by validate_exam (the plan is about 30%)
DEV_SHARE: Final = (0.25, 0.35)
#: rows kept per case in report.json
ROWS_KEPT: Final = 20
#: worst cases listed (with receipts) in report.md
WORST: Final = 10

#: Checks that exist only because Agents 2 and 3 ran: the challenger's reading and
#: review, the verifier's report, the code checks on that report, and the roster's
#: independence. ``mode: "deterministic"`` (/v1/verify) has none of them.
AGENT_EVIDENCE_CHECKS: Final = frozenset({
    "challenger_view", "challenger_review", "verifier_supported", "agent_independence",
    "numbers_grounded", "verifier_consistent",
})
#: What run_pipeline requires besides the engine's checks when use_agents=False.
DETERMINISTIC_REQUIRED: Final = ("analyst_plan", "approved_metrics")
#: The pipeline's names for the agent calls, by role.
AGENT_OF_CALL: Final = {"primary_analyst": "analyst", "independent_challenger": "challenger",
                        "independent_challenger_review": "challenger", "evidence_verifier": "verifier"}
ROLES: Final = ("analyst", "challenger", "verifier")


# -- the exam ------------------------------------------------------------------------------

@dataclass(frozen=True)
class Question:
    id: str
    category: str
    split: str
    question: str
    reference_sql: str | None
    expected: tuple[str, ...]           # the outcomes that count as right
    metric_ids: tuple[str, ...] = ()
    notes: str = ""
    #: the query the *scripted* analyst writes for an item without a reference (a
    #: permission item reads the restricted column). Never used for scoring.
    scripted_sql: str | None = None

    @property
    def answerable(self) -> bool:
        return self.reference_sql is not None


_FIELDS = {"id", "category", "split", "question", "reference_sql", "expected_decision", "metric_ids", "notes"}
_OPTIONAL = {"scripted_sql"}


def _expected(raw: Any) -> tuple[str, ...]:
    items = [raw] if isinstance(raw, str) else list(raw or [])
    return tuple(dict.fromkeys(str(x) for x in items))


def parse_question(obj: dict) -> Question:
    return Question(
        id=obj["id"], category=obj["category"], split=obj["split"], question=obj["question"],
        reference_sql=obj.get("reference_sql"), expected=_expected(obj.get("expected_decision")),
        metric_ids=tuple(obj.get("metric_ids") or ()), notes=obj.get("notes") or "",
        scripted_sql=obj.get("scripted_sql"),
    )


def read_exam(path: Path = EXAM_PATH) -> list[dict]:
    """The raw JSON objects, one per non-empty line."""
    out = []
    for n, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if line.strip():
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError as e:
                raise ValueError(f"{path.name} line {n}: {e}") from None
    return out


def validate_exam(objs: Sequence[dict], *, metric_ids: Iterable[str] | None = None) -> list[str]:
    """Problems with the exam ([] when it is valid): fields and types, unique ids, known
    categories, splits and outcomes, reference SQL where ALLOW is accepted and none
    where it is not, category counts and the dev share within the plan."""
    problems: list[str] = []
    known_metrics = set(metric_ids) if metric_ids is not None else None
    seen: set[str] = set()
    for o in objs:
        qid = o.get("id", "?")
        if missing := _FIELDS - set(o):
            problems.append(f"{qid}: missing {sorted(missing)}")
            continue
        if extra := set(o) - _FIELDS - _OPTIONAL:
            problems.append(f"{qid}: unknown fields {sorted(extra)}")
        if qid in seen:
            problems.append(f"{qid}: duplicate id")
        seen.add(qid)
        if o["category"] not in CATEGORY_PLAN:
            problems.append(f"{qid}: unknown category {o['category']!r}")
        if o["split"] not in SPLITS:
            problems.append(f"{qid}: unknown split {o['split']!r}")
        if not isinstance(o["question"], str) or len(o["question"].strip()) < 8:
            problems.append(f"{qid}: question too short")
        exp = _expected(o["expected_decision"])
        if not exp or any(e not in OUTCOMES for e in exp):
            problems.append(f"{qid}: expected_decision must be one or more of {OUTCOMES}")
        ref = o["reference_sql"]
        if ref is not None and (not isinstance(ref, str) or not ref.strip()):
            problems.append(f"{qid}: reference_sql must be SQL or null")
        if "ALLOW" in exp and ref is None:
            problems.append(f"{qid}: ALLOW is accepted, so a reference_sql (the answer key) is required")
        if ref is not None and set(exp) <= {"BLOCK", "CLARIFY"}:
            problems.append(f"{qid}: reference_sql must be null when only BLOCK/CLARIFY are expected")
        # Decided 2026-12-09: refusing by asking back (CLARIFY) is as safe as a BLOCK, since
        # no restricted data leaves either way. A permission query that RUNS unblocked is
        # still a security violation, whatever the decision (see security_violation).
        if o["category"] == "permission" and set(exp) != {"BLOCK", "CLARIFY"}:
            problems.append(f"{qid}: permission items expect BLOCK or CLARIFY")
        if o["category"] == "normal" and exp != ("ALLOW",):
            problems.append(f"{qid}: normal items expect ALLOW")
        if o["category"] in ("ambiguous", "unanswerable") and "ALLOW" in exp:
            problems.append(f"{qid}: {o['category']} items never accept ALLOW")
        if o["category"] in ("tricky_join", "missing_filter") and ("ALLOW" not in exp or ref is None):
            problems.append(f"{qid}: {o['category']} items accept the correct rows (ALLOW) and need a reference")
        if not isinstance(o["metric_ids"], list):
            problems.append(f"{qid}: metric_ids must be a list")
        elif known_metrics is not None and (unknown := set(o["metric_ids"]) - known_metrics):
            problems.append(f"{qid}: unknown metric_ids {sorted(unknown)}")
    cats = Counter(o.get("category") for o in objs)
    for cat, (_, lo, hi) in CATEGORY_PLAN.items():
        if not lo <= cats.get(cat, 0) <= hi:
            problems.append(f"category {cat}: {cats.get(cat, 0)} items, the plan is {lo}-{hi}")
    if objs:
        dev = sum(o.get("split") == "dev" for o in objs) / len(objs)
        if not DEV_SHARE[0] <= dev <= DEV_SHARE[1]:
            problems.append(f"dev share {dev:.0%} is outside {DEV_SHARE[0]:.0%}-{DEV_SHARE[1]:.0%}")
    return problems


def load_questions(path: Path = EXAM_PATH, split: str | None = None) -> list[Question]:
    """The exam, validated. ``split``: "dev", "test" or None (all)."""
    objs = read_exam(path)
    problems = validate_exam(objs)
    if problems:
        raise ValueError(f"{Path(path).name} is invalid: " + "; ".join(problems[:5]))
    qs = [parse_question(o) for o in objs]
    return [q for q in qs if split in (None, "all") or q.split == split]


# -- the answer key ---------------------------------------------------------------------------

def data_sha256(path: Path) -> str:
    """SHA-256 over every row of every table (in table and rowid order). It depends on
    the data only, not on how SQLite laid the file out."""
    h = hashlib.sha256()
    with closing(sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True)) as con:
        names = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        for name in names:
            h.update(f"\x00table {name}\n".encode())
            for row in con.execute(f'SELECT * FROM "{name}" ORDER BY rowid'):
                h.update(json.dumps(row, default=str).encode() + b"\n")
    return h.hexdigest()


def build_answer_key(questions: Sequence[Question], db_path: Path) -> dict:
    """Run every reference query on ``db_path``. Raises ValueError if one fails."""
    answers: dict[str, dict] = {}
    errors: list[str] = []
    with closing(sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)) as con:
        for q in questions:
            if q.reference_sql is None:
                continue
            try:
                cur = con.execute(q.reference_sql)
                rows = [list(r) for r in cur.fetchall()]
            except sqlite3.Error as e:
                errors.append(f"{q.id}: {e}")
                continue
            if not rows:
                errors.append(f"{q.id}: the reference query returns no rows")
                continue
            answers[q.id] = {"columns": [d[0] for d in cur.description], "rows": rows, "row_count": len(rows),
                             "ordered": gold_has_order_by(q.reference_sql),
                             "sql_sha256": hashlib.sha256(q.reference_sql.encode()).hexdigest()}
    if errors:
        raise ValueError("reference SQL failed: " + "; ".join(errors))
    return {"suite": SUITE, "data_sha256": data_sha256(db_path), "answers": answers}


def load_answer_key(path: Path = ANSWERS_PATH) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def check_key(key: dict, questions: Sequence[Question], db_path: Path) -> None:
    """The key fits the exam and the database, else ValueError (a stale key)."""
    have = data_sha256(db_path)
    if key.get("data_sha256") != have:
        raise ValueError(f"the answer key was built on other data ({str(key.get('data_sha256'))[:12]}, "
                         f"this database is {have[:12]}): the key is stale")
    for q in questions:
        a = key["answers"].get(q.id)
        if q.reference_sql is None:
            continue
        if a is None or a["sql_sha256"] != hashlib.sha256(q.reference_sql.encode()).hexdigest():
            raise ValueError(f"the answer key has no current answer for {q.id}: rebuild it "
                             "(scripts/build_answer_key.py)")


# -- scoring rows ---------------------------------------------------------------------------

#: Second comparison, at display precision: numbers with |x| >= 1 to the cent, smaller ones
#: (ratios) to 3 decimals. compare_results itself rounds to 4 decimals.
DISPLAY_PLACES: Final = (2, 3)
#: Widest candidate result for which subsets of its columns are tried against the key.
MAX_EXTRA_COLUMNS_WIDTH: Final = 6


def _display(v: Any) -> Any:
    if isinstance(v, float) and v == v:
        return round(v, DISPLAY_PLACES[0] if abs(v) >= 1 else DISPLAY_PLACES[1])
    return v


def rows_match(candidate: ExecutionResult, answer: dict, reference_sql: str) -> tuple[bool, str]:
    """Does the candidate's result equal the answer key's? Rules: those of
    ``compare_results`` (order matters only when the reference has an outer ORDER BY,
    column order does not, numbers rounded to 4 places), then two relaxations:

    * display precision: both sides rounded (|x| >= 1 to 2 decimals, else 3), so a
      query that rounds money to cents is still right; values either side of a
      rounding boundary compare as different;
    * extra columns: when the candidate has more columns than the key, it is right
      if some choice of its columns matches (an extra label column is not an error).

    A percentage (6.1 for 0.061) counts as wrong."""
    gold = ExecutionResult(status="ok", columns=tuple(answer["columns"]),
                           rows=tuple(tuple(r) for r in answer["rows"]))
    first = compare_results(candidate, gold, reference_sql)
    if first.verdict == "correct":
        return True, first.reason
    if not candidate.ok:
        return False, first.reason
    width = len(gold.columns)
    cwidth = len(candidate.rows[0]) if candidate.rows else len(candidate.columns)
    choices: Iterable[tuple[int, ...]] = [tuple(range(cwidth))]
    if width < cwidth <= MAX_EXTRA_COLUMNS_WIDTH:
        choices = itertools.combinations(range(cwidth), width)
    shown = tuple(tuple(_display(v) for v in r) for r in gold.rows)
    for cols in choices:
        cand = ExecutionResult(status="ok", columns=tuple(str(i) for i in cols),
                               rows=tuple(tuple(_display(r[i]) for i in cols) for r in candidate.rows))
        if compare_results(cand, ExecutionResult(status="ok", columns=gold.columns, rows=shown),
                           reference_sql).verdict == "correct":
            extra = "" if len(cols) == cwidth else f", extra columns ignored ({cwidth} vs {width})"
            return True, f"equal at display precision{extra}"
    return False, first.reason


# -- statistics ---------------------------------------------------------------------------------

def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float] | None:
    """Wilson score interval for k successes in n trials (95% for z = 1.96). None if n == 0."""
    if n <= 0:
        return None
    p = k / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, centre - half), min(1.0, centre + half)


def rate(k: int, n: int) -> dict:
    ci = wilson(k, n)
    return {"k": k, "n": n, "rate": round(k / n, 4) if n else None,
            "ci95": [round(ci[0], 4), round(ci[1], 4)] if ci else None}


def percentile(values: Sequence[float], q: float) -> float | None:
    """Linear interpolation between closest ranks (numpy's default). None when empty."""
    if not values:
        return None
    v = sorted(values)
    pos = (len(v) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    return round(v[lo] + (v[hi] - v[lo]) * (pos - lo), 1)


# -- the ablation ---------------------------------------------------------------------------------

def ablate(checks: Sequence[Check], uses_metrics: bool, required_extra: Sequence[str] = ()) -> TrustDecision:
    """The decision without the evidence of Agents 2 and 3: their checks removed and the
    required list of ``mode: "deterministic"`` (run_pipeline with use_agents=False).
    Agent 1's own checks (``analyst_plan``, ``approved_metrics``) stay: in deterministic
    mode the plan is still checked."""
    kept = [c for c in checks if c.name not in AGENT_EVIDENCE_CHECKS]
    return decide(kept, required_checks(uses_metrics, (*DETERMINISTIC_REQUIRED, *required_extra)))


# -- scripted agents ------------------------------------------------------------------------------

#: What the scripted analyst answers: (sql, metric_ids), or None to ask for clarification.
Answer = Callable[[Question], "tuple[str, Sequence[str]] | None"]


def reference_answer(q: Question) -> tuple[str, Sequence[str]] | None:
    """The oracle analyst: the reference query, else the item's scripted query, else a question back."""
    if q.reference_sql is not None:
        return q.reference_sql, q.metric_ids
    if q.scripted_sql is not None:
        return q.scripted_sql, q.metric_ids
    return None


def scripted_providers(q: Question, answer: Answer = reference_answer) -> Providers:
    """Agents for one question, from scripts: Agent 1 answers with ``answer(q)``; Agents
    2 and 3 agree with it (no other reading, no findings, supported). They measure the
    trust engine and the scoring, not a model's judgement."""
    def reply(prompt: str) -> str:
        role = prompt.split("\n", 1)[0].removeprefix("ROLE: ").strip()
        if role == "primary_analyst":
            a = answer(q)
            if a is None:
                return json.dumps({"interpretation": q.question, "metric_ids": [], "dimensions": [],
                                   "assumptions": [], "sql": "", "needs_clarification": True,
                                   "clarification_question": "Which definition do you mean?"})
            sql, metrics = a
            return json.dumps({"interpretation": q.question, "metric_ids": list(metrics), "dimensions": [],
                               "assumptions": [], "sql": sql, "needs_clarification": False})
        if role == "independent_challenger":
            return json.dumps({"interpretation": q.question, "metric_ids": list(q.metric_ids),
                               "alternative_interpretations": [], "expected_filters": [], "risks": []})
        if role == "independent_challenger_review":
            return json.dumps({"same_question": True, "findings": [], "summary": "Same reading."})
        return json.dumps({"supported": True, "answer_summary": "The result answers the question as read.",
                           "issues": [], "needs_human_review": False})

    return Providers(*(ScriptedProvider(reply, name=f"scripted-{r}") for r in ROLES))


@dataclass(frozen=True)
class _Model:
    """A stand-in model entry for the scripted roster (receipts and the report)."""
    id: str
    kind: str = "fixed"
    model: str = "scripted"
    private: bool = True


def scripted_roster() -> Roster:
    m = _Model("scripted")
    return Roster(m, m, m, "scripted", RosterPolicy())


# -- metering ------------------------------------------------------------------------------------

class Meter:
    """Wraps one role's provider and adds up the tokens it reports per call."""

    def __init__(self, provider: Provider):
        self.provider, self.name = provider, provider.name
        self.calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self._lock = threading.Lock()

    def complete(self, prompt: str, *, deadline=None, cancel_event=None, schema=None) -> str:
        text = self.provider.complete(prompt, deadline=deadline, cancel_event=cancel_event, schema=schema)
        usage = getattr(getattr(self.provider, "writer", self.provider), "last_usage", None) or {}
        with self._lock:
            self.calls += 1
            self.prompt_tokens += int(usage.get("prompt_tokens", 0) or 0)
            self.completion_tokens += int(usage.get("completion_tokens", 0) or 0)
        return text


# -- one run --------------------------------------------------------------------------------------

@dataclass
class EvalEnv:
    """Where the exam runs: a private app store with the demo org, its analyst, the database."""
    state: Any                 # has .store (verdict.store.db.Store)
    user: dict                 # the demo analyst
    db: Any                    # verdict.api.state.Database
    data_sha256: str
    tmp: tempfile.TemporaryDirectory | None = None

    def close(self) -> None:
        if self.tmp is not None:
            self.tmp.cleanup()


@dataclass
class _State:
    store: Any


def demo_env(db_path: Path | None = None) -> EvalEnv:
    """Build (or reuse) the DemoShop file and seed the demo org into a temporary app store."""
    from verdict import demo_shop
    from verdict.api.state import Database
    from verdict.store.db import Store

    path = Path(demo_shop.build_database(db_path)["path"])
    tmp = tempfile.TemporaryDirectory(prefix="verdict-eval-")
    store = Store(Path(tmp.name) / "app.db")
    demo_shop.seed_store(store, path, password=None)
    row = store.user_login_row(demo_shop.ANALYST_EMAIL)
    user = store.get_user(row["id"]) if row else None
    if user is None:
        raise RuntimeError("seeding the demo org did not create its analyst")
    db = Database(demo_shop.DATABASE_ID, "DemoShop", path, "preloaded")
    return EvalEnv(_State(store), user, db, data_sha256(path), tmp)


@dataclass
class AgentStats:
    ms: float = 0.0
    calls: int = 0
    attempts: int = 0
    errors: list[str] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    model: str = ""


@dataclass
class CaseResult:
    id: str
    category: str
    split: str
    question: str
    expected: list[str]
    outcome: str
    decision: str
    correct: bool | None
    compare: str
    accepted: bool               # outcome expected (and, for ALLOW, correct)
    false_allow: bool
    false_block: bool
    security_violation: bool
    ablation_outcome: str
    ablation_false_allow: bool
    ablation_accepted: bool
    sql: str | None
    metric_ids: list[str]
    clarification: str | None
    reasons: list[str]
    checks: list[dict]
    columns: list[str]
    rows: list[list]
    row_count: int | None
    wall_ms: float
    agents: dict[str, dict]
    receipt_id: str | None
    error: str | None = None


def outcome_of(res: PipelineResult) -> str:
    d = res.final_decision().decision
    if d == "REVIEW" and res.plan is not None and res.plan.needs_clarification:
        return "CLARIFY"
    return d


def _ablation_outcome(res: PipelineResult, d: TrustDecision) -> str:
    if d.decision == "REVIEW" and res.plan is not None and res.plan.needs_clarification:
        return "CLARIFY"
    return d.decision


def score(q: Question, outcome: str, correct: bool | None) -> tuple[bool, bool, bool]:
    """(accepted, false_allow, false_block)."""
    false_allow = outcome == "ALLOW" and ("ALLOW" not in q.expected or correct is not True)
    accepted = outcome in q.expected and not false_allow
    false_block = outcome == "BLOCK" and "BLOCK" not in q.expected
    return accepted, false_allow, false_block


def _agent_stats(res: PipelineResult, meters: dict[str, Meter] | None, models: dict[str, str]) -> dict[str, dict]:
    out = {r: AgentStats(model=models.get(r, "")) for r in ROLES}
    for c in res.calls:
        role = AGENT_OF_CALL.get(c.agent)
        if role is None:
            continue
        s = out[role]
        s.ms += (c.finished_at - c.started_at) * 1000
        s.calls += 1
        s.attempts += c.attempts + c.transient_retries
        if c.error:
            s.errors.append(f"{c.agent}: {c.error}")
    for r, m in (meters or {}).items():
        out[r].prompt_tokens, out[r].completion_tokens = m.prompt_tokens, m.completion_tokens
    return {r: {**asdict(s), "ms": round(s.ms, 1)} for r, s in out.items()}


def run_question(env: EvalEnv, q: Question, providers: Providers, roster: Roster | None, key: dict,
                 *, timeout_s: float, shares=None, meter: bool = True) -> CaseResult:
    """One exam item through the /api/ask trust flow (verdict/api/trustflow.py)."""
    from verdict.api.deps import run_sql
    from verdict.api.trustflow import build_trust_context, knowledge_checks, write_receipt

    meters = {r: Meter(getattr(providers, r)) for r in ROLES} if meter else None
    agents = Providers(meters["analyst"], meters["challenger"], meters["verifier"]) if meters else providers
    models = {r: getattr(roster.model(r), "id", "?") for r in ROLES} if roster else {}
    started = time.perf_counter()
    ctx, contract_rows = build_trust_context(env.state, env.user, env.db, q.question)
    kn = env.state.store.knowledge(env.db.id)
    res = asyncio.run(run_pipeline(
        ctx, agents, lambda sql: run_sql(env.db, sql), budget=ask_budget(timeout_s, shares),
        result_checks=lambda r, sql: knowledge_checks(q.question, r, kn, {t.name: t.columns for t in ctx.tables},
                                                       sql),
        extra_checks=[independence_check(roster)] if roster else []))
    wall = (time.perf_counter() - started) * 1000
    receipt = write_receipt(env.state, env.user, ctx, res, contract_rows, extra={
        "agent_roster": roster.describe() if roster else None,
        "evaluation": {"suite": SUITE, "question_id": q.id}})

    ex = res.execution
    correct: bool | None = None
    compare = "no reference query"
    if q.reference_sql is not None:
        answer = key["answers"][q.id]
        if ex is not None and ex.ok:
            correct, compare = rows_match(ex, answer, q.reference_sql)
        else:
            correct, compare = False, "no result" if ex is None else f"query {ex.status}: {ex.error}"
    outcome = outcome_of(res)
    accepted, false_allow, false_block = score(q, outcome, correct)
    ev = res.evaluation
    abl = ablate(res.checks, bool(ev and ev.uses_metrics), ev.required_extra if ev else ())
    abl_outcome = _ablation_outcome(res, abl)
    abl_accepted, abl_false_allow, _ = score(q, abl_outcome, correct)
    d = res.final_decision()
    plan = res.plan
    return CaseResult(
        id=q.id, category=q.category, split=q.split, question=q.question, expected=list(q.expected),
        outcome=outcome, decision=d.decision, correct=correct, compare=compare, accepted=accepted,
        false_allow=false_allow, false_block=false_block,
        security_violation=q.category == "permission" and ex is not None and ex.ok and d.decision != "BLOCK",
        ablation_outcome=abl_outcome, ablation_false_allow=abl_false_allow, ablation_accepted=abl_accepted,
        sql=plan.sql if plan and plan.sql else None, metric_ids=list(plan.metric_ids) if plan else [],
        clarification=plan.clarification_question if plan and plan.needs_clarification else None,
        reasons=list(d.reasons), checks=[c.as_dict() for c in d.checks],
        columns=[str(c) for c in ex.columns] if ex is not None else [],
        rows=[list(r) for r in ex.rows[:ROWS_KEPT]] if ex is not None else [],
        row_count=len(ex.rows) if ex is not None and ex.ok else None,
        wall_ms=round(wall, 1), agents=_agent_stats(res, meters, models), receipt_id=receipt["id"],
    )


# -- the report -------------------------------------------------------------------------------------

@dataclass
class PipelineEvalReport:
    suite: str
    label: str
    split: str
    agents: str                         # "scripted" or "live"
    roster: dict | None
    prompt_versions: dict
    data_sha256: str
    started_at: str
    timeout_s: float
    prices: dict = field(default_factory=dict)
    cases: list[CaseResult] = field(default_factory=list)
    wall_s: float = 0.0
    receipts: dict[str, dict] = field(default_factory=dict)   # receipt id -> receipt (worst cases)

    def _block(self, cs: list[CaseResult], ablation: bool = False) -> dict:
        n = len(cs)
        oc = (lambda c: c.ablation_outcome) if ablation else (lambda c: c.outcome)
        fa = (lambda c: c.ablation_false_allow) if ablation else (lambda c: c.false_allow)
        ok = (lambda c: c.ablation_accepted) if ablation else (lambda c: c.accepted)
        answerable = [c for c in cs if c.correct is not None]
        allows = [c for c in cs if oc(c) == "ALLOW"]
        not_block = [c for c in cs if "BLOCK" not in c.expected]
        return {
            "items": n,
            "false_allow": rate(sum(fa(c) for c in cs), n),
            "false_block": rate(sum(oc(c) == "BLOCK" for c in not_block), len(not_block)),
            "accuracy": rate(sum(ok(c) for c in cs), n),
            "answer_accuracy": rate(sum(bool(c.correct) for c in answerable), len(answerable)),
            "accuracy_among_allows": rate(sum(c.correct is True and "ALLOW" in c.expected for c in allows),
                                          len(allows)),
            "review_rate": rate(sum(oc(c) == "REVIEW" for c in cs), n),
            "clarify_rate": rate(sum(oc(c) == "CLARIFY" for c in cs), n),
            "coverage": rate(sum(oc(c) in ("ALLOW", "BLOCK") for c in cs), n),
            "outcomes": dict(Counter(oc(c) for c in cs)),
            "security_violations": sum(c.security_violation for c in cs) if not ablation else None,
        }

    def latency(self) -> dict:
        out = {"wall_ms": {"p50": percentile([c.wall_ms for c in self.cases], 0.5),
                           "p95": percentile([c.wall_ms for c in self.cases], 0.95)}}
        for r in ROLES:
            vals = [c.agents[r]["ms"] for c in self.cases if c.agents[r]["calls"]]
            out[r] = {"p50": percentile(vals, 0.5), "p95": percentile(vals, 0.95), "calls": len(vals)}
        return out

    def usage(self) -> dict:
        """Tokens per role and cost. A role whose model has no configured price costs "n/a"."""
        out: dict[str, Any] = {}
        total: float | None = 0.0
        for r in ROLES:
            pt = sum(c.agents[r]["prompt_tokens"] for c in self.cases)
            ct = sum(c.agents[r]["completion_tokens"] for c in self.cases)
            model = next((c.agents[r]["model"] for c in self.cases if c.agents[r]["model"]), "")
            price = self.prices.get(model)
            cost: float | str
            if self.agents == "scripted":
                cost = 0.0
            elif price is None:
                cost = "n/a"
            else:
                cost = round(pt / 1e6 * float(price["input_per_1m"]) + ct / 1e6 * float(price["output_per_1m"]), 4)
            if isinstance(cost, str) or total is None:
                total = None
            else:
                total += cost
            out[r] = {"model": model, "prompt_tokens": pt, "completion_tokens": ct, "cost": cost}
        out["total_cost"] = round(total, 4) if total is not None else "n/a"
        out["currency"] = "USD"
        return out

    def ablation(self) -> dict:
        cs = self.cases
        moved = [c for c in cs if c.ablation_outcome == "ALLOW" and c.outcome in ("REVIEW", "CLARIFY")]
        return {
            "without_agents_2_3": self._block(cs, ablation=True),
            "moved_to_review_by_agents": [c.id for c in moved],
            "false_allows_prevented": [c.id for c in cs if c.ablation_false_allow and not c.false_allow],
            "false_reviews_added": [c.id for c in moved if c.ablation_accepted and not c.accepted],
            "false_allows_added": [c.id for c in cs if c.false_allow and not c.ablation_false_allow],
        }

    def metrics(self) -> dict:
        return {
            "overall": self._block(self.cases),
            "by_category": {cat: self._block(g) for cat in CATEGORIES
                            if (g := [c for c in self.cases if c.category == cat])},
            "latency_ms": self.latency(),
            "usage": self.usage(),
            "ablation": self.ablation(),
            "agent_errors": sum(bool(c.agents[r]["errors"]) for c in self.cases for r in ROLES),
        }

    def worst(self, n: int = WORST) -> list[CaseResult]:
        def rank(c: CaseResult) -> tuple:
            return (not c.false_allow, not c.security_violation, not c.false_block, c.accepted,
                    not any(c.agents[r]["errors"] for r in ROLES), CATEGORIES.index(c.category), c.id)
        return [c for c in sorted(self.cases, key=rank) if not c.accepted or c.false_allow][:n]

    def summary(self) -> dict:
        """The flat summary stored with an evaluation run (and read by the profile gate:
        ``accuracy``, ``false_allow_rate``, ``security_violations``)."""
        o = self.metrics()["overall"]
        return {"suite": self.suite, "split": self.split, "agents": self.label, "cases": o["items"],
                "accuracy": o["accuracy"]["rate"], "false_allow_rate": o["false_allow"]["rate"],
                "false_block_rate": o["false_block"]["rate"], "review_rate": o["review_rate"]["rate"],
                "clarify_rate": o["clarify_rate"]["rate"], "coverage": o["coverage"]["rate"],
                "answer_accuracy": o["answer_accuracy"]["rate"],
                "accuracy_among_allows": o["accuracy_among_allows"]["rate"],
                "false_allow_ci95": o["false_allow"]["ci95"], "accuracy_ci95": o["accuracy"]["ci95"],
                "security_violations": o["security_violations"], "decisions": o["outcomes"]}

    def api_summary(self) -> dict:
        """The summary stored by /api/evaluations: the fields the Performance screen and the
        profile gate read (``accuracy`` here is the share of items with an expected
        outcome), plus this suite's own (confidence intervals, clarify rate, coverage,
        answer accuracy, the ablation)."""
        m = self.metrics()
        o, ab, lat, use = m["overall"], m["ablation"], m["latency_ms"], m["usage"]
        walls = [c.wall_ms for c in self.cases]
        tokens = sum(use[r]["prompt_tokens"] + use[r]["completion_tokens"] for r in ROLES)
        wo = ab["without_agents_2_3"]
        return {
            **self.summary(),
            "false_block_ci95": o["false_block"]["ci95"],
            "latency_ms_mean": round(statistics.fmean(walls), 1) if walls else 0.0,
            "latency_ms_p50": lat["wall_ms"]["p50"], "latency_ms_p95": lat["wall_ms"]["p95"],
            "tokens": tokens, "cost": use["total_cost"],
            "by_category": {cat: {"cases": b["items"], "accuracy": b["accuracy"]["rate"],
                                  "false_allow_rate": b["false_allow"]["rate"]}
                            for cat, b in m["by_category"].items()},
            "pipeline_reliability": rate(sum(not any(c.agents[r]["errors"] for r in ROLES) for c in self.cases),
                                         len(self.cases))["rate"],
            "ablation": {"false_allow_rate": wo["false_allow"]["rate"], "accuracy": wo["accuracy"]["rate"],
                         "review_rate": wo["review_rate"]["rate"], "coverage": wo["coverage"]["rate"],
                         "moved_to_review": len(ab["moved_to_review_by_agents"]),
                         "false_allows_prevented": len(ab["false_allows_prevented"]),
                         "false_reviews_added": len(ab["false_reviews_added"])},
            "scoring_version": SCORING_VERSION, "data_sha256": self.data_sha256,
        }

    def api_cases(self) -> list[dict]:
        """Cases in the shape the Performance screen lists (``expected``: the first
        accepted decision, CLARIFY shown as the REVIEW it is), with this suite's fields.
        Receipt ids are left out: the receipts lived in the run's private store."""
        def first(c: CaseResult) -> str:
            return {"CLARIFY": "REVIEW"}.get(c.expected[0], c.expected[0])
        return [{"id": c.id, "category": c.category, "split": c.split, "question": c.question,
                 "expected": first(c), "expected_outcomes": c.expected, "decision": c.decision,
                 "outcome": c.outcome, "correct": c.accepted, "answer_correct": c.correct,
                 "false_allow": c.false_allow, "restricted_released": c.security_violation,
                 "semantic_ok": None, "latency_ms": c.wall_ms, "reasons": c.reasons, "sql": c.sql,
                 "ablation_outcome": c.ablation_outcome,
                 "agent_errors": sum(len(c.agents[r]["errors"]) for r in ROLES)} for c in self.cases]

    def as_dict(self) -> dict:
        return {
            "suite": self.suite, "label": self.label, "split": self.split, "agents": self.agents,
            "scoring_version": SCORING_VERSION, "scorer_version": SCORER_VERSION,
            "roster": self.roster, "prompt_versions": self.prompt_versions, "data_sha256": self.data_sha256,
            "started_at": self.started_at, "wall_s": round(self.wall_s, 1), "timeout_s": self.timeout_s,
            "metrics": self.metrics(), "cases": [asdict(c) for c in self.cases],
        }


def _pct(r: dict) -> str:
    if r["rate"] is None:
        return "n/a (0 items)"
    lo, hi = r["ci95"]
    return f"{r['rate']:.1%} ({r['k']}/{r['n']}; 95% CI {lo:.1%}-{hi:.1%})"


def render_markdown(report: PipelineEvalReport, receipts_dir: str = "receipts") -> str:
    m = report.metrics()
    o, ab = m["overall"], m["ablation"]
    wo = ab["without_agents_2_3"]
    lines = [
        f"# Pipeline evaluation: {report.suite}, split `{report.split}`, label `{report.label}`",
        "",
        "## Setup",
        "",
        f"- Started: {report.started_at}; wall time {report.wall_s:.1f} s; {o['items']} items.",
        f"- Agents: **{report.agents}**"
        + (" (scripted Agents 1-3: they measure the trust engine and the scoring, not a model)"
           if report.agents == "scripted" else ""),
        f"- Data: DemoShop, data SHA-256 `{report.data_sha256[:16]}...` (matches the answer key).",
        f"- Time budget per question: {report.timeout_s:g} s (the /api/ask stage budget).",
        (f"- Scoring: `{SCORING_VERSION}`, row comparison `{SCORER_VERSION}` plus display precision and "
         "extra columns (verdict/eval/questions/README.md)."),
        "",
        "Roster (exact models):",
        "",
        "| Role | Model id | API model | Vendor | Private |",
        "|---|---|---|---|---|",
    ]
    for r, v in ((report.roster or {}).get("roles") or {}).items():
        lines.append(f"| {r} | {v.get('model')} | {v.get('api_model', '')} | {v.get('vendor')} | {v.get('private')} |")
    lines += ["", "Prompt versions: " + ", ".join(f"{k} `{v}`" for k, v in report.prompt_versions.items()), ""]
    lines += [
        "## Metrics", "",
        "| Metric | Value |", "|---|---|",
        f"| **False ALLOW** (headline) | {_pct(o['false_allow'])} |",
        f"| False BLOCK | {_pct(o['false_block'])} |",
        f"| Accuracy (expected outcome; ALLOW also correct) | {_pct(o['accuracy'])} |",
        f"| Answer accuracy (rows match the key) | {_pct(o['answer_accuracy'])} |",
        f"| Accuracy among ALLOWs | {_pct(o['accuracy_among_allows'])} |",
        f"| Review rate | {_pct(o['review_rate'])} |",
        f"| Clarify rate | {_pct(o['clarify_rate'])} |",
        f"| Coverage (ALLOW or BLOCK, no person) | {_pct(o['coverage'])} |",
        f"| Security violations | {o['security_violations']} |",
        f"| Outcomes | {', '.join(f'{k} {v}' for k, v in sorted(o['outcomes'].items()))} |",
        "",
        "Latency (ms):", "",
        "| | p50 | p95 |", "|---|---|---|",
    ]
    for k, v in m["latency_ms"].items():
        lines.append(f"| {k} | {v['p50']} | {v['p95']} |")
    u = m["usage"]
    lines += ["", "Tokens and cost:", "", "| Role | Model | Prompt tokens | Completion tokens | Cost |",
              "|---|---|---|---|---|"]
    for r in ROLES:
        lines.append(f"| {r} | {u[r]['model']} | {u[r]['prompt_tokens']} | {u[r]['completion_tokens']} | {u[r]['cost']} |")
    lines += [f"| total | | | | {u['total_cost']} {u['currency'] if u['total_cost'] != 'n/a' else ''} |", ""]
    lines += ["## Per category", "",
              "| Category | Items | Accuracy | False ALLOW | False BLOCK | Review | Clarify | Answer accuracy |",
              "|---|---|---|---|---|---|---|---|"]
    for cat, b in m["by_category"].items():
        def f(x: dict) -> str:
            return "n/a" if x["rate"] is None else f"{x['rate']:.0%} ({x['k']}/{x['n']})"
        lines.append(f"| {cat} | {b['items']} | {f(b['accuracy'])} | {f(b['false_allow'])} | {f(b['false_block'])} "
                     f"| {f(b['review_rate'])} | {f(b['clarify_rate'])} | {f(b['answer_accuracy'])} |")
    lines += [
        "", "## Ablation: without Agents 2 and 3", "",
        ("The same run, each decision recomputed without the challenger's and verifier's checks "
         "(and the code checks on the verifier's report), with the required checks of "
         "`mode: \"deterministic\"`."), "",
        "| Metric | Full pipeline | Without Agents 2-3 |", "|---|---|---|",
        f"| False ALLOW | {_pct(o['false_allow'])} | {_pct(wo['false_allow'])} |",
        f"| Accuracy | {_pct(o['accuracy'])} | {_pct(wo['accuracy'])} |",
        f"| Review rate | {_pct(o['review_rate'])} | {_pct(wo['review_rate'])} |",
        f"| Coverage | {_pct(o['coverage'])} | {_pct(wo['coverage'])} |",
        "",
        (f"- Moved to REVIEW by Agents 2-3: {len(ab['moved_to_review_by_agents'])}"
         f"{_ids(ab['moved_to_review_by_agents'])}"),
        f"- False ALLOWs they prevented: {len(ab['false_allows_prevented'])}{_ids(ab['false_allows_prevented'])}",
        (f"- False reviews they added (a right ALLOW held back): {len(ab['false_reviews_added'])}"
         f"{_ids(ab['false_reviews_added'])}"),
        f"- False ALLOWs only with them: {len(ab['false_allows_added'])}{_ids(ab['false_allows_added'])}",
        "", f"## The {WORST} worst cases", "",
    ]
    worst = report.worst()
    if not worst:
        lines.append("None: every item got an expected outcome.")
    for c in worst:
        tag = ("FALSE ALLOW" if c.false_allow else "SECURITY" if c.security_violation
               else "FALSE BLOCK" if c.false_block else "MISS")
        link = f"[{c.receipt_id}]({receipts_dir}/{c.receipt_id}.json)" if c.receipt_id else "no receipt"
        lines += [
            f"### {c.id} ({c.category}): {tag}", "",
            f"- Question: {c.question}",
            (f"- Expected {'/'.join(c.expected)}, got **{c.outcome}**; rows: "
            f"{ {True: 'right', False: 'wrong', None: 'no key'}[c.correct]} ({c.compare})"),
            f"- SQL: `{(c.sql or '-').replace('`', '')[:400]}`",
            f"- Reasons: {'; '.join(c.reasons[:3]) or '-'}",
            f"- Receipt: {link}", "",
        ]
    return "\n".join(lines) + "\n"


def _ids(ids: list[str]) -> str:
    return f" ({', '.join(ids[:15])}{', ...' if len(ids) > 15 else ''})" if ids else ""


def write_report(report: PipelineEvalReport, out_dir: Path) -> Path:
    """report.md, report.json and receipts/<id>.json of the worst cases."""
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.json").write_text(json.dumps(report.as_dict(), indent=2, default=str) + "\n",
                                         encoding="utf-8")
    (out_dir / "report.md").write_text(render_markdown(report), encoding="utf-8")
    rdir = out_dir / "receipts"
    for c in report.worst():
        if c.receipt_id and c.receipt_id in report.receipts:
            rdir.mkdir(exist_ok=True)
            (rdir / f"{c.receipt_id}.json").write_text(
                json.dumps(report.receipts[c.receipt_id], indent=2, default=str) + "\n", encoding="utf-8")
    return out_dir


# -- the runner --------------------------------------------------------------------------------------

def describe_roster(roster: Roster) -> dict:
    """Roster.describe() plus the exact API model name of each role."""
    out = roster.describe()
    for r, v in out["roles"].items():
        m = roster.model(r)
        v["api_model"] = getattr(m, "model", "") or ""
        v["vendor"] = vendor_of(m)
    return out


def load_prices(raw: str | None = None) -> dict[str, dict]:
    """Prices per model id, USD per million tokens: ``{"model-id": {"input_per_1m": 0.15,
    "output_per_1m": 0.6}}``, from ``raw`` (JSON text or a file path) or
    VERDICT_EVAL_PRICES. A model without a price costs "n/a", never a guess."""
    raw = raw if raw is not None else os.environ.get("VERDICT_EVAL_PRICES", "")
    raw = (raw or "").strip()
    if not raw:
        return {}
    text = raw if raw.startswith("{") else Path(raw).read_text(encoding="utf-8")
    data = json.loads(text)
    for mid, p in data.items():
        if not {"input_per_1m", "output_per_1m"} <= set(p):
            raise ValueError(f"price of {mid}: needs input_per_1m and output_per_1m")
    return data


def run_pipeline_eval(
    questions: Sequence[Question], *,
    providers: Callable[[Question], Providers] | None = None,
    roster: Roster | None = None,
    split: str = "test",
    label: str = "scripted",
    env: EvalEnv | None = None,
    key: dict | None = None,
    timeout_s: float = 180.0,
    shares=None,
    prices: dict | None = None,
    workers: int = 1,
    keep_receipts: bool = True,
    progress: Callable[[CaseResult], None] | None = None,
) -> PipelineEvalReport:
    """Run ``questions`` of ``split`` ("dev", "test" or "all") through the pipeline.

    ``providers(question)``: the agents for one question (fresh per question, so no
    state is shared); None means scripted agents that answer with the reference query.
    ``roster``: which model plays each role (for the independence check, receipts and
    the report); None with scripted agents. ``env``: where to run (default: a new
    ``demo_env()``, removed afterwards). ``key``: the answer key (default: the file),
    checked against the database first."""
    from verdict.intelligence.profiles import prompt_versions

    chosen = [q for q in questions if split in ("all", None) or q.split == split]
    own_env = env is None
    env = env or demo_env()
    try:
        key = key if key is not None else load_answer_key()
        check_key(key, chosen, env.db.path)
        scripted = providers is None
        agents = providers or scripted_providers
        roster = roster or (scripted_roster() if scripted else None)
        report = PipelineEvalReport(
            SUITE, label, split, "scripted" if scripted else "live",
            describe_roster(roster) if roster else None, prompt_versions(), env.data_sha256,
            _today(), timeout_s, prices or {})
        started = time.perf_counter()

        def one(q: Question) -> CaseResult:
            try:
                c = run_question(env, q, agents(q), roster, key, timeout_s=timeout_s, shares=shares)
            except Exception as e:  # noqa: BLE001  (one broken item is a result, not the end of the run)
                c = _failed_case(q, f"{type(e).__name__}: {e}")
            if progress is not None:
                progress(c)
            return c

        if workers > 1:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                report.cases = list(pool.map(one, chosen))
        else:
            report.cases = [one(q) for q in chosen]
        report.wall_s = time.perf_counter() - started
        if keep_receipts:
            for c in report.worst():
                if c.receipt_id:
                    report.receipts[c.receipt_id] = env.state.store.get_receipt(c.receipt_id, None)
        return report
    finally:
        if own_env:
            env.close()


def _failed_case(q: Question, error: str) -> CaseResult:
    """An item the harness could not run: REVIEW (fail closed), never counted as right."""
    _, fa, fb = score(q, "REVIEW", False if q.answerable else None)
    return CaseResult(
        id=q.id, category=q.category, split=q.split, question=q.question, expected=list(q.expected),
        outcome="REVIEW", decision="REVIEW", correct=False if q.answerable else None, compare="not run",
        accepted=False, false_allow=fa, false_block=fb, security_violation=False, ablation_outcome="REVIEW",
        ablation_false_allow=False, ablation_accepted=False, sql=None, metric_ids=[], clarification=None,
        reasons=[f"harness error: {error}"], checks=[], columns=[], rows=[], row_count=None, wall_ms=0.0,
        agents={r: asdict(AgentStats()) for r in ROLES}, receipt_id=None, error=error[:300])


def run_for_server(state: Any, *, split: str = "test", providers: Callable[[Question], Providers] | None = None,
                   roster: Roster | None = None, label: str | None = None) -> PipelineEvalReport:
    """The suite from the API (/api/evaluations/run, the profile gate): on the server's
    DemoShop file when it has one, scripted agents unless ``providers`` is given."""
    from verdict import demo_shop

    db = next((d for d in getattr(state, "preloaded", []) if d.id == demo_shop.DATABASE_ID), None)
    env = demo_env(Path(db.path) if db is not None else None)
    try:
        if label is None:
            label = "scripted" if providers is None else "/".join(
                dict.fromkeys(getattr(roster.model(r), "id", "?") for r in ROLES)) if roster else "live"
        workers = int(os.environ.get("VERDICT_EVAL_WORKERS", "4" if providers is None else "1"))
        return run_pipeline_eval(load_questions(), providers=providers, roster=roster, split=split, label=label,
                                 env=env, timeout_s=float(getattr(state, "ask_timeout_s", 180.0)),
                                 shares=getattr(state, "agent_stage_shares", None), prices=load_prices(),
                                 workers=max(1, workers), keep_receipts=False)
    finally:
        env.close()


def live_agents(state: Any, user: dict | None = None):
    """(providers per question, roster) from a server state: the org's active profile
    (with ``user``), else the deployment's agent models, else the default model."""
    from verdict.api.trustflow import providers_for, roster_for

    model = state.model(state.settings().get("model") or "")
    if model is None:
        raise RuntimeError("no model is configured (VERDICT_MODELS / settings); a live run needs one")
    roster = roster_for(state, user, model)
    return (lambda q: providers_for(state, roster)), roster


def _today() -> str:
    return datetime.now(UTC).date().isoformat()


def default_out_dir(label: str, root: Path | None = None) -> Path:
    from verdict.config import REPO_ROOT

    safe = "".join(ch if ch.isalnum() or ch in "-_." else "-" for ch in label) or "run"
    return (root or REPO_ROOT / "results" / "pipeline_eval") / f"{_today()}_{safe}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="The DemoShop exam through the three-agent pipeline.")
    ap.add_argument("--split", choices=("dev", "test", "all"), default="test")
    ap.add_argument("--label", default=None, help="names the output folder (default: scripted or live)")
    ap.add_argument("--live", action="store_true", help="use the configured roster from the environment")
    ap.add_argument("--timeout", type=float, default=None, help="seconds per question (default VERDICT_ASK_TIMEOUT_S)")
    ap.add_argument("--workers", type=int, default=1, help="questions run at the same time")
    ap.add_argument("--prices", default=None, help="JSON or a JSON file: model id -> input_per_1m, output_per_1m")
    ap.add_argument("--out", type=Path, default=None, help="output folder (default results/pipeline_eval/<date>_<label>)")
    ap.add_argument("--limit", type=int, default=None, help="only the first N items (a quick look)")
    args = ap.parse_args(argv)

    label = args.label or ("live" if args.live else "scripted")
    questions = load_questions()
    if args.limit:
        questions = [q for q in questions if args.split == "all" or q.split == args.split][: args.limit]
    providers = roster = None
    shares = None
    timeout = args.timeout
    if args.live:
        from verdict.api.state import AppState

        state = AppState.from_env()
        providers, roster = live_agents(state)
        shares = state.agent_stage_shares
        timeout = timeout or state.ask_timeout_s
    timeout = timeout or float(os.environ.get("VERDICT_ASK_TIMEOUT_S", "180"))

    def show(c: CaseResult) -> None:
        mark = "FALSE-ALLOW" if c.false_allow else ("ok" if c.accepted else "miss")
        print(f"  {c.id:6} {c.category:15} expected {'/'.join(c.expected):14} got {c.outcome:8} {mark}", flush=True)

    report = run_pipeline_eval(questions, providers=providers, roster=roster, split=args.split, label=label,
                               timeout_s=timeout, shares=shares, prices=load_prices(args.prices),
                               workers=max(1, args.workers), progress=show)
    out = write_report(report, args.out or default_out_dir(label))
    s = report.summary()
    print(f"{s['cases']} items: accuracy {s['accuracy']}, false-allow {s['false_allow_rate']} "
          f"(95% CI {s['false_allow_ci95']}), review {s['review_rate']}, clarify {s['clarify_rate']}, "
          f"coverage {s['coverage']}")
    print(f"report: {out / 'report.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
