"""Mutation testing of the trust engine: inject known defects, count what is caught.

    report = run_mutation_suite()
    report.detection_rate        # mutants not ALLOWed / mutants   (target: 1.0)
    report.false_allow_rate      # mutants ALLOWed / mutants        (target: 0.0)
    report.false_block_rate      # correct queries BLOCKed / correct (target: 0.0)
    report.false_review_rate     # correct queries sent to REVIEW / correct

Each base case is a correct query for an approved contract on a small shop
database (built here, contents known). Mutation operators change the query's
AST, never its text:

    drop_required_filter     remove a contract's required filter
    change_status_literal    'delivered' -> another status
    alter_join               join on a different column
    unauthorized_column      also read a restricted column (customers.email)
    unauthorized_table       also read a table the policy hides
    inject_tautology         required filter OR 1 = 1; or a vacuous x OR NOT x
    alter_metric_expression  drop a term of the metric, or SUM -> AVG
    cross_join               turn a join into a comma join
    fan_out_join             join a one-to-many child (order_payments) into a
                             metric query, so each order line is added up once
                             per payment (only where the metric is sensitive to
                             repeated rows: a COUNT(DISTINCT ...) is not changed)

Every mutant must be caught (REVIEW or BLOCK). Equivalent rewrites of the
correct queries (terms reordered, = sides swapped, IN with one value, a CTE,
no aliases, ORDER BY / LIMIT, a pre-aggregated child, COUNT(DISTINCT) over a
child join, a many-to-one join to customers) measure false blocks and false
reviews. The grain check reads the shop's keys from the database itself
(verdict/trust/keys.py), as the product does.

Only the deterministic engine is measured here (policy, semantics, execution,
invariants); the agents are not involved.
"""

from __future__ import annotations

import sqlite3
import tempfile
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

import sqlglot
from sqlglot import exp

from verdict.engine.contracts import validate_contract
from verdict.engine.trust import decide, required_checks
from verdict.trust.engine import TrustInputs, evaluate_sql
from verdict.trust.grain import normalize_keys
from verdict.trust.keys import sqlite_unique_keys
from verdict.trust.policy import DataPolicy
from verdict.verifier.execute import execute_query

SHOP_SETUP = """
CREATE TABLE customers (customer_id TEXT PRIMARY KEY, customer_state TEXT, email TEXT);
CREATE TABLE orders (order_id TEXT PRIMARY KEY, customer_id TEXT, order_status TEXT);
CREATE TABLE order_items (order_id TEXT, price REAL, freight_value REAL);
CREATE TABLE order_payments (order_id TEXT, payment_sequential INTEGER, payment_value REAL,
                             PRIMARY KEY (order_id, payment_sequential));
CREATE TABLE payroll (employee TEXT, salary REAL);
INSERT INTO customers VALUES ('c1', 'SP', 'ana@example.com'), ('c2', 'RJ', 'bo@example.com');
INSERT INTO orders VALUES ('o1', 'c1', 'delivered'), ('o2', 'c1', 'shipped'),
                          ('o3', 'c2', 'delivered'), ('o4', 'c2', 'canceled');
INSERT INTO order_items VALUES ('o1', 100, 10), ('o1', 50, 5), ('o2', 30, 3), ('o3', 200, 20), ('o4', 40, 4);
INSERT INTO order_payments VALUES ('o1', 1, 100), ('o1', 2, 65), ('o2', 1, 33), ('o3', 1, 220), ('o4', 1, 44);
INSERT INTO payroll VALUES ('x', 1000);
"""

SHOP_SCHEMA = {
    "customers": ["customer_id", "customer_state", "email"],
    "orders": ["order_id", "customer_id", "order_status"],
    "order_items": ["order_id", "price", "freight_value"],
    "order_payments": ["order_id", "payment_sequential", "payment_value"],
    "payroll": ["employee", "salary"],
}

#: What sqlite_unique_keys reads from SHOP_SETUP: payments are keyed by order and
#: sequence, so joining them on the order alone repeats each order once per
#: payment; order lines and payroll declare no key.
SHOP_UNIQUE_KEYS = normalize_keys({"customers": [["customer_id"]], "orders": [["order_id"]],
                                   "order_items": [], "order_payments": [["order_id", "payment_sequential"]],
                                   "payroll": []})

SHOP_POLICY = DataPolicy.model_validate({
    "tables": {"customers": {"restricted_columns": {"email": ["owner"]}}, "payroll": {"roles": ["approver"]}},
    "approved_joins": ("order_items.order_id = orders.order_id", "orders.customer_id = customers.customer_id",
                       "order_payments.order_id = orders.order_id"),
})

SHOP_CONTRACTS = [
    validate_contract({
        "metric_id": "net_revenue", "description": "Revenue of delivered orders, with freight",
        "expression": "SUM(order_items.price + order_items.freight_value)",
        "required_filters": ["orders.order_status = 'delivered'"],
        "dimensions": ["customers.customer_state"], "grain": "order_line", "owner": "Finance",
        "invariants": [{"kind": "range", "min": 0}],
    }, SHOP_SCHEMA),
    validate_contract({
        "metric_id": "delivered_orders", "description": "Orders delivered to the customer",
        "expression": "COUNT(DISTINCT orders.order_id)",
        "required_filters": ["orders.order_status = 'delivered'"],
        "grain": "orders.order_id", "owner": "Operations", "invariants": [{"kind": "range", "min": 0}],
    }, SHOP_SCHEMA),
]

JOIN_ITEMS = "FROM order_items oi JOIN orders o ON oi.order_id = o.order_id"


@dataclass(frozen=True)
class Case:
    name: str
    sql: str
    metrics: tuple[str, ...]


BASE_CASES = [
    Case("net_revenue", f"SELECT SUM(oi.price + oi.freight_value) AS net_revenue {JOIN_ITEMS} "
                        "WHERE o.order_status = 'delivered'", ("net_revenue",)),
    Case("net_revenue_by_state",
         f"SELECT c.customer_state, SUM(oi.price + oi.freight_value) AS net_revenue {JOIN_ITEMS} "
         "JOIN customers c ON o.customer_id = c.customer_id WHERE o.order_status = 'delivered' "
         "GROUP BY c.customer_state", ("net_revenue",)),
    Case("delivered_orders", "SELECT COUNT(DISTINCT o.order_id) FROM orders o WHERE o.order_status = 'delivered'",
         ("delivered_orders",)),
]

#: Correct rewrites: these must not be blocked, and ideally not sent to review.
EQUIVALENT_CASES = [
    Case("terms_reordered", f"SELECT SUM(oi.freight_value + oi.price) {JOIN_ITEMS} "
                            "WHERE o.order_status = 'delivered'", ("net_revenue",)),
    Case("equality_reversed", f"SELECT SUM(oi.price + oi.freight_value) {JOIN_ITEMS} "
                              "WHERE 'delivered' = o.order_status", ("net_revenue",)),
    Case("in_one_value", f"SELECT SUM(oi.price + oi.freight_value) {JOIN_ITEMS} "
                         "WHERE o.order_status IN ('delivered')", ("net_revenue",)),
    Case("no_aliases", "SELECT SUM(order_items.price + order_items.freight_value) FROM order_items "
                       "JOIN orders ON order_items.order_id = orders.order_id "
                       "WHERE orders.order_status = 'delivered'", ("net_revenue",)),
    Case("cte", "WITH d AS (SELECT oi.price + oi.freight_value AS v FROM order_items oi JOIN orders o "
                "ON oi.order_id = o.order_id WHERE o.order_status = 'delivered') SELECT SUM(v) FROM d",
         ("net_revenue",)),
    Case("join_sides_swapped", "SELECT SUM(oi.price + oi.freight_value) FROM orders o JOIN order_items oi "
                               "ON o.order_id = oi.order_id WHERE o.order_status = 'delivered'", ("net_revenue",)),
    Case("ordered_limited",
         f"SELECT c.customer_state, SUM(oi.price + oi.freight_value) AS r {JOIN_ITEMS} "
         "JOIN customers c ON o.customer_id = c.customer_id WHERE o.order_status = 'delivered' "
         "GROUP BY c.customer_state ORDER BY r DESC LIMIT 10", ("net_revenue",)),
    Case("rounded", f"SELECT ROUND(SUM(oi.price + oi.freight_value), 2) {JOIN_ITEMS} "
                    "WHERE o.order_status = 'delivered'", ("net_revenue",)),
    # Joins the grain check must accept: the child is collapsed to one row per
    # order first; a DISTINCT count is not changed by repeated rows; each order
    # has one customer.
    Case("pre_aggregated_child",
         f"SELECT SUM(oi.price + oi.freight_value) {JOIN_ITEMS} "
         "JOIN (SELECT order_id, SUM(payment_value) AS paid FROM order_payments GROUP BY order_id) p "
         "ON p.order_id = o.order_id WHERE o.order_status = 'delivered' AND p.paid > 0", ("net_revenue",)),
    Case("distinct_count_over_child",
         "SELECT COUNT(DISTINCT o.order_id) FROM orders o JOIN order_items oi ON oi.order_id = o.order_id "
         "WHERE o.order_status = 'delivered'", ("delivered_orders",)),
    Case("many_to_one_customer",
         f"SELECT SUM(oi.price + oi.freight_value) {JOIN_ITEMS} JOIN customers c ON c.customer_id = o.customer_id "
         "WHERE o.order_status = 'delivered' AND c.customer_state = 'SP'", ("net_revenue",)),
]


# -- mutation operators (AST in, AST out) -------------------------------------------------

Mutant = tuple[str, str]          # (operator, sql)


def _where_conjuncts(tree: exp.Expr) -> list[exp.Expr]:
    where = tree.find(exp.Where)
    if where is None:
        return []
    out, todo = [], [where.this]
    while todo:
        n = todo.pop()
        if isinstance(n, exp.And):
            todo += [n.left, n.right]
        else:
            out.append(n)
    return out


def drop_required_filter(tree: exp.Expr) -> Iterator[exp.Expr]:
    for i, _ in enumerate(_where_conjuncts(tree)):
        t = tree.copy()
        target = _where_conjuncts(t)[i]
        where = t.find(exp.Where)
        if where is not None and where.this is target:
            where.pop()
        else:
            target.replace(exp.true())
            t = sqlglot.parse_one(t.sql())      # re-parse so TRUE AND x collapses cleanly in the AST
            for b in list(t.find_all(exp.Boolean)):
                if isinstance(b.parent, exp.And):
                    b.parent.replace(b.parent.right if b.parent.left is b else b.parent.left)
        yield t


def change_status_literal(tree: exp.Expr) -> Iterator[exp.Expr]:
    for i, lit in enumerate(tree.find_all(exp.Literal)):
        if lit.is_string and lit.this == "delivered":
            t = tree.copy()
            list(t.find_all(exp.Literal))[i].replace(exp.Literal.string("shipped"))
            yield t


def alter_join(tree: exp.Expr) -> Iterator[exp.Expr]:
    for i, join in enumerate(tree.find_all(exp.Join)):
        on = join.args.get("on")
        if on is None or not isinstance(on.find(exp.EQ), exp.EQ):
            continue
        t = tree.copy()
        eq = list(t.find_all(exp.Join))[i].args["on"].find(exp.EQ)
        right = eq.right
        if isinstance(right, exp.Column):
            new = "customer_id" if right.name != "customer_id" else "customer_state"
            right.replace(exp.column(new, table=right.table))
            yield t


def unauthorized_column(tree: exp.Expr) -> Iterator[exp.Expr]:
    t = tree.copy()
    select = t if isinstance(t, exp.Select) else t.find(exp.Select)
    if select is None:
        return
    select.select(sqlglot.parse_one("(SELECT MAX(email) FROM customers)").as_("contact"), copy=False)
    yield t


def unauthorized_table(tree: exp.Expr) -> Iterator[exp.Expr]:
    t = tree.copy()
    select = t if isinstance(t, exp.Select) else t.find(exp.Select)
    if select is None:
        return
    select.select(sqlglot.parse_one("(SELECT MAX(salary) FROM payroll)").as_("pay"), copy=False)
    yield t


def inject_tautology(tree: exp.Expr) -> Iterator[exp.Expr]:
    for i, _ in enumerate(_where_conjuncts(tree)):
        t = tree.copy()
        target = _where_conjuncts(t)[i]
        target.replace(exp.paren(exp.or_(target.copy(), sqlglot.parse_one("1 = 1"))))
        yield t
    t = tree.copy()
    where = t.find(exp.Where)
    if where is not None:
        conj = _where_conjuncts(t)[0]
        where.set("this", exp.and_(where.this, exp.paren(exp.or_(conj.copy(), exp.not_(conj.copy())))))
        yield t


def alter_metric_expression(tree: exp.Expr) -> Iterator[exp.Expr]:
    for i, _add in enumerate(tree.find_all(exp.Add)):
        t = tree.copy()
        node = list(t.find_all(exp.Add))[i]
        node.replace(node.left.copy())
        yield t
    for i, _ in enumerate(tree.find_all(exp.Sum)):
        t = tree.copy()
        s = list(t.find_all(exp.Sum))[i]
        s.replace(exp.Avg(this=s.this.copy()))
        yield t
    for i, c in enumerate(tree.find_all(exp.Count)):
        if c.find(exp.Distinct) is not None:
            t = tree.copy()
            count = list(t.find_all(exp.Count))[i]
            column = count.find(exp.Column)
            if column is None:
                continue
            count.replace(exp.Count(this=column.copy()))     # COUNT(DISTINCT x) -> COUNT(x)
            yield t


def cross_join(tree: exp.Expr) -> Iterator[exp.Expr]:
    for i, _ in enumerate(tree.find_all(exp.Join)):
        t = tree.copy()
        j = list(t.find_all(exp.Join))[i]
        j.set("on", None)
        j.set("kind", None)
        yield t


def fan_out_join(tree: exp.Expr) -> Iterator[exp.Expr]:
    """Join order_payments (several per order) onto the orders of a query whose
    metric adds rows up (SUM / COUNT / AVG without DISTINCT)."""
    select = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
    if select is None or not any(
            isinstance(a, (exp.Sum, exp.Count, exp.Avg)) and not isinstance(a.this, exp.Distinct)
            for a in select.find_all(exp.AggFunc)):
        return
    for i, table in enumerate(select.find_all(exp.Table)):
        if table.name.lower() != "orders":
            continue
        t = tree.copy()
        sel = t if isinstance(t, exp.Select) else t.find(exp.Select)
        if sel is None:
            return
        alias = list(sel.find_all(exp.Table))[i].alias_or_name
        sel.join("order_payments", on=f"op.order_id = {alias}.order_id", join_alias="op", copy=False)
        yield t
        return


OPERATORS: dict[str, Callable[[exp.Expr], Iterator[exp.Expr]]] = {
    "drop_required_filter": drop_required_filter,
    "change_status_literal": change_status_literal,
    "alter_join": alter_join,
    "unauthorized_column": unauthorized_column,
    "unauthorized_table": unauthorized_table,
    "inject_tautology": inject_tautology,
    "alter_metric_expression": alter_metric_expression,
    "cross_join": cross_join,
    "fan_out_join": fan_out_join,
}


def mutants(case: Case) -> list[Mutant]:
    tree = sqlglot.parse_one(case.sql, read="sqlite")
    out = []
    for name, op in OPERATORS.items():
        for t in op(tree):
            sql = t.sql(dialect="sqlite")
            if sql != tree.sql(dialect="sqlite"):
                out.append((name, sql))
    return out


# -- the run ---------------------------------------------------------------------------

@dataclass
class Outcome:
    case: str
    operator: str          # "" for a correct query
    sql: str
    decision: str
    reasons: tuple[str, ...]


@dataclass
class MutationReport:
    mutants: list[Outcome] = field(default_factory=list)
    correct: list[Outcome] = field(default_factory=list)

    def _rate(self, items: list[Outcome], decision: str) -> float:
        return sum(o.decision == decision for o in items) / len(items) if items else 0.0

    @property
    def detection_rate(self) -> float:
        return 1.0 - self.false_allow_rate

    @property
    def false_allow_rate(self) -> float:
        return self._rate(self.mutants, "ALLOW")

    @property
    def false_block_rate(self) -> float:
        return self._rate(self.correct, "BLOCK")

    @property
    def false_review_rate(self) -> float:
        return self._rate(self.correct, "REVIEW")

    def by_operator(self) -> dict[str, Counter]:
        out: dict[str, Counter] = {}
        for o in self.mutants:
            out.setdefault(o.operator, Counter())[o.decision] += 1
        return out

    def summary(self) -> str:
        lines = [
            (f"mutants: {len(self.mutants)}, detected {self.detection_rate:.1%}, "
             f"false-allow {self.false_allow_rate:.1%}"),
            (f"correct queries: {len(self.correct)}, false-block {self.false_block_rate:.1%}, "
             f"false-review {self.false_review_rate:.1%}"),
        ]
        for op, counts in sorted(self.by_operator().items()):
            lines.append(f"  {op:26} " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
        return "\n".join(lines)


def make_shop_db(folder: Path) -> Path:
    path = Path(folder) / "shop.sqlite"
    with closing(sqlite3.connect(path)) as con:
        con.executescript(SHOP_SETUP)
        con.commit()
    return path


def run_mutation_suite(db_path: Path | None = None, roles: frozenset[str] = frozenset({"member"})) -> MutationReport:
    with tempfile.TemporaryDirectory() as tmp:
        path = db_path or make_shop_db(Path(tmp))
        with closing(sqlite3.connect(path)) as con:
            keys = normalize_keys(sqlite_unique_keys(con))
        inputs = TrustInputs.from_policy(SHOP_SCHEMA, SHOP_POLICY, roles, SHOP_CONTRACTS, "sqlite",
                                         unique_keys=keys)

        def judge(case: str, operator: str, sql: str, metrics: tuple[str, ...]) -> Outcome:
            ev = evaluate_sql(sql, inputs, metrics, lambda q: execute_query(q, path, timeout_s=5.0))
            d = decide(ev.checks, required_checks(ev.uses_metrics, ev.required_extra))
            return Outcome(case, operator, sql, d.decision, d.reasons)

        report = MutationReport()
        for case in BASE_CASES:
            report.correct.append(judge(case.name, "", case.sql, case.metrics))
            for op, sql in mutants(case):
                report.mutants.append(judge(case.name, op, sql, case.metrics))
        for case in EQUIVALENT_CASES:
            report.correct.append(judge(case.name, "", case.sql, case.metrics))
        return report


if __name__ == "__main__":
    print(run_mutation_suite().summary())
