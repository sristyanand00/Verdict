"""Tests for Phase 2 autonomous AI Data Analyst modules."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from tests.fixtures import make_tiny_db
from verdict.api.present import infer_chart_spec
from verdict.engine.ask import ask
from verdict.engine.ingest import ingest
from verdict.engine.llm import FixedWriter
from verdict.engine.narrative import Narrative, VerifiedCitation, build_narrative, verify_narrative
from verdict.engine.planner import classify_intent, run_investigation
from verdict.engine.profiler import format_profile_for_prompt, profile_database
from verdict.engine.sanity import check_sanity
from verdict.engine.schema import describe_ddl
from verdict.verifier.execute import execute_query
from verdict.verifier.python_sandbox import run_python_sandbox


EXAMPLES_SALES = Path(__file__).resolve().parent.parent / "examples" / "sales.csv"


def test_profiler_extracts_stats_distinct_values_fks_and_privacy_mode(tmp_path):
    db = make_tiny_db(tmp_path)
    p = profile_database(db, use_cache=False)
    assert len(p.tables) == 2
    assert any(r.from_table == "marks" and r.from_column == "student_id" and r.to_table == "students" for r in p.relationships)

    marks = next(t for t in p.tables if t.name == "marks")
    score_col = next(c for c in marks.columns if c.name == "score")
    assert score_col.null_pct == 25.0
    subj_col = next(c for c in marks.columns if c.name == "subject")
    assert dict(subj_col.top_values) == {"DBMS": 2, "OS": 2}

    private_ctx = format_profile_for_prompt(p, include_values=True)
    assert "DBMS" in private_ctx
    cloud_ctx = format_profile_for_prompt(p, include_values=False)
    for val in ("Priya", "Rahul", "DBMS", "OS"):
        assert val not in cloud_ctx


def test_ddl_schema_privacy_mode(tmp_path):
    db = make_tiny_db(tmp_path)
    ddl_safe = describe_ddl(db, sample_rows=0)
    assert "CREATE TABLE students" in ddl_safe
    assert "Priya" not in ddl_safe
    ddl_local = describe_ddl(db, sample_rows=2)
    assert "Priya" in ddl_local


def test_self_repair_fixes_case_mismatch_automatically(tmp_path):
    res = ingest(EXAMPLES_SALES, out_dir=tmp_path)
    # Initial writer outputs lowercase 'laptop', which returns 0 rows / empty sum.
    bad_sql = "SELECT city, SUM(amount) AS total FROM sales WHERE product = 'laptop' GROUP BY city ORDER BY total DESC LIMIT 1"
    w = FixedWriter([f"```sql\n{bad_sql}\n```"] * 8)
    ans = ask(res.db_path, "Which city sold the most laptops?", writer=w, thresholds={"green": 0.75, "yellow": 0.5, "cannot_answer": 0.5}, auto_repair=True)
    assert ans.verdict == "trusted"
    assert ans.rows == (("Pune", 110000.0),)
    assert "'Laptop'" in ans.sql
    assert ans.repair_attempts >= 1
    assert any("Laptop" in note for note in ans.repair_notes)


def test_self_repair_fixes_syntax_error_with_llm_retry(tmp_path):
    db = make_tiny_db(tmp_path)

    class TwoStageWriter:
        def __init__(self):
            self.calls = 0

        def write(self, prompt: str, n: int) -> list[str]:
            self.calls += 1
            if self.calls == 1:
                return ["```sql\nSELECT COUNT(*) FROM missing_table\n```"] * n
            return ["```sql\nSELECT COUNT(*) FROM students\n```"] * n

    w = TwoStageWriter()
    ans = ask(db, "How many students?", writer=w, thresholds={"green": 0.75, "yellow": 0.5, "cannot_answer": 0.5}, auto_repair=True)
    assert w.calls == 2
    assert ans.verdict == "trusted"
    assert ans.rows == ((3,),)
    assert ans.repair_attempts == 1


def test_sanity_detects_join_fanout_and_range_violations(tmp_path):
    db = make_tiny_db(tmp_path)
    # Cartesian join without ON
    bad_join = "SELECT SUM(s.year) FROM students s JOIN marks m"
    r_join = execute_query(bad_join, db)
    rep_join = check_sanity(bad_join, r_join, db)
    assert not rep_join.ok and rep_join.should_repair
    assert any("Cartesian" in w for w in rep_join.warnings)

    # Out-of-range percentage
    bad_pct = "SELECT 150.0 AS pass_pct"
    r_pct = execute_query(bad_pct, db)
    rep_pct = check_sanity(bad_pct, r_pct, db)
    assert not rep_pct.ok and rep_pct.should_repair

    # Negative count
    bad_cnt = "SELECT -5 AS total_count"
    r_cnt = execute_query(bad_cnt, db)
    rep_cnt = check_sanity(bad_cnt, r_cnt, db)
    assert not rep_cnt.ok and rep_cnt.should_repair


def test_python_sandbox_executes_analytics_and_blocks_hostile_code():
    res = run_python_sandbox(
        "import numpy as np\nvals = np.array([10, 20, 30])\n"
        "result = {'columns': ['mean'], 'rows': [[float(np.mean(vals))]], 'summary': {'n': 3}}",
        {},
    )
    assert res.ok and res.rows == ((20.0,),) and res.summary == {"n": 3}

    for hostile in (
        "import os\nresult = {}",
        "open('/etc/passwd').read()",
        "().__class__.__bases__[0].__subclasses__()",
        "eval('1+1')",
        "import socket\nsocket.socket()",
    ):
        bad = run_python_sandbox(hostile, {})
        assert not bad.ok, f"Hostile code was not blocked: {hostile}"


def test_planner_investigation_runs_sql_and_python(tmp_path):
    res = ingest(EXAMPLES_SALES, out_dir=tmp_path)
    assert classify_intent("Why did sales drop in February?") == "investigation"
    assert classify_intent("How many orders are there?") == "direct"

    prof = profile_database(res.db_path)
    inv = run_investigation(res.db_path, "Why did sales drop across months?", prof)
    assert len(inv.steps) >= 2
    assert any(st.kind == "sql" and st.status == "ok" for st in inv.steps)
    assert any(st.kind == "python" and st.status == "ok" for st in inv.steps)
    assert inv.rows


def test_auto_chart_and_verified_narrative():
    ts_chart = infer_chart_spec(["month", "monthly_revenue"], [["2024-01", 70000], ["2024-02", 75000]])
    assert ts_chart is not None and ts_chart["type"] == "line"

    yr_chart = infer_chart_spec(["year", "yearly_revenue"], [[2024, 150000], [2025, 220000]])
    assert yr_chart is not None and yr_chart["type"] == "line"

    bar_chart = infer_chart_spec(["city", "sales"], [["Pune", 110000], ["Mumbai", 50000]])
    assert bar_chart is not None and bar_chart["type"] == "bar"

    scatter_chart = infer_chart_spec(["price", "qty"], [[10.0, 5], [20.0, 3], [30.0, 1]])
    assert scatter_chart is not None and scatter_chart["type"] == "scatter"

    nar = build_narrative("Sales by city", ("city", "sales"), (("Pune", 110000), ("Mumbai", 50000)))
    assert nar is not None
    assert "110,000" in nar.summary
    assert verify_narrative(nar, {"main": (("city", "sales"), (("Pune", 110000), ("Mumbai", 50000)))})

    # Fabricated number must fail verification
    fake = Narrative(
        summary="Sales reached 999,999.",
        citations=[VerifiedCitation("c1", "110,000", "main", 0, "sales", 110000)],
    )
    assert not verify_narrative(fake, {"main": (("city", "sales"), (("Pune", 110000),))})

    # Numeric column headers like "2024 Revenue" must verify cleanly while rejecting hallucinations
    nar_hdr = build_narrative(
        "Total 2024 Revenue?",
        ("2024 Revenue",),
        ((150000,),),
    )
    assert nar_hdr is not None and "2024" in nar_hdr.summary and "150,000" in nar_hdr.summary

    # Investigation prose with English commas after numbers (e.g. "current 0, change -60,000.")
    inv_nar = build_narrative(
        "Why did Pune sales change?",
        ("dimension", "segment", "metric_value", "change", "pct_change"),
        (
            ("period", "2024-02", 60000.0, 10000.0, 20.0),
            ("period", "2024-03", 40000.0, -20000.0, -33.33),
            ("product", "Laptop", 0.0, -60000.0, -100.0),
            ("product", "Phone", 40000.0, 40000.0, None),
        ),
        steps=[{
            "step_id": "step_py",
            "status": "ok",
            "columns": ["dimension", "segment", "metric_value", "change", "pct_change"],
            "rows": [
                ["period", "2024-02", 60000.0, 10000.0, 20.0],
                ["period", "2024-03", 40000.0, -20000.0, -33.33],
                ["product", "Laptop", 0.0, -60000.0, -100.0],
                ["product", "Phone", 40000.0, 40000.0, None],
            ],
        }],
        analysis_mode="investigation",
    )
    assert inv_nar is not None and inv_nar.citations
    assert any(c.step_id == "step_py" for c in inv_nar.citations)


def test_python_sandbox_blocks_pandas_numpy_io_and_allows_in_memory():
    ok = run_python_sandbox(
        "d = pd.DataFrame([[1, 2], [3, 4]], columns=['a', 'b'])\n"
        "result = {'columns': ['a', 'b'], 'rows': d.to_numpy().tolist(), 'summary': {'as_dict': d.to_dict(orient='records')}}",
        {},
    )
    assert ok.ok and ok.rows == ((1, 2), (3, 4))

    for hostile in (
        "pd.DataFrame([[1]]).to_json('pwn.json')",
        "pd.DataFrame([[1]]).to_html('pwn.html')",
        "pd.DataFrame([[1]]).to_markdown('pwn.md')",
        "np.savetxt('pwn.txt', [1])",
        "np.load('pwn.npy')",
        "np.memmap('pwn.bin', dtype='float32', mode='w+', shape=(2,))",
        "pd.read_xml('pwn.xml')",
    ):
        bad = run_python_sandbox(hostile, {})
        assert not bad.ok, f"Sandbox I/O method was not blocked: {hostile}"


def test_repair_in_and_like_literals_single_execution(tmp_path):
    res = ingest(EXAMPLES_SALES, out_dir=tmp_path)
    bad_in = "SELECT product, SUM(amount) AS rev FROM sales WHERE product IN ('laptop', 'phone') GROUP BY product ORDER BY product"
    w = FixedWriter([f"```sql\n{bad_in}\n```"] * 8)
    ans = ask(res.db_path, "Revenue for laptop and phone?", writer=w, thresholds={"green": 0.75, "yellow": 0.5, "cannot_answer": 0.5}, auto_repair=True)
    assert ans.verdict == "trusted"
    assert "'Laptop'" in ans.sql and "'Phone'" in ans.sql
    assert ans.repair_attempts == 1

    bad_like = "SELECT COUNT(*) FROM sales WHERE product LIKE 'laptop%'"
    w2 = FixedWriter([f"```sql\n{bad_like}\n```"] * 8)
    ans2 = ask(res.db_path, "How many laptop orders?", writer=w2, thresholds={"green": 0.75, "yellow": 0.5, "cannot_answer": 0.5}, auto_repair=True)
    assert ans2.verdict == "trusted" and ans2.rows == ((3,),)


def test_llm_driven_investigation_planner_with_filters(tmp_path):
    res = ingest(EXAMPLES_SALES, out_dir=tmp_path)
    prof = profile_database(res.db_path)

    class PlanWriter:
        def write(self, prompt, n):
            import json as _json
            plan = {
                "analysis_type": "trend_anomaly",
                "sql_steps": [
                    {
                        "step_id": "step_1",
                        "title": "Monthly revenue in Pune",
                        "sql": "SELECT substr(order_date, 1, 7) AS period, SUM(amount) AS total_amount FROM sales WHERE city = 'pune' GROUP BY period ORDER BY period",
                    }
                ],
                "python_code": (
                    "r = DATASETS['step_1']['rows']\n"
                    "result = {'columns': ['period', 'total_amount'], 'rows': r, 'summary': {'periods': len(r)}}"
                ),
            }
            return [f"```json\n{_json.dumps(plan)}\n```"] * n

    inv = run_investigation(
        res.db_path,
        "Why did Pune sales change?",
        prof,
        writer=PlanWriter(),
        schema="CREATE TABLE sales (order_date TEXT, amount REAL, city TEXT, product TEXT);",
    )
    # Repair automatically fixed 'pune' -> 'Pune' on the planned SQL step
    assert any(st.kind == "sql" and st.status == "ok" and "'Pune'" in (st.sql or "") for st in inv.steps)
    assert any(st.step_id == "step_py" and st.status == "ok" for st in inv.steps)
    assert inv.rows == (("2024-01", 50000.0), ("2024-02", 60000.0), ("2024-03", 40000.0))


def test_perturb_and_semantic_and_connectors(tmp_path):
    from verdict.connectors import DuckDBConnector, PostgresConnector, SQLiteConnector, get_connector
    from verdict.engine.semantic import discover_metrics
    from verdict.verifier.perturb import check_constant_query, verify_data_sensitivity

    res = ingest(EXAMPLES_SALES, out_dir=tmp_path)
    prof = profile_database(res.db_path)
    sugg = discover_metrics(prof)
    assert any(s["term"] == "total amount" and "SUM" in s["sql_hint"] for s in sugg)

    hardcoded = "SELECT 'Pune' AS city, 150000 AS total"
    rh = execute_query(hardcoded, res.db_path)
    assert not check_constant_query(hardcoded, rh, "Total sales in Pune?").grounded
    assert not verify_data_sensitivity(hardcoded, res.db_path, rh).grounded

    real_sql = "SELECT city, SUM(amount) FROM sales GROUP BY city"
    rr = execute_query(real_sql, res.db_path)
    assert verify_data_sensitivity(real_sql, res.db_path, rr).grounded

    sqlite_c = get_connector(res.db_path)
    assert isinstance(sqlite_c, SQLiteConnector)
    assert sqlite_c.execute("SELECT COUNT(*) FROM sales").rows == ((6,),)
    assert "sales" in sqlite_c.describe_schema()

    duck_c = DuckDBConnector(EXAMPLES_SALES, table_name="sales")
    assert duck_c.execute("DROP TABLE sales").status == "blocked"
    # DuckDB not installed in default env -> reports clean missing dependency error instead of crash
    duck_res = duck_c.execute("SELECT 1")
    assert duck_res.status in ("ok", "error")

    pg_c = PostgresConnector("")
    assert pg_c.execute("DROP TABLE x").status == "blocked"
    assert pg_c.execute("SELECT 1").status == "error"


def test_python_sandbox_blocks_pandas_eval_query_hdf_and_caps_output():
    for hostile in (
        "pd.eval('1 + 1')",
        "df = pd.DataFrame([[1, 2]], columns=['a', 'b'])\ndf.eval('a + b')",
        "df = pd.DataFrame([[1, 2]], columns=['a', 'b'])\ndf.query('a > 0')",
        "pd.HDFStore('x.h5')",
        "pd.ExcelFile('x.xlsx')",
    ):
        bad = run_python_sandbox(hostile, {})
        assert not bad.ok, f"Expected AST sandbox rejection for: {hostile}"

    # Row cap at 5000 rows succeeds cleanly and truncates safely
    capped = run_python_sandbox(
        "result = {'columns': ['i'], 'rows': [[i] for i in range(6000)], 'summary': {}}",
        {},
    )
    assert capped.ok and len(capped.rows) == 5000

    # Oversized serialized payload (> 4 MB) fails cleanly without OOM
    huge = run_python_sandbox(
        "big = 'x' * 100000\nresult = {'columns': ['s'], 'rows': [[big] for _ in range(60)], 'summary': {}}",
        {},
    )
    assert not huge.ok and "limit" in (huge.error or "").lower()


def test_investigation_ungrounded_planner_abstention_and_partial_failure(tmp_path, monkeypatch):
    res = ingest(EXAMPLES_SALES, out_dir=tmp_path)
    thresholds = {"green": 0.75, "yellow": 0.5, "cannot_answer": 0.5}

    # 1. Ungrounded "Why did customer satisfaction drop?" is rejected BEFORE investigation routing
    ans = ask(
        res.db_path,
        "Why did customer satisfaction drop in February?",
        writer=FixedWriter(["```sql\nSELECT SUM(amount) FROM sales\n```"] * 8),
        thresholds=thresholds,
    )
    assert ans.verdict == "reject"
    assert any(r.code == "not_in_data" for r in ans.reasons)
    assert ans.missing and "satisfaction" in ans.missing
    by_key = {c.key: c for c in ans.checks}
    assert by_key["agreement"].status == "fail"
    assert by_key["not_empty"].status == "off"

    # 2. LLM planner explicit abstention returns reject(not_in_data) without heuristic fallback
    class AbstainPlanner:
        def write(self, prompt, n):
            return ['{"cannot_answer": true, "missing": "net promoter score"}'] * n

    ans_abstain = ask(
        res.db_path,
        "Why did revenue trend change by net promoter score?",
        writer=AbstainPlanner(),
        thresholds=thresholds,
        mode="investigation",
    )
    assert ans_abstain.verdict == "reject"
    assert ans_abstain.missing == "net promoter score"
    assert any(r.code == "not_in_data" for r in ans_abstain.reasons)

    # 3. Partial step failure downgrades investigation from trusted -> review honestly
    class PartialPlanWriter:
        def write(self, prompt, n):
            import json as _json
            plan = {
                "analysis_type": "trend_anomaly",
                "sql_steps": [
                    {
                        "step_id": "step_1",
                        "title": "Monthly revenue",
                        "sql": "SELECT substr(order_date, 1, 7) AS period, SUM(amount) AS total_amount FROM sales GROUP BY period ORDER BY period",
                    },
                    {
                        "step_id": "step_2",
                        "title": "Broken step",
                        "sql": "SELECT missing_col FROM sales",
                    },
                ],
            }
            return [f"```json\n{_json.dumps(plan)}\n```"] * n

    from verdict.verifier.python_sandbox import PythonSandboxResult

    monkeypatch.setattr(
        "verdict.engine.planner.run_python_sandbox",
        lambda code, ds: PythonSandboxResult(ok=False, error="Synthetic python error", elapsed_ms=1.0),
    )
    partial = ask(
        res.db_path,
        "Why did revenue drop?",
        writer=PartialPlanWriter(),
        thresholds=thresholds,
        mode="investigation",
    )
    assert partial.verdict == "review"
    partial_checks = {c.key: c for c in partial.checks}
    assert partial_checks["ran"].status == "fail"
    assert "of" in partial_checks["ran"].detail
    assert partial_checks["sanity"].status == "pass"


def test_sensitivity_ddl_clone_catches_limit_constant_and_multi_table_duckdb(tmp_path, monkeypatch):
    import sys
    import types
    from verdict.connectors import DuckDBConnector
    from verdict.verifier.perturb import verify_data_sensitivity

    res = ingest(EXAMPLES_SALES, out_dir=tmp_path)
    # Catches FROM + LIMIT 1 hardcoded literal output via synthetic probe rows
    fake_from = "SELECT 'Pune' AS city, 150000 AS total FROM sales LIMIT 1"
    rf = execute_query(fake_from, res.db_path)
    assert not verify_data_sensitivity(fake_from, res.db_path, rf).grounded

    # Legitimate filtered COUNT(*) -> (0,) passes cleanly
    zero_cnt = "SELECT COUNT(*) FROM sales WHERE city = 'Nowhere'"
    rz = execute_query(zero_cnt, res.db_path)
    assert verify_data_sensitivity(zero_cnt, res.db_path, rz).grounded

    # Mock DuckDB driver to test multi-table SHOW TABLES inspection and timer interrupt wiring
    interrupted = {"flag": False}

    class FakeCursor:
        def __init__(self, desc, rows):
            self.description = desc
            self._rows = list(rows)

        def fetchmany(self, n):
            out = self._rows[:n]
            self._rows = self._rows[n:]
            return out

        def fetchone(self):
            return self._rows.pop(0) if self._rows else None

    class FakeCon:
        def execute(self, sql):
            s = sql.strip().upper()
            if s == "SHOW TABLES":
                return FakeCursor([("name",)], [("orders",), ("customers",)])
            if "COUNT(*)" in s:
                return FakeCursor([("cnt",)], [(5,)])
            if '"ORDERS"' in s:
                return FakeCursor([("id",), ("amount",)], [])
            return FakeCursor([("id",), ("city",)], [])

        def interrupt(self):
            interrupted["flag"] = True

        def close(self):
            pass

    fake_duckdb = types.SimpleNamespace(connect=lambda *a, **kw: FakeCon())
    monkeypatch.setitem(sys.modules, "duckdb", fake_duckdb)

    ddb_path = tmp_path / "warehouse.duckdb"
    ddb_path.write_bytes(b"")
    dc = DuckDBConnector(ddb_path)
    schema_txt = dc.describe_schema()
    assert "orders(id, amount)" in schema_txt and "customers(id, city)" in schema_txt
    prof = dc.profile()
    assert [t["name"] for t in prof["tables"]] == ["orders", "customers"]
    assert prof["tables"][0]["row_count"] == 5


def test_knowledge_synonyms_expand_without_loosening_conflict():
    from verdict.engine.knowledge import find_conflict, matching_meanings, similar_examples
    from verdict.verifier.types import ExecutionResult

    meanings = [
        {"term": "revenue", "definition": "Total paid amount excluding cancelled orders", "sql_hint": "SUM(amount)"},
    ]
    matched = matching_meanings("What was total sales by customer last year?", meanings)
    assert len(matched) == 1 and matched[0]["term"] == "revenue"

    examples = [
        {"question": "Monthly revenue by city", "sql": "SELECT city, SUM(amount) FROM sales GROUP BY city"},
    ]
    sim = similar_examples("Monthly turnover by city", examples)
    assert len(sim) == 1

    # Strict known-number conflict detection stays exact/near>=0.9 without synonym expansion.
    known = [
        {
            "name": "Revenue 2024",
            "question": "What is revenue in 2024?",
            "sql": "SELECT 100",
            "columns": ["total"],
            "value": [[100]],
        },
    ]
    conflict, compared = find_conflict(
        "What is sales in 2024?",
        ExecutionResult(status="ok", columns=("total",), rows=((200,),)),
        [],
        known,
    )
    assert conflict is None and compared == 0


def test_postgres_profile_extracts_fks_and_row_counts(monkeypatch):
    import sys
    import types
    from verdict.connectors import PostgresConnector

    class FakePgCursor:
        def __init__(self):
            self.description = None
            self._rows = []

        def execute(self, sql, params=None):
            s = " ".join(sql.split()).lower()
            if "information_schema.columns" in s:
                self.description = [("table_name",), ("column_name",), ("data_type",)]
                self._rows = [
                    ("orders", "id", "integer"),
                    ("orders", "customer_id", "integer"),
                    ("customers", "id", "integer"),
                ]
            elif "pg_class" in s:
                self.description = [("relname",), ("reltuples",)]
                self._rows = [("orders", 1200), ("customers", 350)]
            elif "information_schema.table_constraints" in s:
                self.description = [("t1",), ("c1",), ("t2",), ("c2",)]
                self._rows = [("orders", "customer_id", "customers", "id")]
            else:
                self.description = None
                self._rows = []

        def fetchmany(self, n):
            out = self._rows[:n]
            self._rows = self._rows[n:]
            return out

        def fetchone(self):
            return self._rows.pop(0) if self._rows else None

        def fetchall(self):
            return list(self._rows)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class FakePgConn:
        def cursor(self):
            return FakePgCursor()

        def rollback(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def close(self):
            pass

    monkeypatch.setitem(sys.modules, "psycopg", types.SimpleNamespace(connect=lambda *a, **kw: FakePgConn()))
    pg = PostgresConnector("postgresql://ro:pw@localhost:5432/analytics")
    prof = pg.profile()
    tables = {t["name"]: t for t in prof["tables"]}
    assert tables["orders"]["row_count"] == 1200
    assert tables["customers"]["row_count"] == 350
    assert prof["relationships"] == [
        {
            "from_table": "orders",
            "from_column": "customer_id",
            "to_table": "customers",
            "to_column": "id",
            "source": "fk",
        }
    ]


def test_suggest_followups_schema_grounded_and_empty_on_reject(tmp_path):
    from verdict.api.present import suggest_followups
    from verdict.engine.ask import ask
    from verdict.engine.ingest import ingest
    from verdict.engine.llm import FixedWriter

    res = ingest(EXAMPLES_SALES, out_dir=tmp_path)
    thresholds = {"green": 0.75, "yellow": 0.5, "cannot_answer": 0.5}
    ans = ask(
        res.db_path,
        "How many orders?",
        writer=FixedWriter(["```sql\nSELECT COUNT(*) FROM sales\n```"] * 8),
        thresholds=thresholds,
        mode="direct",
    )
    followups = suggest_followups(ans, ans.profile)
    assert 1 <= len(followups) <= 3

    rej = ask(
        res.db_path,
        "What was customer satisfaction?",
        writer=FixedWriter(["cannot_answer: no satisfaction column"] * 8),
        thresholds=thresholds,
        mode="direct",
    )
    assert suggest_followups(rej, rej.profile) == []


def test_postgres_row_count_query_parses_via_sqlglot():
    """Regression: CAST(c.reltuples AS BIGINT) must parse cleanly via sqlglot."""
    import sqlglot

    sql = (
        "SELECT c.relname, GREATEST(0, COALESCE(CAST(c.reltuples AS BIGINT), 0)) "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'm')"
    )
    parsed = sqlglot.parse(sql, read="postgres")
    assert len(parsed) == 1 and parsed[0] is not None


def test_ask_stream_cancel_event_parameter_accepted():
    """Regression: _run_fresh must accept a caller-supplied cancel_event."""
    import inspect
    from verdict.api.routes.ask import _run_fresh

    sig = inspect.signature(_run_fresh)
    assert "cancel_event" in sig.parameters
    assert "on_stage" in sig.parameters
    param = sig.parameters["cancel_event"]
    # Default must be None so callers that omit it still work
    assert param.default is None
