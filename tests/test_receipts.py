"""Audit receipts: immutable, org-scoped, approved once by the right person."""

from __future__ import annotations

import hashlib
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient
from verdict.store.db import Store
from verdict.store.scope import SYSTEM, Scope, use_scope

from tests.test_api import as_admin, login_as, signup
from tests.test_tenancy import me, member_of


@pytest.fixture(params=["sqlite", "postgres"])
def store(request, tmp_path):
    return Store(tmp_path / "app.db") if request.param == "sqlite" else request.getfixturevalue("pg_store")


def errors(store):
    return (*store.db_errors, sqlite3.IntegrityError)


def test_receipts_are_hashed_and_cannot_change_or_disappear(store):
    with use_scope(SYSTEM):
        u = store.create_user("Ana", "a@x", "h")
    with use_scope(Scope(org_id=u["org_id"])):
        r = store.add_receipt(u["id"], "REVIEW", {"checks": [{"name": "joins"}], "decision": "REVIEW"})
        body = json.dumps(r["payload"], sort_keys=True, separators=(",", ":"))
        assert r["payload_sha256"] == hashlib.sha256(body.encode()).hexdigest()
        assert r["approval_status"] == "pending"
        for sql in ("UPDATE receipts SET payload = '{}' WHERE id = ?",
                    "UPDATE receipts SET decision = 'ALLOW' WHERE id = ?",
                    "UPDATE receipts SET org_id = 'org_x' WHERE id = ?",
                    "DELETE FROM receipts WHERE id = ?"):
            with pytest.raises(errors(store)):
                store._run(sql, (r["id"],))
        done = store.resolve_receipt(r["id"], u["org_id"], u["id"], True, "checked the join")
        assert done["approval_status"] == "approved" and done["approval_note"] == "checked the join"
        with pytest.raises(ValueError):
            store.resolve_receipt(r["id"], u["org_id"], u["id"], False)            # only once
        with pytest.raises(errors(store)):                                        # not even directly
            store._run("UPDATE receipts SET approval_status = 'rejected' WHERE id = ?", (r["id"],))
        allow = store.add_receipt(u["id"], "ALLOW", {})
        assert allow["approval_status"] == "not_required"
        with pytest.raises(ValueError):
            store.resolve_receipt(allow["id"], u["org_id"], u["id"], True)


def test_another_orgs_receipts_are_invisible_even_to_raw_sql(pg_store):
    with use_scope(SYSTEM):
        a = pg_store.create_user("Ana", "a@x", "h")
        b = pg_store.create_user("Bo", "b@x", "h")
    with use_scope(Scope(org_id=b["org_id"])):
        rb = pg_store.add_receipt(b["id"], "REVIEW", {})
    with use_scope(Scope(org_id=a["org_id"])):
        assert pg_store.get_receipt(rb["id"], None) is None
        assert pg_store.resolve_receipt(rb["id"], b["org_id"], a["id"], True) is None
        assert pg_store._run("UPDATE receipts SET approval_status = 'approved' WHERE id = ?", (rb["id"],)) == 0
    with use_scope(SYSTEM):
        assert pg_store.get_receipt(rb["id"], None)["approval_status"] == "pending"


def test_receipt_routes(env):
    client, _, state = env
    owner_id, org = me(client)["id"], me(client)["org_id"]
    with use_scope(SYSTEM):
        mine = state.store.add_receipt(owner_id, "REVIEW", {"decision": "REVIEW"})
    member = member_of(client, state, "mo@test.local", org)
    with use_scope(SYSTEM):
        theirs = state.store.add_receipt(me(member)["id"], "REVIEW", {"decision": "REVIEW"})

    assert {r["id"] for r in client.get("/api/receipts").json()} == {mine["id"], theirs["id"]}   # owner: org
    assert [r["id"] for r in member.get("/api/receipts").json()] == [theirs["id"]]               # member: own
    assert member.get(f"/api/receipts/{mine['id']}").status_code == 404
    assert member.post(f"/api/receipts/{theirs['id']}/resolve", json={"approve": True}).status_code == 403

    other = TestClient(client.app)
    login_as(other, signup(other, "eve@test.local", name="Eve"))
    assert other.get(f"/api/receipts/{mine['id']}").status_code == 404
    assert other.get("/api/receipts").json() == []

    r = client.post(f"/api/receipts/{theirs['id']}/resolve", json={"approve": False, "note": "wrong filter"})
    assert r.status_code == 200 and r.json()["approval_status"] == "rejected"
    assert client.post(f"/api/receipts/{theirs['id']}/resolve", json={"approve": True}).status_code == 409
    assert client.get("/api/receipts", params={"approval_status": "pending"}).json()[0]["id"] == mine["id"]


def test_the_requester_cannot_approve_their_own_review_when_another_owner_exists(env):
    client, _, state = env
    with use_scope(SYSTEM):
        mine = state.store.add_receipt(me(client)["id"], "REVIEW", {})
    co = member_of(client, state, "co@test.local", me(client)["org_id"], org_role="owner")
    assert client.post(f"/api/receipts/{mine['id']}/resolve", json={"approve": True}).status_code == 403
    assert co.post(f"/api/receipts/{mine['id']}/resolve", json={"approve": True}).json()["approval_status"] \
        == "approved"
    assert as_admin(client).get(f"/api/receipts/{mine['id']}").status_code == 404     # another org's


def test_receipt_payloads_are_validated(store):
    with use_scope(SYSTEM):
        u = store.create_user("Ana", "a@x", "h")
    with use_scope(Scope(org_id=u["org_id"])):
        with pytest.raises(ValueError):
            store.add_receipt(u["id"], "ALLOW", {"decision": "BLOCK"})
        with pytest.raises(ValueError):
            store.add_receipt(u["id"], "REVIEW", {"value": float("nan")})
        r = store.add_receipt(u["id"], "REVIEW", {})
        for sql in ("UPDATE receipts SET approval_status = 'pending' WHERE id = ?",
                    "UPDATE receipts SET approval_status = 'whatever', approved_by = 'u' WHERE id = ?",
                    "UPDATE receipts SET approval_status = 'approved' WHERE id = ?"):          # no approver
            with pytest.raises(errors(store)):
                store._run(sql, (r["id"],))
