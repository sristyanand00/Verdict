"""The grain check: a join must not repeat the rows a metric adds up (verdict/trust/grain.py)."""

from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest
from verdict.engine.contracts import validate_contract
from verdict.engine.trust import decide, required_checks
from verdict.eval.mutations import (
    BASE_CASES,
    EQUIVALENT_CASES,
    SHOP_CONTRACTS,
    SHOP_POLICY,
    SHOP_SCHEMA,
    SHOP_UNIQUE_KEYS,
    make_shop_db,
)
from verdict.trust.engine import TrustInputs, assess, evaluate_sql
from verdict.trust.grain import normalize_keys
from verdict.trust.keys import keys_of_tables, postgres_unique_keys, sqlite_unique_keys
from verdict.trust.policy import DataPolicy
from verdict.verifier.execute import execute_query

MEMBER = frozenset({"member"})

# An order-level metric: the classic overcount is SUM(orders.total) after JOIN order_items.
SCHEMA = {
    "orders": ["order_id", "customer_id", "status", "total"],
    "order_items": ["order_id", "line_no", "sku", "qty"],
    "customers": ["customer_id", "city"],
}
KEYS = normalize_keys({"orders": [["order_id"]], "order_items": [["order_id", "line_no"]],
                       "customers": [["customer_id"]]})
POLICY = DataPolicy.model_validate({"approved_joins": (
    "order_items.order_id = orders.order_id", "orders.customer_id = customers.customer_id")})
REVENUE = validate_contract({
    "metric_id": "revenue", "description": "Paid order totals", "expression": "SUM(orders.total)",
    "required_filters": ["orders.status = 'paid'"], "grain": "orders.order_id", "owner": "Finance",
}, SCHEMA)
PAID_ORDERS = validate_contract({
    "metric_id": "paid_orders", "description": "Paid orders", "expression": "COUNT(*)",
    "required_filters": ["orders.status = 'paid'"], "grain": "orders.order_id", "owner": "Finance",
}, SCHEMA)
LARGEST = validate_contract({
    "metric_id": "largest_order", "description": "Largest paid order", "expression": "MAX(orders.total)",
    "required_filters": ["orders.status = 'paid'"], "grain": "order", "owner": "Finance",
}, SCHEMA)
CONTRACTS = [REVENUE, PAID_ORDERS, LARGEST]


def grain(sql: str, metrics=("revenue",), keys=KEYS):
    ins = TrustInputs.from_policy(SCHEMA, POLICY, MEMBER, CONTRACTS, "sqlite", unique_keys=keys)
    ev = assess(sql, ins, metrics)
    return {c.name: c for c in ev.checks}["grain"], ev


def test_the_classic_overcount_fails_with_a_clear_reason():
    check, _ = grain("SELECT SUM(o.total) FROM orders o JOIN order_items i ON i.order_id = o.order_id "
                     "WHERE o.status = 'paid'")
    assert check.status == "failed" and check.severity == "review" and check.category == "semantic"
    assert "revenue: joining order_items repeats each orders.order_id row" in check.detail
    assert "SUM(o.total) would overcount" in check.detail


@pytest.mark.parametrize("sql", [
    # a filter-only many-to-one join
    ("SELECT SUM(o.total) FROM orders o JOIN customers c ON c.customer_id = o.customer_id "
     "WHERE o.status = 'paid' AND c.city = 'Pune'"),
    # the child collapsed to one row per order first
    ("SELECT SUM(o.total) FROM orders o JOIN (SELECT order_id, SUM(qty) AS n FROM order_items GROUP BY order_id) i "
     "ON i.order_id = o.order_id WHERE o.status = 'paid' AND i.n > 1"),
    # the whole composite key of the child is bound (a column and a constant)
    ("SELECT SUM(o.total) FROM orders o JOIN order_items i ON i.order_id = o.order_id AND i.line_no = 1 "
     "WHERE o.status = 'paid'"),
    # a DISTINCT child list is unique on what it returns
    ("SELECT SUM(o.total) FROM orders o JOIN (SELECT DISTINCT order_id FROM order_items) i "
     "ON i.order_id = o.order_id WHERE o.status = 'paid'"),
    # a CTE that passes orders through unrepeated keeps its key
    ("WITH paid AS (SELECT o.order_id, o.total FROM orders o WHERE o.status = 'paid') "
     "SELECT SUM(paid.total) FROM paid JOIN orders o2 ON o2.order_id = paid.order_id"),
])
def test_joins_that_cannot_repeat_order_rows_pass(sql):
    check, _ = grain(sql)
    assert check.status == "passed", check.detail


def test_a_fan_out_inside_a_cte_feeding_the_metric_fails():
    check, _ = grain("WITH x AS (SELECT o.total AS t FROM orders o JOIN order_items i ON i.order_id = o.order_id "
                     "WHERE o.status = 'paid') SELECT SUM(t) FROM x")
    assert check.status == "failed" and "order_items" in check.detail


def test_a_derived_table_that_repeats_its_key_is_not_unique():
    # The derived table joins order_items, so it holds one row per item, not per order.
    check, _ = grain("SELECT SUM(o.total) FROM orders o JOIN (SELECT o2.order_id FROM orders o2 JOIN order_items i "
                     "ON i.order_id = o2.order_id) d ON d.order_id = o.order_id WHERE o.status = 'paid'")
    assert check.status == "failed" and "d (a subquery)" in check.detail


def test_count_star_uses_the_contract_grain_table():
    sql = ("SELECT COUNT(*) FROM orders o JOIN order_items i ON i.order_id = o.order_id "
           "WHERE o.status = 'paid'")
    check, _ = grain(sql, ("paid_orders",))
    assert check.status == "failed" and "paid_orders: joining order_items" in check.detail
    ok, _ = grain("SELECT COUNT(*) FROM orders o WHERE o.status = 'paid'", ("paid_orders",))
    assert ok.status == "passed"


def test_aggregates_that_repeats_do_not_change_pass():
    check, _ = grain("SELECT MAX(o.total) FROM orders o JOIN order_items i ON i.order_id = o.order_id "
                     "WHERE o.status = 'paid'", ("largest_order",))
    assert check.status == "passed"


def test_unknown_keys_skip_the_check_with_a_reason_and_do_not_force_review(tmp_path):
    sql = "SELECT SUM(o.total) FROM orders o WHERE o.status = 'paid'"
    check, ev = grain(sql, keys=None)
    assert check.status == "skipped" and "not known" in check.detail
    assert ev.required_extra == ()
    # one table without keys: only joins that touch it are in doubt (declaring none is not knowing)
    partial = {**KEYS, "customers": ()}
    check, _ = grain("SELECT SUM(o.total) FROM orders o JOIN customers c ON c.customer_id = o.customer_id "
                     "WHERE o.status = 'paid'", keys=partial)
    assert check.status == "skipped" and "revenue: customers" in check.detail
    # a known fan-out still fails, whatever else is unknown
    check, _ = grain("SELECT SUM(o.total) FROM orders o JOIN customers c ON c.customer_id = o.customer_id "
                     "JOIN order_items i ON i.order_id = o.order_id WHERE o.status = 'paid'", keys=partial)
    assert check.status == "failed"


def test_with_known_keys_grain_is_required_and_decides(tmp_path):
    db = tmp_path / "s.sqlite"
    with closing(sqlite3.connect(db)) as con:
        con.executescript("CREATE TABLE orders (order_id TEXT PRIMARY KEY, customer_id TEXT, status TEXT, total REAL);"
                          "CREATE TABLE order_items (order_id TEXT, line_no INT, sku TEXT, qty INT, "
                          "PRIMARY KEY (order_id, line_no));"
                          "CREATE TABLE customers (customer_id TEXT PRIMARY KEY, city TEXT);"
                          "INSERT INTO orders VALUES ('a', 'c', 'paid', 10);"
                          "INSERT INTO order_items VALUES ('a', 1, 'x', 1), ('a', 2, 'y', 1);")
        keys = normalize_keys(sqlite_unique_keys(con))
    assert keys == KEYS
    ins = TrustInputs.from_policy(SCHEMA, POLICY, MEMBER, CONTRACTS, "sqlite", unique_keys=keys)

    def decision(sql):
        ev = evaluate_sql(sql, ins, ["revenue"], lambda q: execute_query(q, db))
        assert ev.required_extra == ("grain",)
        return decide(ev.checks, required_checks(ev.uses_metrics, ev.required_extra))

    good = decision("SELECT SUM(o.total) FROM orders o WHERE o.status = 'paid'")
    assert good.decision == "ALLOW" and any(c.name == "grain" and c.status == "passed" for c in good.checks)
    bad = decision("SELECT SUM(o.total) FROM orders o JOIN order_items i ON i.order_id = o.order_id "
                   "WHERE o.status = 'paid'")
    assert bad.decision == "REVIEW" and any(r.startswith("grain: revenue") for r in bad.reasons)
    # without the grain check, ALLOW is not reachable once it is required
    no_grain = [c for c in good.checks if c.name != "grain"]
    assert decide(no_grain, required_checks(True, ("grain",))).decision == "REVIEW"


def test_no_metric_no_grain_check():
    ins = TrustInputs.from_policy(SCHEMA, POLICY, MEMBER, CONTRACTS, "sqlite", unique_keys=KEYS)
    ev = assess("SELECT o.order_id FROM orders o JOIN order_items i ON i.order_id = o.order_id", ins, [])
    assert "grain" not in {c.name for c in ev.checks}


# -- the mutation shop ---------------------------------------------------------------------------

def test_the_shop_keys_are_read_from_the_shop_database(tmp_path):
    with closing(sqlite3.connect(make_shop_db(tmp_path))) as con:
        assert normalize_keys(sqlite_unique_keys(con)) == SHOP_UNIQUE_KEYS


@pytest.mark.parametrize("case", BASE_CASES + EQUIVALENT_CASES, ids=lambda c: c.name)
def test_every_correct_shop_query_passes_the_grain_check(case):
    ins = TrustInputs.from_policy(SHOP_SCHEMA, SHOP_POLICY, MEMBER, SHOP_CONTRACTS, "sqlite",
                                  unique_keys=SHOP_UNIQUE_KEYS)
    check = {c.name: c for c in assess(case.sql, ins, case.metrics).checks}["grain"]
    assert check.status == "passed", check.detail


# -- collecting keys -----------------------------------------------------------------------------

def test_sqlite_keys_count_only_what_the_database_guarantees():
    with closing(sqlite3.connect(":memory:")) as con:
        con.executescript(
            "CREATE TABLE a (id INTEGER PRIMARY KEY, code TEXT UNIQUE, x TEXT, y TEXT);"
            "CREATE UNIQUE INDEX a_xy ON a (x, y);"
            "CREATE UNIQUE INDEX a_partial ON a (y) WHERE x IS NOT NULL;"     # not unique for every row
            "CREATE UNIQUE INDEX a_expr ON a (lower(x));"                     # an expression, not a column
            "CREATE INDEX a_plain ON a (y);"
            "CREATE TABLE b (k1 TEXT, k2 TEXT, v REAL, PRIMARY KEY (k2, k1));"
            "CREATE TABLE c (v REAL);")
        keys = sqlite_unique_keys(con)
    assert sorted(map(sorted, keys["a"])) == [["code"], ["id"], ["x", "y"]]
    assert keys["b"] == [["k2", "k1"]] and keys["c"] == []


def test_postgres_keys_group_constraint_columns_and_list_every_base_table():
    rows = [("orders", "orders_pkey", "order_id", 1),
            ("order_items", "items_pkey", "order_id", 1), ("order_items", "items_pkey", "line_no", 2),
            ("customers", "customers_email_key", "email", 1), ("customers", "customers_pkey", "customer_id", 1)]
    keys = postgres_unique_keys(rows, [("orders",), ("order_items",), ("customers",), ("events",)])
    assert keys == {"orders": [["order_id"]], "order_items": [["order_id", "line_no"]],
                    "customers": [["email"], ["customer_id"]], "events": []}
    assert postgres_unique_keys([("orders", "pk", "order_id")], [("orders",)]) == {}      # not the expected shape


def test_database_tables_carry_keys_only_where_known(tmp_path):
    from types import SimpleNamespace

    from verdict.api.routes.data import database_tables

    db = SimpleNamespace(engine="sqlite", path=make_shop_db(tmp_path), profile_loader=None)
    tables = database_tables(db)
    assert normalize_keys(keys_of_tables(tables)) == SHOP_UNIQUE_KEYS
    # a cached profile from before keys were collected: unknown, not "no keys"
    old = SimpleNamespace(engine="postgres", profile_loader=lambda: {"tables": [{"name": "t", "columns": []}]})
    assert keys_of_tables(database_tables(old)) is None


def test_a_table_that_declares_no_key_is_unknown_not_a_fan_out():
    # Tables loaded from CSV / Excel declare no key: the join is in doubt, not proven wrong.
    check, ev = grain("SELECT SUM(o.total) FROM orders o JOIN order_items i ON i.order_id = o.order_id "
                      "WHERE o.status = 'paid'", keys={**KEYS, "order_items": ()})
    assert check.status == "skipped" and "revenue: order_items" in check.detail
    assert ev.required_extra == ()
