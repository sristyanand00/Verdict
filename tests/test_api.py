"""The API end to end, on the tiny fixture database with fixed model replies."""

import json
import os
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from verdict.api.main import create_app
from verdict.api.state import AppState, Database, ModelEntry
from verdict.engine.llm import FixedWriter, LLMError
from verdict.store.db import Store
from verdict.store.scope import SYSTEM, use_scope

from tests.fixtures import make_tiny_db


def block(q):
    return f"```sql\n{q}\n```"


class Writers:
    """Lets each test set the replies the next ask gets, and see the prompts."""

    def __init__(self):
        self.replies = [block("SELECT 1")]
        self.prompts = []
        self.down = False

    def __call__(self, model):
        if self.down:
            class Down:
                def write(self, prompt, n):
                    raise LLMError("connection refused")
            return Down()
        w = FixedWriter(self.replies)
        outer = self

        class Recording:
            def write(self, prompt, n):
                outer.prompts.append(prompt)
                if prompt.startswith("ROLE: "):
                    return [agent_reply(prompt, outer.replies)] * n
                return w.write(prompt, n)
        return Recording()


def _sql_of(reply: str) -> str | None:
    if "CANNOT_ANSWER" in reply:
        return None
    return reply.split("```sql", 1)[1].split("```", 1)[0].strip() if "```sql" in reply else reply.strip()


def agent_reply(prompt: str, replies: list[str]) -> str:
    """The agents' JSON for tests written as scripted SQL replies: the first reply
    is the analyst's query, the challenger reads the second, and agrees only if
    every scripted reply is the same query. CANNOT_ANSWER asks for clarification."""
    role = prompt.split("\n", 1)[0].removeprefix("ROLE: ")
    sqls = [_sql_of(r) for r in replies]
    first = sqls[0]
    if role == "primary_analyst":
        if first is None:
            return json.dumps({"interpretation": "Not answerable from this data", "metric_ids": [],
                               "dimensions": [], "assumptions": [], "sql": "", "needs_clarification": True,
                               "clarification_question": "This data cannot answer the question. What else could help?"})
        return json.dumps({"interpretation": "As asked", "metric_ids": [], "dimensions": [], "assumptions": [],
                           "sql": first, "needs_clarification": False})
    if role == "independent_challenger":
        other = next((x for x in sqls if x != first), first)
        return json.dumps({"interpretation": "As asked", "metric_ids": [], "alternative_interpretations": [],
                           "expected_filters": [], "risks": [], "sql": other})
    if role == "independent_challenger_review":
        same = len(set(sqls)) == 1
        findings = [] if same else [{"kind": "ambiguity", "severity": "critical",
                                     "detail": "My reading gives a different query."}]
        return json.dumps({"same_question": same, "findings": findings, "summary": "Compared."})
    return json.dumps({"supported": True, "answer_summary": "The query result answers the question.",
                       "issues": [], "needs_human_review": False})


@pytest.fixture
def env(request, tmp_path):
    if os.environ.get("VERDICT_TEST_APP_DB") == "postgres":   # see tests/pg_fixtures.py
        return make_env(tmp_path, request.getfixturevalue("pg_store"))
    return make_env(tmp_path, Store(tmp_path / "app.db"))


def make_env(tmp_path, store):
    """(client logged in as Ana, writers, state) on the given app ``store``."""
    db = make_tiny_db(tmp_path)
    writers = Writers()
    state = AppState(
        store=store,
        models=[ModelEntry("fixed", "Fixed replies", "fixed", True)],
        preloaded=[
            Database("tiny", "Tiny school", db, "preloaded"),
            Database("gone", "Missing", tmp_path / "nope.sqlite", "preloaded"),
        ],
        results_dir=tmp_path / "results",
        writer_factory=writers,
        reachable=lambda m: True,
        signup_credits=1000,
        admin_email="admin@test.local",
        admin_password="admin-password-1",
        auth_rate_per_minute=0,
        cache_enabled=False,
        ask_rate_per_minute=0,
    )
    client = TestClient(create_app(state, frontend_dist=None))
    login_as(client, signup(client, "ana@test.local"))
    return client, writers, state


def signup(client, email, password="password-123", name="Ana"):
    r = client.post("/api/auth/signup", json={"name": name, "email": email, "password": password})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def login_as(client, token):
    client.headers["Authorization"] = f"Bearer {token}"


def as_admin(client):
    """A second client on the same app, logged in as the provider."""
    a = TestClient(client.app)
    r = a.post("/api/auth/login", json={"email": "admin@test.local", "password": "admin-password-1"})
    assert r.status_code == 200, r.text
    login_as(a, r.json()["token"])
    return a


def ask(client, q, **kw):
    r = client.post("/api/ask", json={"question": q, "database_id": "tiny", "model": "fixed", **kw})
    assert r.status_code == 200, r.text
    return r.json()


# -- basics ------------------------------------------------------------------

def test_health(env):
    client, _, _ = env
    h = client.get("/api/health").json()
    assert h["ok"] and h["databases"] == {"tiny": True, "gone": False}
    assert h["models"] == {"fixed": True} and h["results_ready"] is False


def test_tested_trust_is_public_and_empty_without_results(env):
    client, _, state = env
    client.headers.pop("Authorization", None)
    assert client.get("/api/tested-trust").json() == {"tested_trust": None}
    state.results_dir.mkdir(parents=True, exist_ok=True)
    (state.results_dir / "results.json").write_text(
        '{"tested_trust": {"precision": 0.84, "low": 0.76, "high": 0.9, "on": "test"}}', encoding="utf-8")
    assert client.get("/api/tested-trust").json()["tested_trust"]["precision"] == 0.84
    assert client.get("/api/results").status_code == 401


def test_databases_and_schema(env):
    client, _, _ = env
    dbs = {d["id"]: d for d in client.get("/api/databases").json()}
    assert dbs["tiny"]["tables_count"] == 2 and dbs["gone"]["available"] is False
    sch = client.get("/api/databases/tiny/schema").json()
    students = next(t for t in sch["tables"] if t["name"] == "students")
    assert students["row_count"] == 3
    assert {"name": "name", "type": "TEXT"} in students["columns"]
    assert client.get("/api/databases/gone/schema").status_code == 409
    assert client.get("/api/databases/nope/schema").status_code == 404


# -- asking --------------------------------------------------------------------

def test_trusted_answer(env):
    client, w, _ = env
    # Agent 1 answers, Agent 2 agrees, every trust check passes: ALLOW, shown as Trusted.
    w.replies = [block("SELECT COUNT(*) FROM students")]
    r = ask(client, "How many students?")
    assert r["level"] == "trusted" and r["decision"] == "ALLOW"
    assert r["answer_text"] == "3" and r["rows"] == [[3]] and r["columns"] == ["COUNT(*)"]
    assert r["sql"] == "SELECT COUNT(*) FROM students"
    assert r["review_id"] is None and r["receipt_id"].startswith("rcpt_")
    assert r["approval_status"] == "not_required"
    assert {c["key"] for c in r["checks"]} >= {"read_only_sql", "authorized_columns", "execution_ok",
                                              "challenger_review", "verifier_supported"}
    # Every check passed, except that agent independence is shown as not required (off), naming the shared model.
    indep = next(c for c in r["checks"] if c["key"] == "agent_independence")
    assert indep["status"] == "off" and "fixed" in indep["detail"]
    assert all(c["status"] == "pass" for c in r["checks"] if c["key"] != "agent_independence")
    assert r["groups"] == [] and r["n_attempts"] == 1 and r["agreement_level"] is None
    assert r["trust"]["challenger_view"]["interpretation"] and r["tested_trust"] is None

    listed = client.get("/api/asks").json()
    assert listed[0]["ask_id"] == r["ask_id"] and listed[0]["level"] == "trusted"
    again = client.get(f"/api/asks/{r['ask_id']}").json()
    assert again["sql"] == r["sql"] and again["flagged"] is False


def test_settings_pick_database_and_model(env):
    client, w, _ = env
    w.replies = [block("SELECT COUNT(*) FROM students")]
    as_admin(client).put("/api/settings", json={"database_id": "tiny", "model": "fixed"})
    r = client.post("/api/ask", json={"question": "How many students?"})
    assert r.status_code == 200 and r.json()["database_id"] == "tiny"


def test_bad_requests(env):
    client, _, _ = env
    assert client.post("/api/ask", json={"question": "q", "database_id": "nope", "model": "fixed"}).status_code == 404
    assert client.post("/api/ask", json={"question": "q", "database_id": "tiny", "model": "nope"}).status_code == 400
    assert client.post("/api/ask", json={"question": "", "database_id": "tiny"}).status_code == 422
    assert client.get("/api/asks/a_missing").status_code == 404


def test_model_down_is_503(env):
    client, w, _ = env
    w.down = True
    r = client.post("/api/ask", json={"question": "q", "database_id": "tiny", "model": "fixed"})
    assert r.status_code == 503 and "not reachable" in r.json()["detail"]


def test_a_question_the_data_cannot_answer_asks_for_clarification(env):
    # No query runs; the answer is a clarification question, waiting for a person.
    client, w, _ = env
    w.replies = ["CANNOT_ANSWER: there is no attendance table"]
    r = ask(client, "What is attendance?")
    assert r["level"] == "review" and r["decision"] == "REVIEW"
    assert r["reasons"][0]["code"] == "analyst_plan" and r["clarification_question"]
    assert r["answer_text"] is None and r["sql"] is None and r["rows"] == []
    assert r["review_id"] is not None and r["approval_status"] == "pending"


def test_two_meanings_then_choose(env):
    client, w, _ = env
    w.replies = [block("SELECT COUNT(*) FROM marks")] * 4 + \
                [block("SELECT COUNT(*) FROM marks WHERE score IS NOT NULL")] * 4
    r = ask(client, "How many marks?")
    assert r["level"] == "review" and r["reasons"][0]["code"] == "two_meanings"
    assert r["answer_text"] is None
    labels = [o["label"] for o in r["options"]]
    assert labels[1].startswith("Only where") and [o["answer_text"] for o in r["options"]] == ["4", "3"]

    done = client.post(f"/api/asks/{r['ask_id']}/choose", json={"option": 1}).json()
    assert done["status"] == "approved" and done["final_rows"] == [[3]]
    # "tiny" is shared and the analyst is not the provider: her choice closes
    # her own item but does not become knowledge for everyone.
    assert done["knowledge_saved"] is False
    kn = client.get("/api/knowledge", params={"database_id": "tiny"}).json()
    assert kn["examples"] == []
    assert client.post(f"/api/asks/{r['ask_id']}/choose", json={"option": 5}).status_code == 400


def test_provider_choice_becomes_knowledge(env):
    client, w, _ = env
    admin = as_admin(client)
    w.replies = [block("SELECT COUNT(*) FROM marks")] * 4 + \
                [block("SELECT COUNT(*) FROM marks WHERE score IS NOT NULL")] * 4
    r = ask(admin, "How many marks?")
    done = admin.post(f"/api/asks/{r['ask_id']}/choose", json={"option": 1}).json()
    assert done["knowledge_saved"] is True
    kn = admin.get("/api/knowledge", params={"database_id": "tiny"}).json()
    assert kn["examples"][0]["question"] == "How many marks?"


# -- the learning loop (plan flow 4) ------------------------------------------------

def test_review_fix_then_similar_question_uses_it(env):
    # The provider runs the loop: on a shared database only the provider may
    # turn a fix into knowledge (the test_shared_knowledge_* tests cover analysts).
    client, w, _ = env
    client = as_admin(client)
    # 1. The challenger reads it differently: review, goes to the queue.
    w.replies = [block("SELECT AVG(score) FROM marks")] * 5 + [block("SELECT 1")] * 2 + [block("SELECT 2")]
    r = ask(client, "What is the average DBMS score?")
    assert r["level"] == "review" and r["reasons"][0]["code"] == "challenger_review"
    queue = client.get("/api/review").json()
    assert queue["items"][0]["review_id"] == r["review_id"]
    assert queue["open_counts"] == {"review": 1, "reject": 0} and queue["today"]["asked"] == 1

    # 2. The analyst opens it, tries SQL, fixes it, and saves a meaning.
    item = client.get(f"/api/review/{r['review_id']}").json()
    assert item["ask"]["question"] == "What is the average DBMS score?"
    fix_sql = "SELECT AVG(score) FROM marks WHERE subject = 'DBMS'"
    tried = client.post("/api/sql/run", json={"database_id": "tiny", "sql": fix_sql}).json()
    assert tried["status"] == "ok" and tried["rows"] == [[82.5]]
    done = client.post(f"/api/review/{r['review_id']}/resolve", json={
        "action": "fix", "sql": fix_sql, "note": "filter on subject",
        "save_meaning": {"term": "DBMS score", "definition": "score where subject = 'DBMS'"},
        "save_known_number": {"name": "Average DBMS score"},
    }).json()
    assert done["status"] == "fixed" and done["final_rows"] == [[82.5]]
    assert client.get("/api/review").json()["items"] == []

    # 3. A similar question: the approved example and meaning go into the prompt.
    w.replies = [block(fix_sql)] * 8
    r2 = ask(client, "Average DBMS score for all students?")
    # (approved knowledge reaches the agents as data, inside the prompt's JSON data block)
    assert "Question: What is the average DBMS score?" in w.prompts[-1]
    assert "DBMS score: score where subject = 'DBMS'" in w.prompts[-1]
    assert r2["level"] == "trusted"
    assert any("DBMS score" in k for k in r2["knowledge_used"])

    # 4. The same question again with a different answer is a conflict: review.
    w.replies = [block("SELECT AVG(score) FROM marks")] * 8
    r3 = ask(client, "What is the average DBMS score?")
    assert r3["level"] == "review" and r3["reasons"][0]["code"] == "known_numbers"
    known = next(c for c in r3["checks"] if c["key"] == "known_numbers")
    assert known["status"] == "fail"


def test_resolve_rules(env):
    client, w, _ = env
    w.replies = [block("SELECT AVG(score) FROM marks")] * 5 + [block("SELECT 1")] * 2 + [block("SELECT 2")]
    rid = ask(client, "avg score?")["review_id"]
    url = f"/api/review/{rid}/resolve"
    assert client.post(url, json={"action": "fix"}).status_code == 400
    bad = client.post(url, json={"action": "fix", "sql": "SELECT nope FROM nowhere"})
    assert bad.status_code == 400 and bad.json()["detail"]["result"]["status"] == "blocked"   # refused by the policy
    assert client.post(url, json={"action": "approve"}).json()["status"] == "approved"
    assert client.post(url, json={"action": "approve"}).status_code == 409
    assert client.post("/api/review/r_missing/resolve", json={"action": "reject"}).status_code == 404


def test_reject_item(env):
    client, w, _ = env
    w.replies = ["CANNOT_ANSWER"]
    rid = ask(client, "attendance?")["review_id"]
    done = client.post(f"/api/review/{rid}/resolve", json={"action": "reject", "note": "no data"}).json()
    assert done["status"] == "rejected" and done["note"] == "no data"
    assert client.get("/api/knowledge", params={"database_id": "tiny"}).json()["examples"] == []


def test_flag_trusted_answer(env):
    client, w, _ = env
    w.replies = [block("SELECT COUNT(*) FROM students")]
    r = ask(client, "How many students?")
    f = client.post(f"/api/asks/{r['ask_id']}/flag", json={"note": "should exclude year 3"}).json()
    assert f["ok"]
    item = client.get(f"/api/review/{f['review_id']}").json()
    assert item["source"] == "flagged" and item["ask"]["flagged"] is True
    assert item["ask"]["flag_note"] == "should exclude year 3"
    # Flagging twice does not make a second item.
    again = client.post(f"/api/asks/{r['ask_id']}/flag", json={"note": "x"}).json()
    assert again["review_id"] == f["review_id"]


# -- SQL, knowledge, settings, results ------------------------------------------------

def test_sql_run_is_read_only(env):
    client, _, _ = env
    r = client.post("/api/sql/run", json={"database_id": "tiny", "sql": "DELETE FROM students"}).json()
    assert r["status"] == "blocked"
    r = client.post("/api/sql/run", json={"database_id": "tiny", "sql": "SELECT COUNT(*) FROM students"}).json()
    assert r["rows"] == [[3]]


def test_meanings_and_known_numbers(env):
    client, w, _ = env
    admin = as_admin(client)
    m = admin.post("/api/knowledge/meanings", json={
        "database_id": "tiny", "term": "top student", "definition": "highest average score"}).json()
    assert client.get("/api/knowledge", params={"database_id": "tiny"}).json()["meanings"][0]["id"] == m["id"]
    # Knowledge is shared, so only the provider deletes it.
    assert client.delete(f"/api/knowledge/meanings/{m['id']}").status_code == 403
    assert admin.delete(f"/api/knowledge/meanings/{m['id']}").json() == {"ok": True}
    assert admin.delete(f"/api/knowledge/meanings/{m['id']}").status_code == 404
    assert admin.delete("/api/knowledge/bogus/x").status_code == 400

    w.replies = [block("SELECT COUNT(*) FROM students")] * 5 + [block("SELECT 1")] * 2 + [block("SELECT 2")]
    rid = ask(admin, "students?")["review_id"]
    admin.post(f"/api/review/{rid}/resolve", json={
        "action": "approve", "save_known_number": {"name": "Students"}})
    k = client.get("/api/knowledge", params={"database_id": "tiny"}).json()["known_numbers"][0]
    # Anyone who can use the database may re-check a known number.
    check = client.post(f"/api/knowledge/known/{k['id']}/recheck").json()
    assert check["ok"] and not check["changed"] and check["value_now"] == [[3]]


# -- shared knowledge: only the provider writes it ----------------------------

def _empty_knowledge(client):
    kn = client.get("/api/knowledge", params={"database_id": "tiny"}).json()
    return kn == {"meanings": [], "examples": [], "known_numbers": []}


def test_shared_knowledge_analyst_cannot_add_meaning(env):
    client, _, state = env
    before = state.store.knowledge_version("tiny")
    r = client.post("/api/knowledge/meanings", json={
        "database_id": "tiny", "term": "revenue", "definition": "price times 10"})
    assert r.status_code == 403 and "provider" in r.json()["detail"]
    assert _empty_knowledge(client)
    # A refused write must not clear everyone's cached answers either.
    assert state.store.knowledge_version("tiny") == before


def test_shared_knowledge_analyst_fix_does_not_become_knowledge(env):
    client, w, state = env
    w.replies = [block("SELECT AVG(score) FROM marks")] * 5 + [block("SELECT 1")] * 2 + [block("SELECT 2")]
    rid = ask(client, "avg score?")["review_id"]
    before = state.store.knowledge_version("tiny")
    done = client.post(f"/api/review/{rid}/resolve", json={
        "action": "fix", "sql": "SELECT AVG(score) * 10 FROM marks"}).json()
    # Her own item is closed with her SQL ...
    assert done["status"] == "fixed" and done["final_sql"] == "SELECT AVG(score) * 10 FROM marks"
    assert done["knowledge_saved"] is False
    # ... but nothing reaches the shared knowledge or the next prompt.
    assert _empty_knowledge(client) and state.store.knowledge_version("tiny") == before
    w.replies = [block("SELECT AVG(score) FROM marks")] * 8
    ask(client, "What is the average score?")
    assert "AVG(score) * 10" not in w.prompts[-1]


@pytest.mark.parametrize("extra", [
    {"save_meaning": {"term": "score", "definition": "score times 10"}},
    {"save_known_number": {"name": "Average score"}},
])
def test_shared_knowledge_analyst_cannot_save_with_approval(env, extra):
    client, w, _ = env
    w.replies = [block("SELECT AVG(score) FROM marks")] * 5 + [block("SELECT 1")] * 2 + [block("SELECT 2")]
    rid = ask(client, "avg score?")["review_id"]
    r = client.post(f"/api/review/{rid}/resolve", json={"action": "approve", **extra})
    assert r.status_code == 403
    assert _empty_knowledge(client)
    # Refused before anything changed: the item is still open.
    assert client.get(f"/api/review/{rid}").json()["status"] == "open"


def test_shared_knowledge_analyst_cannot_save_meaning_on_reject(env):
    client, w, _ = env
    w.replies = ["CANNOT_ANSWER"]
    rid = ask(client, "attendance?")["review_id"]
    r = client.post(f"/api/review/{rid}/resolve", json={
        "action": "reject", "save_meaning": {"term": "attendance", "definition": "count of students"}})
    assert r.status_code == 403
    assert _empty_knowledge(client)
    assert client.get(f"/api/review/{rid}").json()["status"] == "open"


def test_shared_knowledge_analyst_cannot_save_meaning_on_choose(env):
    client, w, _ = env
    w.replies = [block("SELECT COUNT(*) FROM marks")] * 4 + \
                [block("SELECT COUNT(*) FROM marks WHERE score IS NOT NULL")] * 4
    r = ask(client, "How many marks?")
    res = client.post(f"/api/asks/{r['ask_id']}/choose", json={
        "option": 1, "save_meaning": {"term": "marks", "definition": "marks with a score"}})
    assert res.status_code == 403
    assert _empty_knowledge(client)


def test_database_list_says_who_may_edit_knowledge(env):
    client, _, _ = env
    mine = {d["id"]: d["knowledge_editable"] for d in client.get("/api/databases").json()}
    assert mine["tiny"] is False
    admin = {d["id"]: d["knowledge_editable"] for d in as_admin(client).get("/api/databases").json()}
    assert admin["tiny"] is True


def test_knowledge_rule_on_uploads():
    upload = Database("u1", "Mine", Path("x.sqlite"), "upload", owner="ana")
    shared = Database("tiny", "Tiny", Path("x.sqlite"), "preloaded")
    ana = {"id": "ana", "role": "analyst"}
    bob = {"id": "bob", "role": "analyst"}
    admin = {"id": "z", "role": "admin"}
    assert upload.knowledge_editable_by(ana) and not upload.knowledge_editable_by(bob)
    assert not shared.knowledge_editable_by(ana) and shared.knowledge_editable_by(admin)
    assert upload.knowledge_editable_by(None) and shared.knowledge_editable_by(None)


def test_settings(env):
    client, _, _ = env
    s = client.get("/api/settings").json()
    assert s["database_id"] == "tiny" and s["model"] == "fixed" and s["second_model"] is False
    assert client.put("/api/settings", json={"second_model": True}).status_code == 403
    admin = as_admin(client)
    s = admin.put("/api/settings", json={"second_model": True}).json()
    assert s["second_model"] is True
    assert admin.put("/api/settings", json={"model": "nope"}).status_code == 404
    models = client.get("/api/models").json()
    assert models == [{"id": "fixed", "label": "Fixed replies", "kind": "own", "provider": "fixed",
                       "private": True, "reachable": True}]


def test_results_and_arena(env):
    client, _, state = env
    assert client.get("/api/results").status_code == 404
    state.results_dir.mkdir()
    (state.results_dir / "results.json").write_text(json.dumps(
        {"tested_trust": {"precision": 0.9, "low": 0.87, "high": 0.93, "on": "BIRD dev, 1,534"}}))
    (state.results_dir / "arena.json").write_text(json.dumps({"q1": {"answers": []}}))
    assert client.get("/api/results").json()["tested_trust"]["precision"] == 0.9
    # the Arena is for the provider only
    assert client.get("/api/arena").status_code == 403
    assert client.get("/api/arena/models").status_code == 403
    admin = as_admin(client)
    assert admin.get("/api/arena").json() == ["q1"]
    assert admin.get("/api/arena/q1").json() == {"answers": []}
    assert admin.get("/api/arena/q2").status_code == 404
    assert ask(client, "q?")["tested_trust"]["on"] == "BIRD dev, 1,534"


def test_upload_csv(env, tmp_path, monkeypatch):
    monkeypatch.setenv("VERDICT_UPLOADS_ROOT", str(tmp_path / "uploads"))
    client, _, _ = env
    r = client.post("/api/databases/upload",
                    files={"file": ("Sales 2024.csv", b"City,Amount\nPune,10\nDelhi,5\n", "text/csv")})
    assert r.status_code == 200, r.text
    up = r.json()
    assert up["source"] == "upload" and up["tables_count"] == 1
    ids = [d["id"] for d in client.get("/api/databases").json()]
    assert up["id"] in ids
    sch = client.get(f"/api/databases/{up['id']}/schema").json()
    assert sch["tables"][0]["row_count"] == 2
    bad = client.post("/api/databases/upload", files={"file": ("x.exe", b"MZ", "application/octet-stream")})
    assert bad.status_code == 400


def test_upload_sqlite_listed_with_real_size_and_date(env, tmp_path):
    client, _, _ = env
    src = tmp_path / "shop.db"
    con = sqlite3.connect(src)
    con.execute("CREATE TABLE pets (name TEXT, kind TEXT)")
    con.executemany("INSERT INTO pets VALUES (?, ?)", [("a", "cat"), ("b", "dog"), ("c", "cat")])
    con.commit()
    con.close()
    r = client.post("/api/databases/upload", files={"file": ("shop.db", src.read_bytes(), "application/octet-stream")})
    assert r.status_code == 200, r.text
    listed = {d["id"]: d for d in client.get("/api/databases").json()}
    up = listed[r.json()["id"]]
    assert up["name"] == "shop" and up["tables_count"] == 1 and up["engine"] == "sqlite"
    assert up["size_bytes"] and up["size_bytes"] > 0 and up["created_at"]
    assert listed["tiny"]["created_at"] is None   # preloaded: no upload date
    # the stored file is under a server-made name, never the user's filename or path
    assert "path" not in up
    not_sqlite = client.post("/api/databases/upload", files={"file": ("fake.db", b"hello, not a database", "application/octet-stream")})
    assert not_sqlite.status_code == 400 and "not a SQLite database" in not_sqlite.json()["detail"]


def test_serves_built_frontend(tmp_path):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html>verdict</html>")
    (dist / "assets" / "app.js").write_text("console.log(1)")
    state = AppState(store=Store(tmp_path / "app.db"), models=[], preloaded=[],
                     reachable=lambda m: True)
    client = TestClient(create_app(state, frontend_dist=dist))
    assert client.get("/").text == "<html>verdict</html>"
    assert client.get("/review/r_1").text == "<html>verdict</html>"   # frontend route
    assert client.get("/assets/app.js").text == "console.log(1)"
    assert client.get("/api/nothing").status_code == 404


def test_arena_scoreboard_never_fills_numbers(env):
    client, _, state = env
    client = as_admin(client)
    assert client.get("/api/arena/models").json() == []
    state.results_dir.mkdir(exist_ok=True)
    (state.results_dir / "results.json").write_text(json.dumps({"arena_models": [
        {"model_id": "qwen-base", "label": "Qwen2.5-Coder-1.5B base", "kind": "own",
         "benchmark": "BIRD dev", "n_questions": 1534, "accuracy": 0.246, "measured_at": "2026-11-20"},
        {"model_id": "qwen-sft", "label": "Qwen SFT v2", "kind": "own"},
    ]}), encoding="utf-8")
    rows = client.get("/api/arena/models").json()
    assert rows[0]["accuracy"] == 0.246 and rows[0]["n_questions"] == 1534
    assert rows[1]["accuracy"] is None and rows[1]["measured_at"] is None
    # "models" is not read as a cached question key.
    assert client.get("/api/arena").json() == []


def test_ask_has_lineage_only_when_an_answer_is_shown(env):
    client, w, _ = env
    w.replies = [block("SELECT COUNT(*) FROM students")] * 8
    lin = ask(client, "How many students?")["lineage"]
    assert lin["tables"] == ["students"] and lin["formula"] == "COUNT(*)"
    w.replies = ["CANNOT_ANSWER"]
    assert ask(client, "anything?")["lineage"] is None          # no query, nothing to trace


def test_empty_review_queue_has_zero_open_counts(env):
    client, _, _ = env
    q = client.get("/api/review").json()
    assert q["open_counts"] == {"review": 0, "reject": 0}


def test_store_wal_busy_timeout_and_session_cleanup(tmp_path):
    import sqlite3
    from contextlib import closing

    from verdict.store.db import Store

    store = Store(tmp_path / "wal.db")
    with closing(store._connect()) as con:
        mode = con.execute("PRAGMA journal_mode").fetchone()[0]
        busy = con.execute("PRAGMA busy_timeout").fetchone()[0]
    assert str(mode).lower() == "wal"
    assert int(busy) == 10000

    u = store.create_user("Ana", "ana@wal.test", "hash")
    store.create_session(u["id"], "expired_tok", ttl_hours=-1)
    store.create_session(u["id"], "valid_tok", ttl_hours=1)
    assert store.session_user("expired_tok") is None
    assert store.session_user("valid_tok") is not None
    # Creating a new session cleans up expired rows automatically.
    store.create_session(u["id"], "valid_tok_2", ttl_hours=1)
    with closing(sqlite3.connect(store.path)) as con:
        hashes = {r[0] for r in con.execute("SELECT token_hash FROM sessions").fetchall()}
    assert "expired_tok" not in hashes and "valid_tok" in hashes and "valid_tok_2" in hashes


def test_threads_profile_and_scheduled_monitors(env):
    client, w, state = env
    w.replies = [block("SELECT COUNT(*) FROM students")] * 8
    first = ask(client, "How many students?")
    assert first["thread_id"] == first["ask_id"]

    w.replies = [block("SELECT year, COUNT(*) AS n FROM students GROUP BY year ORDER BY year")] * 8
    second = ask(
        client, "Break that down by year",
        thread_id=first["thread_id"], parent_ask_id=first["ask_id"],
    )
    assert second["thread_id"] == first["thread_id"]
    assert second["parent_ask_id"] == first["ask_id"]
    assert "Previous turns in this analysis thread" in w.prompts[-1]
    assert second["chart"] is not None and second["chart"]["type"] in ("line", "bar")
    assert second["narrative"] is not None and second["narrative"]["summary"]

    turns = client.get(f"/api/threads/{first['thread_id']}").json()
    assert [t["ask_id"] for t in turns] == [first["ask_id"], second["ask_id"]]

    prof = client.get("/api/databases/tiny/profile").json()
    assert prof["database_id"] == "tiny"
    assert any(r["from_table"] == "marks" and r["to_table"] == "students" for r in prof["relationships"])

    # Scheduled monitor & anomaly detection
    saved = client.post("/api/saved", json={"ask_id": first["ask_id"], "name": "Students monitor"}).json()
    sched = client.put(f"/api/saved/{saved['id']}/schedule", json={"cadence": "hourly"}).json()
    assert sched["cadence"] == "hourly" and sched["next_run_at"] is not None
    # Force due immediately and change underlying query to simulate shift
    with use_scope(SYSTEM):  # direct store access: act as an internal caller (RLS on PostgreSQL)
        state.store._run(
            "UPDATE saved SET next_run_at = '2000-01-01T00:00:00+00:00', sql = 'SELECT 100' WHERE id = ?",
            (saved["id"],),
        )
    due_res = client.post("/api/saved/check-due").json()
    assert due_res["checked"] == 1 and due_res["anomalies"] == 1
    assert due_res["items"][0]["anomaly_detected"] is True


def test_thread_cache_bypass_disambiguation_persistence_and_investigation_monitor(tmp_path):
    from tests.fixtures import make_tiny_db

    db = make_tiny_db(tmp_path)
    writers = Writers()
    state = AppState(
        store=Store(tmp_path / "app.db"),
        models=[ModelEntry("fixed", "Fixed replies", "fixed", True)],
        preloaded=[],
        results_dir=tmp_path / "results",
        writer_factory=writers,
        reachable=lambda m: True,
        signup_credits=1000,
        auth_rate_per_minute=0,
        cache_enabled=True,
        ask_rate_per_minute=0,
    )
    # Empty preloaded must not crash settings().
    assert state.settings()["database_id"] == ""
    state.preloaded = [Database("tiny", "Tiny school", db, "preloaded")]
    client = TestClient(create_app(state, frontend_dist=None))
    login_as(client, signup(client, "ana2@test.local"))

    # Cache bypass when thread_id (without parent_ask_id) has prior context
    writers.replies = [block("SELECT COUNT(*) FROM students")] * 8
    t1 = ask(client, "How many students?")
    writers.replies = [block("SELECT COUNT(*) FROM marks")] * 8
    t2 = ask(client, "How many students?", thread_id=t1["thread_id"])
    assert t2["cache_hit"] is False
    assert "Previous turns" in writers.prompts[-1]

    # Disambiguation persistence across reload
    writers.replies = [block("SELECT SUM(score) FROM marks")] * 4 + [block("SELECT AVG(score) FROM marks")] * 4
    ambig = ask(client, "What is overall mark?")
    assert ambig["options"] and len(ambig["options"]) == 2
    chose = client.post(f"/api/asks/{ambig['ask_id']}/choose", json={"option": 1}).json()
    assert chose["status"] == "approved"
    reloaded = client.get(f"/api/asks/{ambig['ask_id']}").json()
    assert reloaded["review_status"] == "approved" and reloaded["chosen_option"] == 1
    thread_turns = client.get(f"/api/threads/{ambig['thread_id']}").json()
    assert thread_turns[0]["review_status"] == "approved" and thread_turns[0]["chosen_option"] == 1

    # A monitor re-run is checked again by the trust engine and stays consistent
    writers.replies = [block("SELECT COUNT(*) FROM students")] * 8
    plain = ask(client, "How many students are there?")
    sv = client.post("/api/saved", json={"ask_id": plain["ask_id"], "name": "Students"}).json()
    client.put(f"/api/saved/{sv['id']}/schedule", json={"cadence": "hourly"})
    with use_scope(SYSTEM):  # direct store access: act as an internal caller (RLS on PostgreSQL)
        state.store._run(
            "UPDATE saved SET next_run_at = '2000-01-01T00:00:00+00:00' WHERE id = ?",
            (sv["id"],),
        )
    mon = client.post("/api/saved/check-due").json()
    assert mon["checked"] == 1 and mon["anomalies"] == 0

    # Metric auto-discovery endpoint returns suggestions excluding already saved terms
    sugg = client.get("/api/knowledge/suggestions?database_id=tiny").json()
    assert len(sugg) >= 1 and any("sql_hint" in x for x in sugg)


def test_thread_cache_isolated_saved_rerun_mode_and_postgres_upload(tmp_path, monkeypatch):
    import sys
    import types

    import pandas as pd
    from verdict.api.state import preloaded_databases

    db = make_tiny_db(tmp_path)
    writers = Writers()
    state = AppState(
        store=Store(tmp_path / "app2.db"),
        models=[ModelEntry("fixed", "Fixed replies", "fixed", True)],
        preloaded=[Database("tiny", "Tiny school", db, "preloaded")],
        results_dir=tmp_path / "results",
        writer_factory=writers,
        reachable=lambda m: True,
        signup_credits=1000,
        auth_rate_per_minute=0,
        cache_enabled=True,
        ask_rate_per_minute=0,
        uploads_enabled=True,
        admin_email="admin@test.local",
        admin_password="admin-password-1",
        # parse in-process, so the monkeypatched Parquet reader below is used
        ingest_in_subprocess=False,
    )
    client = TestClient(create_app(state, frontend_dist=None))
    login_as(client, signup(client, "ana3@test.local"))

    # 1. Contextual thread follow-up must NOT poison standalone cache
    writers.replies = [block("SELECT COUNT(*) FROM marks")] * 8
    root_turn = ask(client, "How many mark rows?")
    writers.replies = [block("SELECT 42")] * 8
    followup_turn = ask(client, "How many students?", thread_id=root_turn["thread_id"])
    assert followup_turn["rows"] == [[42]]
    writers.replies = [block("SELECT COUNT(*) FROM students")] * 8
    standalone = ask(client, "How many students?")
    assert standalone["cache_hit"] is False
    assert standalone["rows"] == [[3]]

    # 2. A saved rerun asks again through the trust engine
    sv = client.post("/api/saved", json={"ask_id": standalone["ask_id"], "name": "Students"}).json()
    rerun_res = client.post(f"/api/saved/{sv['id']}/rerun").json()
    assert rerun_res["analysis_mode"] == "direct" and rerun_res["last_value"] == "3"

    # 3. VERDICT_POSTGRES_DSN exposes 'postgres' DB and routes run_sql via PostgresConnector
    monkeypatch.setenv("VERDICT_POSTGRES_DSN", "postgresql://readonly:pw@localhost:5432/analytics")
    pre = preloaded_databases()
    pg_db = next(d for d in pre if d.id == "postgres")
    assert pg_db.engine == "postgres" and pg_db.available

    state.preloaded.append(pg_db)
    fake_rows = [("public", "orders", "bigint")]

    class FakePgCursor:
        def __init__(self):
            self.description = [("table_schema",), ("table_name",), ("data_type",)]
            self._rows = list(fake_rows)

        def execute(self, sql):
            if "ORDER BY 1" in sql or "SELECT 7" in sql:
                self.description = [("val",)]
                self._rows = [(7,)]

        def fetchmany(self, n):
            return self._rows[:n]

        def fetchone(self):
            return None

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    class FakePgCon:
        def cursor(self):
            return FakePgCursor()

        def rollback(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    monkeypatch.setitem(sys.modules, "psycopg", types.SimpleNamespace(connect=lambda dsn: FakePgCon()))
    # Postgres has no SQLite authorizer, so only the provider may query it.
    assert client.post("/api/sql/run", json={"database_id": "postgres", "sql": "SELECT 7 AS val"}).status_code == 404
    sql_r = as_admin(client).post("/api/sql/run", json={"database_id": "postgres", "sql": "SELECT 7 AS val"}).json()
    assert sql_r["status"] == "ok" and sql_r["rows"] == [[7]]

    # 4. Upload .parquet endpoint acceptance
    monkeypatch.setattr(pd, "read_parquet", lambda p: pd.DataFrame([{"city": "Pune", "rev": 100}]))
    up = client.post(
        "/api/databases/upload",
        files={"file": ("metrics.parquet", b"PAR1fake", "application/octet-stream")},
    )
    assert up.status_code == 200
    assert up.json()["tables"] == {"metrics": 1}


# -- investigation mode is retired: its multi-step answers are not trust-checked ------------------

def test_investigation_mode_is_refused(env):
    client, w, _ = env
    before = client.get("/api/me").json()["credits"]["balance"]
    r = client.post("/api/ask", json={
        "question": "Why did scores change?", "database_id": "tiny", "model": "fixed", "mode": "investigation"})
    assert r.status_code == 400 and "not available" in r.json()["detail"]
    # Refused before anything ran or was charged.
    assert w.prompts == []
    assert client.get("/api/me").json()["credits"]["balance"] == before


def test_investigation_mode_is_refused_in_the_stream(env):
    client, w, _ = env
    r = client.post("/api/ask/stream", json={
        "question": "Why did scores change?", "database_id": "tiny", "model": "fixed", "mode": "investigation"})
    assert "event: error" in r.text and "not available" in r.text
    assert w.prompts == []


def test_normal_mode_still_works_with_investigation_off(env):
    client, w, _ = env
    w.replies = [block("SELECT COUNT(*) FROM students")] * 8
    assert ask(client, "How many students?")["analysis_mode"] != "investigation"
