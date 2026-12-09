"""Separate models per agent role, the agent policy, provider retries, and agent audit records."""

from __future__ import annotations

import json
import threading
import time

import pytest
from verdict.agents.provider import RetryingProvider, ScriptedProvider, is_transient
from verdict.agents.roster import (
    RosterError,
    RosterPolicy,
    independence_check,
    parse_vendors,
    resolve_roster,
    vendor_of,
)
from verdict.api.state import ModelEntry
from verdict.engine.llm import LLMError
from verdict.store.db import Store

from tests.test_api import agent_reply, block, make_env

ANALYST = ModelEntry("m_analyst", "Analyst model", "fixed", True, vendor="vendor-a")
CHALLENGER = ModelEntry("m_challenger", "Challenger model", "fixed", True, vendor="vendor-b")
VERIFIER = ModelEntry("m_verifier", "Verifier model", "fixed", True, vendor="vendor-c")
CLOUD = ModelEntry("m_cloud", "Cloud model", "fixed", False, vendor="vendor-cloud")
ARENA = ModelEntry("m_arena", "Arena only", "fixed", True, vendor="vendor-a", arena_only=True)
MODELS = {m.id: m for m in (ANALYST, CHALLENGER, VERIFIER, CLOUD, ARENA)}


class RoleWriters:
    """One recording writer per model: who got which prompt, and what the verifier says."""

    def __init__(self, sql: str = "SELECT COUNT(*) FROM students") -> None:
        self.replies = [block(sql)]
        self.prompts: dict[str, list[str]] = {}
        self.verifier_reply: str | None = None

    def __call__(self, model):
        outer = self

        class W:
            def write(self, prompt, n):
                outer.prompts.setdefault(model.id, []).append(prompt)
                role = prompt.split("\n", 1)[0].removeprefix("ROLE: ")
                if role == "evidence_verifier" and outer.verifier_reply is not None:
                    return [outer.verifier_reply] * n
                return [agent_reply(prompt, outer.replies)] * n

        return W()

    def roles_seen_by(self, model_id: str) -> set[str]:
        return {p.split("\n", 1)[0].removeprefix("ROLE: ") for p in self.prompts.get(model_id, [])}


@pytest.fixture
def roster_env(tmp_path):
    client, _, state = make_env(tmp_path, Store(tmp_path / "app.db"))
    state.models = [*state.models, ANALYST, CHALLENGER, VERIFIER, CLOUD, ARENA]
    state.agent_models = {"analyst": "m_analyst", "challenger": "m_challenger", "verifier": "m_verifier"}
    writers = RoleWriters()
    state.writer_factory = writers
    return client, writers, state


def _ask(client, **kw):
    return client.post("/api/ask", json={"question": "How many students?", "database_id": "tiny",
                                         "model": "fixed", **kw})


# -- the roster ----------------------------------------------------------------------

def test_each_agent_role_runs_on_its_own_model_and_vendor(roster_env):
    client, writers, _ = roster_env
    r = _ask(client)
    assert r.status_code == 200, r.text
    assert writers.roles_seen_by("m_analyst") == {"primary_analyst"}
    assert writers.roles_seen_by("m_challenger") == {"independent_challenger", "independent_challenger_review"}
    assert writers.roles_seen_by("m_verifier") == {"evidence_verifier"}
    assert "fixed" not in writers.prompts                              # the requested model played no role


def test_the_challenger_reads_the_question_before_seeing_the_analysts_sql(roster_env):
    client, writers, _ = roster_env
    writers.replies = [block("SELECT COUNT(*) FROM students WHERE age > 17")]
    assert _ask(client).status_code == 200
    first_challenger_prompt = writers.prompts["m_challenger"][0]
    assert first_challenger_prompt.startswith("ROLE: independent_challenger\n")
    assert "age > 17" not in first_challenger_prompt and "primary_analyst" not in first_challenger_prompt
    # only its second step (the comparison) is shown the analyst's plan
    assert "age > 17" in writers.prompts["m_challenger"][1]


def test_the_verifier_is_shown_the_rows_the_query_returned(roster_env):
    client, writers, _ = roster_env
    assert _ask(client).json()["rows"] == [[3]]
    verifier_prompt = writers.prompts["m_verifier"][0]
    assert '"rows": [\n' in verifier_prompt or '"rows": [[3]]' in verifier_prompt.replace(" ", "").replace(
        '"rows":[[3]]', '"rows": [[3]]') or "[[3]]" in verifier_prompt.replace(" ", "").replace("\n", "")


def test_a_verifier_claim_the_rows_do_not_support_cannot_produce_allow(roster_env):
    client, writers, _ = roster_env
    writers.verifier_reply = json.dumps({"supported": True, "answer_summary": "There are 7 students.",
                                         "issues": [], "needs_human_review": False})
    r = _ask(client).json()
    assert r["decision"] != "ALLOW"
    assert any(c["status"] == "fail" for c in r["checks"])


def test_the_roster_is_recorded_in_the_response_and_the_receipt(roster_env):
    client, _, _ = roster_env
    r = _ask(client).json()
    receipt = client.get(f"/api/receipts/{r['receipt_id']}").json()
    roster = receipt["payload"]["agent_roster"]
    assert roster["source"] == "deployment"
    assert {k: v["model"] for k, v in roster["roles"].items()} == {
        "analyst": "m_analyst", "challenger": "m_challenger", "verifier": "m_verifier"}
    assert roster["roles"]["challenger"]["vendor"] == "vendor-b"
    agents = receipt["payload"]["agents"]
    assert all(len(a["output_sha256"]) == 64 for a in agents if a["ok"])


def test_independence_required_but_one_model_for_all_goes_to_review(roster_env):
    client, _, state = roster_env
    state.agent_models = {}
    state.agent_policy = RosterPolicy(independence="challenger")
    r = _ask(client).json()
    indep = next(c for c in r["checks"] if c["key"] == "agent_independence")
    assert indep["status"] == "fail" and r["decision"] == "REVIEW"


def test_independence_required_and_met_passes(roster_env):
    client, _, state = roster_env
    state.agent_policy = RosterPolicy(independence="all")
    r = _ask(client).json()
    assert next(c for c in r["checks"] if c["key"] == "agent_independence")["status"] == "pass"
    assert r["decision"] == "ALLOW"


def test_a_vendor_outside_the_policy_is_refused_and_not_charged(roster_env):
    client, writers, state = roster_env
    state.agent_policy = RosterPolicy(allowed_vendors=frozenset({"vendor-a", "vendor-b"}))
    before = client.get("/api/me").json()["credits"]["balance"]
    r = _ask(client)
    assert r.status_code == 409 and "vendor-c" in r.json()["detail"]
    assert client.get("/api/me").json()["credits"]["balance"] == before
    assert writers.prompts == {}                                        # no model was called


def test_rows_go_only_to_a_private_verifier_when_the_policy_says_so(roster_env):
    client, _, state = roster_env
    state.agent_models = {**state.agent_models, "verifier": "m_cloud"}
    state.agent_policy = RosterPolicy(rows_to_private_only=True)
    r = _ask(client)
    assert r.status_code == 409 and "private" in r.json()["detail"]


# -- unit: roster resolution ---------------------------------------------------------

def test_vendor_is_read_from_kind_and_address():
    assert vendor_of(ModelEntry("g", "G", "gemini", False)) == "google"
    assert vendor_of(ModelEntry("o", "O", "openai", False, base_url="https://api.openai.com/v1")) == "openai"
    assert vendor_of(ModelEntry("q", "Q", "openai", True, base_url="http://127.0.0.1:11434/v1")) == "self-hosted"
    assert vendor_of(ModelEntry("x", "X", "openai", False, base_url="https://api.groq.com/openai/v1")) == "groq"
    assert vendor_of(ANALYST) == "vendor-a"


def test_unknown_or_arena_only_configured_models_are_refused():
    with pytest.raises(RosterError, match="not configured"):
        resolve_roster(MODELS.get, ANALYST, {"verifier": "nope"}, RosterPolicy(), "test")
    with pytest.raises(RosterError, match="Arena"):
        resolve_roster(MODELS.get, ANALYST, {"challenger": "m_arena"}, RosterPolicy(), "test")
    # the requested model's eligibility is its caller's decision (the Arena runs Arena-only models)
    assert resolve_roster(MODELS.get, ARENA, {}, RosterPolicy(), "test").analyst is ARENA


def test_independence_check_states():
    one = resolve_roster(MODELS.get, ANALYST, {}, RosterPolicy(), "t")
    assert independence_check(one).status == "skipped" and "m_analyst" in independence_check(one).detail
    same = resolve_roster(MODELS.get, ANALYST, {}, RosterPolicy(independence="challenger"), "t")
    assert independence_check(same).status == "failed" and independence_check(same).severity == "review"
    two = resolve_roster(MODELS.get, ANALYST, {"challenger": "m_challenger"}, RosterPolicy(independence="challenger"), "t")
    assert independence_check(two).status == "passed"
    assert parse_vendors(" a, B ,") == frozenset({"a", "b"}) and parse_vendors("") is None


# -- unit: retries -------------------------------------------------------------------

class Flaky:
    def __init__(self, errors: list[Exception]):
        self.errors, self.name, self.calls = list(errors), "flaky", 0

    def complete(self, prompt, *, deadline=None, cancel_event=None):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return "ok"


def test_a_transient_failure_is_retried_once():
    inner = Flaky([LLMError("HTTP 503: overloaded")])
    p = RetryingProvider(inner, retries=1, backoff_s=0.01)
    assert p.complete("x") == "ok" and p.retries == 1 and inner.calls == 2


def test_a_permanent_failure_is_not_retried():
    inner = Flaky([LLMError("HTTP 401: invalid api key")])
    with pytest.raises(LLMError):
        RetryingProvider(inner, retries=3, backoff_s=0.01).complete("x")
    assert inner.calls == 1 and not is_transient(LLMError("HTTP 401: invalid api key"))


def test_retries_stop_at_the_deadline_and_on_cancel():
    inner = Flaky([LLMError("HTTP 429: rate limit")] * 5)
    with pytest.raises(LLMError):
        RetryingProvider(inner, retries=5, backoff_s=1.0).complete("x", deadline=time.monotonic() + 0.2)
    assert inner.calls == 1
    cancel = threading.Event()
    cancel.set()
    inner2 = Flaky([LLMError("connection refused")] * 5)
    with pytest.raises(LLMError):
        RetryingProvider(inner2, retries=5, backoff_s=0.01).complete("x", cancel_event=cancel)
    assert inner2.calls == 1


def test_agent_calls_record_retries_and_output_hashes():
    from verdict.agents.pipeline import _ask
    from verdict.agents.prompts import Prompt
    from verdict.agents.schemas import ChallengerReview

    reply = json.dumps({"same_question": True, "findings": [], "summary": "ok"})
    outcomes = iter([LLMError("HTTP 502: bad gateway")])

    def script(_prompt: str) -> str:
        err = next(outcomes, None)
        if err:
            raise err
        return reply

    value, call = _ask(Prompt("independent_challenger_review", "v", "ROLE: x", "n"),
                       ScriptedProvider(script), ChallengerReview)
    assert value is not None and call.transient_retries == 1 and len(call.output_sha256 or "") == 64
