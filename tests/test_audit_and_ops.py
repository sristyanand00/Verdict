"""The audit log (content limits, isolation, append-only, retention), readiness, startup checks."""

from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient
from verdict.agents.roster import RosterPolicy
from verdict.api.audit_log import audit, safe_detail
from verdict.api.observability import METRICS
from verdict.api.readiness import purge_audit_events, startup_problems
from verdict.store.db import Store
from verdict.store.scope import SYSTEM, Scope, use_scope

from tests.test_agent_roster import ANALYST, CHALLENGER, CLOUD, VERIFIER
from tests.test_api import login_as, make_env, signup


def _actions(client) -> list[str]:
    return [e["action"] for e in client.get("/api/audit").json()["events"]]


# -- what is recorded, and what never is ----------------------------------------------

def test_governance_actions_are_audited_without_secrets(env):
    client, _, _ = env
    member = client.post("/api/org/members", json={"name": "Bo", "email": "bo@test.local",
                                                   "password": "password-123", "role": "viewer"}).json()
    client.put(f"/api/org/members/{member['id']}", json={"role": "approver"})
    key = client.post("/api/org/api-keys", json={"name": "ci", "role": "analyst"}).json()
    client.delete(f"/api/org/api-keys/{key['id']}")
    client.put("/api/databases/tiny/policy", json={"tables": {"students": {"restricted_columns": {"name": ["owner"]}}}})
    events = client.get("/api/audit").json()["events"]
    assert {"member.add", "member.change", "apikey.create", "apikey.revoke", "policy.update"} <= {
        e["action"] for e in events}
    text = str(events)
    assert key["key"] not in text and "password-123" not in text
    assert all(e["request_id"] for e in events)
    assert client.get("/api/audit?action=apikey.").json()["events"][0]["action"].startswith("apikey.")
    assert client.get("/api/audit?action=x%25").status_code == 422


def test_details_keep_ids_and_counts_and_drop_content():
    out = safe_detail({"decision": "ALLOW", "rows": 3, "sql": "SELECT secret FROM t", "question": "who?",
                       "password": "pw", "agents": [{"agent": "a", "ok": True, "nested": {"x": 1}}]})
    assert out == {"decision": "ALLOW", "rows": 3, "agents": [{"agent": "a", "ok": True}]}


def test_an_org_sees_only_its_own_audit_events_and_analysts_none(env):
    client, _, _ = env
    client.post("/api/org/api-keys", json={"name": "ci", "role": "analyst"})
    eve = TestClient(client.app)
    login_as(eve, signup(eve, "eve@test.local", name="Eve"))
    assert eve.get("/api/audit").json()["events"] == []
    client.post("/api/org/members", json={"name": "Al", "email": "al@test.local",
                                          "password": "password-123", "role": "analyst"})
    al = TestClient(client.app)
    login_as(al, al.post("/api/auth/login", json={"email": "al@test.local", "password": "password-123"}).json()["token"])
    assert al.get("/api/audit").status_code == 403


def test_an_audit_outage_does_not_fail_the_action(env, monkeypatch):
    client, _, state = env

    def broken(*_a, **_k):
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(state.store, "add_audit_event", broken)
    before = METRICS.value("verdict_audit_write_failures_total", ())
    r = client.post("/api/org/api-keys", json={"name": "ci", "role": "analyst"})
    assert r.status_code == 200
    assert METRICS.value("verdict_audit_write_failures_total", ()) == before + 1


def test_sqlite_audit_events_cannot_be_changed(tmp_path):
    store = Store(tmp_path / "a.db")
    audit(store, None, "test.event", "t", {"count": 1}, org_id="org_x")
    with sqlite3.connect(tmp_path / "a.db") as con, pytest.raises(sqlite3.IntegrityError):
        con.execute("UPDATE audit_events SET action = 'forged'")


def test_retention_removes_only_old_events(tmp_path):
    store = Store(tmp_path / "a.db")
    audit(store, None, "test.new", None, {}, org_id="org_x")
    with sqlite3.connect(tmp_path / "a.db") as con:
        con.execute("INSERT INTO audit_events (id, org_id, action, detail, at) VALUES ('old', 'org_x', 'test.old',"
                    " '{}', '2020-01-01T00:00:00+00:00')")
    assert purge_audit_events(store, days=30) == 1
    assert [e["action"] for e in store.list_audit_events("org_x")] == ["test.new"]
    assert purge_audit_events(store, days=0) == 0                 # 0 keeps everything


# -- PostgreSQL: append-only and row-level security at the database -------------------

def test_postgres_audit_events_are_append_only_and_tenant_scoped(pg_store):
    psycopg = pytest.importorskip("psycopg")
    with use_scope(SYSTEM):
        audit(pg_store, None, "test.a", None, {"count": 1}, org_id="org_a")
        audit(pg_store, None, "test.b", None, {"count": 2}, org_id="org_b")
    with use_scope(Scope(org_id="org_a")):
        assert [e["action"] for e in pg_store.list_audit_events(None)] == ["test.a"]   # RLS, not the WHERE
    with use_scope(SYSTEM), pytest.raises(psycopg.errors.RaiseException), pg_store._write() as con:
        con.execute("UPDATE audit_events SET action = 'forged'")
    with use_scope(SYSTEM), pytest.raises(psycopg.errors.RaiseException), pg_store._write() as con:
        con.execute("DELETE FROM audit_events")
    with use_scope(SYSTEM):
        with pg_store._write() as con:
            con.execute("SELECT set_config('app.audit_purge', 'on', true)")
            con.execute("INSERT INTO audit_events (id, org_id, action, detail, at) VALUES"
                        " ('old', 'org_a', 'test.old', '{}', '2020-01-01T00:00:00+00:00')")
        assert purge_audit_events(pg_store, days=30) == 1
        assert sorted(e["action"] for e in pg_store.list_audit_events(None)) == ["test.a", "test.b"]


# -- readiness ------------------------------------------------------------------------

def test_ready_reports_each_dependency(env, monkeypatch):
    client, _, state = env
    r = client.get("/ready")
    assert r.status_code == 200 and r.json() == {"ready": True, "checks": {
        "database": True, "migrations": True, "models": True, "secrets": True}}
    monkeypatch.setattr(state.store, "pending_migrations", lambda: ["0003"])
    r = client.get("/ready")
    assert r.status_code == 503 and r.json()["checks"]["migrations"] is False


def test_not_ready_when_stored_connections_cannot_be_decrypted(env, monkeypatch):
    client, _, state = env
    monkeypatch.setattr(state.store, "all_connections", lambda: [{"id": "conn_1"}])
    state.secretbox = None
    r = client.get("/ready")
    assert r.status_code == 503 and r.json()["checks"]["secrets"] is False


# -- startup configuration checks ---------------------------------------------------

def _state(tmp_path):
    _, _, state = make_env(tmp_path, Store(tmp_path / "s.db"))
    state.models = [*state.models, ANALYST, CHALLENGER, VERIFIER, CLOUD]
    return state


def test_startup_refuses_unknown_agent_models(tmp_path):
    state = _state(tmp_path)
    state.agent_models = {"verifier": "nope"}
    assert any("nope" in p for p in startup_problems(state))


def test_startup_refuses_a_roster_that_breaks_its_own_policy(tmp_path):
    state = _state(tmp_path)
    state.agent_models = {"analyst": "m_analyst", "challenger": "m_analyst", "verifier": "m_verifier"}
    state.agent_policy = RosterPolicy(independence="challenger")
    assert any("REVIEW" in p for p in startup_problems(state))
    state.agent_models = {"analyst": "m_analyst", "challenger": "m_challenger", "verifier": "m_cloud"}
    state.agent_policy = RosterPolicy(rows_to_private_only=True)
    assert any("private" in p for p in startup_problems(state))
    state.agent_policy = RosterPolicy(independence="all")
    state.agent_models = {"analyst": "m_analyst", "challenger": "m_challenger", "verifier": "m_verifier"}
    assert startup_problems(state) == []


def test_a_server_configured_from_the_environment_will_not_start_misconfigured(tmp_path, monkeypatch):
    from verdict.api.main import create_app

    monkeypatch.setenv("VERDICT_APP_DB", str(tmp_path / "env.db"))
    monkeypatch.setenv("VERDICT_AGENT_VERIFIER_MODEL", "no-such-model")
    with pytest.raises(RuntimeError, match="no-such-model"):
        create_app(frontend_dist=None)
    monkeypatch.setenv("VERDICT_AGENT_INDEPENDENCE", "sometimes")
    with pytest.raises(ValueError, match="VERDICT_AGENT_INDEPENDENCE"):
        create_app(frontend_dist=None)
