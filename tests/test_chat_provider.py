"""ChatProvider: the agents' own line to an OpenAI-compatible chat API.

A local fake server (stdlib http.server in a thread) records every request, so
the tests see exactly what the agents send: one user message and no system
prompt, temperature 0, the role's max_tokens and the JSON mode.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from verdict.agents.provider import ChatProvider, RetryingProvider, WriterProvider, structured
from verdict.agents.roster import AgentDecoding, Roster, RosterPolicy, agent_provider
from verdict.agents.schemas import AnalystPlan, ChallengerView
from verdict.api.state import ModelEntry, make_writer
from verdict.api.trustflow import providers_for
from verdict.engine.llm import LLMError

from tests.test_api import agent_reply, block

PLAN = {"interpretation": "Students", "metric_ids": [], "dimensions": [], "assumptions": [],
        "sql": "SELECT COUNT(*) FROM students", "needs_clarification": False}


class FakeChat:
    """A fake /v1/chat/completions. ``reply(body) -> str`` gives the content; ``statuses``
    are returned first (one per request) before falling back to 200; ``delay_s`` stalls."""

    def __init__(self, reply=None, statuses=(), delay_s: float = 0.0):
        self.requests: list[dict] = []
        self.headers: list[dict] = []
        self.reply = reply or (lambda body: json.dumps(PLAN))
        self.statuses = list(statuses)
        self.delay_s = delay_s
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):          # quiet
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.requests.append(body)
                fake.headers.append(dict(self.headers))
                if fake.delay_s:
                    time.sleep(fake.delay_s)
                status = fake.statuses.pop(0) if fake.statuses else 200
                if status != 200:
                    out = json.dumps({"error": {"message": "server error"}}).encode()
                else:
                    out = json.dumps({"choices": [{"message": {"role": "assistant", "content": fake.reply(body)}}],
                                      "usage": {"prompt_tokens": 11, "completion_tokens": 7}}).encode()
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)
                except OSError:                 # the client gave up first
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def fake():
    servers: list[FakeChat] = []

    def start(**kw) -> FakeChat:
        f = FakeChat(**kw)
        servers.append(f)
        return f

    yield start
    for f in servers:
        f.close()


# -- the request ------------------------------------------------------------------------------

def test_one_user_message_never_a_system_prompt(fake):
    f = fake()
    p = ChatProvider(f.url, "m", max_tokens=1500, name="qwen")
    assert json.loads(p.complete("ROLE: primary_analyst\nplan this")) == PLAN
    body = f.requests[0]
    assert body["messages"] == [{"role": "user", "content": "ROLE: primary_analyst\nplan this"}]
    assert not any(m["role"] == "system" for m in body["messages"])
    assert body["model"] == "m" and body["temperature"] == 0 and body["max_tokens"] == 1500
    assert p.last_usage == {"prompt_tokens": 11, "completion_tokens": 7}
    assert f.headers[0]["User-Agent"] == "verdict/1.0" and "Authorization" not in f.headers[0]


def test_api_key_is_sent_as_bearer(fake):
    f = fake()
    ChatProvider(f.url, "m", api_key="sk-test-not-real").complete("x")
    assert f.headers[0]["Authorization"] == "Bearer sk-test-not-real"


@pytest.mark.parametrize("mode, expected", [
    ("object", {"type": "json_object"}),
    ("none", None),
])
def test_response_format_per_json_mode(fake, mode, expected):
    f = fake()
    ChatProvider(f.url, "m", json_mode=mode).complete("x", schema=AnalystPlan)
    assert f.requests[0].get("response_format") == expected


def test_schema_mode_sends_the_pydantic_json_schema_non_strict(fake):
    f = fake()
    p = ChatProvider(f.url, "m", json_mode="schema")
    p.complete("x", schema=AnalystPlan)
    fmt = f.requests[0]["response_format"]
    assert fmt["type"] == "json_schema"
    assert fmt["json_schema"]["name"] == "AnalystPlan"
    assert fmt["json_schema"]["schema"] == AnalystPlan.model_json_schema()
    # optional fields (clarification_question) are not "required": OpenAI's strict mode would refuse it
    assert fmt["json_schema"]["strict"] is False
    # no schema given: falls back to plain JSON mode
    p.complete("y")
    assert f.requests[1]["response_format"] == {"type": "json_object"}


def test_structured_passes_the_schema_to_the_provider(fake):
    f = fake()
    out = structured(ChatProvider(f.url, "m", json_mode="schema"), "x", AnalystPlan)
    assert out.value.sql == PLAN["sql"]
    assert f.requests[0]["response_format"]["json_schema"]["name"] == "AnalystPlan"


def test_unknown_json_mode_is_refused():
    with pytest.raises(ValueError):
        ChatProvider("http://127.0.0.1:1/v1", "m", json_mode="strict")


def test_only_http_urls_are_opened():
    with pytest.raises(LLMError, match="http or https"):
        ChatProvider("file:///etc/passwd", "m").complete("x")


# -- failures, deadlines and cancellation ----------------------------------------------------

def test_empty_reply_is_an_llm_error(fake):
    f = fake(reply=lambda body: "  ")
    with pytest.raises(LLMError, match="no reply"):
        ChatProvider(f.url, "m").complete("x")


def test_passed_deadline_sends_no_request(fake):
    f = fake()
    with pytest.raises(LLMError, match="timed out"):
        ChatProvider(f.url, "m").complete("x", deadline=time.monotonic() - 1)
    assert f.requests == []


def test_cancelled_call_sends_no_request(fake):
    f = fake()
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(LLMError, match="cancelled"):
        ChatProvider(f.url, "m").complete("x", cancel_event=cancel)
    assert f.requests == []


def test_a_slow_server_is_abandoned_at_the_deadline(fake):
    f = fake(delay_s=3.0)
    t = time.monotonic()
    with pytest.raises(LLMError):
        ChatProvider(f.url, "m").complete("x", deadline=time.monotonic() + 0.4)
    assert time.monotonic() - t < 2.0


def test_a_reply_after_cancel_is_not_handed_back(fake):
    f = fake(delay_s=0.4)
    cancel = threading.Event()
    threading.Timer(0.1, cancel.set).start()
    with pytest.raises(LLMError, match="cancelled"):
        ChatProvider(f.url, "m").complete("x", cancel_event=cancel)


def test_http_500_is_retried_once_through_retrying_provider(fake):
    f = fake(statuses=[500])
    p = RetryingProvider(ChatProvider(f.url, "m"), retries=1, backoff_s=0.01)
    assert json.loads(p.complete("x", schema=AnalystPlan)) == PLAN
    assert len(f.requests) == 2 and p.retries == 1
    # the schema reached the second try too
    assert all(r["response_format"] == {"type": "json_object"} for r in f.requests)


def test_http_400_is_not_retried(fake):
    f = fake(statuses=[400])
    with pytest.raises(LLMError, match="HTTP 400"):
        RetryingProvider(ChatProvider(f.url, "m"), retries=1, backoff_s=0.01).complete("x")
    assert len(f.requests) == 1


# -- the roster builds one ChatProvider per role -----------------------------------------------

def _openai(mid="qwen", **kw) -> ModelEntry:
    return ModelEntry(mid, "Qwen", "openai", True, base_url="http://127.0.0.1:11434/v1", model="verdict-qwen",
                      prompt_version="qwen_v1", **kw)


def _roster(m) -> Roster:
    return Roster(m, m, m, "request", RosterPolicy())


def test_openai_model_gets_chat_providers_with_per_role_max_tokens():
    s = SimpleNamespace(writer_factory=make_writer, agent_decoding=AgentDecoding())
    p = providers_for(s, _roster(_openai(json_mode="schema")))
    assert all(isinstance(x, ChatProvider) for x in (p.analyst, p.challenger, p.verifier))
    assert (p.analyst.max_tokens, p.challenger.max_tokens, p.verifier.max_tokens) == (1500, 800, 800)
    assert {x.temperature for x in (p.analyst, p.challenger, p.verifier)} == {0.0}
    assert p.analyst.json_mode == "schema" and p.analyst.name == "qwen"
    assert p.analyst is not p.challenger          # no state shared between roles


def test_decoding_is_overridable_from_the_environment():
    env = {"VERDICT_AGENT_MAX_TOKENS_ANALYST": "3000", "VERDICT_AGENT_MAX_TOKENS_CHALLENGER": "600",
           "VERDICT_AGENT_MAX_TOKENS_VERIFIER": "700", "VERDICT_AGENT_TEMPERATURE": "0.1"}
    d = AgentDecoding.from_env(env.get)
    s = SimpleNamespace(writer_factory=make_writer, agent_decoding=d)
    p = providers_for(s, _roster(_openai()))
    assert (p.analyst.max_tokens, p.challenger.max_tokens, p.verifier.max_tokens) == (3000, 600, 700)
    assert p.verifier.temperature == 0.1
    for bad in ({"VERDICT_AGENT_MAX_TOKENS_ANALYST": "0"}, {"VERDICT_AGENT_MAX_TOKENS_VERIFIER": "lots"},
                {"VERDICT_AGENT_TEMPERATURE": "-1"}):
        with pytest.raises(ValueError):
            AgentDecoding.from_env(lambda k, default, bad=bad: bad.get(k, default))


def test_other_kinds_and_replaced_writer_factories_keep_the_writer_path():
    fixed = ModelEntry("fixed", "Fixed", "fixed", True, replies=("x",))
    s = SimpleNamespace(writer_factory=make_writer, agent_decoding=AgentDecoding())
    assert isinstance(providers_for(s, _roster(fixed)).analyst, WriterProvider)
    # a test or demo that injects its own writers keeps them, even for an openai-kind model
    s.writer_factory = lambda m: make_writer(fixed)
    assert isinstance(providers_for(s, _roster(_openai())).analyst, WriterProvider)


def test_api_key_comes_from_the_models_env_variable(monkeypatch):
    monkeypatch.setenv("TEST_CHAT_KEY", "sk-from-env")
    p = agent_provider(_openai(api_key_env="TEST_CHAT_KEY"), "verifier", decoding=AgentDecoding(),
                       writer_factory=make_writer)
    assert isinstance(p, ChatProvider) and p.api_key == "sk-from-env"


def test_models_file_reads_json_mode(tmp_path, monkeypatch):
    from verdict.api.state import load_models

    f = tmp_path / "models.json"
    f.write_text(json.dumps([{"id": "a", "kind": "openai", "base_url": "http://x/v1", "json_mode": "schema"},
                             {"id": "b", "kind": "openai", "base_url": "http://x/v1"}]), encoding="utf-8")
    monkeypatch.setenv("VERDICT_MODELS_FILE", str(f))
    assert [m.json_mode for m in load_models()] == ["schema", "object"]
    f.write_text(json.dumps([{"id": "a", "kind": "openai", "json_mode": "maybe"}]), encoding="utf-8")
    with pytest.raises(ValueError, match="json_mode"):
        load_models()


# -- the whole ask: no agent call carries the SQL engine's system prompt -----------------------

def test_an_ask_on_a_local_model_never_sends_the_qwen_v1_system_prompt(env, fake):
    from verdict.engine.prompts import get_version

    client, _, state = env
    replies = [block("SELECT COUNT(*) FROM students")]

    f = fake(reply=lambda body: agent_reply(body["messages"][-1]["content"], replies))
    state.models = [ModelEntry("qwen", "Qwen", "openai", True, base_url=f.url, model="verdict-qwen",
                               prompt_version="qwen_v1")]
    state.writer_factory = make_writer            # the real path, as on a server
    r = client.post("/api/ask", json={"question": "How many students?", "database_id": "tiny", "model": "qwen"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["rows"] == [[3]] and body["answered"] is True
    assert body["usage"]["prompt_tokens"] == 11 * len(f.requests)          # metered like the writers
    system = get_version("qwen_v1").system
    assert len(f.requests) == 4                    # analyst, challenger view, review, verifier
    for req in f.requests:
        assert [m["role"] for m in req["messages"]] == ["user"]
        assert system not in req["messages"][0]["content"]
        assert req["temperature"] == 0 and req["response_format"] == {"type": "json_object"}
    by_role = {req["messages"][0]["content"].split("\n", 1)[0]: req["max_tokens"] for req in f.requests}
    assert by_role == {"ROLE: primary_analyst": 1500, "ROLE: independent_challenger": 800,
                       "ROLE: independent_challenger_review": 800, "ROLE: evidence_verifier": 800}


def test_challenger_view_schema_has_optional_sql():
    """Why schema mode is sent non-strict: the generated schema leaves optional fields out of required."""
    schema = ChallengerView.model_json_schema()
    assert "sql" in schema["properties"] and "sql" not in schema.get("required", [])
