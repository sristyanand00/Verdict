"""An ask is charged only for an answer (verdict/api/routes/ask.py).

Answered: the analyst made a plan with SQL, not a clarifying question, and the
trust engine reached a verdict on it (the query ran, zero rows included, or
the engine blocked it by policy). Anything else is saved for the record, free,
never cached, with a notice saying so. Same rule on /api/ask and /api/ask/stream.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from verdict.api.routes.ask import CLARIFICATION, NOT_ANSWERED, is_answered, run_answered

from tests.test_api import agent_reply, block
from tests.test_cache import _stream_events


class AnalystBroken:
    """A writer factory whose analyst never returns valid JSON; the other agents answer normally."""

    def __init__(self):
        self.analyst_calls = 0

    def __call__(self, model):
        outer = self

        class W:
            def write(self, prompt, n):
                if prompt.startswith("ROLE: primary_analyst"):
                    outer.analyst_calls += 1
                    return ["Sure! Here is the SQL: SELECT COUNT(*) FROM students"] * n
                return [agent_reply(prompt, [block("SELECT COUNT(*) FROM students")])] * n
        return W()


@pytest.fixture
def cenv(env):
    """The API with the answer cache on (an unanswered response must not be cached)."""
    client, w, state = env
    state.cache_enabled = True
    return client, w, state


def balance(client) -> int:
    return client.get("/api/me").json()["credits"]["balance"]


def post_ask(client, q):
    r = client.post("/api/ask", json={"question": q, "database_id": "tiny", "model": "fixed"})
    assert r.status_code == 200, r.text
    return r.json()


# -- /api/ask -----------------------------------------------------------------------------------

def test_invalid_json_twice_is_free_and_not_cached(cenv):
    client, _, state = cenv
    broken = AnalystBroken()
    state.writer_factory = broken
    r = post_ask(client, "How many students?")
    assert broken.analyst_calls == 2                     # asked again once, then gave up
    assert r["answered"] is False and r["credits_charged"] == 0
    assert r["notice"] == NOT_ANSWERED and r["level"] != "trusted"
    assert balance(client) == 1000
    assert [e["kind"] for e in client.get("/api/me/usage").json()] == ["grant"]
    # saved for the record, but not cached: the same question runs fresh next time
    assert client.get("/api/asks").json()[0]["ask_id"] == r["ask_id"]
    again = post_ask(client, "How many students?")
    assert again["cache_hit"] is False and broken.analyst_calls == 4
    assert balance(client) == 1000


def test_clarification_is_free(cenv):
    client, w, _ = cenv
    w.replies = ["CANNOT_ANSWER"]
    r = post_ask(client, "How happy are the students?")
    assert r["clarification_question"] and r["answered"] is False
    assert r["notice"] == CLARIFICATION and r["credits_charged"] == 0
    assert balance(client) == 1000
    assert post_ask(client, "How happy are the students?")["cache_hit"] is False


def test_an_answer_is_charged_once(cenv):
    client, w, _ = cenv
    w.replies = [block("SELECT COUNT(*) FROM students")] * 8
    r = post_ask(client, "How many students?")
    assert r["answered"] is True and r["credits_charged"] == 1 and "notice" not in r
    assert balance(client) == 999
    usage = client.get("/api/me/usage").json()
    assert [e["kind"] for e in usage].count("ask") == 1 and usage[0]["ask_id"] == r["ask_id"]
    # the answer was cached, and a cache hit is an answer too (charged like before)
    hit = post_ask(client, "How many students?")
    assert hit["cache_hit"] is True and hit["answered"] is True and balance(client) == 998


def test_zero_rows_is_still_an_answer(cenv):
    client, w, _ = cenv
    w.replies = [block("SELECT name FROM students WHERE year = 99")] * 8
    r = post_ask(client, "Which students are in year 99?")
    assert r["row_count"] == 0 and r["answered"] is True and balance(client) == 999


def test_a_policy_block_is_a_verdict_and_charged(cenv):
    """Decided with the product owner: a BLOCK on a real plan is an answer."""
    client, w, _ = cenv
    w.replies = [block("SELECT COUNT(*) FROM nowhere")]
    r = post_ask(client, "anything?")
    assert r["level"] == "reject" and r["answered"] is True and balance(client) == 999


# -- /api/ask/stream ------------------------------------------------------------------------------

def test_stream_does_not_charge_for_no_answer(cenv):
    client, _, state = cenv
    state.writer_factory = AnalystBroken()
    kind, done = _stream_events(client, "How many students?")[-1]
    assert kind == "done" and done["answered"] is False and done["notice"] == NOT_ANSWERED
    assert balance(client) == 1000
    kind, again = _stream_events(client, "How many students?")[-1]
    assert again["cache_hit"] is False and balance(client) == 1000


def test_stream_clarification_is_free(cenv):
    client, w, _ = cenv
    w.replies = ["CANNOT_ANSWER"]
    kind, done = _stream_events(client, "How happy are the students?")[-1]
    assert kind == "done" and done["notice"] == CLARIFICATION and balance(client) == 1000


def test_stream_charges_an_answer_once(cenv):
    client, w, _ = cenv
    w.replies = [block("SELECT COUNT(*) FROM students")] * 8
    kind, done = _stream_events(client, "How many students?")[-1]
    assert kind == "done" and done["answered"] is True and done["credits_charged"] == 1
    assert balance(client) == 999


# -- the rule itself --------------------------------------------------------------------------------

def _run(plan=None, ex=None, evaluated=True, decision="REVIEW"):
    res = SimpleNamespace(plan=plan, execution=ex, evaluation=object() if evaluated else None,
                          final_decision=lambda: SimpleNamespace(decision=decision))
    return SimpleNamespace(result=res)


def test_run_answered_rule():
    plan = SimpleNamespace(sql="SELECT 1", needs_clarification=False)
    ok, failed = SimpleNamespace(ok=True), SimpleNamespace(ok=False)
    assert run_answered(_run(plan, ok))
    assert not run_answered(_run(None, None, evaluated=False))                       # no plan
    assert not run_answered(_run(SimpleNamespace(sql="", needs_clarification=True), None, evaluated=False))
    assert not run_answered(_run(plan, failed))                                      # failed while running
    assert run_answered(_run(plan, None, decision="BLOCK"))                          # blocked before running
    assert not run_answered(_run(plan, None, decision="REVIEW"))


def test_is_answered_reads_old_cached_responses():
    assert is_answered({"answered": False, "sql": "SELECT 1", "n_failed": 0}) is False
    assert is_answered({"sql": "SELECT 1", "clarification_question": None, "n_failed": 0})
    assert not is_answered({"sql": "", "clarification_question": "Which year?", "n_failed": 1})
    assert not is_answered({"sql": "SELECT 1", "n_failed": 1, "decision": "REVIEW"})
    assert is_answered({"sql": "SELECT x FROM nowhere", "n_failed": 1, "decision": "BLOCK"})
    assert json.dumps(NOT_ANSWERED).count("not charged") == 1
