"""Tenant intelligence profiles: validation, evaluation gate, four eyes, activation, rollback, audit."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from verdict.eval.benchmark import CASES
from verdict.store.db import Store

from tests.test_agent_roster import ANALYST, CHALLENGER, CLOUD, VERIFIER, RoleWriters
from tests.test_api import as_admin, block, login_as, make_env, signup

_BY_QUESTION = sorted(CASES, key=lambda c: -len(c.question))


class CompetentAgents(RoleWriters):
    """Stand-in models for the benchmark: the challenger names the other reading on the
    benchmark's ambiguous questions (as a competent model should); otherwise they agree."""

    def __call__(self, model):
        outer = self
        base = super().__call__(model)

        class W:
            def write(self, prompt, n):
                case = next((c for c in _BY_QUESTION if c.question in prompt), None)
                role = prompt.split("\n", 1)[0].removeprefix("ROLE: ")
                outer.prompts.setdefault(model.id, []).append(prompt)
                if case is None:
                    return base.write(prompt, n)
                if role == "independent_challenger":
                    return [json.dumps({"interpretation": case.question, "metric_ids": list(case.metrics),
                                        "alternative_interpretations": [case.alternative] if case.alternative else [],
                                        "expected_filters": [], "risks": []})] * n
                if role == "independent_challenger_review":
                    findings = [{"kind": "ambiguity", "severity": "critical", "detail": case.alternative}] \
                        if case.alternative else []
                    return [json.dumps({"same_question": not case.alternative, "findings": findings,
                                        "summary": "Compared."})] * n
                return [json.dumps({"supported": True, "answer_summary": "The result answers the question.",
                                    "issues": [], "needs_human_review": False})] * n

        return W()


AGENTS = {"analyst": "m_analyst", "challenger": "m_challenger", "verifier": "m_verifier"}


@pytest.fixture
def penv(tmp_path):
    client, _, state = make_env(tmp_path, Store(tmp_path / "app.db"))
    state.models = [*state.models, ANALYST, CHALLENGER, VERIFIER, CLOUD]
    state.writer_factory = CompetentAgents()
    return client, state


def _create(client, agents=AGENTS, **cfg) -> dict:
    r = client.post("/api/profiles", json={"config": {"agents": agents, "independence": "all", **cfg}})
    assert r.status_code == 200, r.text
    return r.json()


def _ready(client, agents=AGENTS) -> dict:
    p = _create(client, agents)
    assert client.post(f"/api/profiles/{p['id']}/evaluate").status_code == 200
    r = client.post(f"/api/profiles/{p['id']}/approve")
    assert r.status_code == 200, r.text
    return r.json()


def _second_approver(client) -> TestClient:
    new = client.post("/api/org/members", json={"name": "Bo", "email": "bo@test.local",
                                                "password": "password-123", "role": "approver"})
    assert new.status_code == 200, new.text
    bo = TestClient(client.app)
    r = bo.post("/api/auth/login", json={"email": "bo@test.local", "password": "password-123"})
    login_as(bo, r.json()["token"])
    return bo


# -- validation ----------------------------------------------------------------------

@pytest.mark.parametrize("config, why", [
    ({"agents": {"analyst": "nope"}}, "not configured"),
    ({"agents": {"analyst": "m_analyst", "challenger": "m_analyst"}, "independence": "challenger"}, "different"),
    ({"agents": {"verifier": "m_cloud"}, "independence": "off", "rows_to_private_models_only": True}, "private"),
    ({"agents": AGENTS, "allowed_vendors": ["vendor-a"]}, "allowed_vendors"),
    ({"agents": AGENTS, "surprise": 1}, "invalid profile"),
])
def test_bad_profiles_are_refused(penv, config, why):
    client, _ = penv
    r = client.post("/api/profiles", json={"config": config})
    assert r.status_code == 422 and why in r.json()["detail"]


def test_an_adapter_needs_an_owners_training_authorization(penv):
    client, _ = penv
    adapter = {"model_id": "m_analyst", "base_model": "qwen2.5-coder-1.5b", "training_run": "run-7",
               "dataset_sha256": "a" * 64,
               "training_authorization": {"authorized_by": "u_someone_else", "authorized_at": "2026-12-01T10:00:00",
                                          "scope": "approved examples of the finance database"}}
    r = client.post("/api/profiles", json={"config": {"agents": AGENTS, "independence": "all", "adapter": adapter}})
    assert r.status_code == 422 and "owner" in r.json()["detail"]
    me = client.get("/api/me").json()["user"]["id"]
    adapter["training_authorization"]["authorized_by"] = me
    ok = client.post("/api/profiles", json={"config": {"agents": AGENTS, "independence": "all", "adapter": adapter}})
    assert ok.status_code == 200 and ok.json()["config"]["adapter"]["training_authorization"]["authorized_by"] == me


# -- the gate ------------------------------------------------------------------------

def test_no_approval_without_an_evaluation_of_this_configuration(penv):
    client, _ = penv
    p = _create(client)
    r = client.post(f"/api/profiles/{p['id']}/approve")
    assert r.status_code == 409 and "no evaluation" in r.json()["detail"]


def test_a_profile_whose_challenger_misses_ambiguity_fails_the_gate(penv):
    client, state = penv
    state.writer_factory = RoleWriters()            # agents that always agree with the candidate
    p = _create(client)
    ev = client.post(f"/api/profiles/{p['id']}/evaluate").json()
    assert ev["evaluation_summary"]["false_allow_rate"] > 0
    assert ev["evaluation_summary"]["roster"]["roles"]["challenger"]["model"] == "m_challenger"
    r = client.post(f"/api/profiles/{p['id']}/approve")
    assert r.status_code == 409 and "false ALLOW" in r.json()["detail"]


def test_a_changed_prompt_invalidates_the_evaluation(penv, monkeypatch):
    client, _ = penv
    p = _create(client)
    client.post(f"/api/profiles/{p['id']}/evaluate")
    import verdict.intelligence.profiles as profiles
    monkeypatch.setattr(profiles, "prompt_versions", lambda: {"primary_analyst": "analyst-v2"})
    r = client.post(f"/api/profiles/{p['id']}/approve")
    assert r.status_code == 409 and "prompts changed" in r.json()["detail"]


def test_four_eyes_when_the_org_has_two_approvers(penv):
    client, _ = penv
    bo = _second_approver(client)
    p = _create(client)
    client.post(f"/api/profiles/{p['id']}/evaluate")
    assert client.post(f"/api/profiles/{p['id']}/approve").status_code == 403
    assert bo.post(f"/api/profiles/{p['id']}/approve").json()["status"] == "approved"
    assert bo.post(f"/api/profiles/{p['id']}/activate").status_code == 403      # approvers cannot activate


# -- activation, use, rollback -------------------------------------------------------

def test_the_active_profile_decides_which_models_answer(penv):
    client, state = penv
    p = _ready(client)
    assert client.post(f"/api/profiles/{p['id']}/activate").json()["status"] == "active"
    state.writer_factory.prompts.clear()
    state.writer_factory.replies = [block("SELECT COUNT(*) FROM students")]
    r = client.post("/api/ask", json={"question": "How many students?", "database_id": "tiny", "model": "fixed"})
    assert r.status_code == 200, r.text
    assert set(state.writer_factory.prompts) == {"m_analyst", "m_challenger", "m_verifier"}
    receipt = client.get(f"/api/receipts/{r.json()['receipt_id']}").json()
    assert receipt["payload"]["agent_roster"]["source"] == "profile v1"
    assert next(c for c in r.json()["checks"] if c["key"] == "agent_independence")["status"] == "pass"


def test_rollback_reactivates_the_previous_approved_version_and_is_audited(penv):
    client, _ = penv
    v1 = _ready(client)
    client.post(f"/api/profiles/{v1['id']}/activate")
    v2 = _ready(client, {"analyst": "m_challenger", "challenger": "m_analyst", "verifier": "m_verifier"})
    client.post(f"/api/profiles/{v2['id']}/activate")
    statuses = {p["version"]: p["status"] for p in client.get("/api/profiles").json()["profiles"]}
    assert statuses == {1: "approved", 2: "active"}
    r = client.post("/api/profiles/rollback")
    assert r.status_code == 200 and r.json()["version"] == 1 and r.json()["status"] == "active"
    actions = [e["action"] for e in client.get("/api/audit").json()["events"]]
    assert {"profile.create", "profile.evaluate", "profile.approve", "profile.activate",
            "profile.rollback"} <= set(actions)


def test_another_org_cannot_see_or_touch_a_profile(penv):
    client, _ = penv
    p = _create(client)
    eve = TestClient(client.app)
    login_as(eve, signup(eve, "eve@test.local", name="Eve"))
    assert eve.get("/api/profiles").json()["profiles"] == []
    for action in ("evaluate", "approve", "activate"):
        assert eve.post(f"/api/profiles/{p['id']}/{action}").status_code == 404


def test_analysts_cannot_draft_profiles(penv):
    client, _ = penv
    new = client.post("/api/org/members", json={"name": "Al", "email": "al@test.local",
                                                "password": "password-123", "role": "analyst"})
    assert new.status_code == 200
    al = TestClient(client.app)
    login_as(al, al.post("/api/auth/login", json={"email": "al@test.local", "password": "password-123"}).json()["token"])
    assert al.post("/api/profiles", json={"config": {"agents": AGENTS}}).status_code == 403


def test_the_profile_controls_retrieval_of_approved_knowledge(penv):
    client, state = penv
    saved = as_admin(client).post("/api/knowledge/meanings", json={"database_id": "tiny", "term": "senior",
                                                         "definition": "a student aged 18 or more"})
    assert saved.status_code == 200, saved.text
    state.writer_factory.replies = [block("SELECT COUNT(*) FROM students")]
    client.post("/api/ask", json={"question": "How many seniors?", "database_id": "tiny", "model": "fixed"})
    assert any("a student aged 18 or more" in p for p in state.writer_factory.prompts["fixed"])   # control
    p = _create(client, retrieval={"enabled": False})
    client.post(f"/api/profiles/{p['id']}/evaluate")
    client.post(f"/api/profiles/{p['id']}/approve")
    client.post(f"/api/profiles/{p['id']}/activate")
    state.writer_factory.prompts.clear()
    state.writer_factory.replies = [block("SELECT COUNT(*) FROM students")]
    client.post("/api/ask", json={"question": "How many seniors?", "database_id": "tiny", "model": "fixed"})
    assert all("a student aged 18 or more" not in p for p in state.writer_factory.prompts["m_analyst"])
