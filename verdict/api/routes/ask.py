"""/api/ask and /api/asks: ask a question, read past ones, flag, pick a meaning.

Asking costs credits (prices.ask, flat per question). The balance is checked
before anything runs (402 if too low), and the charge is written in the same
transaction that saves the ask. Only an answer is charged: the analyst made a
plan with SQL, it is not a clarifying question, and the trust engine reached a
verdict on it: the query ran (zero rows count), or the engine blocked it before
it ran (a policy BLOCK is a real verdict). Review and Reject are charged. No
plan, a clarifying question, a query that failed while running, or a server
failure (model unreachable, timeout, crash) is not charged, and an unanswered
response is never cached.

Cancellation: each ask has one cancel event. It is set when the outer deadline
(``ask_timeout_s``) passes, and on /api/ask/stream when the client disconnects.
It reaches every agent call through ``run_trust`` -> ``run_pipeline``, so agent
calls in flight stop instead of running on to their own deadlines. A cancelled
ask is not charged, not cached and not saved; it gets an ``ask.cancelled`` audit
event ("cancelled by client" or "deadline passed").

Every ask belongs to the user who asked it. Other users get 404, not 403, so
ask ids do not leak. The provider (admin) sees all.
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import logging
import queue
import threading
import time
from collections.abc import Callable
from concurrent.futures import TimeoutError as FutureTimeout
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from verdict.agents.budget import ask_budget
from verdict.agents.pipeline import Cancelled
from verdict.agents.roster import ROLES, RosterError
from verdict.api.audit_log import audit
from verdict.api.auth import current_user, is_admin, require
from verdict.api.deps import get_database, state, tested_trust
from verdict.api.observability import record_cancelled_ask
from verdict.api.present import trust_ask_response
from verdict.api.routes.review import approve_with_sql
from verdict.api.schemas import AskRequest, ChooseRequest, FlagRequest
from verdict.api.trustflow import alternative_options, roster_for, run_trust
from verdict.engine.knowledge import normalize
from verdict.engine.llm import LLMError
from verdict.rbac import ASK, org_role
from verdict.store.db import NotEnoughCredits, new_id, now
from verdict.store.scope import current_org_id

router = APIRouter()

Asker = Annotated[dict, Depends(require(ASK))]
log = logging.getLogger("verdict.api")

NO_CREDITS = "You have no credits left. Ask the provider for more."


def cache_key(s, db_id: str, question: str, model_id: str, second_id: str, version: int | None = None,
              role: str = "", user_id: str = "") -> str:
    """Same org, database, question (case and spacing ignored), model and
    setup, same knowledge version: same key. The org is part of the key because
    an answer depends on the org's own knowledge and contracts, and one org's
    answer is never served to another."""
    v = s.store.knowledge_version(db_id) if version is None else version
    # ENGINE: answers made before the trust engine are never served as trust-checked.
    # role: the data policy shows each role different columns, so an owner's answer is
    # never served to an analyst. Saving a policy or approving a contract bumps the
    # knowledge version, so answers made under the old rules are not served either.
    parts = [ENGINE, current_org_id(), role, db_id, normalize(question), model_id, second_id, str(v)]
    parts += prompt_key_part(s, model_id)
    parts += roster_key_part(s)
    # The org's documents this asker may read (verdict/engine/documents.py); nothing without documents.
    from verdict.engine.documents import document_cache_part

    parts += document_cache_part(s, current_org_id(), role, user_id)
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def roster_key_part(s) -> list[str]:
    """The agent setup an answer was made under: the org's active profile (by its config hash),
    the deployment roster and policy, and the agents' prompt versions. Activating, rolling back or changing either means a
    cached answer from the old setup is never served (it could have passed a weaker policy)."""
    org = current_org_id()
    profile = s.store.active_profile(org) if org else None
    p = s.agent_policy
    from verdict.agents import prompts

    return [(profile or {}).get("config_sha256") or "no-profile",
            ",".join(f"{k}={v}" for k, v in sorted(s.agent_models.items())),
            f"{p.independence}:{','.join(sorted(p.allowed_vendors or ()))}:{p.rows_to_private_only}",
            # the agents' prompt versions: an answer made with other prompts is never served
            ",".join(v for _, v in (prompts.ANALYST, prompts.CHALLENGER_VIEW, prompts.CHALLENGER_REVIEW,
                                    prompts.VERIFIER))]


def prompt_key_part(s, model_id: str) -> list[str]:
    """The model's prompt version, so an answer made with one prompt is never
    served after the prompt changes. Left out for standard_v1, the prompt every
    answer cached before versions existed was made with, so those stay valid."""
    m = next((x for x in s.models if x.id == model_id), None)
    pv = getattr(m, "prompt_version", "standard_v1") if m is not None else "standard_v1"
    return [] if pv == "standard_v1" else [f"prompt={pv}"]


def earlier_cached(s, db_id: str, key_for) -> dict | None:
    """The newest answer cached under an earlier knowledge version, or None.

    Used only when the model cannot answer right now: an answer checked before
    the last knowledge change is better than no answer, and it is marked
    ``cache_stale`` so the page can say so. ``key_for(version)`` builds the key.
    """
    for v in range(s.store.knowledge_version(db_id) - 1, -1, -1):
        hit = s.store.cache_get(key_for(v))
        if hit is not None:
            return hit
    return None


def _prepare_ask(
    s,
    user: dict,
    question: str,
    database_id: str | None,
    model_id: str | None,
    thread_id: str | None = None,
):
    """Validate ask inputs, build thread context, enforce limits, and reserve credits."""
    settings = s.settings()
    db = get_database(s, database_id or settings["database_id"], user)
    # The org's own connections run the full trust flow through their read-only connector.
    # The provider's legacy VERDICT_POSTGRES_DSN database has no tenant policy, so it stays out.
    if db.engine != "sqlite" and db.source != "connection":
        raise HTTPException(
            400,
            "Ask supports SQLite, uploaded files and your organization's connections; "
            "use /api/sql/run for the provider's PostgreSQL database.",
        )
    model = s.model(model_id or settings["model"])
    if model is None:
        raise HTTPException(400, f"Unknown model: {model_id}")
    if model.arena_only:
        raise HTTPException(400, f"{model.label} is only for the Model Arena.")
    if not question or not question.strip():
        raise HTTPException(400, "The question is empty.")

    m2 = None
    if settings.get("second_model"):
        m2 = s.model(settings.get("second_model_id") or "")
        if m2 is not None and m2.id == model.id:
            m2 = None

    owner = None if is_admin(user) else user["id"]
    conversation_context: str | None = None
    if thread_id:
        prior = s.store.list_thread_asks(thread_id, owner, limit=6)
        if prior:
            ctx_lines = ["Previous turns in this analysis thread:"]
            for p in prior[-3:]:
                ctx_lines.append(f"- Q: {p['question']}")
                if p.get("sql"):
                    ctx_lines.append(f"  SQL: {p['sql']}")
                if p.get("answer_text"):
                    ctx_lines.append(f"  Answer: {p['answer_text']}")
            conversation_context = "\n".join(ctx_lines)

    key = cache_key(s, db.id, question, model.id, m2.id if m2 else "", role=org_role(user),
                    user_id=user["id"])
    s.ask_limiter.check(user["id"])

    price = 0 if is_admin(user) else s.price_ask
    if not s.reserve_credits(user["id"], price):
        raise HTTPException(402, NO_CREDITS)
    return db, model, m2, key, price, conversation_context


def _cached_response(
    cached: dict, question: str, start: float, thread_id: str | None, parent_ask_id: str | None,
    stale: bool = False,
) -> dict:
    """A cached answer as a new ask. ``stale``: it was checked before the last
    knowledge change and is shown only because the model is down right now."""
    new_id_val = new_id("a")
    resp = dict(cached["response"])
    resp.update(
        ask_id=new_id_val,
        thread_id=thread_id or new_id_val,
        parent_ask_id=parent_ask_id,
        question=question,
        created_at=now(),
        latency_ms=int((time.perf_counter() - start) * 1000),
        cache_hit=True,
        cached_at=cached["created_at"],
        cache_stale=stale,
        review_id=None,
        flagged=False,
        flag_note=None,
    )
    resp["usage"] = dict(NO_USAGE)
    return resp


def _stale_fallback(s, user, db, model, m2, question: str, e: HTTPException, start: float,
                    *, allowed: bool) -> dict | None:
    """Log a failed fresh run. If the model is down or too slow, return the
    answer cached before the last knowledge change (or None)."""
    log_failure(s, "ask", user, db.id, model.id, e, start)
    if not (allowed and s.cache_enabled and outcome_of(e) in ("model_down", "timeout")):
        return None
    return earlier_cached(
        s, db.id, lambda v: cache_key(s, db.id, question, model.id, m2.id if m2 else "", v, role=org_role(user),
                                      user_id=user["id"]))


def _finalize_ask(
    s,
    user: dict,
    db,
    model,
    question: str,
    resp: dict,
    key: str,
    price: int,
    *,
    fresh_run: bool,
    cacheable: bool,
) -> dict:
    """Save to the cache (when eligible), charge, log usage, and queue anything
    that is not trusted for review.

    Only an answer (``is_answered``) is charged or cached. Anything else (no plan,
    a clarifying question, a query that did not run) is saved for the record,
    free, with a ``notice`` saying so."""
    answered = is_answered(resp)
    resp["answered"] = answered
    charge = price if answered else 0
    resp["credits_charged"] = charge
    if not answered:
        resp["notice"] = CLARIFICATION if resp.get("clarification_question") else NOT_ANSWERED
    if fresh_run and cacheable and answered:
        s.store.cache_put(key, db.id, question, resp, org_id=current_org_id() or None)
    try:
        s.store.save_ask_and_charge(resp, user["id"], charge)
    except NotEnoughCredits:
        # Only if the provider took credits back while this ask ran.
        raise HTTPException(402, NO_CREDITS) from None
    log_success(s, "ask", user, db.id, model.id, resp)
    # Everything that is not trusted goes to the review queue.
    if resp["level"] != "trusted":
        resp["review_id"] = s.store.add_review_item(resp["ask_id"], "auto")["id"]
    return resp


def _cacheable(s, parent_ask_id: str | None, conversation_context: str | None, mode: str) -> bool:
    """Follow-up turns and explicit modes depend on more than the question, so
    they are neither read from nor written to the answer cache."""
    return s.cache_enabled and not parent_ask_id and not conversation_context and mode == "auto"


INVESTIGATION_OFF = (
    "Investigation mode is not available: every answer now goes through the trust engine, which checks "
    "one query. Ask the question in the normal mode."
)

#: Part of every cache key: the engine that made the answer.
ENGINE = "trust-v1"


def check_mode(s, mode: str) -> None:
    """400 for investigation mode: its multi-step answers are not trust-checked."""
    if mode == "investigation":
        raise HTTPException(400, INVESTIGATION_OFF)


def perform_ask(
    s, user: dict, question: str, database_id: str | None, model_id: str | None, fresh: bool = False,
    thread_id: str | None = None, parent_ask_id: str | None = None, mode: str = "auto",
) -> dict:
    """Run one ask for ``user``, charge for it, and return the response.

    A repeated question is answered from the cache (``cache_hit: true``) when
    nothing that could change the answer has changed. It is still saved as the
    user's own ask and charged like any answer. The provider's own asks are free.
    ``fresh=True`` skips the cache (asking a saved question again). If the model
    is down, an answer cached before the last knowledge change is shown with
    ``cache_stale: true``.
    """
    check_mode(s, mode)
    db, model, m2, key, price, conversation_context = _prepare_ask(
        s, user, question, database_id, model_id, thread_id=thread_id
    )
    try:
        start = time.perf_counter()
        cacheable = _cacheable(s, parent_ask_id, conversation_context, mode)
        cached = s.store.cache_get(key) if cacheable and not fresh else None
        if cached is not None:
            resp = _cached_response(cached, question, start, thread_id, parent_ask_id)
            fresh_run = False
        else:
            try:
                resp = _run_fresh(
                    s, db, model, m2, question, start,
                    thread_id=thread_id, parent_ask_id=parent_ask_id, mode=mode,
                    conversation_context=conversation_context, user=user,
                )
                fresh_run = True
            except HTTPException as e:
                old = _stale_fallback(s, user, db, model, m2, question, e, start,
                                      allowed=cacheable and not fresh)
                if old is None:
                    raise
                resp = _cached_response(old, question, start, thread_id, parent_ask_id, stale=True)
                fresh_run = False
        return _finalize_ask(
            s, user, db, model, question, resp, key, price,
            fresh_run=fresh_run, cacheable=cacheable,
        )
    finally:
        s.release_credits(user["id"], price)


BUSY = "The server is busy with other questions. Try again in a minute. You were not charged."
TOO_SLOW = "The question took too long to answer, so it was stopped. You were not charged."
MODEL_DOWN = "The model is not reachable right now. Try again later. You were not charged."

NOT_ANSWERED = "No answer was produced. You were not charged."
CLARIFICATION = "The analyst asked a clarifying question. You were not charged."

#: "usage" of an answer that did not call a model (a cache hit).
NO_USAGE = {"model_ms": 0, "prompt_tokens": 0, "completion_tokens": 0}


#: How often the stream checks whether its client is still there, in seconds.
DISCONNECT_POLL_S = 0.1
#: Audit reasons of a cancelled ask.
BY_CLIENT = "cancelled by client"
BY_DEADLINE = "deadline passed"


def record_cancelled(s, user: dict, db_id: str, model_id: str, reason: str, start: float,
                     calls: list | None = None) -> None:
    """A cancelled ask: counted, logged as a run (outcome "cancelled"), and audited. Not charged,
    not cached, not saved as an ask. ``calls``: the agent calls made before it stopped."""
    record_cancelled_ask("client" if reason == BY_CLIENT else "deadline")
    try:
        s.store.log_run(kind="ask", user_id=user["id"], database_id=db_id, model=model_id, outcome="cancelled",
                        total_ms=int((time.perf_counter() - start) * 1000))
    except Exception:
        log.exception("could not write the usage log")
    audit(s.store, user, "ask.cancelled", None, {          # audit detail keys are an allowlist
        "reason": reason, "database_id": db_id, "status": "not charged",
        "agents": [{"agent": c.agent, "ok": c.ok, "ms": round((c.finished_at - c.started_at) * 1000)}
                   for c in (calls or [])],
    })


def outcome_of(e: HTTPException) -> str:
    if e.status_code == 504:
        return "timeout"
    if e.status_code == 503:
        return "busy" if e.detail == BUSY else "model_down"
    return "error"


def log_success(s, kind: str, user: dict, db_id: str, model_id: str, resp: dict) -> None:
    usage = resp.get("usage") or NO_USAGE
    try:
        s.store.log_run(
            kind=kind, user_id=user["id"], database_id=db_id, model=model_id, outcome="ok",
            cache_hit=resp.get("cache_hit"), level=resp.get("level"),
            n_attempts=resp.get("n_attempts"), total_ms=resp.get("latency_ms"),
            model_ms=usage.get("model_ms"), prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"), ask_id=resp.get("ask_id"),
        )
    except Exception:
        log.exception("could not write the usage log")  # never fail an answer over statistics


def log_failure(s, kind: str, user: dict, db_id: str, model_id: str, e: HTTPException, start: float) -> None:
    try:
        s.store.log_run(
            kind=kind, user_id=user["id"], database_id=db_id, model=model_id,
            outcome=outcome_of(e), total_ms=int((time.perf_counter() - start) * 1000),
        )
    except Exception:
        log.exception("could not write the usage log")


class _Metered:
    """Wraps a writer to measure the time spent waiting for the model and the
    tokens it reports. Everything after that (running SQL, grouping, checks)
    is the rest of latency_ms."""

    def __init__(self, writer):
        self._w = writer
        self.ms = 0.0
        self.prompt_tokens = 0
        self.completion_tokens = 0

    def _measure(self, call):
        t = time.perf_counter()
        try:
            return call()
        finally:
            self.ms += (time.perf_counter() - t) * 1000
            u = getattr(self._w, "last_usage", None) or {}
            self.prompt_tokens += int(u.get("prompt_tokens") or 0)
            self.completion_tokens += int(u.get("completion_tokens") or 0)

    def write(self, prompt: str, n: int, cancel_event=None, deadline=None) -> list[str]:
        kw = _supported_kwargs(self._w.write, cancel_event=cancel_event, deadline=deadline)
        return self._measure(lambda: self._w.write(prompt, n, **kw))

    def complete(self, prompt: str, *, deadline=None, cancel_event=None, schema=None) -> str:
        """For a wrapped agent provider (ChatProvider)."""
        return self._measure(lambda: self._w.complete(
            prompt, deadline=deadline, cancel_event=cancel_event, schema=schema))

    def __getattr__(self, name):
        attr = getattr(self._w, name)
        if name == "write_batch" and callable(attr):
            return lambda prompts, **kw: self._measure(lambda: attr(prompts, **kw))
        return attr


def _supported_kwargs(fn, **kwargs) -> dict:
    """The keyword arguments ``fn`` accepts, leaving out None values. Test
    writers only take (prompt, n)."""
    import inspect

    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return {}
    return {k: v for k, v in kwargs.items() if v is not None and k in params}


def _run_fresh(
    s, db, model, m2, question: str, start: float, n: int | None = None,
    thread_id: str | None = None, parent_ask_id: str | None = None, mode: str = "auto",
    conversation_context: str | None = None, auto_repair: bool | None = None,
    on_stage: Callable[[str, str], None] | None = None,
    cancel_event: threading.Event | None = None,
    user: dict | None = None,
) -> dict:
    """Run the pipeline in a worker thread, at most max_concurrent_asks at a
    time, and stop waiting after ask_timeout_s.

    A stopped ask sets ``cancel_event`` so remaining LLM/SQL attempts stop
    immediately, while keeping its slot until the worker thread exits.

    ``cancel_event`` may be supplied by callers (e.g. the SSE stream endpoint)
    so they can signal cancellation independently of the timeout mechanism.
    """
    if auto_repair is None:
        auto_repair = bool(getattr(s, "auto_repair", False))
    if not s.ask_slots.acquire(timeout=s.queue_wait_s):
        raise HTTPException(503, BUSY)
    cancel_event = cancel_event if cancel_event is not None else threading.Event()
    deadline = time.monotonic() + s.ask_timeout_s
    try:
        # copy_context: the worker keeps this request's tenant scope.
        future = s.ask_pool.submit(
            contextvars.copy_context().run,
            _pipeline, s, db, model, m2, question, start, n, cancel_event, deadline,
            thread_id, parent_ask_id, mode, conversation_context, auto_repair, on_stage, user,
        )
    except Exception:
        s.ask_slots.release()
        raise
    future.add_done_callback(lambda _: s.ask_slots.release())
    try:
        return future.result(timeout=s.ask_timeout_s)
    except FutureTimeout:
        cancel_event.set()          # every agent call in flight stops (run_pipeline's cancel)
        log.warning("ask stopped after %.0f s", s.ask_timeout_s)
        if user is not None:
            record_cancelled(s, user, db.id, model.id, BY_DEADLINE, start)
        raise HTTPException(504, TOO_SLOW) from None


def _pipeline(
    s, db, model, m2, question: str, start: float, n: int | None = None,
    cancel_event: threading.Event | None = None, deadline: float | None = None,
    thread_id: str | None = None, parent_ask_id: str | None = None, mode: str = "auto",
    conversation_context: str | None = None, auto_repair: bool = False,
    on_stage: Callable[[str, str], None] | None = None, user: dict | None = None,
) -> dict:
    """One answer from the three agents and the trust engine (verdict/api/trustflow.py).

    ``n`` and ``auto_repair`` belong to the retired agreement engine and are
    ignored. The decision (ALLOW / REVIEW / BLOCK) sets the product level
    (trusted / review / reject); every run stores a receipt.
    """
    if user is None:
        raise RuntimeError("an ask needs the asking user (for the org, the policy and the receipt)")
    stage = on_stage or (lambda *_: None)
    try:
        # Which model plays each role (the org's profile, the deployment, else the request).
        roster = roster_for(s, user, model, m2)
    except RosterError as e:
        # The agent configuration breaks the org's policy: refused, never run on a weaker setup.
        raise HTTPException(409, f"Agent configuration refused: {e}. You were not charged.") from None
    try:
        # Fail fast: the models the roster uses must be reachable (not the requested model,
        # which a profile or the deployment roster may not use at all).
        for m in {id(roster.model(r)): roster.model(r) for r in ROLES}.values():
            s.writer_factory(m)
    except LLMError:
        log.exception("model not available")
        raise HTTPException(503, MODEL_DOWN) from None
    ask_id = new_id("a")
    metered: list[_Metered] = []

    def wrap(w):
        m = _Metered(w)
        metered.append(m)
        return m

    budget = ask_budget((deadline - time.monotonic()) if deadline else s.ask_timeout_s,
                        s.agent_stage_shares)
    stage("generating", "The analyst plans the query; the challenger reads the question on its own")
    try:
        run = run_trust(s, user, db, question, model, second=m2, ask_id=ask_id, wrap=wrap,
                        conversation=conversation_context, budget=budget, cancel=cancel_event, roster=roster)
    except Cancelled:
        raise                                # the caller decides: client gone or deadline passed
    except LLMError:
        log.exception("model not reachable")
        raise HTTPException(503, MODEL_DOWN) from None
    except HTTPException:
        raise
    except RosterError as e:
        # The agent configuration breaks the org's policy: refused, never run on a weaker setup.
        raise HTTPException(409, f"Agent configuration refused: {e}. You were not charged.") from None
    except Exception:
        # Any other failure is the server's, not the question's.
        log.exception("ask failed")
        raise HTTPException(500, "Something went wrong on the server. You were not charged.") from None
    analyst = run.result.call("primary_analyst")
    if run.result.plan is None and analyst is not None and (analyst.error or "").startswith("LLMError"):
        raise HTTPException(503, MODEL_DOWN)
    if run.result.plan is None and analyst is not None and (analyst.error or "").startswith("timed out"):
        # No plan because the model ran out of time: the question was never answered, so not charged.
        raise HTTPException(504, TOO_SLOW)
    stage("verifying", f"Trust decision: {run.result.final_decision().decision}")
    options = alternative_options(run, db)
    resp = trust_ask_response(
        run, ask_id=ask_id, question=question, database_id=db.id, model_id=model.id,
        model_label=model.label, latency_ms=int((time.perf_counter() - start) * 1000),
        created_at=now(), thread_id=thread_id, parent_ask_id=parent_ask_id, tested_trust=tested_trust(s),
        options=options,
    )
    resp["cache_hit"] = False
    resp["answered"] = run_answered(run)
    resp["prompt_version"] = getattr(model, "prompt_version", "standard_v1")
    resp["cached_at"] = None
    resp["usage"] = {
        "model_ms": int(sum(w.ms for w in metered)),
        "prompt_tokens": sum(w.prompt_tokens for w in metered),
        "completion_tokens": sum(w.completion_tokens for w in metered),
    }
    return resp


def run_answered(run) -> bool:
    """An answer: the analyst made a plan with SQL, not a clarifying question, and the
    trust engine reached a verdict on it: the query ran (zero rows count), or the
    engine blocked it before running it. A query that failed while running is not."""
    res = run.result
    plan, ex = res.plan, res.execution
    if plan is None or plan.needs_clarification or not (plan.sql or "").strip() or res.evaluation is None:
        return False
    if ex is None:                       # nothing ran: only a block by the engine is a verdict
        return res.final_decision().decision == "BLOCK"
    return ex.ok


def is_answered(resp: dict) -> bool:
    """``resp["answered"]``; for a response cached before the field existed, read from
    the same facts (SQL, no clarifying question, the query ran or was blocked)."""
    if "answered" in resp:
        return bool(resp["answered"])
    return bool((resp.get("sql") or "").strip() and not resp.get("clarification_question")
                and (resp.get("n_failed") == 0 or resp.get("decision") == "BLOCK"))


def _sse_event(event: str, data: object) -> str:
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


@router.post("/ask")
def ask(body: AskRequest, request: Request, user: Asker) -> dict:
    return perform_ask(
        state(request), user, body.question, body.database_id, body.model,
        thread_id=body.thread_id, parent_ask_id=body.parent_ask_id, mode=body.mode,
    )


@router.post("/ask/stream")
def ask_stream(body: AskRequest, request: Request, user: Asker) -> StreamingResponse:
    """Stream real-time Ask stages as Server-Sent Events (stage, done, error).

    The ask runs in its own thread (``_stream_ask``), which charges, caches, saves and
    releases credits by itself, whatever happens to the connection. The response only
    relays its events and watches the client: when the client disconnects (Starlette's
    ``request.is_disconnected``, or the response task being cancelled), the ask's cancel
    event is set, the agents stop, and nothing is charged or cached."""
    s = state(request)
    cancel = threading.Event()          # the ask's cancel event (agents, SQL stages)
    client_gone = threading.Event()     # why it was cancelled: the client left (not the deadline)
    events: queue.Queue[tuple[str, object]] = queue.Queue()

    async def _relay():
        worker = threading.Thread(target=contextvars.copy_context().run,
                                  args=(_stream_ask, s, user, body, cancel, client_gone, events.put),
                                  daemon=True, name="ask-stream")
        worker.start()
        finished = False
        try:
            while True:
                try:
                    kind, payload = events.get_nowait()
                except queue.Empty:
                    if await request.is_disconnected():
                        break
                    await asyncio.sleep(DISCONNECT_POLL_S)
                    continue
                if kind == "end":
                    finished = True
                    break
                yield _sse_event(kind, payload)
        finally:
            # Reached without "end": the client disconnected, or the response was cancelled
            # (an ASGI server that reports a disconnect by cancelling the response task).
            if not finished:
                client_gone.set()
                cancel.set()

    return StreamingResponse(
        _relay(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _stream_ask(s, user: dict, body: AskRequest, cancel: threading.Event, client_gone: threading.Event,
                emit: Callable[[tuple[str, object]], None]) -> None:
    """One streamed ask, start to end, in its own thread. Emits ("stage" | "done" | "error",
    payload) and always ("end", None) last. If the client is gone before the answer is
    saved, the ask is cancelled: not charged, not cached, not saved, audited."""
    reserved_price = 0
    start = time.perf_counter()
    try:
        check_mode(s, body.mode)
        db, model, m2, key, reserved_price, conversation_context = _prepare_ask(
            s, user, body.question, body.database_id, body.model, thread_id=body.thread_id
        )
        cacheable = _cacheable(s, body.parent_ask_id, conversation_context, body.mode)
        cached = s.store.cache_get(key) if cacheable else None
        if cached is not None:
            emit(("stage", {"stage": "cache", "detail": "Matched an earlier answer in the cache"}))
            resp = _cached_response(cached, body.question, start, body.thread_id, body.parent_ask_id)
            fresh_run = False
        else:
            try:
                resp = _run_fresh(
                    s, db, model, m2, body.question, start,
                    thread_id=body.thread_id, parent_ask_id=body.parent_ask_id,
                    mode=body.mode, conversation_context=conversation_context,
                    on_stage=lambda st, detail: emit(("stage", {"stage": st, "detail": detail})),
                    cancel_event=cancel, user=user,
                )
                fresh_run = True
            except Cancelled as c:
                if not client_gone.is_set():      # stopped by the deadline, not by the client
                    raise HTTPException(504, TOO_SLOW) from None
                record_cancelled(s, user, db.id, model.id, BY_CLIENT, start, c.calls)
                return
            except HTTPException as e:
                if client_gone.is_set():
                    record_cancelled(s, user, db.id, model.id, BY_CLIENT, start)
                    return
                old = _stale_fallback(s, user, db, model, m2, body.question, e, start, allowed=cacheable)
                if old is None:
                    raise
                emit(("stage", {"stage": "cache", "detail": "Model unavailable; showing an earlier checked answer"}))
                resp = _cached_response(old, body.question, start, body.thread_id, body.parent_ask_id, stale=True)
                fresh_run = False
        if client_gone.is_set():
            # Nobody is there to receive it: not charged, not cached, not saved.
            record_cancelled(s, user, db.id, model.id, BY_CLIENT, start)
            return
        resp = _finalize_ask(
            s, user, db, model, body.question, resp, key, reserved_price,
            fresh_run=fresh_run, cacheable=cacheable,
        )
        emit(("done", resp))
    except HTTPException as exc:
        emit(("error", {"status": exc.status_code, "detail": exc.detail}))
    except Exception:
        log.exception("ask stream failed")
        emit(("error", {"status": 500, "detail": "Something went wrong on the server. You were not charged."}))
    finally:
        cancel.set()                      # nothing still running for this ask
        if reserved_price:
            s.release_credits(user["id"], reserved_price)
        emit(("end", None))


@router.get("/threads")
def list_threads(
    request: Request,
    limit: int = 50,
    database_id: str | None = None,
    user: dict = Depends(current_user),
) -> list[dict]:
    s = state(request)
    owner = None if is_admin(user) else user["id"]
    return s.store.list_threads(min(max(limit, 1), 200), database_id, owner)


@router.get("/threads/{thread_id}")
def get_thread(thread_id: str, request: Request, user: dict = Depends(current_user)) -> list[dict]:
    s = state(request)
    owner = None if is_admin(user) else user["id"]
    turns = s.store.list_thread_asks(thread_id, owner)
    if not turns:
        raise HTTPException(404, f"Unknown thread: {thread_id}")
    return turns


@router.get("/asks")
def recent(
    request: Request, limit: int = 20, database_id: str | None = None,
    user: dict = Depends(current_user),
) -> list[dict]:
    owner = None if is_admin(user) else user["id"]
    return state(request).store.list_asks(min(max(limit, 1), 200), database_id, owner)


def own_ask_or_404(s, ask_id: str, user: dict) -> dict:
    """The ask, if it exists and belongs to ``user`` (or ``user`` is the provider).

    Both the user and the org must match: the org check is defence in depth
    should a user id ever be reused or moved between orgs.
    """
    scope = s.store.ask_scope(ask_id)
    if scope is None or (not is_admin(user) and (
        scope["user_id"] != user["id"] or scope["org_id"] != user.get("org_id")
    )):
        raise HTTPException(404, f"Unknown ask: {ask_id}")
    a = s.store.get_ask(ask_id)
    item = s.store.open_item_for_ask(ask_id)
    a["review_id"] = item["id"] if item else a.get("review_id")
    return a


@router.get("/asks/{ask_id}")
def get_ask(ask_id: str, request: Request, user: dict = Depends(current_user)) -> dict:
    return own_ask_or_404(state(request), ask_id, user)


@router.get("/asks/{ask_id}/events")
def events(ask_id: str, request: Request, user: dict = Depends(current_user)) -> list[dict]:
    """The history of one ask: asked, flagged, chosen, approved, fixed, rejected."""
    s = state(request)
    own_ask_or_404(s, ask_id, user)
    return s.store.list_events(ask_id)


@router.post("/asks/{ask_id}/flag")
def flag(ask_id: str, body: FlagRequest, request: Request, user: dict = Depends(current_user)) -> dict:
    """The analyst says a Trusted answer is wrong. It goes to the review queue."""
    s = state(request)
    own_ask_or_404(s, ask_id, user)
    s.store.flag_ask(ask_id, body.note)
    s.store.add_event(ask_id, "analyst", "flagged", body.note or None)
    item = s.store.open_item_for_ask(ask_id) or s.store.add_review_item(ask_id, "flagged")
    return {"ok": True, "review_id": item["id"]}


@router.post("/asks/{ask_id}/choose")
def choose(ask_id: str, body: ChooseRequest, request: Request, user: dict = Depends(current_user)) -> dict:
    """Pick one reading of a two-meaning question. Approves it as the answer."""
    s = state(request)
    a = own_ask_or_404(s, ask_id, user)
    options = a.get("options") or []
    if body.option >= len(options):
        raise HTTPException(400, f"This question has {len(options)} options.")
    item = s.store.open_item_for_ask(ask_id) or s.store.add_review_item(ask_id, "auto")
    label = options[body.option]["label"]
    s.store.add_event(ask_id, "analyst", "chosen", label)
    return approve_with_sql(
        s, item, a, options[body.option]["sql"], "approved",
        note=f"Chose: {label}", meaning=body.save_meaning, known=None, user=user,
    )
