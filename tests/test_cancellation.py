"""Cancellation: an abandoned or timed-out ask stops its agents and costs nothing.

* run_pipeline(cancel=...): every agent call in flight sees the ask's cancel event
  within a second, and no later stage starts.
* /api/ask/stream: a client that disconnects cancels the ask: the agents stop, no
  credits are charged, nothing is cached or saved, and an audit event says why.
* /api/ask: the outer deadline cancels the agents too (they do not run on to their
  own, later deadlines).
* ChatProvider: a request waiting on the server is aborted by the cancel event.
* The roster is resolved before reachability is checked: a requested model that is
  down does not fail an org whose profile or deployment roster uses other models.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest
from verdict.agents.pipeline import CANCELLED, Providers, _bounded, run_pipeline
from verdict.agents.provider import ChatProvider
from verdict.api.observability import METRICS
from verdict.engine.llm import LLMError
from verdict.store.db import Store

from tests.test_agent_roster import ANALYST, CHALLENGER, VERIFIER, RoleWriters
from tests.test_agents import DEFAULT, ctx, scripted, tiny  # noqa: F401  (tiny: fixture)
from tests.test_api import agent_reply, block, make_env

#: How quickly every agent call must see a cancellation.
WITHIN_S = 1.0


# -- the pipeline ------------------------------------------------------------------------------------

class Stalling:
    """Scripted agents that each wait on their own call's cancel event and record when they saw it."""

    def __init__(self, roles=("primary_analyst", "independent_challenger")):
        self.roles = set(roles)
        self.seen: dict[str, float] = {}
        self.provider = scripted({**DEFAULT, **{r: self._stall(r) for r in self.roles}})

    def _stall(self, role):
        def reply(prompt):
            p = self.provider
            event = p.cancel_events[p.prompts.index(prompt)]      # this call's own event
            if event is not None and event.wait(10):
                self.seen[role] = time.monotonic()
            return "{}"
        return reply


def test_cancelling_an_ask_stops_every_agent_call_in_flight(tiny):  # noqa: F811
    agents = Stalling()
    stop = threading.Event()
    threading.Timer(0.2, stop.set).start()
    t = time.monotonic()
    res = asyncio.run(run_pipeline(ctx(), Providers.same(agents.provider), tiny, agent_timeout_s=30, cancel=stop))
    took = time.monotonic() - t
    assert took < 0.2 + WITHIN_S, took
    assert set(agents.seen) == {"primary_analyst", "independent_challenger"}
    assert all(seen - t < 0.2 + WITHIN_S for seen in agents.seen.values())
    assert res.cancelled and res.final_decision().decision != "ALLOW"
    assert {c.error for c in res.calls} == {CANCELLED}
    # no later stage ran: no review, no SQL, no verifier
    assert res.evaluation is None and res.call("evidence_verifier") is None
    assert res.call("independent_challenger_review") is None


def test_a_cancel_during_a_later_stage_stops_that_stage(tiny):  # noqa: F811
    agents = Stalling(roles=("evidence_verifier",))
    stop = threading.Event()

    def stop_when_verifier_starts():
        while not any(p.startswith("ROLE: evidence_verifier") for p in agents.provider.prompts):
            time.sleep(0.01)
        stop.set()

    threading.Thread(target=stop_when_verifier_starts, daemon=True).start()
    res = asyncio.run(run_pipeline(ctx(), Providers.same(agents.provider), tiny, agent_timeout_s=30, cancel=stop))
    assert "evidence_verifier" in agents.seen and res.cancelled
    assert res.call("evidence_verifier").error == CANCELLED


def test_an_already_cancelled_ask_calls_no_agent():
    stop = threading.Event()
    stop.set()
    provider = scripted(DEFAULT)
    value, call = asyncio.run(_bounded(lambda *a: (_ for _ in ()).throw(AssertionError("called")), 5.0,
                                       "primary_analyst", provider, stop=stop))
    assert value is None and call.error == CANCELLED and provider.prompts == []


def test_without_a_cancel_the_pipeline_is_unchanged(tiny):  # noqa: F811
    res = asyncio.run(run_pipeline(ctx(), Providers.same(scripted(DEFAULT)), tiny, cancel=threading.Event()))
    assert not res.cancelled and res.final_decision().decision == "ALLOW"


# -- the API -------------------------------------------------------------------------------------------

class SlowAgents:
    """A writer factory whose agents wait on their call's cancel event (as a real provider
    stops waiting for a model server) and record when they saw it."""

    def __init__(self):
        self.started: list[str] = []
        self.seen: dict[str, float] = {}
        self.lock = threading.Lock()

    def __call__(self, model):
        outer = self

        class W:
            def write(self, prompt, n, cancel_event=None, deadline=None):
                role = prompt.split("\n", 1)[0].removeprefix("ROLE: ")
                with outer.lock:
                    outer.started.append(role)
                if cancel_event is not None and cancel_event.wait(30):
                    with outer.lock:
                        outer.seen[role] = time.monotonic()
                    raise LLMError("cancelled")
                return [agent_reply(prompt, [block("SELECT COUNT(*) FROM students")])] * n

        return W()


@pytest.fixture
def slow_env(tmp_path):
    client, _, state = make_env(tmp_path, Store(tmp_path / "app.db"))
    state.cache_enabled = True
    agents = SlowAgents()
    state.writer_factory = agents
    cached: list[str] = []
    real_put = state.store.cache_put

    def cache_put(key, *a, **kw):
        cached.append(key)
        return real_put(key, *a, **kw)

    state.store.cache_put = cache_put
    return client, state, agents, cached


def _balance(client) -> int:
    return client.get("/api/me").json()["credits"]["balance"]


def _wait_for(pred, timeout=5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


def _cancelled_events(state, user_org):
    return [e for e in state.store.list_audit_events(user_org, action_prefix="ask.") if e["action"] == "ask.cancelled"]


async def _stream_then_disconnect(app, token: str, payload: dict, in_flight, spec: str = "2.4"
                                  ) -> tuple[list[bytes], float]:
    """POST /api/ask/stream as a raw ASGI client that disconnects once the first stage event
    has arrived and ``in_flight()`` is true (TestClient reads a streamed response whole, so it
    cannot disconnect midway). Returns the body chunks received and the time of the disconnect."""
    body = json.dumps(payload).encode()
    gone = asyncio.Event()
    sent_body = False
    chunks: list[bytes] = []
    disconnected_at = 0.0

    async def receive():
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": body, "more_body": False}
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        nonlocal disconnected_at
        if message["type"] == "http.response.body" and message.get("body"):
            chunks.append(message["body"])
            if b"event: stage" in message["body"] and not gone.is_set():
                end = time.monotonic() + 10
                while not in_flight() and time.monotonic() < end:  # noqa: ASYNC110  (a condition set by threads)
                    await asyncio.sleep(0.01)
                disconnected_at = time.monotonic()
                gone.set()

    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": spec}, "http_version": "1.1",
        "method": "POST", "scheme": "http", "path": "/api/ask/stream", "raw_path": b"/api/ask/stream",
        "query_string": b"", "root_path": "", "server": ("testserver", 80), "client": ("127.0.0.1", 5000),
        "headers": [(b"host", b"testserver"), (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()), (b"authorization", f"Bearer {token}".encode())],
    }
    await asyncio.wait_for(app(scope, receive, send), timeout=10)
    return chunks, disconnected_at


@pytest.mark.parametrize("spec", ["2.4", "2.3"])   # 2.4: we poll is_disconnected; 2.3: Starlette cancels us
def test_a_disconnected_stream_cancels_the_ask_charges_nothing_and_caches_nothing(slow_env, spec):
    client, state, agents, cached = slow_env
    me = client.get("/api/me").json()["user"]
    before = _balance(client)
    METRICS.reset()
    token = client.headers["Authorization"].removeprefix("Bearer ")
    chunks, gone_at = asyncio.run(_stream_then_disconnect(
        client.app, token, {"question": "How many students?", "database_id": "tiny", "model": "fixed"},
        lambda: len(agents.started) == 2, spec))
    assert gone_at, b"".join(chunks)
    assert not any(b"event: done" in c for c in chunks)
    # every agent call in flight saw the cancel within a second of the disconnect
    assert _wait_for(lambda: _cancelled_events(state, me["org_id"]), timeout=10)
    assert sorted(agents.started) == ["independent_challenger", "primary_analyst"]     # no later stage
    assert set(agents.seen) == set(agents.started)
    assert all(t - gone_at < WITHIN_S for t in agents.seen.values()), (agents.seen, gone_at)
    # audited, not charged, not cached, not saved
    event = _cancelled_events(state, me["org_id"])[0]
    assert event["detail"]["reason"] == "cancelled by client" and event["detail"]["status"] == "not charged"
    assert _balance(client) == before
    assert cached == []
    assert client.get("/api/asks").json() == []
    assert METRICS.value("verdict_asks_cancelled_total", ("client",)) == 1
    assert METRICS.value("verdict_agent_calls_total", ("primary_analyst", "cancelled")) == 1
    assert METRICS.value("verdict_trust_decisions_total", ("REVIEW",)) == 0     # not counted as a verdict


def test_the_outer_deadline_cancels_the_agents(slow_env, monkeypatch):
    """The agents' own stage budgets are far away (30 s): only the ask's outer deadline
    stops them, and it does so at once instead of letting them run on."""
    import verdict.api.routes.ask as ask_mod
    from verdict.agents.budget import Budget

    client, state, agents, cached = slow_env
    me = client.get("/api/me").json()["user"]
    monkeypatch.setattr(ask_mod, "ask_budget", lambda *_a, **_k: Budget(30.0))
    state.ask_timeout_s = 1.5
    before = _balance(client)
    r = client.post("/api/ask", json={"question": "How many students?", "database_id": "tiny", "model": "fixed"})
    answered_at = time.monotonic()        # the deadline passed (and the cancel was set) before this
    assert r.status_code == 504, r.text
    assert agents.started, "no agent was in flight at the deadline"
    assert _wait_for(lambda: set(agents.seen) == set(agents.started), timeout=10), agents.seen
    assert all(seen - answered_at < WITHIN_S for seen in agents.seen.values()), (agents.seen, answered_at)
    assert _balance(client) == before and cached == []
    events = _cancelled_events(state, me["org_id"])
    assert events and events[0]["detail"]["reason"] == "deadline passed"


def test_a_stream_that_is_not_disconnected_still_answers_and_charges(tmp_path):
    client, w, _ = make_env(tmp_path, Store(tmp_path / "app.db"))
    w.replies = [block("SELECT COUNT(*) FROM students")] * 3
    before = _balance(client)
    r = client.post("/api/ask/stream", json={"question": "How many students?", "database_id": "tiny",
                                             "model": "fixed"})
    events = [blk.split("\n")[0].removeprefix("event: ") for blk in r.text.strip().split("\n\n")]
    assert events[-1] == "done" and "stage" in events
    assert _balance(client) == before - 1


# -- ChatProvider: a request in flight is aborted --------------------------------------------------------

def test_a_chat_request_waiting_on_the_server_is_aborted_by_cancel():
    from tests.test_chat_provider import FakeChat

    f = FakeChat(delay_s=5.0)
    try:
        cancel = threading.Event()
        threading.Timer(0.2, cancel.set).start()
        t = time.monotonic()
        with pytest.raises(LLMError, match="cancelled"):
            ChatProvider(f.url, "m").complete("x", cancel_event=cancel)
        assert time.monotonic() - t < 0.2 + WITHIN_S
    finally:
        f.close()


# -- roster before reachability ------------------------------------------------------------------------

class DownFor(RoleWriters):
    """RoleWriters, except the listed models cannot build a writer (unreachable)."""

    def __init__(self, down: set[str]):
        super().__init__()
        self.down = down

    def __call__(self, model):
        if model.id in self.down:
            raise LLMError(f"{model.id} is not reachable")
        return super().__call__(model)


def test_a_deployment_roster_answers_although_the_requested_model_is_down(tmp_path):
    client, _, state = make_env(tmp_path, Store(tmp_path / "app.db"))
    state.models = [*state.models, ANALYST, CHALLENGER, VERIFIER]
    state.agent_models = {"analyst": "m_analyst", "challenger": "m_challenger", "verifier": "m_verifier"}
    state.writer_factory = DownFor({"fixed"})
    r = client.post("/api/ask", json={"question": "How many students?", "database_id": "tiny", "model": "fixed"})
    assert r.status_code == 200, r.text
    assert r.json()["decision"] == "ALLOW"


def test_a_profile_roster_answers_although_the_requested_model_is_down(tmp_path):
    from tests.test_profiles import CompetentAgents, _ready

    client, _, state = make_env(tmp_path, Store(tmp_path / "app.db"))
    state.models = [*state.models, ANALYST, CHALLENGER, VERIFIER]
    agents = CompetentAgents()
    state.writer_factory = agents
    p = _ready(client)
    assert client.post(f"/api/profiles/{p['id']}/activate").json()["status"] == "active"
    agents.replies = [block("SELECT COUNT(*) FROM students")]

    def factory(model):
        if model.id == "fixed":
            raise LLMError("the requested model is not reachable")
        return agents(model)

    state.writer_factory = factory
    r = client.post("/api/ask", json={"question": "How many students?", "database_id": "tiny", "model": "fixed"})
    assert r.status_code == 200, r.text
    receipt = client.get(f"/api/receipts/{r.json()['receipt_id']}").json()
    assert receipt["payload"]["agent_roster"]["source"] == "profile v1"


def test_a_roster_model_that_is_down_is_still_a_503(tmp_path):
    client, _, state = make_env(tmp_path, Store(tmp_path / "app.db"))
    state.models = [*state.models, ANALYST, CHALLENGER, VERIFIER]
    state.agent_models = {"analyst": "m_analyst", "challenger": "m_challenger", "verifier": "m_verifier"}
    state.writer_factory = DownFor({"m_verifier"})
    before = _balance(client)
    r = client.post("/api/ask", json={"question": "How many students?", "database_id": "tiny", "model": "fixed"})
    assert r.status_code == 503 and _balance(client) == before
