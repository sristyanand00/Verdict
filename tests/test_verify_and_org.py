"""/v1/verify, roles, members, API keys, data policies, health and evaluations."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from verdict.store.scope import SYSTEM, use_scope

from tests.test_api import as_admin, ask, block, login_as, signup
from tests.test_contracts import AVG_SCORE
from tests.test_tenancy import me, member_of
from tests.test_upload_limits import upload

GOOD = ("SELECT AVG(marks.score) FROM marks JOIN students ON students.id = marks.student_id "
        "WHERE marks.subject = 'DBMS' AND students.year = 2")


def verify(client, sql=GOOD, **kw):
    body = {"question": "Average DBMS mark of second-year students?", "database_id": "tiny",
            "candidate": {"type": "sql", "content": sql, "metric_ids": kw.pop("metric_ids", [])}, **kw}
    return client.post("/v1/verify", json=body)


def key_client(client, role="analyst") -> tuple[TestClient, dict]:
    made = client.post("/api/org/api-keys", json={"name": "bot", "role": role}).json()
    c = TestClient(client.app)
    c.headers["Authorization"] = f"Bearer {made['key']}"
    return c, made


# -- /v1/verify ------------------------------------------------------------------------------

def test_verify_needs_credentials_and_takes_no_org_from_the_body(env):
    client, _, _ = env
    anon = TestClient(client.app)
    assert verify(anon, mode="deterministic").status_code == 401
    r = client.post("/v1/verify", json={"question": "q", "database_id": "tiny", "org_id": "org_other",
                                        "candidate": {"type": "sql", "content": "SELECT 1"}})
    assert r.status_code == 422                                    # unknown field: refused, never used
    wrong = client.post("/v1/verify", json={"question": "q", "database_id": "tiny",
                                            "candidate": {"type": "python", "content": "print(1)"}})
    assert wrong.status_code == 422


def test_verify_returns_a_decision_and_a_receipt_but_no_rows(env):
    client, _, _ = env
    r = verify(client, mode="deterministic")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["decision"] == "ALLOW" and body["requires_human_review"] is False
    assert body["verification_id"].startswith("ver_") and body["receipt_id"].startswith("rcpt_")
    assert "rows" not in body and "execution" not in body
    receipt = client.get(f"/api/receipts/{body['receipt_id']}").json()
    assert receipt["payload"]["verification_id"] == body["verification_id"]
    assert receipt["payload"]["mode"] == "deterministic"


def test_verify_full_mode_runs_the_challenger_and_the_verifier(env):
    client, _, _ = env
    body = verify(client).json()                                    # mode "full" by default
    names = {c["name"] for c in body["checks"]}
    assert {"challenger_view", "challenger_review", "verifier_supported"} <= names


@pytest.mark.parametrize("sql, decision", [
    ("DELETE FROM marks", "BLOCK"),
    ("SELECT * FROM marks m, students s", "BLOCK"),
    ("SELECT AVG(score) FROM marks", "ALLOW"),                     # no contract claimed
])
def test_verify_decisions(env, sql, decision):
    client, _, _ = env
    assert verify(client, sql, mode="deterministic").json()["decision"] == decision


def test_verify_checks_claimed_metrics_against_approved_contracts(env):
    client, _, _ = env
    admin = as_admin(client)
    # contracts belong to the org; Ana is a sole owner, so she may approve her own
    c = client.post("/api/contracts", json={"database_id": "tiny", "contract": AVG_SCORE}).json()
    client.post(f"/api/contracts/{c['id']}/approve")
    ok = verify(client, metric_ids=["avg_dbms_score"], mode="deterministic").json()
    assert ok["decision"] == "ALLOW", ok["reasons"]
    bad = verify(client, "SELECT AVG(marks.score) FROM marks WHERE marks.subject = 'DBMS'",
                 metric_ids=["avg_dbms_score"], mode="deterministic").json()
    assert bad["decision"] == "REVIEW" and any("students.year = 2" in r for r in bad["reasons"])
    assert admin.get("/api/contracts", params={"database_id": "tiny"}).json() == []   # another org


def test_verify_cannot_reach_another_orgs_upload(env, uploads):
    client, _, _ = env
    up = upload(client)
    other = TestClient(client.app)
    login_as(other, signup(other, "eve@test.local", name="Eve"))
    r = other.post("/v1/verify", json={"question": "q", "database_id": up, "mode": "deterministic",
                                       "candidate": {"type": "sql", "content": "SELECT 1"}})
    assert r.status_code == 404


# -- roles -------------------------------------------------------------------------------------

def test_viewers_read_but_cannot_ask_verify_or_draft(env):
    client, _, state = env
    viewer = member_of(client, state, "vi@test.local", me(client)["org_id"], org_role="viewer")
    assert viewer.post("/api/ask", json={"question": "q", "database_id": "tiny"}).status_code == 403
    assert verify(viewer, mode="deterministic").status_code == 403
    assert viewer.post("/api/contracts", json={"database_id": "tiny", "contract": AVG_SCORE}).status_code == 403
    assert viewer.get("/api/contracts", params={"database_id": "tiny"}).status_code == 200
    assert viewer.get("/api/org").json()["permissions"] == ["read"]


def test_an_approver_approves_but_cannot_manage_the_org(env):
    client, _, state = env
    org = me(client)["org_id"]
    analyst = member_of(client, state, "an@test.local", org)
    approver = member_of(client, state, "ap@test.local", org, org_role="approver")
    draft = analyst.post("/api/contracts", json={"database_id": "tiny", "contract": AVG_SCORE}).json()
    assert analyst.post(f"/api/contracts/{draft['id']}/approve").status_code == 403
    assert approver.post(f"/api/contracts/{draft['id']}/approve").json()["status"] == "approved"
    for path in ("/api/org/members", "/api/org/api-keys", "/api/databases/tiny/policy"):
        assert approver.get(path).status_code == 403, path


def test_an_approver_cannot_approve_their_own_review_when_another_approver_exists(env):
    client, w, state = env
    state.price_ask = 0                     # members added here start without credits
    org = me(client)["org_id"]
    approver = member_of(client, state, "ap@test.local", org, org_role="approver")
    w.replies = [block("SELECT COUNT(*) FROM students"), block("SELECT COUNT(*) FROM marks")]
    a = ask(approver, "How many?")
    assert approver.post(f"/api/receipts/{a['receipt_id']}/resolve", json={"approve": True}).status_code == 403
    assert client.post(f"/api/receipts/{a['receipt_id']}/resolve", json={"approve": True}).status_code == 200


# -- members -----------------------------------------------------------------------------------

def test_owners_manage_members_but_never_their_own_role(env):
    client, _, _ = env
    new = client.post("/api/org/members", json={"name": "Bo", "email": "bo@test.local",
                                                "password": "password-123", "role": "viewer"}).json()
    assert new["org_role"] == "viewer"
    assert {m["email"] for m in client.get("/api/org/members").json()} == {"ana@test.local", "bo@test.local"}
    assert client.put(f"/api/org/members/{new['id']}", json={"role": "approver"}).json()["org_role"] == "approver"
    assert client.put(f"/api/org/members/{me(client)['id']}", json={"role": "viewer"}).status_code == 403
    assert client.put(f"/api/org/members/{new['id']}", json={"role": "god"}).status_code == 422
    assert client.post("/api/org/members", json={"name": "X", "email": "bo@test.local",
                                                 "password": "password-123"}).status_code == 409

    bo = TestClient(client.app)
    login_as(bo, bo.post("/api/auth/login", json={"email": "bo@test.local", "password": "password-123"}).json()["token"])
    assert bo.put(f"/api/org/members/{new['id']}", json={"role": "owner"}).status_code == 403   # no self-promotion
    assert client.put(f"/api/org/members/{new['id']}", json={"active": False}).json()["active"] is False
    other = TestClient(client.app)
    login_as(other, signup(other, "eve@test.local", name="Eve"))
    assert other.put(f"/api/org/members/{new['id']}", json={"role": "owner"}).status_code == 404     # another org


def test_the_last_owner_cannot_be_demoted(env):
    client, _, state = env
    org = me(client)["org_id"]
    co = member_of(client, state, "co@test.local", org, org_role="owner")
    assert co.put(f"/api/org/members/{me(client)['id']}", json={"role": "analyst"}).status_code == 200
    assert client.put(f"/api/org/members/{me(co)['id']}", json={"role": "analyst"}).status_code == 403
    with use_scope(SYSTEM), pytest.raises(ValueError):    # direct store access (RLS on PostgreSQL)
        state.store.set_org_role(me(co)["id"], org, "analyst")


# -- API keys ----------------------------------------------------------------------------------

def test_api_keys_verify_as_the_org_and_can_be_revoked(env):
    client, _, _ = env
    bot, made = key_client(client)
    assert made["key"].startswith("vk_") and "key" not in client.get("/api/org/api-keys").json()[0]
    r = verify(bot, mode="deterministic")
    assert r.status_code == 200 and r.json()["decision"] == "ALLOW"
    receipt = client.get(f"/api/receipts/{r.json()['receipt_id']}").json()     # the owner sees the key's receipt
    assert receipt["user_id"] == made["user_id"]
    assert bot.get("/api/org/members").status_code == 403                     # a key is never an owner
    assert all(m["email"] != f"{made['id']}@api-key.invalid" for m in client.get("/api/org/members").json())
    client.delete(f"/api/org/api-keys/{made['id']}")
    assert verify(bot, mode="deterministic").status_code == 401
    assert client.post("/api/org/api-keys", json={"name": "x", "role": "owner"}).status_code == 422
    assert bot.post("/api/auth/login", json={"email": f"{made['id']}@api-key.invalid", "password": "!"}) \
        .status_code == 401


def test_a_viewer_key_cannot_verify(env):
    client, _, _ = env
    bot, _ = key_client(client, role="viewer")
    assert verify(bot, mode="deterministic").status_code == 403


# -- data policies -----------------------------------------------------------------------------

def test_a_policy_restricts_what_answers_may_read(env):
    client, _, state = env
    org = me(client)["org_id"]
    analyst = member_of(client, state, "an@test.local", org)
    policy = {"tables": {"students": {"restricted_columns": {"name": ["owner", "approver"]}}},
              "approved_joins": ["marks.student_id = students.id"], "max_rows": 100}
    assert analyst.put("/api/databases/tiny/policy", json=policy).status_code == 403
    r = client.put("/api/databases/tiny/policy", json=policy)
    assert r.status_code == 200 and r.json()["custom"] is True
    assert client.get("/api/databases/tiny/policy").json()["policy"]["max_rows"] == 100
    assert "name" not in analyst.get("/api/databases/tiny/access").json()["tables"]["students"]
    names = "SELECT name FROM students"
    assert verify(analyst, names, mode="deterministic").json()["decision"] == "BLOCK"
    assert verify(client, names, mode="deterministic").json()["decision"] == "ALLOW"   # the owner may


@pytest.mark.parametrize("policy, problem", [
    ({"tables": {"nope": {}}}, "unknown table: nope"),
    ({"tables": {"students": {"restricted_columns": {"ssn": []}}}}, "unknown column: students.ssn"),
    ({"tables": {"students": {"roles": ["finance"]}}}, "unknown role"),
    ({"approved_joins": ["marks.x = students.id"]}, "unknown column in join"),
    ({"max_rows": 0}, "max_rows"),
])
def test_invalid_policies_are_refused(env, policy, problem):
    client, _, _ = env
    r = client.put("/api/databases/tiny/policy", json=policy)
    assert r.status_code == 422 and any(problem in p for p in r.json()["detail"]["problems"]), r.json()


# -- health and evaluations ----------------------------------------------------------------------

def test_health_needs_no_login(env):
    client, _, _ = env
    anon = TestClient(client.app)
    r = anon.get("/health")
    assert r.status_code == 200 and r.json() == {"status": "ok", "database": "ok", "trust_rules": "trust-v1"}
    assert anon.get("/api/health").json()["trust_rules"] == "trust-v1"


def test_evaluations_run_and_are_kept_per_org(env):
    client, _, state = env
    viewer = member_of(client, state, "vi@test.local", me(client)["org_id"], org_role="viewer")
    assert viewer.post("/api/evaluations/run", json={}).status_code == 403
    run = client.post("/api/evaluations/run", json={"agents": "scripted"}).json()
    s = run["summary"]
    assert s["cases"] >= 30 and s["accuracy"] == 1.0 and s["false_allow_rate"] == 0.0
    assert s["security_violations"] == 0 and s["agents"] == "scripted"
    assert viewer.get("/api/evaluations").json()[0]["id"] == run["id"]          # read by the org
    assert len(client.get(f"/api/evaluations/{run['id']}").json()["cases"]) == s["cases"]
    other = TestClient(client.app)
    login_as(other, signup(other, "eve@test.local", name="Eve"))
    assert other.get(f"/api/evaluations/{run['id']}").status_code == 404
    assert client.get("/api/evaluations/suites").json()[0]["cases"] == s["cases"]


# -- regressions from the second-opinion review -------------------------------------------------

NAME_RESTRICTED = {"tables": {"students": {"restricted_columns": {"name": ["owner", "approver"]}}},
                   "approved_joins": ["marks.student_id = students.id"]}


def _restricted_org(client, state):
    client.put("/api/databases/tiny/policy", json=NAME_RESTRICTED)
    state.price_ask = 0
    return member_of(client, state, "an@test.local", me(client)["org_id"])


def test_sql_console_schema_and_profile_follow_the_data_policy(env):
    client, _, state = env
    analyst = _restricted_org(client, state)
    r = analyst.post("/api/sql/run", json={"database_id": "tiny", "sql": "SELECT name FROM students"}).json()
    assert r["status"] == "blocked" and r["rows"] == []
    assert client.post("/api/sql/run", json={"database_id": "tiny", "sql": "SELECT name FROM students"}) \
        .json()["status"] == "ok"
    cols = {t["name"]: [c["name"] for c in t["columns"]] for t in analyst.get("/api/databases/tiny/schema").json()["tables"]}
    assert "name" not in cols["students"] and "id" in cols["students"]
    prof = analyst.get("/api/databases/tiny/profile").json()
    students = next(t for t in prof["tables"] if t["name"] == "students")
    assert "name" not in [c["name"] for c in students["columns"]]


def test_a_review_fix_cannot_read_what_the_policy_hides(env):
    client, w, state = env
    analyst = _restricted_org(client, state)
    w.replies = [block("SELECT COUNT(*) FROM students"), block("SELECT COUNT(*) FROM marks")]
    rid = ask(analyst, "How many?")["review_id"]
    r = analyst.post(f"/api/review/{rid}/resolve", json={"action": "fix", "sql": "SELECT name FROM students"})
    assert r.status_code == 400 and r.json()["detail"]["result"]["status"] == "blocked"


def test_an_owners_cached_answer_is_not_served_to_an_analyst(env):
    client, w, state = env
    state.cache_enabled = True
    analyst = _restricted_org(client, state)
    w.replies = [block("SELECT COUNT(*) FROM students")]
    assert ask(client, "How many students?")["cache_hit"] is False
    assert ask(client, "How many students?")["cache_hit"] is True
    assert ask(analyst, "How many students?")["cache_hit"] is False            # another role
    before = state.store.knowledge_version("tiny")
    client.put("/api/databases/tiny/policy", json={**NAME_RESTRICTED, "max_rows": 50})
    assert state.store.knowledge_version("tiny") == before + 1                # the policy changed
    assert ask(client, "How many students?")["cache_hit"] is False


def test_api_keys_never_approve(env):
    from verdict.rbac import APPROVE_CONTRACT, RESOLVE_REVIEW, can

    client, _, _ = env
    assert client.post("/api/org/api-keys", json={"name": "x", "role": "approver"}).status_code == 422
    service = {"role": "analyst", "org_role": "approver", "service": True}
    assert not can(service, APPROVE_CONTRACT) and not can(service, RESOLVE_REVIEW)


def test_policy_names_are_case_blind_and_unique(env):
    client, _, _ = env
    r = client.put("/api/databases/tiny/policy", json={"tables": {"Students": {"roles": ["owner"]}, "students": {}}})
    assert r.status_code == 422


def test_verify_details_leave_out_row_values(env):
    client, _, _ = env
    bad = {**AVG_SCORE, "invariants": [{"kind": "range", "max": 10}]}
    c = client.post("/api/contracts", json={"database_id": "tiny", "contract": bad}).json()
    client.post(f"/api/contracts/{c['id']}/approve")
    body = verify(client, metric_ids=["avg_dbms_score"], mode="deterministic").json()
    inv = next(x for x in body["checks"] if x["category"] == "invariant")
    assert inv["status"] == "failed" and "82.5" not in inv["detail"] and body["decision"] == "REVIEW"
    receipt = client.get(f"/api/receipts/{body['receipt_id']}").json()
    assert any("82.5" in x["detail"] for x in receipt["payload"]["checks"])      # the receipt keeps it


def test_the_last_active_owner_cannot_be_turned_off(env):
    client, _, state = env
    org = me(client)["org_id"]
    co = member_of(client, state, "co@test.local", org, org_role="owner")
    assert co.put(f"/api/org/members/{me(client)['id']}", json={"active": False}).status_code == 200
    with use_scope(SYSTEM), pytest.raises(ValueError):    # direct store access (RLS on PostgreSQL)
        state.store.deactivate_member(me(co)["id"], org)


def test_the_arena_does_not_mix_orgs(env, uploads):
    client, _, _ = env
    up = upload(client)
    r = as_admin(client).post("/api/arena/run", json={"question": "x", "database_id": up, "models": ["fixed"]})
    assert r.status_code == 404
