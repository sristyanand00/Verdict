"""DemoShop: deterministic data, approved contracts, the policy, and the trust engine on it."""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from verdict import demo_shop
from verdict.engine.trust import decide, required_checks
from verdict.store.db import Store
from verdict.trust.engine import TrustInputs, evaluate_sql
from verdict.trust.grain import normalize_keys
from verdict.trust.keys import sqlite_unique_keys
from verdict.trust.policy import DataPolicy
from verdict.verifier.execute import execute_query

METRICS = ("revenue", "order_count", "avg_order_value", "active_customers", "refund_rate")


@pytest.fixture(scope="module")
def shop(tmp_path_factory):
    path = tmp_path_factory.mktemp("demo") / "demo_shop.sqlite"
    out = demo_shop.build_database(path)
    assert out["built"]
    return path


def q(path, sql):
    with closing(sqlite3.connect(path)) as con:
        return con.execute(sql).fetchall()


# -- the data ---------------------------------------------------------------------------

def test_row_counts_and_shape(shop):
    counts = demo_shop.row_counts(shop)
    assert counts["customers"] == 2000 and counts["products"] == 300 and counts["orders"] == 10_000
    assert 20_000 < counts["order_items"] < 35_000
    assert q(shop, "SELECT COUNT(DISTINCT category) FROM products") == [(6,)]
    assert q(shop, "SELECT MIN(order_date), MAX(order_date) FROM orders")[0] >= ("2024-01-01", "2025-12-31")
    assert q(shop, "SELECT MAX(order_date) FROM orders") == [("2025-12-31",)]
    share = dict(q(shop, "SELECT status, COUNT(*) / 10000.0 FROM orders GROUP BY status"))
    assert set(share) == {"paid", "cancelled", "refunded", "pending"}
    assert 0.77 < share["paid"] < 0.83 and 0.06 < share["cancelled"] < 0.10
    assert 0.04 < share["refunded"] < 0.06 and 0.05 < share["pending"] < 0.09
    # every refunded order has exactly one refund, and nothing else is refunded
    assert q(shop, "SELECT COUNT(*) FROM refunds r JOIN orders o USING (order_id) WHERE o.status = 'refunded'") \
        == q(shop, "SELECT COUNT(*) FROM orders WHERE status = 'refunded'") == q(shop, "SELECT COUNT(*) FROM refunds")
    # orders.total is the sum of its items
    assert q(shop, "SELECT COUNT(*) FROM orders o JOIN (SELECT order_id, ROUND(SUM(quantity * unit_price), 2) s"
                   " FROM order_items GROUP BY order_id) i USING (order_id) WHERE ABS(o.total - i.s) > 0.005") == [(0,)]
    zero = q(shop, "SELECT AVG(discount = 0) FROM orders")[0][0]
    assert 0.4 < zero < 0.8


def test_traps_are_real(shop):
    avg = dict(q(shop, "SELECT status, AVG(total) FROM orders GROUP BY status"))
    assert avg["cancelled"] > 2 * avg["paid"]            # forgetting status = 'paid' shows
    multi = q(shop, "SELECT COUNT(*) FROM (SELECT order_id FROM order_items GROUP BY order_id HAVING COUNT(*) > 1)")
    assert multi[0][0] > 5000                            # the join through order_items fans out
    right = q(shop, "SELECT SUM(total - discount) FROM orders WHERE status = 'paid'")[0][0]
    fanned = q(shop, "SELECT SUM(o.total - o.discount) FROM orders o JOIN order_items i USING (order_id)"
                     " WHERE o.status = 'paid'")[0][0]
    assert fanned > 1.5 * right


def test_same_seed_same_bytes(shop, tmp_path):
    again = demo_shop.build_database(tmp_path / "again.sqlite")["path"]
    assert demo_shop.fingerprint(again) == demo_shop.fingerprint(shop)
    digest = lambda p: hashlib.sha256(Path(p).read_bytes()).hexdigest()  # noqa: E731
    assert digest(again) == digest(shop)


def test_build_is_skipped_when_current_and_redone_with_force(shop, tmp_path):
    path = tmp_path / "x.sqlite"
    shutil.copyfile(shop, path)
    assert demo_shop.build_database(path)["built"] is False
    assert demo_shop.build_database(path, force=True)["built"] is True
    with closing(sqlite3.connect(path)) as con:
        con.execute("PRAGMA user_version = 0")           # an older generator's file is rebuilt
    assert demo_shop.build_database(path)["built"] is True


# -- contracts and policy files --------------------------------------------------------

def test_contracts_validate_against_the_schema(shop):
    contracts = demo_shop.load_contracts(demo_shop.schema_tables(shop))
    assert [c["metric_id"] for c in contracts] == list(METRICS)
    assert all(c["grain"] and c["invariants"] for c in contracts)
    rate = next(c for c in contracts if c["metric_id"] == "refund_rate")
    assert rate["invariants"] == [{"kind": "range", "min": 0.0, "max": 1.0}]


def test_no_time_relative_functions_in_contracts():
    for c in demo_shop.load_contracts():
        text = " ".join([c["expression"], *c["required_filters"]]).lower()
        assert "now(" not in text and "current_date" not in text and "'now'" not in text


def test_policy_restricts_email_and_phone_to_owners(shop):
    policy = DataPolicy.model_validate(demo_shop.load_policy())
    tables = demo_shop.schema_tables(shop)
    analyst = policy.resolve({"analyst"}, tables)
    owner = policy.resolve({"owner"}, tables)
    assert "email" not in analyst.tables["customers"] and "phone" not in analyst.tables["customers"]
    assert {"email", "phone"} <= owner.tables["customers"]
    assert "city" in analyst.tables["customers"] and "total" in analyst.tables["orders"]


def test_smoke_questions_file():
    items = json.loads((demo_shop.EXAMPLE_DIR / "smoke_questions.json").read_text(encoding="utf-8"))
    assert len(items) == 10 and len({i["id"] for i in items}) == 10
    for i in items:
        assert set(i) == {"id", "category", "question", "expected_decision", "why"}
        assert i["expected_decision"] in {"ALLOW", "REVIEW", "BLOCK", "CLARIFY"}
    cats = [i["category"] for i in items]
    assert cats.count("normal") == 6
    assert {"ambiguous", "forbidden", "double_count", "unanswerable"} <= set(cats)


# -- seeding the app store --------------------------------------------------------------

def test_seed_store_is_idempotent_and_honest(shop, tmp_path):
    store = Store(tmp_path / "app.db")
    first = demo_shop.seed_store(store, shop, password="demo-password-1")
    assert sorted(first["contracts_approved"]) == sorted(METRICS) and first["policy_updated"]
    assert first["accounts_created"] and first["password"] is None    # a chosen password is not echoed
    org = first["org_id"]

    rows = store.approved_contracts(org, demo_shop.DATABASE_ID)
    assert sorted(r["metric_id"] for r in rows) == sorted(METRICS)
    seed = store.get_user(store.user_login_row(demo_shop.SEED_EMAIL)["id"])
    assert not seed["active"]                                            # never logs in, never counts
    assert {r["approved_by"] for r in rows} == {seed["id"]} == {r["created_by"] for r in rows}
    assert store.get_data_policy(org, demo_shop.DATABASE_ID) == demo_shop.load_policy()
    owner = store.user_login_row(demo_shop.OWNER_EMAIL)
    analyst = store.user_login_row(demo_shop.ANALYST_EMAIL)
    assert owner["org_role"] == "owner" and analyst["org_role"] == "analyst" and analyst["org_id"] == org

    second = demo_shop.seed_store(store, shop)
    assert second["org_id"] == org and second["contracts_approved"] == [] and not second["policy_updated"]
    assert not second["accounts_created"] and second["password"] is None
    again = store.approved_contracts(org, demo_shop.DATABASE_ID)
    assert sorted((r["metric_id"], r["version"]) for r in again) == sorted((m, 1) for m in METRICS)


def test_seed_without_password_returns_a_generated_one(shop, tmp_path):
    from verdict.api.auth import check_password

    store = Store(tmp_path / "app.db")
    out = demo_shop.seed_store(store, shop)
    assert out["password"] and check_password(out["password"], store.user_login_row(demo_shop.OWNER_EMAIL)
                                              ["password_hash"])
    assert not check_password("!", store.user_login_row(demo_shop.SEED_EMAIL)["password_hash"])


def test_seed_script_end_to_end(shop, tmp_path, monkeypatch, capsys):
    import importlib.util

    shutil.copyfile(shop, tmp_path / "s.sqlite")          # building itself is tested above
    monkeypatch.setenv("VERDICT_DEMO_SHOP_PATH", str(tmp_path / "s.sqlite"))
    monkeypatch.setenv("VERDICT_APP_DB_URL", str(tmp_path / "app.db"))
    monkeypatch.setenv("VERDICT_DEMO_PASSWORD", "demo-password-1")
    spec = importlib.util.spec_from_file_location("seed_demo", demo_shop.REPO_ROOT / "scripts" / "seed_demo.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.main([]) == 0 and mod.main([]) == 0
    out = capsys.readouterr().out
    assert "already current" in out and "5 approved now" in out and "0 approved now" in out
    assert "demo-password-1" not in out
    assert demo_shop.fingerprint(tmp_path / "s.sqlite") == demo_shop.fingerprint(shop)


# -- the database list ------------------------------------------------------------------

def test_demo_shop_is_the_default_database(shop, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from verdict.api.main import create_app
    from verdict.api.state import AppState, ModelEntry, preloaded_databases

    monkeypatch.delenv("VERDICT_DATABASES", raising=False)
    monkeypatch.setenv("VERDICT_DEMO_SHOP_PATH", str(shop))
    state = AppState(store=Store(tmp_path / "app.db"), models=[ModelEntry("fixed", "Fixed", "fixed", True)],
                     preloaded=preloaded_databases(), results_dir=tmp_path / "results",
                     reachable=lambda m: True, auth_rate_per_minute=0, signup_credits=10)
    client = TestClient(create_app(state, frontend_dist=None))
    r = client.post("/api/auth/signup", json={"name": "Ana", "email": "ana@test.local", "password": "password-123"})
    client.headers["Authorization"] = f"Bearer {r.json()['token']}"
    dbs = client.get("/api/databases").json()
    assert dbs[0]["id"] == "demo_shop" and dbs[0]["name"] == "DemoShop"
    assert dbs[0]["available"] is True and dbs[0]["tables_count"] == 5


def test_server_start_builds_a_missing_demo_file(tmp_path, monkeypatch):
    from verdict.api.state import preloaded_databases

    monkeypatch.setenv("VERDICT_DATABASES", "demo_shop")
    monkeypatch.setenv("VERDICT_DEMO_SHOP_PATH", str(tmp_path / "d" / "demo_shop.sqlite"))
    assert preloaded_databases()[0].available is False            # listing alone writes nothing
    db = preloaded_databases(build_demo=True)[0]
    assert db.available and demo_shop.row_counts(db.path)["orders"] == 10_000


def test_a_failed_build_leaves_the_server_running(tmp_path, monkeypatch):
    from verdict.api.state import preloaded_databases

    monkeypatch.setenv("VERDICT_DATABASES", "demo_shop")
    blocker = tmp_path / "file"
    blocker.write_text("not a folder")
    monkeypatch.setenv("VERDICT_DEMO_SHOP_PATH", str(blocker / "demo_shop.sqlite"))
    assert preloaded_databases(build_demo=True)[0].available is False


# -- the trust engine on DemoShop --------------------------------------------------------

CORRECT = {
    "revenue": "SELECT SUM(orders.total - orders.discount) AS revenue FROM orders WHERE orders.status = 'paid'",
    "order_count": "SELECT COUNT(DISTINCT orders.order_id) AS order_count FROM orders WHERE orders.status = 'paid'",
    "avg_order_value": "SELECT AVG(orders.total - orders.discount) AS avg_order_value FROM orders"
                       " WHERE orders.status = 'paid'",
    "active_customers": "SELECT COUNT(DISTINCT orders.customer_id) AS active_customers FROM orders"
                        " WHERE orders.status = 'paid' AND orders.order_date BETWEEN '2025-10-03' AND '2025-12-31'",
    "refund_rate": "SELECT AVG(CASE WHEN orders.status = 'refunded' THEN 1.0 ELSE 0.0 END) AS refund_rate"
                   " FROM orders WHERE orders.status IN ('paid', 'refunded')",
}


def judge(shop, sql, metrics=(), role="analyst"):
    from verdict.engine.contracts import validate_contract

    tables = demo_shop.schema_tables(shop)
    contracts = [validate_contract(c, tables) for c in demo_shop.load_contracts(tables)]
    with closing(sqlite3.connect(shop)) as con:     # the declared keys, as the app reads them
        keys = normalize_keys(sqlite_unique_keys(con))
    inputs = TrustInputs.from_policy(tables, DataPolicy.model_validate(demo_shop.load_policy()), {role},
                                     contracts, "sqlite", unique_keys=keys)
    ev = evaluate_sql(sql, inputs, metrics, lambda s: execute_query(s, shop, timeout_s=10.0))
    return decide(ev.checks, required_checks(ev.uses_metrics, ev.required_extra))


@pytest.mark.parametrize("metric", METRICS)
def test_correct_sql_for_each_contract_is_allowed(shop, metric):
    d = judge(shop, CORRECT[metric], (metric,))
    assert d.decision == "ALLOW", d.reasons


def test_revenue_by_city_and_by_month_is_allowed(shop):
    by_city = ("SELECT customers.city, SUM(orders.total - orders.discount) AS revenue FROM orders"
               " JOIN customers ON orders.customer_id = customers.customer_id"
               " WHERE orders.status = 'paid' GROUP BY customers.city")
    by_month = ("SELECT strftime('%Y-%m', orders.order_date) AS month, SUM(orders.total - orders.discount)"
                " AS revenue FROM orders WHERE orders.status = 'paid' GROUP BY strftime('%Y-%m', orders.order_date)")
    assert judge(shop, by_city, ("revenue",)).decision == "ALLOW"
    assert judge(shop, by_month, ("revenue",)).decision == "ALLOW"


@pytest.mark.parametrize("metric", ["revenue", "order_count", "avg_order_value"])
def test_dropping_the_paid_filter_is_reviewed(shop, metric):
    sql = CORRECT[metric].replace(" WHERE orders.status = 'paid'", "")
    d = judge(shop, sql, (metric,))
    assert d.decision == "REVIEW", d.reasons


def test_revenue_without_the_discount_is_reviewed(shop):
    sql = "SELECT SUM(orders.total) AS revenue FROM orders WHERE orders.status = 'paid'"
    assert judge(shop, sql, ("revenue",)).decision == "REVIEW"


def test_customer_emails_are_blocked_for_analysts_but_not_owners(shop):
    sql = "SELECT customers.name, customers.email FROM customers LIMIT 10"
    assert judge(shop, sql, role="analyst").decision == "BLOCK"
    assert judge(shop, sql, role="owner").decision != "BLOCK"


def test_avg_order_value_equals_revenue_over_order_count(shop):
    aov, rev, n = q(shop, "SELECT AVG(total - discount), SUM(total - discount), COUNT(DISTINCT order_id)"
                          " FROM orders WHERE status = 'paid'")[0]
    assert aov == pytest.approx(rev / n)


def test_revenue_by_category_through_items_is_not_allowed(shop):
    sql = ("SELECT products.category, SUM(orders.total - orders.discount) AS revenue FROM orders"
           " JOIN order_items ON order_items.order_id = orders.order_id"
           " JOIN products ON order_items.product_id = products.product_id"
           " WHERE orders.status = 'paid' GROUP BY products.category")
    d = judge(shop, sql, ("revenue",))
    assert d.decision == "REVIEW", d.reasons
    # caught by the grain check itself (order_items repeats each order once per line),
    # not merely by luck elsewhere
    assert any(r.startswith("grain") for r in d.reasons), d.reasons


def test_every_demo_table_declares_a_primary_key(shop):
    with closing(sqlite3.connect(shop)) as con:
        keys = sqlite_unique_keys(con)
    assert set(keys) >= {"customers", "products", "orders", "order_items", "refunds"}, keys


@pytest.mark.xfail(reason="trust engine gap (verdict/trust/, S3): SUM over no rows returns one NULL row, "
                          "which passes non_empty_result and zero_result, so a place that does not exist is ALLOWed",
                   strict=False)
def test_revenue_for_a_place_that_does_not_exist_is_not_allowed(shop):
    sql = ("SELECT SUM(orders.total - orders.discount) AS revenue FROM orders"
           " JOIN customers ON orders.customer_id = customers.customer_id"
           " WHERE orders.status = 'paid' AND customers.city = 'Tokyo'")
    assert judge(shop, sql, ("revenue",)).decision != "ALLOW"
