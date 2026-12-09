"""Semantic contracts: validation, versions, approval, export/import, and tenancy."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from verdict.engine.contracts import (
    ContractError,
    SemanticContract,
    export_contracts,
    parse_contracts,
    schema_problems,
    validate_contract,
)

from tests.test_api import login_as, signup
from tests.test_tenancy import me, member_of

NET_REVENUE = {
    "metric_id": "net_revenue",
    "description": "Revenue recognized for delivered orders",
    "expression": "SUM(item_total - discounts + freight)",
    "required_filters": ["order_status = 'delivered'"],
    "grain": "order_line",
    "owner": "Finance",
}

# A contract over the tiny test database (students, marks).
AVG_SCORE = {
    "metric_id": "avg_dbms_score",
    "description": "Average DBMS mark of second-year students",
    "expression": "AVG(marks.score)",
    "required_filters": ["marks.subject = 'DBMS'", "students.year = 2"],
    "dimensions": ["students.name"],
    "grain": "mark",
    "owner": "Exams office",
}
TINY = {"students": ["id", "name", "year"], "marks": ["id", "student_id", "subject", "score"]}


def problems(data, tables=None) -> list[str]:
    with pytest.raises(ContractError) as e:
        validate_contract(data, tables)
    return e.value.problems


# -- the model ------------------------------------------------------------------------

def test_the_guide_example_is_a_valid_contract():
    c = validate_contract(NET_REVENUE)
    assert c.parsed_filters()[0].sql() == "order_status = 'delivered'"
    assert c.columns() == {(None, "item_total"), (None, "discounts"), (None, "freight"), (None, "order_status")}


@pytest.mark.parametrize("expression, why", [
    ("item_total FROM orders WHERE 1 = 1", "single SQL expression"),
    ("1; DROP TABLE orders", "single SQL expression"),
    ("SUM(x) AS revenue", "alias"),
    ("(SELECT SUM(x) FROM t)", "subquery"),
    ("SUM(*)", "except in COUNT(*)"),
    ("1 + 1", "at least one column"),
    ("pg_sleep(x)", "function not allowed"),
    ("SUM(x) UNION SELECT password_hash FROM users", "single SQL expression"),
    ("SUM(", "could not be parsed"),
])
def test_unsafe_or_unclear_expressions_are_refused(expression, why):
    got = problems({**NET_REVENUE, "expression": expression})
    assert len(got) == 1 and got[0].startswith("expression:") and why in got[0], got


@pytest.mark.parametrize("flt, why", [
    ("order_status", "must be a condition"),
    ("SUM(amount) > 0", "aggregate"),
    ("id IN (SELECT id FROM vip)", "subquery"),
    ("1 = 1", "at least one column"),
    ("a = 1 GROUP BY b", "single SQL expression"),
    ("a = 1 UNION SELECT 1", "single SQL expression"),
    ("a = 1; DELETE FROM orders", "single SQL expression"),
])
def test_bad_required_filters_are_refused(flt, why):
    got = problems({**NET_REVENUE, "required_filters": [flt]})
    assert len(got) == 1 and "required_filters" in got[0] and why in got[0], got


def test_conditions_of_every_kind_are_accepted():
    c = validate_contract({**NET_REVENUE, "required_filters": [
        "order_status IN ('delivered', 'invoiced')", "NOT (is_test = 1)", "created_at BETWEEN '2026-01-01' AND '2026-12-31'",
        "(region = 'EU' OR region = 'UK') AND channel IS NOT NULL", "email LIKE '%@corp.com'",
    ]})
    assert len(c.parsed_filters()) == 5


def test_count_star_is_allowed_when_a_filter_says_what_is_counted():
    c = validate_contract({**NET_REVENUE, "metric_id": "delivered_orders", "expression": "COUNT(*)"})
    assert c.columns() == {(None, "order_status")}
    got = problems({**NET_REVENUE, "expression": "COUNT(*)", "required_filters": []})
    assert got == ["contract: expression COUNT(*) needs a required filter that says what is counted"]


def test_incomplete_or_unknown_fields_are_all_reported():
    got = problems({"metric_id": "Net Revenue", "expression": "SUM(x)", "colour": "red",
                    "required_filters": ["a = 1", "a=1"]})
    text = " | ".join(got)
    for part in ("metric_id", "description", "grain", "owner", "colour", "repeats an earlier filter"):
        assert part in text, (part, got)


def test_dimensions_must_be_distinct_columns():
    assert "dimensions[0]" in problems({**NET_REVENUE, "dimensions": ["SUM(x)"]})[0]
    assert "repeat" in problems({**NET_REVENUE, "dimensions": ["region", "REGION"]})[0]


def test_contracts_are_checked_against_the_schema():
    assert validate_contract(AVG_SCORE, TINY)
    bad = {**AVG_SCORE, "expression": "AVG(marks.grade)", "required_filters": ["teachers.year = 2", "subjekt = 'x'"]}
    assert problems(bad, TINY) == ["unknown column: subjekt", "unknown column: marks.grade", "unknown table: teachers"]
    # names are compared case-blind; an unqualified column may live in any table
    assert schema_problems(SemanticContract(**{**AVG_SCORE, "expression": "AVG(SCORE)"}), TINY) == []


# -- export / import ---------------------------------------------------------------------

@pytest.mark.parametrize("fmt", ["yaml", "json"])
def test_export_and_import_round_trip(fmt):
    rows = [{"contract": validate_contract(AVG_SCORE).model_dump(), "version": 3, "status": "approved",
             "database_id": "tiny", "approved_by": "u_1"}]
    text = export_contracts(rows, fmt)
    if fmt == "json":
        assert json.loads(text)["contracts"][0]["version"] == 3
    else:
        assert "metric_id: avg_dbms_score" in text and "version: 3" in text
    back = parse_contracts(text, fmt, TINY)
    assert [c.model_dump() for c in back] == [validate_contract(AVG_SCORE).model_dump()]


def test_import_is_all_or_nothing():
    doc = json.dumps({"contracts": [AVG_SCORE, {**AVG_SCORE, "expression": "x; DROP TABLE t"},
                                    AVG_SCORE]})
    with pytest.raises(ContractError) as e:
        parse_contracts(doc, "json")
    assert any(p.startswith("contracts[1] expression") for p in e.value.problems)
    assert any("appears twice" in p for p in e.value.problems)
    with pytest.raises(ContractError):
        parse_contracts("contracts: [", "yaml")
    with pytest.raises(ContractError):
        parse_contracts("!!python/object/apply:os.system ['echo hi']", "yaml")   # safe_load refuses tags


# -- the API -------------------------------------------------------------------------------

def create(client, contract=AVG_SCORE, db="tiny"):
    return client.post("/api/contracts", json={"database_id": db, "contract": contract})


def test_draft_approve_and_supersede_versions(env):
    client, _, _ = env
    v1 = create(client).json()
    assert (v1["version"], v1["status"]) == (1, "draft")
    a1 = client.post(f"/api/contracts/{v1['id']}/approve").json()
    assert a1["status"] == "approved" and a1["approved_by"] == me(client)["id"]
    assert client.post(f"/api/contracts/{v1['id']}/approve").status_code == 409   # not a draft any more

    v2 = create(client, {**AVG_SCORE, "required_filters": ["marks.subject = 'DBMS'"]}).json()
    assert v2["version"] == 2 and v2["status"] == "draft"
    approved = client.get("/api/contracts", params={"database_id": "tiny", "status": "approved"}).json()
    assert [c["version"] for c in approved] == [1]                     # a draft changes nothing live
    client.post(f"/api/contracts/{v2['id']}/approve")
    rows = client.get("/api/contracts", params={"database_id": "tiny"}).json()
    assert [(c["version"], c["status"]) for c in rows] == [(2, "approved"), (1, "superseded")]

    exported = client.get("/api/contracts/export", params={"database_id": "tiny"})
    assert exported.status_code == 200 and exported.headers["content-type"].startswith("application/yaml")
    assert "version: 2" in exported.text and "version: 1" not in exported.text


def test_invalid_contracts_never_reach_the_store(env):
    client, _, _ = env
    r = create(client, {**AVG_SCORE, "expression": "AVG(marks.grade)"})
    assert r.status_code == 422 and r.json()["detail"]["problems"] == ["unknown column: marks.grade"]
    r = create(client, {**AVG_SCORE, "required_filters": ["1 = 1) OR (1 = 1"]})
    assert r.status_code == 422
    assert client.get("/api/contracts", params={"database_id": "tiny"}).json() == []
    assert create(client, db="nope").status_code == 404


def test_import_creates_drafts(env):
    client, _, _ = env
    text = export_contracts([{"contract": validate_contract(AVG_SCORE).model_dump(), "status": "approved"}])
    r = client.post("/api/contracts/import", json={"database_id": "tiny", "format": "yaml", "text": text})
    assert r.status_code == 200 and [c["status"] for c in r.json()] == ["draft"]
    bad = text.replace("marks.score", "marks.grade")
    r = client.post("/api/contracts/import", json={"database_id": "tiny", "format": "yaml", "text": bad})
    assert r.status_code == 422 and len(client.get("/api/contracts", params={"database_id": "tiny"}).json()) == 1


def test_only_an_org_owner_approves(env):
    client, _, state = env
    member = member_of(client, state, "mo@test.local", me(client)["org_id"])
    draft = create(member).json()
    assert draft["created_by"] == me(member)["id"]
    assert member.post(f"/api/contracts/{draft['id']}/approve").status_code == 403
    assert client.post(f"/api/contracts/{draft['id']}/approve").json()["status"] == "approved"
    # the member's org sees the same contracts
    assert [c["id"] for c in member.get("/api/contracts", params={"database_id": "tiny"}).json()] == [draft["id"]]


def test_contracts_are_private_to_their_org_even_on_a_shared_database(env):
    client, _, _ = env
    mine = create(client).json()
    other = TestClient(client.app)
    login_as(other, signup(other, "eve@test.local", name="Eve"))

    assert other.get("/api/contracts", params={"database_id": "tiny"}).json() == []
    assert other.get(f"/api/contracts/{mine['id']}").status_code == 404
    assert other.post(f"/api/contracts/{mine['id']}/approve").status_code == 404
    assert "avg_dbms_score" not in other.get("/api/contracts/export",
                                             params={"database_id": "tiny", "status": "all"}).text
    theirs = create(other).json()                           # same metric id, separate versions
    assert theirs["version"] == 1 and client.get(f"/api/contracts/{mine['id']}").json()["status"] == "draft"


# -- hardening from the second-opinion review -------------------------------------------------

@pytest.mark.parametrize("expression, why", [
    ("SUM(amount) -- the rest is cut off", "comments"),
    ("SUM(amount) /* note */", "comments"),
    ("SUM(amount) + :p", "parameters"),
    ("SUM(amount) + ?", "parameters"),
    ("SUM(amount) OVER ()", "window"),
    ("current_setting(amount)", "function not allowed: current_setting"),
    ("COUNT(generate_series(1, amount))", "function not allowed: generate_series"),
    ("SUM(randomblob(amount))", "function not allowed: randomblob"),
    ("SUM(pg_catalog.orders.amount)", "use column or table.column"),
    ("1 + COUNT(*)", "exactly COUNT(*)"),
])
def test_expressions_that_could_misbehave_when_spliced(expression, why):
    got = problems({**NET_REVENUE, "expression": expression})
    assert len(got) == 1 and why in got[0], got


@pytest.mark.parametrize("flt, why", [
    ("order_status = 'delivered' OR 1 = 1", "always true or always false"),
    ("order_id = order_id", "compares a value with itself"),
    ('order_status = "delivered"', "write 'delivered' for text"),
    ("created_at >= CURRENT_DATE", "function not allowed: current_date"),
])
def test_vacuous_or_mistaken_filters(flt, why):
    got = problems({**NET_REVENUE, "required_filters": [flt]})
    assert len(got) == 1 and why in got[0], got


def test_equal_filters_written_either_way_round_are_one_filter():
    got = problems({**NET_REVENUE, "required_filters": ["order_status = 'ok'", "'ok' = order_status"]})
    assert "repeats an earlier filter" in got[0]
    # a quoted column is fine once it says which table it belongs to
    assert validate_contract({**NET_REVENUE, "required_filters": ['orders."Order Status" = \'ok\'']})


def test_a_column_in_several_tables_must_be_qualified():
    got = problems({**AVG_SCORE, "required_filters": ["id = 1"]}, TINY)
    assert got == ["ambiguous column: id is in marks, students; write table.id"]


def test_import_limits():
    many = json.dumps({"contracts": [{**AVG_SCORE, "metric_id": f"m_{i}"} for i in range(201)]})
    with pytest.raises(ContractError) as too_many:
        parse_contracts(many, "json")
    assert "at most 200" in too_many.value.problems[0]
    bomb = "a: &a [x, x, x]\nb: &b [*a, *a, *a]\ncontracts: [*b, *b]\n"
    with pytest.raises(ContractError) as bombed:
        parse_contracts(bomb)
    assert "could not be read" in bombed.value.problems[0]
    future = json.dumps({"verdict_contracts": 999, "contracts": [AVG_SCORE]})
    with pytest.raises(ContractError) as newer:
        parse_contracts(future, "json")
    assert "unsupported" in newer.value.problems[0]


def test_an_older_draft_cannot_roll_back_the_approved_version(env):
    client, _, _ = env
    v1 = create(client).json()
    v2 = create(client).json()
    client.post(f"/api/contracts/{v2['id']}/approve")
    r = client.post(f"/api/contracts/{v1['id']}/approve")
    assert r.status_code == 409 and "older than the approved version 2" in r.json()["detail"]


def test_with_two_owners_the_drafter_cannot_approve(env):
    client, _, state = env
    co_owner = member_of(client, state, "co@test.local", me(client)["org_id"], org_role="owner")
    draft = create(client).json()
    r = client.post(f"/api/contracts/{draft['id']}/approve")
    assert r.status_code == 403 and "Another approver or owner" in r.json()["detail"]
    assert co_owner.post(f"/api/contracts/{draft['id']}/approve").json()["status"] == "approved"


def test_only_one_version_per_metric_can_be_approved_in_the_database(tmp_path):
    import sqlite3

    from verdict.store.db import Store

    s = Store(tmp_path / "app.db")
    u = s.create_user("Ana", "a@x", "h")
    a, b = s.add_contracts(u["id"], "tiny", [{"metric_id": "m"}, {"metric_id": "m"}])
    s.approve_contract(a["id"], u["org_id"], u["id"])
    with pytest.raises(sqlite3.IntegrityError):
        s._run("UPDATE contracts SET status = 'approved' WHERE id = ?", (b["id"],))
