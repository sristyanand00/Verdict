"""The deterministic trust engine: decision rules, policy, semantics, invariants, execution."""

from __future__ import annotations

import pytest
import sqlglot
from verdict.engine.contracts import validate_contract
from verdict.engine.trust import decide, failed, passed, required_checks, skipped
from verdict.eval.mutations import (
    SHOP_CONTRACTS,
    SHOP_POLICY,
    SHOP_SCHEMA,
    make_shop_db,
)
from verdict.trust.engine import TrustInputs, assess, evaluate_sql
from verdict.trust.execute import ExecutionRefused, execute_permitted
from verdict.trust.invariants import check_invariants
from verdict.trust.policy import DataPolicy, check_policy
from verdict.trust.semantic import canon, contract_resolver, tautology_problems
from verdict.verifier.execute import execute_query
from verdict.verifier.types import ExecutionResult

MEMBER = frozenset({"member"})
JOIN = "FROM order_items oi JOIN orders o ON oi.order_id = o.order_id"


def inputs(roles=MEMBER, policy=SHOP_POLICY, contracts=SHOP_CONTRACTS):
    return TrustInputs.from_policy(SHOP_SCHEMA, policy, roles, contracts, "sqlite")


def checks_of(sql, roles=MEMBER, metrics=("net_revenue",), policy=SHOP_POLICY):
    return {c.name: c for c in assess(sql, inputs(roles, policy), metrics).checks}


# -- the decision ---------------------------------------------------------------------------

def test_one_failed_check_decides_however_many_pass():
    ok = [passed(n, "policy") for n in required_checks(False)]
    assert decide(ok).decision == "ALLOW"
    assert decide([*ok, failed("joins", "policy", "x")]).decision == "REVIEW"
    assert decide([*ok, failed("authorized_columns", "permission", "x", "block")]).decision == "BLOCK"
    assert decide([*ok, failed("a", "agent", "x"), failed("b", "policy", "y", "block")]).decision == "BLOCK"


def test_missing_or_skipped_required_checks_are_not_allow():
    ok = [passed(n, "policy") for n in required_checks(False)]
    d = decide(ok[1:])
    assert d.decision == "REVIEW" and d.missing == (ok[0].name,)
    d = decide([skipped(ok[0].name, "policy"), *ok[1:]])
    assert d.decision == "REVIEW" and f"{ok[0].name}: not run" in d.reasons
    assert decide(ok, required_checks(True)).decision == "REVIEW"      # semantic checks were required


def test_a_pass_cannot_hide_a_failure_of_the_same_name():
    ok = [passed(n, "policy") for n in required_checks(False)]
    assert decide([*ok, failed("joins", "policy", "unapproved")]).decision == "REVIEW"


# -- policy ---------------------------------------------------------------------------------

@pytest.mark.parametrize("sql, check, severity", [
    ("SELECT * FROM customers", "authorized_columns", "block"),                       # * includes email
    ("SELECT t.customer_state FROM (SELECT * FROM customers) t", "authorized_columns", "block"),
    ("WITH c AS (SELECT email AS e FROM customers) SELECT COUNT(*) FROM c", "authorized_columns", "block"),
    ("SELECT customer_state FROM customers WHERE email LIKE '%x%'", "authorized_columns", "block"),
    ("SELECT (SELECT MAX(salary) FROM payroll)", "authorized_tables", "block"),
    ("SELECT * FROM main.orders", "authorized_tables", "block"),
    ("SELECT * FROM secret_table", "authorized_tables", "block"),
    ("SELECT order_id FROM orders o, order_items oi", "authorized_columns", "block"),  # ambiguous: fail closed
    ("SELECT o.order_id FROM orders o JOIN customers c ON TRUE", "joins", "block"),
    ("SELECT o.order_id FROM orders o CROSS JOIN customers c", "joins", "block"),
    ("SELECT o.order_id FROM orders o JOIN customers c ON c.customer_state = o.order_status", "joins", "review"),
    ("SELECT order_id FROM orders LIMIT 5000", "query_bounds", "review"),
    ("SELECT order_id FROM orders LIMIT (SELECT 5)", "query_bounds", "review"),
    ("DELETE FROM orders", "read_only_sql", "block"),
    ("SELECT 1; SELECT 2", "read_only_sql", "block"),
])
def test_policy_violations(sql, check, severity):
    c = checks_of(sql, metrics=())[check]
    assert c.status == "failed" and c.severity == severity, c


def test_roles_open_restricted_columns_and_tables():
    owner = frozenset({"owner"})
    assert checks_of("SELECT email FROM customers", roles=owner, metrics=())["authorized_columns"].status == "passed"
    approver = frozenset({"approver"})
    assert checks_of("SELECT SUM(salary) FROM payroll", roles=approver, metrics=())["authorized_tables"].status \
        == "passed"


def test_known_relationships_approve_joins_when_the_policy_lists_none():
    policy = DataPolicy()
    sql = f"SELECT SUM(oi.price) {JOIN}"
    assert checks_of(sql, metrics=(), policy=policy)["joins"].status == "failed"
    ins = TrustInputs.from_policy(SHOP_SCHEMA, policy, MEMBER, [], "sqlite",
                                  relationships=["order_items.order_id = orders.order_id"])
    assert {c.name: c for c in assess(sql, ins, []).checks}["joins"].status == "passed"


def test_policy_input_is_validated():
    with pytest.raises(ValueError):
        DataPolicy(approved_joins=("orders.id",))
    with pytest.raises(ValueError):
        DataPolicy(max_rows=0)
    with pytest.raises(ValueError):
        DataPolicy(tables={"payroll": {"roles": ["finance"]}})          # not an org role


# -- semantics ------------------------------------------------------------------------------

@pytest.mark.parametrize("where", [
    "o.order_status = 'delivered' OR o.order_id = 'o9'",           # the filter only under OR
    "o.order_status IN ('delivered', 'shipped')",                  # weakened
    "o.order_status = 'Delivered'",                                # literal case matters
    "EXISTS (SELECT 1 FROM orders x WHERE x.order_status = 'delivered')",   # an unrelated scope
])
def test_filters_that_do_not_apply_to_the_metric(where):
    c = checks_of(f"SELECT SUM(oi.price + oi.freight_value) {JOIN} WHERE {where}")
    assert c["contract_filters"].status == "failed", c


def test_a_left_join_on_clause_is_not_a_filter():
    sql = ("SELECT SUM(oi.price + oi.freight_value) FROM order_items oi LEFT JOIN orders o "
           "ON oi.order_id = o.order_id AND o.order_status = 'delivered'")
    assert checks_of(sql)["contract_filters"].status == "failed"
    inner = sql.replace("LEFT JOIN", "JOIN")
    assert checks_of(inner)["contract_filters"].status == "passed"


def test_unapproved_dimension_and_undeclared_metric():
    sql = (f"SELECT o.customer_id, SUM(oi.price + oi.freight_value) {JOIN} "
           "WHERE o.order_status = 'delivered' GROUP BY o.customer_id")
    assert checks_of(sql)["contract_dimensions"].status == "failed"
    # recognized by its expression even when the plan does not declare it
    undeclared = checks_of(f"SELECT SUM(oi.price + oi.freight_value) {JOIN}", metrics=())
    assert undeclared["contract_filters"].status == "failed"


def test_contracts_sharing_an_expression_apply_only_when_declared():
    all_orders = validate_contract({"metric_id": "all_orders", "description": "Every order",
                                    "expression": "COUNT(DISTINCT orders.order_id)", "grain": "order",
                                    "owner": "Ops"}, SHOP_SCHEMA)
    ins = inputs(contracts=[*SHOP_CONTRACTS, all_orders])
    sql = "SELECT COUNT(DISTINCT o.order_id) FROM orders o"
    assert {c.name: c for c in assess(sql, ins, ["all_orders"]).checks}["contract_filters"].status == "passed"
    assert {c.name: c for c in assess(sql, ins, ["delivered_orders"]).checks}["contract_filters"].status == "failed"


@pytest.mark.parametrize("cond, bad", [
    ("a = 1 OR NOT a = 1", True),
    ("a = 1 OR a <> 1", True),
    ("a > 5 OR a <= 5", True),
    ("a IS NULL OR a IS NOT NULL", True),
    ("a = 1 AND a <> 1", True),
    ("NOT NOT (a = 1) OR a <> 1", True),
    ("1 = 1", True),
    ("b = b", True),
    ("TRUE", True),
    ("a = 1 OR b = 2", False),
    ("a > 5 OR a < 5", False),
    ("a BETWEEN 1 AND 5", False),
])
def test_tautologies(cond, bad):
    tree = sqlglot.parse_one(f"SELECT 1 WHERE {cond}").args["where"].this
    assert bool(tautology_problems(tree, lambda c: c.name)) is bad


def test_normal_form():
    col = contract_resolver(SHOP_SCHEMA)

    def same(a, b):
        return canon(sqlglot.parse_one(f"SELECT {a}").expressions[0], col) == \
            canon(sqlglot.parse_one(f"SELECT {b}").expressions[0], col)

    assert same("price - discount + freight_value", "freight_value + price - discount")
    assert not same("price - freight_value", "freight_value - price")
    assert same("5 < price", "price > 5") and same("NOT (price = 1)", "price <> 1")
    assert same("order_status IN ('a')", "order_status = 'a'") and not same("SUM(price)", "AVG(price)")


# -- invariants -----------------------------------------------------------------------------

def test_invariants():
    schema = {"t": ["gross", "disc", "net", "delivered", "total", "rate"]}

    def contract(mid, expr, invariants):
        return validate_contract({"metric_id": mid, "description": "a metric", "expression": expr,
                                  "grain": "row", "owner": "x", "invariants": invariants}, schema)

    cs = [contract("net", "SUM(t.net)", [{"kind": "sum_of", "parts": ["gross"], "minus": ["disc"]}]),
          contract("delivered", "SUM(t.delivered)", [{"kind": "at_most", "other_metric": "total"}]),
          contract("rate", "AVG(t.rate)", [{"kind": "range", "min": 0, "max": 1}])]
    cols = {"net": 0, "gross": 1, "disc": 2, "delivered": 3, "total": 4, "rate": 5}
    good = ExecutionResult("ok", rows=((90.0, 100.0, 10.0, 3, 5, 0.6), (None, 1, 1, 1, 1, None)))
    assert {c.status for c in check_invariants(cs, cols, good)} == {"passed"}
    bad = ExecutionResult("ok", rows=((95.0, 100.0, 10.0, 6, 5, 1.4),))
    by = {c.name: c for c in check_invariants(cs, cols, bad)}
    assert all(c.status == "failed" for c in by.values()) and len(by) == 3
    assert "1.4 outside [0.0, 1.0]" in by["invariant:rate:range"].detail
    partial = check_invariants(cs, {"net": 0, "rate": 5}, good)
    assert {c.name: c.status for c in partial}["invariant:net:sum_of"] == "skipped"
    with pytest.raises(ValueError):
        contract("x", "SUM(t.net)", [{"kind": "at_most", "other_metric": "x"}])       # itself
    with pytest.raises(ValueError):
        contract("x", "SUM(t.net)", [{"kind": "range"}])                              # no bound


def test_invariants_run_on_permitted_results(tmp_path):
    db = make_shop_db(tmp_path)
    neg = validate_contract({**SHOP_CONTRACTS[0].model_dump(), "invariants": [{"kind": "range", "max": 100}]},
                            SHOP_SCHEMA)
    ins = inputs(contracts=[neg, SHOP_CONTRACTS[1]])
    sql = f"SELECT SUM(oi.price + oi.freight_value) {JOIN} WHERE o.order_status = 'delivered'"
    ev = evaluate_sql(sql, ins, ["net_revenue"], lambda q: execute_query(q, db))
    assert ev.execution.rows == ((385.0,),)
    d = decide(ev.checks, required_checks(True))
    assert d.decision == "REVIEW" and any("invariant:net_revenue:range" in r for r in d.reasons)


# -- restricted execution ---------------------------------------------------------------------

def test_execution_needs_a_passing_policy_report_and_caps_rows(tmp_path):
    db = make_shop_db(tmp_path)
    ran = []
    blocked = check_policy("SELECT email FROM customers", inputs().policy_inputs(), "sqlite")
    with pytest.raises(ExecutionRefused):
        execute_permitted(blocked, ran.append, "sqlite")
    assert ran == []

    capped = TrustInputs.from_policy(SHOP_SCHEMA, SHOP_POLICY.model_copy(update={"max_rows": 2}), MEMBER, [],
                                     "sqlite")
    ev = evaluate_sql("SELECT order_id FROM order_items", capped, [], lambda q: execute_query(q, db))
    assert len(ev.execution.rows) == 2 and ev.execution.truncated
    assert {c.name: c.status for c in ev.checks}["complete_result"] == "failed"


def test_a_database_refusal_is_a_block():
    ev = evaluate_sql("SELECT order_id FROM orders", inputs(), [],
                      lambda q: ExecutionResult("blocked", error="not authorized"))
    assert decide(ev.checks).decision == "BLOCK"


# -- regressions from the second-opinion review -----------------------------------------------

@pytest.mark.parametrize("sql, dialect", [
    ("SELECT table_to_xml('payroll', true, false, '')", "postgres"),     # reads a whole table as XML
    ("SELECT current_setting('app.current_org_id')", "postgres"),        # reads server settings
    ("SELECT * FROM json_each('[1]')", "sqlite"),                         # table function
    ("SELECT * FROM pragma_table_info('payroll')", "sqlite"),             # schema of a hidden table
    ("SELECT load_extension('x')", "sqlite"),
])
def test_only_allowlisted_functions(sql, dialect):
    ins = TrustInputs.from_policy(SHOP_SCHEMA, SHOP_POLICY, MEMBER, SHOP_CONTRACTS, dialect)
    by = {c.name: c for c in assess(sql, ins, []).checks}
    bad = by.get("allowed_functions") or by["read_only_sql"]
    assert bad.status == "failed" and bad.severity == "block", by


@pytest.mark.parametrize("on, severity", [
    ("ON NOT (oi.order_id = o.order_id)", "block"),
    ("ON oi.order_id = o.order_id OR 1 = 1", "block"),
    ("ON oi.price = o.order_id", "review"),
])
def test_join_conditions_must_be_a_real_equality(on, severity):
    c = checks_of(f"SELECT SUM(oi.price + oi.freight_value) FROM order_items oi JOIN orders o {on} "
                  "WHERE o.order_status = 'delivered'")["joins"]
    assert c.status == "failed" and c.severity == severity, c


def test_joins_through_using_and_ctes_are_checked():
    ok = checks_of("SELECT COUNT(*) FROM order_items JOIN orders USING (order_id)", metrics=())
    assert ok["joins"].status == "passed", ok["joins"]
    bad = checks_of("SELECT COUNT(*) FROM orders JOIN customers USING (customer_id)",
                    metrics=(), policy=DataPolicy(approved_joins=("order_items.order_id = orders.order_id",)))
    assert bad["joins"].status == "failed"
    via_cte = checks_of("WITH c AS (SELECT customer_id AS k FROM customers) "
                        "SELECT COUNT(*) FROM orders o JOIN c ON o.customer_id = c.k", metrics=())
    assert via_cte["joins"].status == "passed", via_cte["joins"]        # traced to customers.customer_id
    computed = checks_of("WITH c AS (SELECT customer_state || 'x' AS k FROM customers) "
                         "SELECT COUNT(*) FROM orders o JOIN c ON o.customer_id = c.k", metrics=())
    assert computed["joins"].status == "failed" and "computed" in computed["joins"].detail


def test_a_self_join_is_not_a_comparison_with_itself():
    sql = "SELECT COUNT(*) FROM orders o1 JOIN orders o2 ON o1.customer_id = o2.customer_id"
    pol = DataPolicy(approved_joins=("orders.customer_id = orders.customer_id",))
    assert checks_of(sql, metrics=(), policy=pol)["tautologies"].status == "passed"


def test_bounds_and_the_database_side_row_cap():
    from verdict.trust.execute import bounded_sql

    pg = TrustInputs.from_policy(SHOP_SCHEMA, SHOP_POLICY, MEMBER, [], "postgres")
    assert {c.name: c for c in assess("SELECT order_id FROM orders FETCH FIRST 5 ROWS ONLY", pg, []).checks}["query_bounds"].status \
        == "passed"
    assert checks_of("SELECT order_id FROM orders LIMIT -1", metrics=())["query_bounds"].status == "failed"
    assert bounded_sql("SELECT a FROM t ORDER BY a", 1000, "sqlite") == "SELECT a FROM t ORDER BY a LIMIT 1001"
    assert bounded_sql("SELECT a FROM t LIMIT 5", 1000, "sqlite") == "SELECT a FROM t LIMIT 5"
    assert bounded_sql("SELECT a FROM t LIMIT -1", 1000, "sqlite").endswith("LIMIT 1001")
    assert bounded_sql("SELECT a FROM t UNION SELECT b FROM u", 10, "sqlite").endswith("LIMIT 11")


@pytest.mark.parametrize("select", [
    "SUM(oi.price + oi.freight_value) * 0",
    "-SUM(oi.price + oi.freight_value)",
    "CASE WHEN 1 = 0 THEN SUM(oi.price + oi.freight_value) ELSE 999 END",
])
def test_the_metric_must_be_what_the_query_returns(select):
    c = checks_of(f"SELECT {select} {JOIN} WHERE o.order_status = 'delivered'")
    assert c["contract_expression"].status == "failed", c


@pytest.mark.parametrize("sql", [
    # one branch unfiltered
    (f"SELECT SUM(oi.price + oi.freight_value) {JOIN} WHERE o.order_status = 'delivered' "
     f"UNION ALL SELECT SUM(oi.price + oi.freight_value) {JOIN}"),
    # HAVING does not filter rows
    f"SELECT SUM(oi.price + oi.freight_value) {JOIN} HAVING o.order_status = 'delivered'",
    # the filter narrows a CTE joined in, not the rows summed
    ("WITH d AS (SELECT customer_id FROM orders WHERE order_status = 'delivered') "
     f"SELECT SUM(oi.price + oi.freight_value) {JOIN} JOIN d ON d.customer_id = o.customer_id"),
])
def test_filters_outside_the_metrics_lineage_do_not_count(sql):
    assert checks_of(sql)["contract_filters"].status == "failed"


@pytest.mark.parametrize("cond", [
    "a LIKE '%'", "a = 'x' AND a = 'y'", "a > 5 AND a < 3", "a > 5 AND a <= 5", "a BETWEEN 10 AND 5",
])
def test_more_tautologies_and_contradictions(cond):
    tree = sqlglot.parse_one(f"SELECT 1 WHERE {cond}").args["where"].this
    assert tautology_problems(tree, lambda c: c.name), cond


def test_a_skipped_check_does_not_count_as_passed():
    ok = [passed(n, "policy") for n in required_checks(False)]
    d = decide([*ok, skipped("joins", "policy", "not applicable")])
    assert d.decision == "REVIEW" and "joins" in d.missing


def test_two_invariants_of_one_kind_are_two_checks():
    c = validate_contract({"metric_id": "rate", "description": "a rate", "expression": "AVG(t.r)",
                           "grain": "row", "owner": "x",
                           "invariants": [{"kind": "range", "min": 0}, {"kind": "range", "max": 1}]},
                          {"t": ["r"]})
    out = check_invariants([c], {"rate": 0}, ExecutionResult("ok", rows=((1.5,),)))
    assert {x.name: x.status for x in out} == {"invariant:rate:range:1": "passed", "invariant:rate:range:2": "failed"}
