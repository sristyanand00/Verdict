"""One trust run for an API request: context, providers, pipeline, receipt.

Shared by /api/ask, /api/agents/run and /v1/verify, so all three apply the same
permissions, contracts, data policy and decision rules, and all write the same
kind of receipt.

    run = run_trust(s, user, db, question, model)                 # the agents answer
    run = run_trust(s, user, db, question, model, candidate=plan) # verify a candidate
    run.result.decision.decision, run.receipt["id"]
"""

from __future__ import annotations

import asyncio
import logging
import threading
from dataclasses import dataclass

from fastapi import HTTPException

from verdict.agents.budget import Budget
from verdict.agents.context import AgentContext, build_context
from verdict.agents.pipeline import Cancelled, PipelineResult, Providers, run_pipeline
from verdict.agents.roster import (
    AgentDecoding,
    Roster,
    agent_provider,
    independence_check,
    resolve_roster,
)
from verdict.agents.schemas import AnalystPlan
from verdict.api.audit_log import audit
from verdict.api.deps import run_sql
from verdict.api.observability import record_cancelled_run, record_trust_run
from verdict.api.routes.data import database_tables
from verdict.rbac import org_role
from verdict.store.vectors import Passage, Principal
from verdict.trust.grain import normalize_keys
from verdict.trust.keys import keys_of_tables
from verdict.trust.policy import DataPolicy
from verdict.trust.receipts import build_receipt

log = logging.getLogger(__name__)

#: Knowledge passages given to the agents, at most.
MAX_KNOWLEDGE = 20


@dataclass
class TrustRun:
    ctx: AgentContext
    result: PipelineResult
    receipt: dict
    contract_rows: list[dict]
    knowledge: dict | None = None      # the database's approved knowledge used in the run
    roster: Roster | None = None       # which model played each agent role (None: no agents)


def s_knowledge(run: TrustRun) -> dict:
    return run.knowledge or {}


def relationships(db) -> list[str]:
    """Known joins of a SQLite database ("a.x = b.y"), declared or inferred."""
    if db.engine != "sqlite":
        return []
    from verdict.engine.profiler import profile_database

    return [f"{r.from_table}.{r.from_column} = {r.to_table}.{r.to_column}"
            for r in profile_database(db.path).relationships]


def knowledge_passages(s, db_id: str, limit: int = MAX_KNOWLEDGE, *, principal: Principal | None = None,
                       question: str | None = None) -> list[Passage]:
    """What the org has taught Verdict, as passages for the agents: data inside the
    prompt's data block, never instructions. At most ``limit``, in this order:

    1. meanings of the database;
    2. the org's document chunks most like ``question`` that ``principal`` may read
       (verdict/engine/documents.py), each labelled with its document's title and
       chunk index; when the database has approved examples, at least half of what
       is left after the meanings stays theirs;
    3. approved examples (question and SQL) of the database.

    Without ``principal`` and ``question`` no documents are searched. A failed
    search (say, the embedding server is down) gives no document passages and is
    logged; it cannot raise a decision, which the trust engine makes from checks."""
    kn = s.store.knowledge(db_id)
    meanings: list[Passage] = []
    for m in kn.get("meanings", [])[:limit]:
        hint = f" (SQL hint: {m['sql_hint']})" if m.get("sql_hint") else ""
        meanings.append(Passage(id=m["id"], document_id="meaning", text=f"{m['term']}: {m['definition']}{hint}",
                                score=1.0))
    examples = kn.get("examples", [])
    left = max(0, limit - len(meanings))
    docs: list[Passage] = []
    k = left - min(len(examples), left // 2)
    if principal is not None and question and k > 0:
        from verdict.engine.documents import documents_for

        try:
            docs = documents_for(s).search(principal, question, k)
        except Exception as exc:  # noqa: BLE001  (retrieval is optional context; the run goes on without it)
            log.warning("document retrieval failed: %s", type(exc).__name__)
    out = meanings + docs
    for e in examples[: max(0, limit - len(out))]:
        out.append(Passage(id=e["id"], document_id="approved_example",
                           text=f"Question: {e['question']}\nApproved SQL: {e['sql']}", score=1.0))
    return out


def knowledge_checks(question: str, result, kn: dict, schema: dict, sql: str) -> list:
    """Checks against what the org has approved and what the data holds:

    known_numbers      the answer contradicts an approved answer to a near-identical
                       question (an approved example or known number): review
    concept_in_schema  the question asks for a concept the database does not hold at
                       all (customer satisfaction on a sales table): review
    """
    from verdict.engine.generate import missing_schema_concept
    from verdict.engine.knowledge import find_conflict
    from verdict.engine.trust import failed, passed

    out = []
    conflict, compared = find_conflict(question, result, kn.get("examples", []), kn.get("known_numbers", []))
    if conflict is not None:
        out.append(failed("known_numbers", "evidence", conflict.text))
    elif compared:
        out.append(passed("known_numbers", "evidence", f"agrees with {compared} approved answer(s)"))
    schema_text = " ".join(f"{t} {' '.join(cs)}" for t, cs in schema.items())
    gap = missing_schema_concept(question, schema_text, [m.get("term", "") for m in kn.get("meanings", [])], sql)
    if gap is not None:
        out.append(failed("concept_in_schema", "evidence", f"the data has nothing about '{gap}'"))
    return out


def org_of(user: dict) -> str:
    org = user.get("org_id")
    if not org:
        raise HTTPException(403, "Your account is not in an organization.")
    return org


def build_trust_context(s, user: dict, db, question: str, conversation: str | None = None
                        ) -> tuple[AgentContext, list[dict]]:
    org = org_of(user)
    described = database_tables(db)
    tables = {t["name"]: [c["name"] for c in t["columns"]] for t in described}
    stored = s.store.get_data_policy(org, db.id)
    rows = s.store.approved_contracts(org, db.id)
    # The org's active profile decides whether approved knowledge is retrieved, and how much.
    from verdict.intelligence.profiles import active_profile

    profile = active_profile(s.store, org)
    retrieval = (profile or {}).get("config", {}).get("retrieval") or {}
    limit = 0 if retrieval.get("enabled") is False else int(retrieval.get("max_passages") or MAX_KNOWLEDGE)
    principal = Principal(org_id=org, user_id=user["id"], roles=frozenset({org_role(user)}))
    ctx = build_context(
        question=question, database_id=db.id, dialect=db.engine,
        principal=principal,
        tables=tables, contract_rows=rows,
        passages=(knowledge_passages(s, db.id, limit, principal=principal, question=question) if limit else []) + (
            [Passage(id="turns", document_id="previous_turns", text=conversation, score=1.0)] if conversation else []),
        policy=DataPolicy.model_validate(stored, context={"dialect": db.engine}) if stored else None,
        relationships=relationships(db), unique_keys=normalize_keys(keys_of_tables(described)),
    )
    return ctx, rows


def roster_for(s, user: dict | None, model, second=None) -> Roster:
    """Which model plays each agent role (verdict/agents/roster.py): the org's active
    intelligence profile, else the deployment defaults, else ``model``. ``second``
    (the user's second-model setting) becomes the challenger only if it is private
    and no profile or default names one. Raises RosterError when the choice breaks policy."""
    from verdict.intelligence.profiles import active_profile, policy_of

    profile = active_profile(s.store, (user or {}).get("org_id")) if user else None
    if profile is not None:
        cfg = profile["config"]
        return resolve_roster(s.model, model, cfg.get("agents") or {}, policy_of(cfg), f"profile v{profile['version']}")
    configured = dict(s.agent_models)
    if second is not None and getattr(second, "private", False) and "challenger" not in configured:
        configured["challenger"] = second.id
    source = "deployment" if s.agent_models else "request"
    return resolve_roster(s.model, model, configured, s.agent_policy, source)


def providers_for(s, roster: Roster, wrap=None) -> Providers:
    """One provider per role, from the roster (no state shared between agents).

    An OpenAI-compatible model gets the agents' own ``ChatProvider`` (no system
    prompt, temperature 0, the role's token limit, JSON mode); other kinds keep
    their writer. A server whose ``writer_factory`` was replaced (tests, offline
    demos) keeps the writer path for every model, so injected writers still answer.
    ``wrap``: applied to each writer or ChatProvider (usage metering)."""
    from verdict.api.state import make_writer

    use_chat = s.writer_factory is make_writer
    decoding = getattr(s, "agent_decoding", None) or AgentDecoding()

    def make(m, role):
        return agent_provider(m, role, decoding=decoding, writer_factory=s.writer_factory,
                              use_chat=use_chat, wrap=wrap)

    return Providers(make(roster.analyst, "analyst"), make(roster.challenger, "challenger"),
                     make(roster.verifier, "verifier"))


def write_receipt(s, user: dict, run_ctx: AgentContext, result: PipelineResult, contract_rows: list[dict],
                  ask_id: str | None = None, extra: dict | None = None) -> dict:
    used = {r.contract.metric_id for r in run_ctx.contracts}
    payload = build_receipt(
        org_id=org_of(user), user_id=user["id"], database_id=run_ctx.database_id, dialect=run_ctx.dialect,
        question=run_ctx.question, schema={t.name: t.columns for t in run_ctx.tables}, policy=run_ctx.policy,
        contracts=[{"metric_id": r["metric_id"], "version": r["version"], "contract": r["contract"]}
                   for r in contract_rows if r["metric_id"] in used],
        calls=[c.__dict__ for c in result.calls], sql=result.plan.sql if result.plan else None,
        execution=result.execution, decision=result.final_decision(),
        challenger_view_sha256=result.challenger_view_sha256,
    )
    from verdict.engine.documents import document_receipt_entries

    docs = document_receipt_entries(run_ctx.passages)
    if docs:        # which document chunks the agents were given: ids and hashes, never the text
        payload["document_passages"] = docs
    payload.update(extra or {})
    return s.store.add_receipt(user["id"], result.final_decision().decision, payload, ask_id=ask_id)


def run_trust(
    s, user: dict, db, question: str, model, *, second=None, candidate: AnalystPlan | None = None,
    use_agents: bool = True, ask_id: str | None = None, extra: dict | None = None,
    agent_timeout_s: float | None = None, conversation: str | None = None, wrap=None,
    budget: Budget | None = None, cancel: threading.Event | None = None, roster: Roster | None = None,
) -> TrustRun:
    """The whole run; call from a worker thread (it starts its own event loop).
    ``conversation``: earlier turns of the thread, given to the agents as data.
    ``budget``: the time per pipeline stage (verdict/agents/budget.py); without it,
    each agent call gets ``agent_timeout_s`` (or the pipeline's default).
    ``cancel``: the ask's cancel event. Once set, agent calls in flight are cancelled, no
    later stage runs, and ``Cancelled`` is raised: no receipt, no decision counted.
    ``roster``: already resolved by the caller (``roster_for``), else resolved here."""
    ctx, rows = build_trust_context(s, user, db, question, conversation)
    if not use_agents:
        roster = None
    elif roster is None:
        roster = roster_for(s, user, model, second)
    providers = providers_for(s, roster, wrap) if roster is not None else None
    kwargs: dict = {} if agent_timeout_s is None else {"agent_timeout_s": agent_timeout_s}
    if budget is not None:
        kwargs["budget"] = budget
    kn = s.store.knowledge(db.id)
    result = asyncio.run(run_pipeline(ctx, providers, lambda sql: run_sql(db, sql),
                                      candidate=candidate, use_agents=use_agents,
                                      result_checks=lambda r, sql: knowledge_checks(
                                          question, r, kn, {t.name: t.columns for t in ctx.tables}, sql),
                                      extra_checks=[independence_check(roster)] if roster else [],
                                      cancel=cancel, **kwargs))
    if result.cancelled:
        record_cancelled_run(result.calls)          # /metrics: the calls made, no decision
        raise Cancelled(result.calls)
    extra = {**(extra or {}), "agent_roster": roster.describe() if roster else None}
    receipt = write_receipt(s, user, ctx, result, rows, ask_id=ask_id, extra=extra)
    record_trust_run(result.final_decision().decision, result.calls)   # /metrics
    ex = result.execution
    audit(s.store, user, "trust.run", receipt["id"], {      # model calls and database access, no content
        "decision": result.final_decision().decision, "database_id": db.id, "engine": db.engine,
        "rows": len(ex.rows) if ex is not None and ex.ok else None,
        "elapsed_ms": ex.elapsed_ms if ex is not None else None,
        "roster_source": roster.source if roster else "deterministic",
        "agents": [{"agent": c.agent, "model": c.provider, "ok": c.ok, "retries": c.transient_retries,
                    "ms": round((c.finished_at - c.started_at) * 1000)} for c in result.calls],
    })
    return TrustRun(ctx, result, receipt, rows, kn, roster)


def alternative_options(run: TrustRun, db) -> list[dict] | None:
    """When Agent 2 reads the question differently and proposes its own query, both
    readings as options for the person to choose from, if Agent 2's query also
    passes the trust engine (policy, permissions, semantics) and runs. None otherwise.

    Each option: {label, sql, columns, rows, decision}. The rows come from the
    restricted run; nothing here is released that the policy would block.
    """
    from verdict.engine.ambiguity import label_meanings
    from verdict.engine.trust import decide, required_checks
    from verdict.trust.engine import evaluate_sql

    res = run.result
    view, review, plan, ex = res.challenger_view, res.challenger_review, res.plan, res.execution
    disagrees = review is not None and (not review.same_question or any(f.severity == "critical" for f in review.findings))
    if not (disagrees and view and view.sql and plan and plan.sql and ex is not None and ex.ok):
        return None
    if " ".join(view.sql.split()).lower() == " ".join(plan.sql.split()).lower():
        return None
    if run.ctx.trust is None:
        return None
    try:
        alt = evaluate_sql(view.sql, run.ctx.trust, view.metric_ids, lambda sql: run_sql(db, sql))
    except Exception:  # noqa: BLE001  (Agent 2's query is optional evidence; a failure just means no options)
        return None
    if alt.execution is None or not alt.execution.ok:
        return None
    # The same knowledge checks as the analyst's answer (approved answers, concepts in the data).
    alt.checks += knowledge_checks(run.ctx.question, alt.execution, s_knowledge(run),
                                   {t.name: t.columns for t in run.ctx.tables}, view.sql)
    alt_decision = decide(alt.checks, required_checks(alt.uses_metrics, alt.required_extra)).decision
    if alt_decision != "ALLOW":       # only a clean alternative is worth offering
        return None
    labels = label_meanings(plan.sql, view.sql)
    return [
        {"label": labels[0], "sql": plan.sql, "columns": list(ex.columns), "rows": ex.rows,
         "decision": res.final_decision().decision, "reading": plan.interpretation},
        {"label": labels[1], "sql": view.sql, "columns": list(alt.execution.columns), "rows": alt.execution.rows,
         "decision": alt_decision, "reading": view.interpretation},
    ]


# -- policy-scoped access for routes that run or show SQL directly -----------------------------

def trust_inputs_for(s, user: dict, db):
    """The caller's TrustInputs for ``db``: the whole schema, what their role may read
    under the org's data policy, approved joins and the row cap."""
    from verdict.trust.engine import TrustInputs

    org = org_of(user)
    described = database_tables(db)
    tables = {t["name"]: [c["name"] for c in t["columns"]] for t in described}
    stored = s.store.get_data_policy(org, db.id)
    policy = DataPolicy.model_validate(stored, context={"dialect": db.engine}) if stored else DataPolicy()
    return TrustInputs.from_policy(tables, policy, {org_role(user)}, [], db.engine, relationships(db),
                                   unique_keys=normalize_keys(keys_of_tables(described)))


def visible_tables(s, user: dict, db) -> dict[str, list[str]]:
    """The tables and columns the caller may see (schema, profile, the agents' view)."""
    inputs = trust_inputs_for(s, user, db)
    return inputs.permissions.visible_schema(inputs.schema)


def run_permitted_sql(s, user: dict, db, sql: str):
    """Run SQL a person typed (SQL console, review fixes, chosen options) under the
    caller's data policy: read-only, permitted tables and columns, allowed
    functions, no cross joins, the row cap. A policy refusal comes back as an
    ExecutionResult with status "blocked" (nothing ran)."""
    from verdict.trust.engine import evaluate_sql
    from verdict.verifier.types import ExecutionResult

    inputs = trust_inputs_for(s, user, db)
    ev = evaluate_sql(sql, inputs, [], lambda q: run_sql(db, q))
    if ev.execution is not None:
        return ev.execution
    why = "; ".join(f"{c.name}: {c.detail}" for c in ev.checks if c.status == "failed" and c.severity == "block")
    return ExecutionResult(status="blocked", error=why or "refused by the data policy")
