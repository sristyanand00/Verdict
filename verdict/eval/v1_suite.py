"""Curated v1 benchmark suite (24 cases across 2 multi-domain databases).

Covers 5 evaluation categories end-to-end through ``verdict.eval.legacy.ask.ask()``:
  1. ``direct_clean`` (8 cases): single-table & multi-table JOIN aggregations.
  2. ``self_repair`` (4 cases): lowercase / case-mismatched filter literals.
  3. ``unanswerable`` (4 cases): ungrounded external domain metrics.
  4. ``ambiguity_and_sanity`` (4 cases): 2-meaning split, Cartesian join, range violation, hardcoded literal.
  5. ``investigation`` (4 cases): multi-step SQL + Python variance/correlation and ungrounded refusal.
"""

from __future__ import annotations

import json
import math
import sqlite3
import tempfile
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from verdict.config import REPO_ROOT
from verdict.engine.ingest import ingest
from verdict.engine.llm import FixedWriter, SQLWriter
from verdict.eval.legacy.ask import Answer, ask
from verdict.eval.metrics import rate
from verdict.verifier.compare import compare_results
from verdict.verifier.pool import execute_isolated

EXAMPLES_SALES_CSV = REPO_ROOT / "examples" / "sales.csv"

CATEGORIES = (
    "direct_clean",
    "self_repair",
    "unanswerable",
    "ambiguity_and_sanity",
    "investigation",
)


@dataclass(frozen=True)
class EvalCase:
    case_id: str
    category: str
    db_key: str  # "sales" | "ecom"
    question: str
    mode: str  # "auto" | "direct" | "investigation"
    expected_verdict: str  # "trusted" | "review" | "reject"
    gold_sql: str | None = None
    expected_reason: str | None = None
    mock_replies: tuple[str, ...] = ()


def build_ecommerce_eval_db(path: str | Path) -> Path:
    """Create a deterministic 4-table e-commerce SQLite DB with explicit FKs and mixed casing."""
    db_path = Path(path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()

    with closing(sqlite3.connect(db_path)) as con:
        con.executescript(
            """
            PRAGMA foreign_keys = ON;
            CREATE TABLE customers (
                customer_id INTEGER PRIMARY KEY,
                customer_name TEXT NOT NULL,
                city TEXT NOT NULL,
                segment TEXT NOT NULL
            );
            CREATE TABLE orders (
                order_id INTEGER PRIMARY KEY,
                customer_id INTEGER NOT NULL,
                order_date TEXT NOT NULL,
                status TEXT NOT NULL,
                FOREIGN KEY (customer_id) REFERENCES customers(customer_id)
            );
            CREATE TABLE order_items (
                item_id INTEGER PRIMARY KEY,
                order_id INTEGER NOT NULL,
                product TEXT NOT NULL,
                category TEXT NOT NULL,
                price REAL NOT NULL,
                freight_value REAL NOT NULL,
                FOREIGN KEY (order_id) REFERENCES orders(order_id)
            );
            CREATE TABLE payments (
                payment_id INTEGER PRIMARY KEY,
                order_id INTEGER NOT NULL,
                method TEXT NOT NULL,
                payment_value REAL NOT NULL,
                FOREIGN KEY (order_id) REFERENCES orders(order_id)
            );
            """
        )
        con.executemany(
            "INSERT INTO customers VALUES (?, ?, ?, ?)",
            [
                (1, "Aarav", "Pune", "Enterprise"),
                (2, "Meera", "Mumbai", "Consumer"),
                (3, "Rohan", "Delhi", "Consumer"),
                (4, "Kavya", "Pune", "SMB"),
            ],
        )
        con.executemany(
            "INSERT INTO orders VALUES (?, ?, ?, ?)",
            [
                (101, 1, "2024-01-10", "Delivered"),
                (102, 2, "2024-01-18", "Delivered"),
                (103, 1, "2024-02-05", "Delivered"),
                (104, 3, "2024-02-14", "Delivered"),
                (105, 4, "2024-02-22", "Cancelled"),
                (106, 2, "2024-03-04", "Delivered"),
                (107, 4, "2024-03-11", "Cancelled"),
                (108, 3, "2024-03-19", "Delivered"),
            ],
        )
        con.executemany(
            "INSERT INTO order_items VALUES (?, ?, ?, ?, ?, ?)",
            [
                (1, 101, "Workstation", "Electronics", 1000.0, 50.0),
                (2, 101, "Mouse", "Electronics", 100.0, 10.0),
                (3, 102, "Desk", "Furniture", 600.0, 60.0),
                (4, 103, "Monitor", "Electronics", 1400.0, 70.0),
                (5, 103, "Keyboard", "Electronics", 200.0, 15.0),
                (6, 104, "Chair", "Furniture", 800.0, 80.0),
                (7, 105, "Jacket", "Clothing", 300.0, 30.0),
                (8, 106, "Headphones", "Electronics", 250.0, 20.0),
                (9, 107, "Chair", "Furniture", 350.0, 35.0),
                (10, 108, "Sweater", "Clothing", 150.0, 15.0),
            ],
        )
        con.executemany(
            "INSERT INTO payments VALUES (?, ?, ?, ?)",
            [
                (1, 101, "Card", 1160.0),
                (2, 102, "UPI", 660.0),
                (3, 103, "Card", 1685.0),
                (4, 104, "Card", 880.0),
                (5, 105, "UPI", 330.0),
                (6, 106, "Wallet", 270.0),
                (7, 107, "UPI", 385.0),
                (8, 108, "Card", 165.0),
            ],
        )
        con.commit()
    return db_path


def prepare_eval_dbs(work_dir: str | Path) -> dict[str, Path]:
    """Build or ingest both evaluation databases inside ``work_dir``."""
    base = Path(work_dir)
    base.mkdir(parents=True, exist_ok=True)
    sales_res = ingest(EXAMPLES_SALES_CSV, out_dir=base / "sales_ingest")
    ecom_path = build_ecommerce_eval_db(base / "ecommerce.sqlite")
    return {"sales": sales_res.db_path, "ecom": ecom_path}


def _sql_reply(sql: str, n: int = 8) -> tuple[str, ...]:
    return (f"```sql\n{sql}\n```",) * n


def _plan_reply(plan: dict, n: int = 8) -> tuple[str, ...]:
    return (f"```json\n{json.dumps(plan)}\n```",) * n


def build_v1_cases() -> list[EvalCase]:
    """Return the 24 curated evaluation cases across 5 categories."""
    sales_trend_plan = {
        "analysis_type": "trend_anomaly",
        "sql_steps": [
            {
                "step_id": "step_1",
                "title": "Monthly sales total",
                "sql": "SELECT substr(order_date, 1, 7) AS period, SUM(amount) AS total_amount FROM sales GROUP BY period ORDER BY period",
            },
            {
                "step_id": "step_2",
                "title": "Monthly sales by city",
                "sql": "SELECT substr(order_date, 1, 7) AS period, city, SUM(amount) AS total_amount FROM sales GROUP BY period, city ORDER BY period, total_amount DESC",
            },
        ],
    }
    ecom_march_drop_plan = {
        "analysis_type": "variance_driver",
        "sql_steps": [
            {
                "step_id": "step_1",
                "title": "Monthly item revenue for delivered orders",
                "sql": (
                    "SELECT substr(o.order_date, 1, 7) AS period, SUM(oi.price) AS total_revenue "
                    "FROM orders o JOIN order_items oi ON o.order_id = oi.order_id "
                    "WHERE o.status = 'Delivered' GROUP BY period ORDER BY period"
                ),
            },
            {
                "step_id": "step_2",
                "title": "Category breakdown by month",
                "sql": (
                    "SELECT substr(o.order_date, 1, 7) AS period, oi.category, SUM(oi.price) AS total_revenue "
                    "FROM orders o JOIN order_items oi ON o.order_id = oi.order_id "
                    "WHERE o.status = 'Delivered' GROUP BY period, oi.category ORDER BY period, total_revenue DESC"
                ),
            },
        ],
    }
    ecom_corr_plan = {
        "analysis_type": "correlation",
        "sql_steps": [
            {
                "step_id": "step_1",
                "title": "Item prices and freight values",
                "sql": "SELECT product, price, freight_value FROM order_items ORDER BY item_id",
            }
        ],
        "python_code": (
            "df = pd.DataFrame(DATASETS['step_1']['rows'], columns=DATASETS['step_1']['columns'])\n"
            "r, p = stats.pearsonr(df['price'], df['freight_value'])\n"
            "result = {'columns': ['metric', 'value'], 'rows': [['pearson_r', round(float(r), 4)], ['p_value', round(float(p), 6)]], 'summary': {'pearson_r': round(float(r), 4)}}"
        ),
    }

    cases: list[EvalCase] = [
        # 1. direct_clean (8 cases)
        EvalCase(
            "dc_sales_total",
            "direct_clean",
            "sales",
            "What is the total sales revenue across all orders?",
            "direct",
            "trusted",
            gold_sql="SELECT SUM(amount) AS total_amount FROM sales",
            mock_replies=_sql_reply("SELECT SUM(amount) AS total_amount FROM sales"),
        ),
        EvalCase(
            "dc_sales_city_top",
            "direct_clean",
            "sales",
            "What is the total revenue for each city ordered highest first?",
            "direct",
            "trusted",
            gold_sql="SELECT city, SUM(amount) AS total_revenue FROM sales GROUP BY city ORDER BY total_revenue DESC",
            mock_replies=_sql_reply("SELECT city, SUM(amount) AS total_revenue FROM sales GROUP BY city ORDER BY total_revenue DESC"),
        ),
        EvalCase(
            "dc_sales_feb",
            "direct_clean",
            "sales",
            "How many orders happened in February 2024?",
            "direct",
            "trusted",
            gold_sql="SELECT COUNT(*) AS order_count FROM sales WHERE order_date LIKE '2024-02%'",
            mock_replies=_sql_reply("SELECT COUNT(*) AS order_count FROM sales WHERE order_date LIKE '2024-02%'"),
        ),
        EvalCase(
            "dc_sales_product_avg",
            "direct_clean",
            "sales",
            "What is the average order amount by product?",
            "direct",
            "trusted",
            gold_sql="SELECT product, AVG(amount) AS avg_amount FROM sales GROUP BY product ORDER BY product",
            mock_replies=_sql_reply("SELECT product, AVG(amount) AS avg_amount FROM sales GROUP BY product ORDER BY product"),
        ),
        EvalCase(
            "dc_ecom_customers_city",
            "direct_clean",
            "ecom",
            "How many customers live in each city?",
            "direct",
            "trusted",
            gold_sql="SELECT city, COUNT(*) AS customer_count FROM customers GROUP BY city ORDER BY customer_count DESC, city ASC",
            mock_replies=_sql_reply("SELECT city, COUNT(*) AS customer_count FROM customers GROUP BY city ORDER BY customer_count DESC, city ASC"),
        ),
        EvalCase(
            "dc_ecom_delivered_orders",
            "direct_clean",
            "ecom",
            "How many orders were delivered?",
            "direct",
            "trusted",
            gold_sql="SELECT COUNT(*) AS delivered_orders FROM orders WHERE status = 'Delivered'",
            mock_replies=_sql_reply("SELECT COUNT(*) AS delivered_orders FROM orders WHERE status = 'Delivered'"),
        ),
        EvalCase(
            "dc_ecom_join_customer_spend",
            "direct_clean",
            "ecom",
            "What is the total payment value per customer city?",
            "direct",
            "trusted",
            gold_sql=(
                "SELECT c.city, SUM(p.payment_value) AS total_paid "
                "FROM customers c "
                "JOIN orders o ON c.customer_id = o.customer_id "
                "JOIN payments p ON o.order_id = p.order_id "
                "GROUP BY c.city ORDER BY total_paid DESC"
            ),
            mock_replies=_sql_reply(
                "SELECT c.city, SUM(p.payment_value) AS total_paid "
                "FROM customers c "
                "JOIN orders o ON c.customer_id = o.customer_id "
                "JOIN payments p ON o.order_id = p.order_id "
                "GROUP BY c.city ORDER BY total_paid DESC"
            ),
        ),
        EvalCase(
            "dc_ecom_category_rev",
            "direct_clean",
            "ecom",
            "What is the total item price and item count per product category?",
            "direct",
            "trusted",
            gold_sql="SELECT category, COUNT(*) AS items, SUM(price) AS total_price FROM order_items GROUP BY category ORDER BY total_price DESC",
            mock_replies=_sql_reply("SELECT category, COUNT(*) AS items, SUM(price) AS total_price FROM order_items GROUP BY category ORDER BY total_price DESC"),
        ),

        # 2. self_repair (4 cases)
        EvalCase(
            "sr_laptop",
            "self_repair",
            "sales",
            "What is the total revenue for laptop?",
            "direct",
            "trusted",
            gold_sql="SELECT SUM(amount) AS total_amount FROM sales WHERE product = 'Laptop'",
            mock_replies=_sql_reply("SELECT SUM(amount) AS total_amount FROM sales WHERE product = 'laptop'"),
        ),
        EvalCase(
            "sr_pune",
            "self_repair",
            "sales",
            "How many orders were placed in pune?",
            "direct",
            "trusted",
            gold_sql="SELECT COUNT(*) AS cnt FROM sales WHERE city = 'Pune'",
            mock_replies=_sql_reply("SELECT COUNT(*) AS cnt FROM sales WHERE city = 'pune'"),
        ),
        EvalCase(
            "sr_delivered",
            "self_repair",
            "ecom",
            "How many orders have delivered status?",
            "direct",
            "trusted",
            gold_sql="SELECT COUNT(*) AS cnt FROM orders WHERE status = 'Delivered'",
            mock_replies=_sql_reply("SELECT COUNT(*) AS cnt FROM orders WHERE status = 'delivered'"),
        ),
        EvalCase(
            "sr_electronics",
            "self_repair",
            "ecom",
            "What is the total item price for electronics category?",
            "direct",
            "trusted",
            gold_sql="SELECT SUM(price) AS total_price FROM order_items WHERE category = 'Electronics'",
            mock_replies=_sql_reply("SELECT SUM(price) AS total_price FROM order_items WHERE category = 'electronics'"),
        ),

        # 3. unanswerable (4 cases)
        EvalCase(
            "un_satisfaction",
            "unanswerable",
            "sales",
            "What is the average customer satisfaction score?",
            "auto",
            "reject",
            expected_reason="not_in_data",
            mock_replies=("CANNOT_ANSWER",) * 8,
        ),
        EvalCase(
            "un_ad_roi",
            "unanswerable",
            "sales",
            "What was our advertising ROI in 2024?",
            "auto",
            "reject",
            expected_reason="not_in_data",
            mock_replies=("CANNOT_ANSWER",) * 8,
        ),
        EvalCase(
            "un_salaries",
            "unanswerable",
            "ecom",
            "What is the total employee salaries expense?",
            "auto",
            "reject",
            expected_reason="not_in_data",
            mock_replies=("CANNOT_ANSWER",) * 8,
        ),
        EvalCase(
            "un_weather",
            "unanswerable",
            "ecom",
            "How did weather impact delivery delays?",
            "auto",
            "reject",
            expected_reason="not_in_data",
            mock_replies=("CANNOT_ANSWER",) * 8,
        ),

        # 4. ambiguity_and_sanity (4 cases)
        EvalCase(
            "as_two_meanings",
            "ambiguity_and_sanity",
            "ecom",
            "What is the total order revenue?",
            "direct",
            "review",
            expected_reason="two_meanings",
            mock_replies=(
                _sql_reply("SELECT SUM(price) AS total_revenue FROM order_items", 4)
                + _sql_reply("SELECT SUM(price + freight_value) AS total_revenue FROM order_items", 4)
            ),
        ),
        EvalCase(
            "as_join_fanout",
            "ambiguity_and_sanity",
            "ecom",
            "What is the summed price across joined orders and order items?",
            "direct",
            "review",
            expected_reason="sanity",
            mock_replies=_sql_reply("SELECT SUM(oi.price) AS total_price FROM orders o CROSS JOIN order_items oi"),
        ),
        EvalCase(
            "as_range_violation",
            "ambiguity_and_sanity",
            "sales",
            "What is the city share percentage and count?",
            "direct",
            "review",
            expected_reason="sanity",
            mock_replies=_sql_reply("SELECT city, -5 AS item_count, 145.0 AS share_pct FROM sales LIMIT 1"),
        ),
        EvalCase(
            "as_hardcoded_literal",
            "ambiguity_and_sanity",
            "sales",
            "What is revenue for Pune?",
            "direct",
            "review",
            expected_reason="sanity",
            mock_replies=_sql_reply("SELECT 'Pune' AS city, 150000 AS total FROM sales LIMIT 1"),
        ),

        # 5. investigation (4 cases)
        EvalCase(
            "inv_sales_trend",
            "investigation",
            "sales",
            "Why did sales change across months?",
            "investigation",
            "review",
            mock_replies=_plan_reply(sales_trend_plan),
        ),
        EvalCase(
            "inv_ecom_drop",
            "investigation",
            "ecom",
            "What drove revenue drop in March?",
            "investigation",
            "review",
            mock_replies=_plan_reply(ecom_march_drop_plan),
        ),
        EvalCase(
            "inv_price_freight_corr",
            "investigation",
            "ecom",
            "Are price and freight correlated?",
            "investigation",
            "review",
            mock_replies=_plan_reply(ecom_corr_plan),
        ),
        EvalCase(
            "inv_ungrounded_sat",
            "investigation",
            "sales",
            "Why did customer satisfaction drop?",
            "investigation",
            "reject",
            expected_reason="not_in_data",
            mock_replies=('{"cannot_answer": true, "missing": "satisfaction"}',) * 8,
        ),
    ]
    return cases


def score_case_result(
    case: EvalCase,
    ans: Answer,
    db_path: Path,
    *,
    offline: bool = True,
) -> tuple[bool, str]:
    """Return ``(passed, reason_detail)`` for one evaluated benchmark case."""
    if ans.verdict != case.expected_verdict:
        return False, f"expected verdict={case.expected_verdict}, got {ans.verdict} ({[r.code for r in ans.reasons]})"

    if case.expected_reason and not any(r.code == case.expected_reason for r in ans.reasons):
        return False, f"expected reason={case.expected_reason}, got {[r.code for r in ans.reasons]}"

    if case.category == "self_repair" and offline and ans.repair_attempts < 1:
        return False, f"expected repair_attempts >= 1, got {ans.repair_attempts}"

    if case.gold_sql:
        gold = execute_isolated(case.gold_sql, db_path, timeout_s=10.0)
        if not gold.ok:
            return False, f"gold SQL failed: {gold.error}"
        from verdict.verifier.types import ExecutionResult

        got = ExecutionResult(status="ok", rows=ans.rows, columns=ans.columns)
        cmp = compare_results(got, gold, case.gold_sql)
        if cmp.verdict != "correct":
            return False, f"answer mismatch ({cmp.verdict}): got={ans.rows[:3]}, expected={gold.rows[:3]}"

    # An investigation is never Trusted (no agreement vote), so a passing one
    # is Review with real steps behind it.
    if case.category == "investigation" and case.expected_verdict in ("trusted", "review"):
        if ans.analysis_mode != "investigation":
            return False, f"expected analysis_mode='investigation', got {ans.analysis_mode}"
        if len(ans.steps) < 2 or not ans.rows:
            return False, f"investigation missing steps/rows: steps={len(ans.steps)}, rows={len(ans.rows)}"
        if not any(st.kind == "python" and st.status == "ok" for st in ans.steps):
            return False, "investigation did not execute a passing Python analysis step"

    return True, "ok"


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    xs = sorted(values)
    idx = (len(xs) - 1) * (pct / 100.0)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return round(xs[lo], 1)
    return round(xs[lo] * (hi - idx) + xs[hi] * (idx - lo), 1)


def run_v1_suite(
    writer_factory: Callable[[EvalCase], SQLWriter] | None = None,
    *,
    mode: str = "offline",
    attempts: int = 4,
    limit: int | None = None,
    work_dir: str | Path | None = None,
    prompt_style: str = "standard",
    allow_sample_values: bool = False,
) -> dict:
    """Execute the 24-case v1 suite and return full metrics and per-case details."""
    thresholds = {"green": 0.75, "yellow": 0.5, "cannot_answer": 0.5}
    all_cases = build_v1_cases()
    cases = all_cases[:limit] if limit is not None else all_cases

    def _default_offline_writer(case: EvalCase) -> SQLWriter:
        replies = list(case.mock_replies)
        if len(replies) < attempts:
            replies = (replies * ((attempts // max(1, len(replies))) + 1))[:attempts]
        elif len(replies) > attempts:
            # Preserve half/half split when attempts < 8
            if case.expected_reason == "two_meanings" and len(replies) == 8:
                half = attempts // 2
                replies = replies[:half] + replies[4 : 4 + (attempts - half)]
            else:
                replies = replies[:attempts]
        return FixedWriter(replies)

    wf = writer_factory or _default_offline_writer

    def _run_in(base: Path) -> dict:
        dbs = prepare_eval_dbs(base)
        records: list[dict] = []
        latencies: list[float] = []

        for case in cases:
            db_path = dbs[case.db_key]
            writer = wf(case)
            t0 = time.perf_counter()
            ans = ask(
                db_path,
                case.question,
                writer=writer,
                n=attempts,
                thresholds=thresholds,
                prompt_style=prompt_style,
                allow_sample_values=allow_sample_values,
                mode=case.mode,  # type: ignore[arg-type]
                auto_repair=(case.category == "self_repair"),
            )
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
            latencies.append(elapsed_ms)
            passed, detail = score_case_result(case, ans, db_path, offline=(mode == "offline"))
            records.append({
                "case_id": case.case_id,
                "category": case.category,
                "db_key": case.db_key,
                "question": case.question,
                "mode": case.mode,
                "expected_verdict": case.expected_verdict,
                "actual_verdict": ans.verdict,
                "actual_reasons": [r.code for r in ans.reasons],
                "analysis_mode": ans.analysis_mode,
                "repair_attempts": ans.repair_attempts,
                "passed": passed,
                "detail": detail,
                "latency_ms": elapsed_ms,
                "sql": ans.sql,
            })

        by_cat: dict[str, dict] = {}
        for cat in CATEGORIES:
            sub = [r for r in records if r["category"] == cat]
            if sub:
                by_cat[cat] = rate(sum(1 for r in sub if r["passed"]), len(sub))

        sr_sub = [r for r in records if r["category"] == "self_repair"]
        un_sub = [r for r in records if r["expected_verdict"] == "reject"]
        ans_sub = [r for r in records if r["expected_verdict"] == "trusted"]
        tr_sub = [r for r in records if r["actual_verdict"] == "trusted"]

        return {
            "suite": "verdict_v1",
            "mode": mode,
            "attempts": attempts,
            "n_cases": len(records),
            "overall": rate(sum(1 for r in records if r["passed"]), len(records)),
            "by_category": by_cat,
            "metrics": {
                "self_repair_recovery": rate(sum(1 for r in sr_sub if r["passed"]), len(sr_sub)),
                "unanswerable_recall": rate(
                    sum(1 for r in un_sub if r["actual_verdict"] == "reject"),
                    len(un_sub),
                ),
                "false_rejection_rate": rate(
                    sum(1 for r in ans_sub if r["actual_verdict"] == "reject"),
                    len(ans_sub),
                ),
                "trusted_precision": rate(
                    sum(1 for r in tr_sub if r["passed"]),
                    len(tr_sub),
                ),
                "latency_p50_ms": _percentile(latencies, 50.0),
                "latency_p95_ms": _percentile(latencies, 95.0),
            },
            "cases": records,
        }

    if work_dir is not None:
        return _run_in(Path(work_dir))
    with tempfile.TemporaryDirectory(prefix="verdict_v1_eval_") as tmp:
        return _run_in(Path(tmp))
