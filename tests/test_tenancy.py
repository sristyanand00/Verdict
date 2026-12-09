"""Orgs (tenants): every org-owned row carries org_id, and no org reaches another's data."""

import sqlite3

import pytest
from fastapi.testclient import TestClient
from verdict.api.auth import hash_password
from verdict.store.db import Store

from tests.test_api import ask, block, login_as, signup
from tests.test_upload_limits import upload


def me(client) -> dict:
    return client.get("/api/me").json()["user"]


def member_of(client, state, email: str, org_id: str, org_role: str = "analyst") -> TestClient:
    """A second client, logged in as a new account that joined ``org_id``."""
    state.store.create_user("Mo", email, hash_password("password-123"), org_id=org_id, org_role=org_role)
    c = TestClient(client.app)
    r = c.post("/api/auth/login", json={"email": email, "password": "password-123"})
    assert r.status_code == 200, r.text
    login_as(c, r.json()["token"])
    return c


# -- the store ------------------------------------------------------------------------

def test_each_account_gets_its_own_org_unless_it_joins_one(tmp_path):
    s = Store(tmp_path / "app.db")
    a = s.create_user("Ana", "a@x", "h")
    b = s.create_user("Bo", "b@x", "h")
    assert a["org_id"] and b["org_id"] and a["org_id"] != b["org_id"]
    assert a["org_role"] == b["org_role"] == "owner"
    assert s.get_org(a["org_id"])["name"] == "Ana's workspace"

    c = s.create_user("Cy", "c@x", "h", org_id=a["org_id"])
    assert c["org_id"] == a["org_id"] and c["org_role"] == "analyst"

    with pytest.raises(KeyError):
        s.create_user("D", "d@x", "h", org_id="org_nope")
    with pytest.raises(ValueError):
        s.create_user("E", "e@x", "h", org_id=a["org_id"], org_role="root")
    assert s.user_login_row("d@x") is None and s.user_login_row("e@x") is None


def test_rows_take_the_org_of_whoever_made_them(tmp_path):
    s = Store(tmp_path / "app.db")
    a = s.create_user("Ana", "a@x", "h")
    up = s.add_database("Sales", "/x.sqlite", "upload", 1, user_id=a["id"])
    assert up["org_id"] == a["org_id"]
    resp = {"ask_id": "a1", "database_id": up["id"], "question": "q", "model": "m",
            "level": "trusted", "created_at": "2026-12-01T00:00:00"}
    s.save_ask(resp, a["id"])
    s.add_review_item("a1")
    saved = s.add_saved(a["id"], resp, "n")
    s.add_meaning(up["id"], "rev", "revenue")
    s.add_meaning("tiny", "kid", "a student")      # preloaded: provider knowledge
    s.log_run(kind="ask", user_id=a["id"], outcome="answered")

    with sqlite3.connect(s.path) as con:
        def org(sql):
            return con.execute(sql).fetchone()[0]
        assert org("SELECT org_id FROM asks") == a["org_id"]
        assert org("SELECT org_id FROM review_items") == a["org_id"]
        assert org(f"SELECT org_id FROM saved WHERE id = '{saved['id']}'") == a["org_id"]
        assert org(f"SELECT org_id FROM meanings WHERE database_id = '{up['id']}'") == a["org_id"]
        assert org("SELECT org_id FROM meanings WHERE database_id = 'tiny'") is None
        assert org("SELECT org_id FROM ask_log") == a["org_id"]


def test_accounts_from_before_orgs_each_get_their_own_org(tmp_path):
    p = tmp_path / "old.db"
    Store(p)  # current schema, then strip orgs to look like an old file
    con = sqlite3.connect(p)
    for uid in ("u_a", "u_b"):
        con.execute(
            "INSERT INTO users (id, name, email, password_hash, role, created_at)"
            " VALUES (?, ?, ?, 'h', 'analyst', '2026-01-01')", (uid, uid, f"{uid}@x"))
    con.execute("INSERT INTO databases (id, name, path, source, tables_count, created_at, user_id)"
                " VALUES ('up_a', 'S', '/s', 'upload', 1, '2026-01-01', 'u_a')")
    con.execute("INSERT INTO meanings (id, database_id, term, definition, created_at)"
                " VALUES ('m1', 'up_a', 't', 'd', '2026-01-01')")
    con.execute("UPDATE users SET org_id = NULL")
    con.execute("DROP TABLE schema_migrations")   # a file from before migrations existed
    con.commit()
    con.close()

    s = Store(p)
    a, b = s.get_user("u_a"), s.get_user("u_b")
    assert a["org_id"] and b["org_id"] and a["org_id"] != b["org_id"]
    assert s.get_database("up_a")["org_id"] == a["org_id"]
    assert s.knowledge("up_a")["meanings"][0]["org_id"] == a["org_id"]
    assert Store(p).get_user("u_a")["org_id"] == a["org_id"]   # backfill runs once


# -- the API ----------------------------------------------------------------------------

def test_another_org_cannot_reach_an_upload(env, uploads):
    client, _, _ = env
    up = upload(client)
    other = TestClient(client.app)
    login_as(other, signup(other, "eve@test.local", name="Eve"))

    assert up not in [d["id"] for d in other.get("/api/databases").json()]
    for path in (f"/api/databases/{up}/schema", f"/api/databases/{up}/profile",
                 f"/api/knowledge?database_id={up}"):
        assert other.get(path).status_code == 404, path
    assert other.post("/api/sql/run", json={"database_id": up, "sql": "SELECT 1"}).status_code == 404
    assert other.post("/api/knowledge/meanings", json={
        "database_id": up, "term": "x", "definition": "y"}).status_code == 404
    assert other.delete(f"/api/databases/{up}").status_code == 404
    assert client.get(f"/api/databases/{up}/schema").status_code == 200


def test_org_members_share_uploads_but_not_asks(env, uploads):
    client, w, state = env
    up = upload(client)
    w.replies = [block("SELECT 1"), block("SELECT 2")]
    a = ask(client, "anything?")
    member = member_of(client, state, "mo@test.local", me(client)["org_id"])

    dbs = {d["id"]: d for d in member.get("/api/databases").json()}
    assert up in dbs and dbs[up]["knowledge_editable"] is False
    assert member.get(f"/api/databases/{up}/schema").status_code == 200
    assert member.post("/api/knowledge/meanings", json={
        "database_id": up, "term": "x", "definition": "y"}).status_code == 403
    assert member.delete(f"/api/databases/{up}").status_code == 404

    assert member.get(f"/api/asks/{a['ask_id']}").status_code == 404
    assert member.get(f"/api/review/{a['review_id']}").status_code == 404
    assert member.get("/api/asks").json() == []


def test_an_org_owner_may_change_knowledge_of_a_members_upload(env, uploads):
    client, _, state = env
    member = member_of(client, state, "mo@test.local", me(client)["org_id"])
    up = upload(member)
    r = client.post("/api/knowledge/meanings", json={"database_id": up, "term": "x", "definition": "y"})
    assert r.status_code == 200, r.text


def test_one_orgs_cached_answer_is_never_served_to_another_org(env):
    client, w, state = env
    state.cache_enabled = True
    w.replies = [block("SELECT COUNT(*) FROM students")] * 8
    assert ask(client, "How many students?")["cache_hit"] is False
    assert ask(client, "How many students?")["cache_hit"] is True       # same org: cached

    other = TestClient(client.app)
    login_as(other, signup(other, "eve@test.local", name="Eve"))
    w.replies = [block("SELECT 99")] * 8
    b = ask(other, "How many students?")
    assert b["cache_hit"] is False and b["answer_text"] == "99"         # ran fresh for Eve's org
