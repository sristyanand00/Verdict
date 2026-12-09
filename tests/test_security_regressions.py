"""Regressions for the issues found in the enterprise-features security review."""

from __future__ import annotations

import json
import time

import pytest
from cryptography.fernet import Fernet
from pydantic import ValidationError
from verdict.agents.roster import RosterPolicy
from verdict.api.audit_log import safe_detail
from verdict.api.readiness import startup_problems
from verdict.connectors.registry import ConnectionSettingsError, validate_settings
from verdict.connectors.warehouse import BigQuerySettings
from verdict.redact import redact
from verdict.secretbox import SecretBox
from verdict.store.db import Store
from verdict.store.scope import Scope, use_scope
from verdict.verifier.safety import read_only_problem

from tests.test_agent_roster import ANALYST, CHALLENGER, VERIFIER, RoleWriters
from tests.test_api import as_admin, make_env

PG_SETTINGS = {"dsn": "postgresql://ro@localhost/customer"}


# -- connections belong to their org, the platform admin included ---------------------

def test_the_platform_admin_cannot_see_or_use_another_orgs_connection(tmp_path):
    client, _, state = make_env(tmp_path, Store(tmp_path / "a.db"))
    state.secretbox = SecretBox(Fernet.generate_key().decode())
    conn = client.post("/api/connections", json={"name": "c", "engine": "postgres", "settings": PG_SETTINGS}).json()
    admin = as_admin(client)
    assert conn["id"] not in {d["id"] for d in admin.get("/api/databases").json()}
    r = admin.post("/api/ask", json={"question": "q", "database_id": conn["id"], "model": "fixed"})
    assert r.status_code == 404
    assert admin.get(f"/api/databases/{conn['id']}/profile").status_code == 404


def test_a_connection_is_listed_as_available_through_its_cached_profile(tmp_path, monkeypatch):
    client, _, state = make_env(tmp_path, Store(tmp_path / "a.db"))
    state.secretbox = SecretBox(Fernet.generate_key().decode())
    conn = client.post("/api/connections", json={"name": "c", "engine": "postgres", "settings": PG_SETTINGS}).json()
    profile = {"tables": [{"name": "t", "row_count": None, "columns": [{"name": "a", "type": "int"}]}],
               "relationships": [], "error": None}
    monkeypatch.setattr(state, "connector_for", lambda *a: type("C", (), {"profile": lambda self: profile})())
    listed = next(d for d in client.get("/api/databases").json() if d["id"] == conn["id"])
    assert listed["available"] is True and listed["tables_count"] == 1


def test_ready_sees_connections_through_row_level_security(tmp_path, pg_store):
    client, _, state = make_env(tmp_path, pg_store)
    state.secretbox = SecretBox(Fernet.generate_key().decode())
    assert client.post("/api/connections", json={"name": "c", "engine": "postgres",
                                                  "settings": PG_SETTINGS}).status_code == 200
    state.secretbox = None
    r = client.get("/ready")
    assert r.status_code == 503 and r.json()["checks"]["secrets"] is False


# -- TLS for PostgreSQL connections ---------------------------------------------------

@pytest.mark.parametrize("dsn", [
    "hostaddr=10.0.0.5 dbname=db user=u",
    "host=localhost hostaddr=10.0.0.5 dbname=db user=u",
    "host=/tmp,db.example.com dbname=db user=u",
    "service=prod",
])
def test_remote_postgres_cannot_sneak_past_the_tls_rule(dsn):
    with pytest.raises(ConnectionSettingsError):
        validate_settings("postgres", {"dsn": dsn})


def test_local_and_tls_postgres_are_accepted():
    validate_settings("postgres", {"dsn": "host=/tmp dbname=db user=u"})
    validate_settings("postgres", {"dsn": "host=localhost,127.0.0.1 dbname=db user=u"})
    validate_settings("postgres", {"dsn": "host=db.example.com dbname=db user=u sslmode=verify-full"})


# -- credentials in errors and audit details ------------------------------------------

def test_private_keys_and_url_passwords_with_slashes_are_redacted():
    assert "pa/ss" not in redact("postgresql://app:pa/ss@db.internal:5432/x failed")
    pem = "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n-----END PRIVATE KEY-----"
    assert "MIIEvQ" not in redact(json.dumps({"private_key": pem}))


def test_audit_details_are_redacted_and_bounded_at_every_level():
    out = safe_detail({"reason": "dsn postgresql://u:secretpw@h/db", "accuracy": float("nan"),
                       "agents": [{"agent": "a", "model": "m", "sql": "SELECT 1", "ms": float("inf")},
                                  object(), "x" * 500]})
    assert "secretpw" not in out["reason"] and "accuracy" not in out
    assert out["agents"][0] == {"agent": "a", "model": "m"} and len(out["agents"]) == 2
    assert len(out["agents"][1]) == 200


def test_bigquery_identifiers_cannot_carry_sql():
    with pytest.raises(ValidationError):
        BigQuerySettings.model_validate({"project": "acme`; DROP", "dataset": "sales", "service_account_json": "{}"})
    with pytest.raises(ValidationError):
        BigQuerySettings.model_validate({"project": "acme-prod", "dataset": "s` UNION SELECT 1 --",
                                         "service_account_json": "{}"})


# -- the read-only filter on warehouse dialects ---------------------------------------

@pytest.mark.parametrize("dialect, sql", [
    ("snowflake", "SELECT SYSTEM$CANCEL_ALL_QUERIES(1)"),
    ("snowflake", "SELECT * FROM TABLE(RESULT_SCAN(LAST_QUERY_ID()))"),
    ("bigquery", "SELECT * FROM EXTERNAL_QUERY('conn', 'select 1')"),
    ("databricks", "SELECT secret('scope', 'key')"),
    ("databricks", "SELECT * FROM read_files('s3://bucket/x')"),
    ("postgres", "SELECT table_to_xml('t', true, true, '')"),
    ("postgres", "SELECT * FROM t FOR UPDATE"),
])
def test_exfiltration_and_state_changing_functions_are_refused(dialect, sql):
    assert read_only_problem(sql, read=dialect) is not None


# -- agents, cache, profiles ---------------------------------------------------------

def test_an_analyst_timeout_is_a_504_and_not_charged(tmp_path):
    client, _, state = make_env(tmp_path, Store(tmp_path / "a.db"))
    base = RoleWriters()

    def slow_factory(model):
        inner = base(model)

        class Slow:
            def write(self, prompt, n):
                if prompt.startswith("ROLE: primary_analyst"):
                    time.sleep(3)
                return inner.write(prompt, n)

        return Slow()

    state.writer_factory = slow_factory
    state.ask_timeout_s = 4.0                     # stage 1 (analyst) gets 55% of what is left: ~2.1 s
    before = client.get("/api/me").json()["credits"]["balance"]
    r = client.post("/api/ask", json={"question": "How many students?", "database_id": "tiny", "model": "fixed"})
    assert r.status_code == 504
    assert client.get("/api/me").json()["credits"]["balance"] == before


def test_the_cache_key_changes_when_the_agent_setup_changes(tmp_path):
    from verdict.api.routes.ask import roster_key_part

    client, _, state = make_env(tmp_path, Store(tmp_path / "a.db"))
    org = client.get("/api/me").json()["user"]["org_id"]
    with use_scope(Scope(org_id=org)):
        before = roster_key_part(state)
        state.agent_policy = RosterPolicy(independence="challenger")
        assert roster_key_part(state) != before


def test_approval_binds_to_the_evaluation_that_was_checked(tmp_path):
    store = Store(tmp_path / "a.db")
    p = store.create_profile("org_x", "u_1", {"agents": {}}, "sha")
    store.record_profile_evaluation(p["id"], "org_x", "ev_new", "sha", {})
    with pytest.raises(ValueError):
        store.approve_profile(p["id"], "org_x", "u_2", "ev_old")
    assert store.approve_profile(p["id"], "org_x", "u_2", "ev_new")["status"] == "approved"


def test_activation_rechecks_the_models_still_exist(tmp_path):
    from tests.test_profiles import CompetentAgents

    client, _, state = make_env(tmp_path, Store(tmp_path / "a.db"))
    state.models = [*state.models, ANALYST, CHALLENGER, VERIFIER]
    state.writer_factory = CompetentAgents()
    agents = {"analyst": "m_analyst", "challenger": "m_challenger", "verifier": "m_verifier"}
    p = client.post("/api/profiles", json={"config": {"agents": agents, "independence": "all"}}).json()
    client.post(f"/api/profiles/{p['id']}/evaluate")
    assert client.post(f"/api/profiles/{p['id']}/approve").status_code == 200
    state.models = [m for m in state.models if m.id != "m_verifier"]      # removed from the server
    r = client.post(f"/api/profiles/{p['id']}/activate")
    assert r.status_code == 409 and "m_verifier" in r.json()["detail"]


def test_a_training_authorization_needs_a_real_date(tmp_path):
    client, _, state = make_env(tmp_path, Store(tmp_path / "a.db"))
    state.models = [*state.models, ANALYST]
    me = client.get("/api/me").json()["user"]["id"]
    adapter = {"model_id": "m_analyst", "base_model": "b", "training_run": "r", "dataset_sha256": "a" * 64,
               "training_authorization": {"authorized_by": me, "authorized_at": "sometime soon", "scope": "all data"}}
    r = client.post("/api/profiles", json={"config": {"agents": {"analyst": "m_analyst"}, "independence": "off",
                                                      "adapter": adapter}})
    assert r.status_code == 422


def test_startup_catches_a_shared_analyst_and_challenger_with_the_verifier_unset(tmp_path):
    _, _, state = make_env(tmp_path, Store(tmp_path / "a.db"))
    state.models = [*state.models, ANALYST]
    state.agent_models = {"analyst": "m_analyst", "challenger": "m_analyst"}
    state.agent_policy = RosterPolicy(independence="challenger")
    assert any("same model" in p for p in startup_problems(state))
