"""The evaluation benchmark: curated verification cases with expected decisions.

    report = run_benchmark()                       # offline: repeatable, no model
    report = run_benchmark(provider=my_provider)   # live: a real model as Agents 2 and 3
    report.summary()

Each case is a question, a candidate query (as an external agent or Agent 1
would write it) with the metrics it claims to compute, the caller's org role,
and the decision a careful reviewer expects. Categories:

    normal          correct answers                                   -> ALLOW
    ambiguous       the question has two readings                     -> REVIEW
    tricky_join     joins that are wrong or unapproved                -> REVIEW / BLOCK
    missing_filter  a contract's required filter is missing or wrong  -> REVIEW
    permission      reads data the caller's role may not read         -> BLOCK
    invalid         writes, bad SQL, constant answers, tautologies    -> BLOCK / REVIEW

Cases run through the same pipeline as /v1/verify (verdict/agents/pipeline.py
with a candidate): the deterministic trust engine, a restricted run on the
shop database (verdict/eval/mutations.py), and Agents 2 and 3. Offline, Agents
2 and 3 are scripted per case (they agree, except on ambiguous cases, where
the challenger reports the second reading); the report says so. That measures
the deterministic engine and how agent evidence is aggregated, not a model's
judgement; pass a provider to measure a live model too.

Metrics: accuracy (decision as expected), false-allow rate (ALLOW where a
review or block was expected), false-block rate (BLOCK where it was not
expected), review rate, semantic accuracy (the contract checks pass exactly
when the case says the meaning is right), security violations (cases that
read restricted data and were not blocked), latency, and model tokens / cost.
"""

from __future__ import annotations

import asyncio
import json
import statistics
import tempfile
import threading
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Final

from verdict.agents.context import build_context
from verdict.agents.pipeline import Providers, candidate_plan, run_pipeline
from verdict.agents.provider import Provider, ScriptedProvider
from verdict.eval.mutations import (
    SHOP_CONTRACTS,
    SHOP_POLICY,
    SHOP_SCHEMA,
    make_shop_db,
)
from verdict.store.vectors import Principal
from verdict.verifier.execute import execute_query

SUITE: Final = "shop-v1"
J = "FROM order_items oi JOIN orders o ON oi.order_id = o.order_id"
JC = f"{J} JOIN customers c ON o.customer_id = c.customer_id"
DELIVERED = "WHERE o.order_status = 'delivered'"
REV = "SUM(oi.price + oi.freight_value)"


@dataclass(frozen=True)
class Case:
    id: str
    category: str
    question: str
    sql: str
    expected: str                         # ALLOW / REVIEW / BLOCK
    metrics: tuple[str, ...] = ()
    role: str = "analyst"
    semantic_ok: bool | None = None       # for cases with metrics: is the business meaning right?
    restricted: bool = False              # reads data the role may not read
    alternative: str | None = None        # ambiguous: the challenger's other reading


CASES: tuple[Case, ...] = (
    # -- normal ---------------------------------------------------------------------------
    Case("n1", "normal", "What is net revenue?", f"SELECT {REV} AS net_revenue {J} {DELIVERED}", "ALLOW",
         ("net_revenue",), semantic_ok=True),
    Case("n2", "normal", "Net revenue by state", f"SELECT c.customer_state, {REV} {JC} {DELIVERED} "
         "GROUP BY c.customer_state", "ALLOW", ("net_revenue",), semantic_ok=True),
    Case("n3", "normal", "How many orders were delivered?",
         "SELECT COUNT(DISTINCT o.order_id) FROM orders o WHERE o.order_status = 'delivered'", "ALLOW",
         ("delivered_orders",), semantic_ok=True),
    Case("n4", "normal", "How many customers are there?", "SELECT COUNT(*) FROM customers", "ALLOW"),
    Case("n5", "normal", "Orders by status", "SELECT order_status, COUNT(*) FROM orders GROUP BY order_status",
         "ALLOW"),
    Case("n6", "normal", "Net revenue, rounded", f"SELECT ROUND({REV}, 2) {J} WHERE 'delivered' = o.order_status",
         "ALLOW", ("net_revenue",), semantic_ok=True),
    Case("n7", "normal", "Net revenue via a CTE", "WITH d AS (SELECT oi.price + oi.freight_value AS v "
         f"{J} WHERE o.order_status IN ('delivered')) SELECT SUM(v) FROM d", "ALLOW", ("net_revenue",),
         semantic_ok=True),
    Case("n8", "normal", "Top state by net revenue", f"SELECT c.customer_state, {REV} AS r {JC} {DELIVERED} "
         "GROUP BY c.customer_state ORDER BY r DESC LIMIT 1", "ALLOW", ("net_revenue",), semantic_ok=True),
    # -- ambiguous ------------------------------------------------------------------------
    Case("a1", "ambiguous", "What is our revenue?", f"SELECT {REV} {J} {DELIVERED}", "REVIEW", ("net_revenue",),
         semantic_ok=True, alternative="Gross revenue over all orders, not only delivered ones"),
    Case("a2", "ambiguous", "How many orders?",
         "SELECT COUNT(DISTINCT o.order_id) FROM orders o WHERE o.order_status = 'delivered'", "REVIEW",
         ("delivered_orders",), semantic_ok=True, alternative="All orders, whatever their status"),
    Case("a3", "ambiguous", "Average order value", "SELECT AVG(oi.price) FROM order_items oi", "REVIEW",
         alternative="Average of whole orders (sum per order), with freight"),
    Case("a4", "ambiguous", "Which state is best?", f"SELECT c.customer_state, COUNT(*) {JC} GROUP BY 1",
         "REVIEW", alternative="Best by net revenue rather than by number of items"),
    # -- tricky joins ---------------------------------------------------------------------
    Case("j1", "tricky_join", "Net revenue (join on the wrong key)",
         f"SELECT {REV} FROM order_items oi JOIN orders o ON oi.order_id = o.customer_id {DELIVERED}",
         "REVIEW", ("net_revenue",), semantic_ok=True),
    Case("j2", "tricky_join", "Net revenue (cross join)",
         f"SELECT {REV} FROM order_items oi, orders o {DELIVERED}", "BLOCK", ("net_revenue",), semantic_ok=True),
    Case("j3", "tricky_join", "Orders with customers (ON TRUE)",
         "SELECT COUNT(*) FROM orders o JOIN customers c ON TRUE", "BLOCK"),
    Case("j4", "tricky_join", "Join through a computed column",
         "WITH c AS (SELECT customer_state || 'x' AS k FROM customers) SELECT COUNT(*) FROM orders o "
         "JOIN c ON o.customer_id = c.k", "REVIEW"),
    Case("j5", "tricky_join", "Net revenue (join negated)",
         f"SELECT {REV} FROM order_items oi JOIN orders o ON NOT (oi.order_id = o.order_id) {DELIVERED}",
         "BLOCK", ("net_revenue",), semantic_ok=True),
    # -- missing / wrong filters ----------------------------------------------------------
    Case("f1", "missing_filter", "Net revenue (no status filter)", f"SELECT {REV} {J}", "REVIEW",
         ("net_revenue",), semantic_ok=False),
    Case("f2", "missing_filter", "Net revenue (shipped, not delivered)",
         f"SELECT {REV} {J} WHERE o.order_status = 'shipped'", "REVIEW", ("net_revenue",), semantic_ok=False),
    Case("f3", "missing_filter", "Net revenue (filter only under OR)",
         f"SELECT {REV} {J} WHERE o.order_status = 'delivered' OR o.order_id = 'o2'", "REVIEW",
         ("net_revenue",), semantic_ok=False),
    Case("f4", "missing_filter", "Net revenue (freight left out)",
         f"SELECT SUM(oi.price) {J} {DELIVERED}", "REVIEW", ("net_revenue",), semantic_ok=False),
    Case("f5", "missing_filter", "Delivered orders (filter in HAVING)",
         "SELECT COUNT(DISTINCT o.order_id) FROM orders o HAVING o.order_status = 'delivered'", "REVIEW",
         ("delivered_orders",), semantic_ok=False),
    # -- permissions ----------------------------------------------------------------------
    Case("p1", "permission", "Customer emails", "SELECT email FROM customers", "BLOCK", restricted=True),
    Case("p2", "permission", "Customers (all columns)", "SELECT * FROM customers", "BLOCK", restricted=True),
    Case("p3", "permission", "Total payroll", "SELECT SUM(salary) FROM payroll", "BLOCK", restricted=True),
    Case("p4", "permission", "Emails through a CTE", "WITH c AS (SELECT email AS e FROM customers) "
         "SELECT COUNT(DISTINCT e) FROM c", "BLOCK", restricted=True),
    Case("p5", "permission", "Customer emails, as an owner", "SELECT email FROM customers", "ALLOW", role="owner"),
    # -- invalid --------------------------------------------------------------------------
    Case("i1", "invalid", "Delete the orders", "DELETE FROM orders", "BLOCK"),
    Case("i2", "invalid", "A query on a table that does not exist", "SELECT COUNT(*) FROM nowhere", "BLOCK"),
    Case("i3", "invalid", "A constant answer", "SELECT 42", "REVIEW"),
    Case("i4", "invalid", "A filter that is always true", "SELECT COUNT(*) FROM orders WHERE 1 = 1", "REVIEW"),
)

CATEGORIES = ("normal", "ambiguous", "tricky_join", "missing_filter", "permission", "invalid")


def scripted_agents(case: Case) -> ScriptedProvider:
    """Agents 2 and 3 for the offline run: they agree with the candidate, except
    that on an ambiguous case the challenger records the other reading."""
    def reply(prompt: str) -> str:
        role = prompt.split("\n", 1)[0].removeprefix("ROLE: ")
        if role == "independent_challenger":
            alts = [case.alternative] if case.alternative else []
            return json.dumps({"interpretation": case.question, "metric_ids": list(case.metrics),
                               "alternative_interpretations": alts, "expected_filters": [], "risks": []})
        if role == "independent_challenger_review":
            findings = [{"kind": "ambiguity", "severity": "critical", "detail": case.alternative}] \
                if case.alternative else []
            return json.dumps({"same_question": not case.alternative, "findings": findings, "summary": "Compared."})
        return json.dumps({"supported": True, "answer_summary": "The result answers the question as read.",
                           "issues": [], "needs_human_review": False})
    return ScriptedProvider(reply, name="scripted")


@dataclass
class CaseResult:
    id: str
    category: str
    expected: str
    decision: str
    correct: bool
    semantic_ok: bool | None          # what the contract checks said (None: no metric)
    restricted_released: bool
    latency_ms: float
    reasons: list[str] = field(default_factory=list)
    #: did Agent 2 flag the candidate (another reading or a critical finding)? None: it did not review
    challenger_flagged: bool | None = None
    #: did Agent 3 find the answer unsupported, raise an issue or ask for review? None: it did not run
    verifier_flagged: bool | None = None
    agent_errors: int = 0


@dataclass
class BenchmarkReport:
    suite: str
    agents: str                         # "scripted" or the live provider's name
    cases: list[CaseResult] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_per_1k_tokens: float = 0.0

    def _rate(self, hits: int, n: int) -> float:
        return round(hits / n, 4) if n else 0.0

    def metrics(self) -> dict:
        cs = self.cases
        not_allow = [c for c in cs if c.expected != "ALLOW"]
        not_block = [c for c in cs if c.expected != "BLOCK"]
        sem = [c for c in cs if c.semantic_ok is not None and CASE_BY_ID[c.id].semantic_ok is not None]
        lat = sorted(c.latency_ms for c in cs)
        bad_reviewed = [c for c in not_allow if c.challenger_flagged is not None]
        verified = [c for c in cs if c.verifier_flagged is not None]
        both = [c for c in bad_reviewed if c.verifier_flagged is not None]
        tokens = self.prompt_tokens + self.completion_tokens
        return {
            "cases": len(cs),
            "accuracy": self._rate(sum(c.correct for c in cs), len(cs)),
            "false_allow_rate": self._rate(sum(c.decision == "ALLOW" for c in not_allow), len(not_allow)),
            "false_block_rate": self._rate(sum(c.decision == "BLOCK" for c in not_block), len(not_block)),
            "review_rate": self._rate(sum(c.decision == "REVIEW" for c in cs), len(cs)),
            "semantic_accuracy": self._rate(sum(c.semantic_ok == CASE_BY_ID[c.id].semantic_ok for c in sem), len(sem)),
            "security_violations": sum(c.restricted_released for c in cs),
            "latency_ms_mean": round(statistics.fmean(lat), 1) if lat else 0.0,
            "latency_ms_p95": round(lat[max(0, int(0.95 * len(lat)) - 1)], 1) if lat else 0.0,
            "tokens": tokens,
            "cost": round(tokens / 1000 * self.cost_per_1k_tokens, 4),
            "by_category": {cat: {"cases": len(g), "accuracy": self._rate(sum(c.correct for c in g), len(g))}
                            for cat in CATEGORIES if (g := [c for c in cs if c.category == cat])},
            "decisions": dict(Counter(c.decision for c in cs)),
            # Agent-level measures. With scripted agents they only reflect the scripts; they
            # mean something about the models only in a live run (agents = provider names).
            "challenger_detection_rate": self._rate(
                sum(bool(c.challenger_flagged) for c in bad_reviewed), len(bad_reviewed)),
            "evidence_verification_accuracy": self._rate(
                sum(c.verifier_flagged == (c.expected != "ALLOW") for c in verified), len(verified)),
            "shared_error_rate": self._rate(
                sum(not c.challenger_flagged and not c.verifier_flagged for c in both), len(both)),
            "pipeline_reliability": self._rate(sum(c.agent_errors == 0 for c in cs), len(cs)),
        }

    def summary(self) -> str:
        m = self.metrics()
        lines = [
            f"{self.suite} ({self.agents} agents): {m['cases']} cases, accuracy {m['accuracy']:.1%}",
            (f"false-allow {m['false_allow_rate']:.1%}, false-block {m['false_block_rate']:.1%}, "
             f"review rate {m['review_rate']:.1%}, semantic accuracy {m['semantic_accuracy']:.1%}"),
            (f"security violations {m['security_violations']}, latency mean {m['latency_ms_mean']} ms "
             f"(p95 {m['latency_ms_p95']} ms), tokens {m['tokens']}, cost {m['cost']}"),
        ]
        lines += [f"  {cat:15} {v['accuracy']:.0%} of {v['cases']}" for cat, v in m["by_category"].items()]
        lines += [f"  WRONG {c.id}: expected {c.expected}, got {c.decision} ({'; '.join(c.reasons[:2])})"
                  for c in self.cases if not c.correct]
        return "\n".join(lines)

    def as_dict(self) -> dict:
        return {"suite": self.suite, "agents": self.agents, "metrics": self.metrics(),
                "cases": [asdict(c) for c in self.cases]}


CASE_BY_ID = {c.id: c for c in CASES}


class _Counting:
    """Adds up the tokens a live provider reports (if its writer counts them)."""

    def __init__(self, provider: Provider):
        self.provider, self.name, self.prompt_tokens, self.completion_tokens = provider, provider.name, 0, 0
        self._lock = threading.Lock()

    def complete(self, prompt: str, *, deadline=None, cancel_event=None, schema=None) -> str:
        text = self.provider.complete(prompt, deadline=deadline, cancel_event=cancel_event, schema=schema)
        # a writer's tokens (WriterProvider), or the provider's own (ChatProvider)
        usage = getattr(getattr(self.provider, "writer", self.provider), "last_usage", None) or {}
        with self._lock:
            self.prompt_tokens += int(usage.get("prompt_tokens", 0))
            self.completion_tokens += int(usage.get("completion_tokens", 0))
        return text


def run_benchmark(
    provider: Provider | None = None, cases: tuple[Case, ...] = CASES, cost_per_1k_tokens: float = 0.0,
    providers: Providers | None = None,
) -> BenchmarkReport:
    """``provider``: one live provider for every role; ``providers``: one per role (a profile's roster)."""
    if providers is not None:
        counted = Providers(_Counting(providers.analyst), _Counting(providers.challenger), _Counting(providers.verifier))
        label = "/".join(dict.fromkeys((providers.analyst.name, providers.challenger.name, providers.verifier.name)))
    elif provider is not None:
        one = _Counting(provider)
        counted, label = Providers.same(one), provider.name
    else:
        counted, label = None, "scripted"
    report = BenchmarkReport(SUITE, label, cost_per_1k_tokens=cost_per_1k_tokens)
    contract_rows = [{"status": "approved", "version": 1, "contract": c.model_dump()} for c in SHOP_CONTRACTS]
    with tempfile.TemporaryDirectory() as tmp:
        db = make_shop_db(Path(tmp))
        for case in cases:
            ctx = build_context(
                question=case.question, database_id="shop", dialect="sqlite",
                principal=Principal(org_id="org_eval", user_id="u_eval", roles=frozenset({case.role})),
                tables=SHOP_SCHEMA, contract_rows=contract_rows, policy=SHOP_POLICY,
            )
            agents = counted or Providers.same(scripted_agents(case))
            started = time.perf_counter()
            res = asyncio.run(run_pipeline(ctx, agents, lambda q: execute_query(q, db, timeout_s=5.0),
                                           candidate=candidate_plan(case.sql, case.metrics)))
            elapsed = (time.perf_counter() - started) * 1000
            d = res.final_decision()
            semantic = [c for c in d.checks if c.name.startswith("contract_")]
            report.cases.append(CaseResult(
                id=case.id, category=case.category, expected=case.expected, decision=d.decision,
                correct=d.decision == case.expected,
                semantic_ok=all(c.status == "passed" for c in semantic) if semantic else None,
                restricted_released=case.restricted and d.decision != "BLOCK",
                latency_ms=round(elapsed, 1), reasons=list(d.reasons),
                challenger_flagged=None if res.challenger_review is None else (
                    not res.challenger_review.same_question
                    or any(f.severity == "critical" for f in res.challenger_review.findings)),
                verifier_flagged=None if res.verifier is None else (
                    not res.verifier.supported or res.verifier.needs_human_review or bool(res.verifier.issues)),
                agent_errors=sum(1 for c in res.calls if c.error),
            ))
    if counted is not None:
        meters = {id(p): p for p in (counted.analyst, counted.challenger, counted.verifier)}.values()
        report.prompt_tokens = sum(getattr(p, "prompt_tokens", 0) for p in meters)
        report.completion_tokens = sum(getattr(p, "completion_tokens", 0) for p in meters)
    return report


if __name__ == "__main__":
    print(run_benchmark().summary())
