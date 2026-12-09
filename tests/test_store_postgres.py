"""The PostgreSQL app store: same contract as SQLite, plus row-level security."""

from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

psycopg = pytest.importorskip("psycopg")

# Imported after the skip: these need psycopg.
from verdict.store.db import EmailTaken, NotEnoughCredits, Store  # noqa: E402
from verdict.store.postgres import PostgresStore, RLSBypassError  # noqa: E402
from verdict.store.scope import SYSTEM, Scope, use_scope  # noqa: E402

from tests.pg_fixtures import ADMIN_DSN  # noqa: E402
from tests.test_api import ask, block, login_as, make_env, signup  # noqa: E402
from tests.test_upload_limits import upload  # noqa: E402


def _ask(ask_id: str, db_id: str, created: str = "2026-12-01T00:00:00") -> dict:
    return {"ask_id": ask_id, "database_id": db_id, "question": f"q {ask_id}", "model": "m",
            "level": "trusted", "answer_text": "3", "created_at": created}


# -- the schema ------------------------------------------------------------------------

def test_postgres_has_the_same_tables_and_columns_as_sqlite(tmp_path, pg_store):
    con = sqlite3.connect(Store(tmp_path / "app.db").path)
    lite = {
        t: {r[1] for r in con.execute(f"PRAGMA table_info({t})")}
        for (t,) in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'"
                                " AND name NOT LIKE 'sqlite_%'")
    }
    with psycopg.connect(pg_store.dsn) as pg:
        rows = pg.execute("SELECT table_name, column_name FROM information_schema.columns"
                          " WHERE table_schema = 'public' AND column_name != 'rowid'").fetchall()
    pg_cols: dict[str, set] = {}
    for t, c in rows:
        pg_cols.setdefault(t, set()).add(c)
    assert pg_cols == lite


def test_refuses_a_role_that_would_skip_row_level_security():
    try:
        with psycopg.connect(ADMIN_DSN, connect_timeout=3) as c:
            superuser = c.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user").fetchone()[0]
    except psycopg.OperationalError:
        pytest.skip("no PostgreSQL server")
    if not superuser:
        pytest.skip("admin DSN is not a superuser")
    with pytest.raises(RLSBypassError):
        PostgresStore(ADMIN_DSN, migrate=False)


# -- one contract, two backends -----------------------------------------------------------

@pytest.fixture(params=["sqlite", "postgres"])
def any_store(request, tmp_path):
    if request.param == "sqlite":
        return Store(tmp_path / "app.db")
    return request.getfixturevalue("pg_store")


def test_store_contract(any_store):
    """The Store methods the API uses behave the same on both backends."""
    s = any_store
    with use_scope(SYSTEM):
        a = s.create_user("Ana", "Ana@X.io", "h", start_credits=5)
        with pytest.raises(EmailTaken):
            s.create_user("Dup", "ana@x.io", "h")
        assert s.user_login_row("ANA@x.io")["id"] == a["id"]
        s.create_session(a["id"], "tok", 1.0)
        assert s.session_user("tok")["org_id"] == a["org_id"]

    with use_scope(Scope(org_id=a["org_id"])):
        up = s.add_database("Sales", "/s.sqlite", "upload", 2, user_id=a["id"])
        assert up["org_id"] == a["org_id"] and s.uploads_of(a["id"])[0]["id"] == up["id"]

        s.save_ask_and_charge(_ask("a1", up["id"]), a["id"], 2)
        with pytest.raises(NotEnoughCredits):
            s.save_ask_and_charge(_ask("a_x", up["id"]), a["id"], 10)
        assert s.get_ask("a_x") is None and s.balance(a["id"]) == 3
        child = {**_ask("a2", up["id"], "2026-12-02T00:00:00"), "thread_id": "a1", "parent_ask_id": "a1"}
        s.save_ask(child, a["id"])
        assert [t["turn_count"] for t in s.list_threads(user_id=a["id"])] == [2]
        assert [x["ask_id"] for x in s.list_thread_asks("a1", a["id"])] == ["a1", "a2"]
        assert [x["ask_id"] for x in s.list_asks(user_id=a["id"])] == ["a2", "a1"]
        s.flag_ask("a1", "odd")
        s.add_event("a1", "analyst", "flagged", "odd")
        assert [e["action"] for e in s.list_events("a1")] == ["asked", "flagged"]

        item = s.add_review_item("a1")
        assert s.review_counts(a["id"]) == {"review": 0, "reject": 0}
        assert s.list_review_items(user_id=a["id"])[0]["id"] == item["id"]
        done = s.resolve_review_item(item["id"], "fixed", "SELECT 1", ["x"], [[1]], "ok")
        assert done["final_rows"] == [[1]] and done["status"] == "fixed"
        assert s.get_ask("a1")["review_status"] == "fixed"

        s.add_meaning(up["id"], "rev", "revenue")
        s.add_example(up["id"], "q", "SELECT 1", ["x"], [[1]])
        k = s.add_known_number(up["id"], "n", "q", "SELECT 1", ["x"], [[1]])
        s.mark_known_checked(k["id"], False)
        assert s.get_known_number(k["id"])["last_ok"] == 0
        kn = s.knowledge(up["id"])
        assert [len(kn[x]) for x in ("meanings", "examples", "known_numbers")] == [1, 1, 1]
        assert s.knowledge_version(up["id"]) == 3

        s.cache_put("key1", up["id"], "q", {"x": 1}, org_id=a["org_id"])
        s.cache_put("key1", up["id"], "q", {"x": 2}, org_id=a["org_id"])
        assert s.cache_get("key1")["response"] == {"x": 2}

        sv = s.add_saved(a["id"], {**_ask("a1", up["id"]), "sql": "SELECT 1"}, "n")
        assert s.list_saved(a["id"])[0]["id"] == sv["id"]
        s.set_saved_schedule(sv["id"], "daily", "2026-01-01T00:00:00")
        assert [x["id"] for x in s.list_due_saved(a["id"])] == [sv["id"]]
        assert s.update_saved_run(sv["id"], {**_ask("a2", up["id"]), "sql": "SELECT 2"})["ask_id"] == "a2"

        s.log_run(kind="ask", user_id=a["id"], outcome="answered", cache_hit=True)
        assert s.run_log()[0]["cache_hit"] == 1
        assert s.credit_summary(a["id"])["used_total"] == 2
        assert [r["kind"] for r in s.ledger(a["id"])] == ["ask", "grant"]

        removed = s.delete_database(up["id"])
        assert removed["asks"] == 2 and removed["meanings"] == 1 and s.get_database(up["id"]) is None

    with use_scope(SYSTEM):
        s.put_settings({"database_id": "tiny"})
        assert s.get_settings()["database_id"] == "tiny"
        assert s.admin_user_rows()[0]["used_total"] == 2
        assert s.stats_counts()["users"] == 1
        s.delete_session("tok")
        assert s.session_user("tok") is None


# -- row-level security -----------------------------------------------------------------

@pytest.fixture
def two_orgs(pg_store):
    """Orgs A and B, each with an upload, an ask, a saved answer, knowledge,
    a contract and a receipt; plus provider knowledge on a preloaded db."""
    s = pg_store
    with use_scope(SYSTEM):
        a = s.create_user("Ana", "a@x", "h")
        b = s.create_user("Bo", "b@x", "h")
        s.add_meaning("tiny", "kid", "a student")          # provider knowledge, org NULL
    rows = {}
    for who, u in (("a", a), ("b", b)):
        with use_scope(Scope(org_id=u["org_id"])):
            up = s.add_database(f"S{who}", "/s", "upload", 1, user_id=u["id"])
            s.save_ask(_ask(f"ask_{who}", up["id"]), u["id"])
            sv = s.add_saved(u["id"], _ask(f"ask_{who}", up["id"]), "n")
            m = s.add_meaning(up["id"], "t", "d")
            ct = s.add_contract(u["id"], up["id"], {"metric_id": "net_revenue"})
            rc = s.add_receipt(u["id"], "ALLOW", {"checks": []}, ask_id=f"ask_{who}")
            rows[who] = {"user": u, "db": up["id"], "saved": sv["id"], "meaning": m["id"],
                         "contract": ct["id"], "receipt": rc["id"]}
    return s, rows


def test_rls_hides_another_orgs_rows_even_without_an_org_filter(two_orgs):
    s, r = two_orgs
    a, b = r["a"], r["b"]
    with use_scope(Scope(org_id=a["user"]["org_id"])):
        # get_contract / get_receipt with no org_id argument: only RLS stands in the way
        assert s.get_contract(b["contract"], None) is None and s.get_contract(a["contract"], None)
        assert s.get_receipt(b["receipt"], None) is None and s.get_receipt(a["receipt"], None)
        assert s.get_database(b["db"]) is None
        assert [d["id"] for d in s.list_databases()] == [a["db"]]
        assert [x["ask_id"] for x in s.list_asks()] == ["ask_a"]          # no user filter
        assert s.get_ask("ask_b") is None and s.list_events("ask_b") == []
        assert [x["id"] for x in s.list_saved()] == [a["saved"]]
        assert s.knowledge(b["db"])["meanings"] == []
        assert s.get_user(b["user"]["id"]) is None and s.get_org(b["user"]["org_id"]) is None
        assert s.stats_counts()["users"] == 1
        # the provider's knowledge on a preloaded database stays readable
        assert [m["term"] for m in s.knowledge("tiny")["meanings"]] == ["kid"]


def test_rls_blocks_writes_to_another_org(two_orgs):
    s, r = two_orgs
    a, b = r["a"], r["b"]
    with use_scope(Scope(org_id=a["user"]["org_id"])):
        s.flag_ask("ask_b", "hacked")
        assert s.delete_saved(b["saved"]) is False
        assert s.delete_knowledge("meanings", b["meaning"]) is False
        assert s.delete_database(b["db"])["databases"] == 0
        assert s.approve_contract(b["contract"], b["user"]["org_id"], a["user"]["id"]) is None
        # provider rows: readable, not writable
        tiny = s.knowledge("tiny")["meanings"][0]["id"]
        assert s.delete_knowledge("meanings", tiny) is False
        # a row claiming another org is refused by the policy's WITH CHECK
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            s._run("INSERT INTO receipts (id, org_id, decision, payload, created_at)"
                   " VALUES ('rcpt_x', ?, 'ALLOW', '{}', 'now')", (b["user"]["org_id"],))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            s._run("UPDATE asks SET org_id = ? WHERE id = 'ask_a'", (b["user"]["org_id"],))
    with use_scope(SYSTEM):
        assert s.get_ask("ask_b")["flagged"] is False
        assert s.get_saved(b["saved"]) and s.get_database(b["db"]) and s.get_receipt(b["receipt"], None)
        assert s.get_contract(b["contract"], None)["status"] == "draft"
        assert len(s.knowledge("tiny")["meanings"]) == 1


def test_no_scope_sees_nothing_and_platform_sees_everything(two_orgs):
    s, r = two_orgs
    assert s.list_databases() == [] and s.list_asks() == [] and s.list_saved() == []
    assert s.get_receipt(r["a"]["receipt"], None) is None
    assert s.user_login_row("a@x")["email"] == "a@x"     # @system method: login still works
    with use_scope(SYSTEM):
        assert {d["id"] for d in s.list_databases()} == {r["a"]["db"], r["b"]["db"]}
        assert len(s.list_asks()) == 2
    with psycopg.connect(s.dsn) as raw:     # an org's scope sees no sessions: internal lookups only
        raw.execute("SELECT set_config('app.current_org_id', %s, false)", (r["a"]["user"]["org_id"],))
        assert raw.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0


# -- the API on PostgreSQL ------------------------------------------------------------------

@pytest.fixture
def pg_env(tmp_path, pg_store):
    return make_env(tmp_path, pg_store)


def test_api_runs_on_postgres_with_tenant_isolation(pg_env, uploads):
    client, w, _ = pg_env
    up = upload(client)
    w.replies = [block("SELECT COUNT(*) FROM students")] * 8
    a = ask(client, "How many students?")
    assert a["level"] == "trusted" and client.get(f"/api/asks/{a['ask_id']}").status_code == 200
    s = client.post("/api/saved", json={"ask_id": a["ask_id"], "name": "n"}).json()
    assert client.get("/api/saved").json()[0]["id"] == s["id"]
    assert client.post("/api/knowledge/meanings", json={
        "database_id": up, "term": "x", "definition": "y"}).status_code == 200

    other = TestClient(client.app)
    login_as(other, signup(other, "eve@test.local", name="Eve"))
    assert up not in [d["id"] for d in other.get("/api/databases").json()]
    assert other.get(f"/api/databases/{up}/schema").status_code == 404
    assert other.get(f"/api/asks/{a['ask_id']}").status_code == 404
    assert other.get("/api/saved").json() == [] and other.get("/api/asks").json() == []

    admin = TestClient(client.app)
    r = admin.post("/api/auth/login", json={"email": "admin@test.local", "password": "admin-password-1"})
    login_as(admin, r.json()["token"])
    assert admin.get(f"/api/asks/{a['ask_id']}").status_code == 200
    assert {u["email"] for u in admin.get("/api/admin/users").json()} >= {"ana@test.local", "eve@test.local"}


def test_streamed_ask_keeps_the_tenant_scope_in_its_worker_thread(pg_env):
    client, w, _ = pg_env
    w.replies = [block("SELECT COUNT(*) FROM students")] * 8
    with client.stream("POST", "/api/ask/stream", json={"question": "How many students?",
                                                        "database_id": "tiny"}) as r:
        body = "".join(r.iter_text())
    assert "event: done" in body, body[-500:]
    assert len(client.get("/api/asks").json()) == 1


# -- hardening from the second-opinion review ------------------------------------------------

def test_placeholders_are_translated_outside_quotes_only():
    from verdict.store.postgres import _pg_sql

    assert _pg_sql("SELECT ? WHERE a LIKE '%?%' AND \"we?ird\" = ?") == (
        "SELECT %s WHERE a LIKE '%%?%%' AND \"we?ird\" = %s")
    assert _pg_sql("SELECT 'it''s ?', ?") == "SELECT 'it''s ?', %s"


def test_bind_request_scope_refuses_to_run_outside_a_request():
    from verdict.store.scope import bind_request_scope, current_scope

    with pytest.raises(RuntimeError):
        bind_request_scope(Scope(platform=True))
    assert current_scope() is None


def test_app_can_run_as_a_role_that_cannot_alter_the_schema(pg_dsn, pg_store):
    """Migrate as the owner, run as a DML-only role: RLS holds, DDL is refused."""
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    from verdict.store.postgres import grant_runtime_role

    with psycopg.connect(ADMIN_DSN, autocommit=True) as admin:
        if admin.execute("SELECT 1 FROM pg_roles WHERE rolname = 'verdict_test_runtime'").fetchone() is None:
            admin.execute("CREATE ROLE verdict_test_runtime LOGIN NOSUPERUSER NOBYPASSRLS")
    grant_runtime_role(pg_dsn, "verdict_test_runtime")
    runtime_dsn = make_conninfo(pg_dsn, user="verdict_test_runtime")
    s = None
    try:
        s = PostgresStore(runtime_dsn, migrate=False)
        with use_scope(SYSTEM):
            a = s.create_user("Ana", "a@x", "h")
            b = s.create_user("Bo", "b@x", "h")
        with use_scope(Scope(org_id=b["org_id"])):
            s.add_receipt(b["id"], "BLOCK", {})
        with use_scope(Scope(org_id=a["org_id"])):
            s.add_receipt(a["id"], "ALLOW", {})
            assert [r["decision"] for r in s.list_receipts(b["org_id"])] == []
            assert [r["decision"] for r in s.list_receipts(a["org_id"])] == ["ALLOW"]
        with psycopg.connect(runtime_dsn) as raw, pytest.raises(psycopg.errors.InsufficientPrivilege):
            raw.execute("ALTER TABLE receipts DISABLE ROW LEVEL SECURITY")
    finally:
        if s is not None:
            s.close()
        with psycopg.connect(make_conninfo(ADMIN_DSN, dbname=conninfo_to_dict(pg_dsn)["dbname"]),
                             autocommit=True) as admin:
            admin.execute("DROP OWNED BY verdict_test_runtime")
