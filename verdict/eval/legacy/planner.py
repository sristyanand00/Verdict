"""Multi-step analytical planner for complex investigations.

Classifies incoming questions into:
  - ``direct``: single verified SQL query (standard trust pipeline)
  - ``investigation``: root-cause analysis, variance breakdown, cohort/trend
    diagnostics, correlations, statistical tests, or anomaly detection.

Investigations execute a DAG of read-only SQL extraction steps followed by
sandboxed Python statistical analysis (``verdict/verifier/python_sandbox.py``).
"""

from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from verdict.engine.generate import _call_writer
from verdict.engine.llm import SQLWriter
from verdict.engine.profiler import DatabaseProfile, TableProfile, format_profile_for_prompt
from verdict.eval.legacy.repair import _try_literal_case_repair
from verdict.verifier.pool import execute_isolated
from verdict.verifier.python_sandbox import (
    SandboxSecurityError,
    run_python_sandbox,
    validate_python_ast,
)

log = logging.getLogger(__name__)

AnalysisMode = Literal["direct", "investigation"]

_INVESTIGATION_RE = re.compile(
    r"("
    r"\bwhy\s+(did|is|are|was|were|has|have)\b|"
    r"\bwhat\s+(caused|drove|explains?)\b|"
    r"\broot\s+cause\b|"
    r"\bvariance(\s+analysis|\s+breakdown)?\b|"
    r"\bcorrelat(e|ed|es|ing|ion|ions)\b|"
    r"\b(p-?value|statistically\s+significant|significance\s+test|t-?test)\b|"
    r"\b(z-?score|anomal(y|ies)|outliers?)\b|"
    r"\b(cohort|retention|seasonality|regression)\b|"
    r"\bexplain\s+(the\s+)?(drop|decline|spike|increase|change|shift)\b|"
    r"\bdrivers?\s+of\b|"
    r"\binvestigat(e|ion)\b"
    r")",
    re.IGNORECASE,
)

_DATE_COL_RE = re.compile(r"date|time|year|month|day|_at$|_on$|period", re.IGNORECASE)
_ID_COL_RE = re.compile(r"(^id$|_id$|^code$|_code$|^zip|postal)", re.IGNORECASE)
_METRIC_PREF_RE = re.compile(r"(amount|revenue|sales|total|price|payment|value|qty|quantity|count|score|profit|cost)", re.IGNORECASE)


@dataclass
class AnalysisStep:
    step_id: str
    title: str
    kind: Literal["sql", "python"]
    sql: str | None = None
    code: str | None = None
    status: str = "ok"
    columns: tuple[str, ...] = ()
    rows: tuple[tuple, ...] = ()
    row_count: int = 0
    summary: dict[str, Any] | None = None
    error: str | None = None
    elapsed_ms: float = 0.0

    def to_dict(self, max_rows: int = 500) -> dict:
        return {
            "step_id": self.step_id,
            "title": self.title,
            "kind": self.kind,
            "sql": self.sql,
            "code": self.code,
            "status": self.status,
            "columns": list(self.columns),
            "rows": [list(r) for r in self.rows[:max_rows]],
            "row_count": self.row_count,
            "summary": self.summary,
            "error": self.error,
            "elapsed_ms": round(self.elapsed_ms, 1),
        }


@dataclass
class InvestigationResult:
    steps: list[AnalysisStep] = field(default_factory=list)
    primary_sql: str = ""
    columns: tuple[str, ...] = ()
    rows: tuple[tuple, ...] = ()
    answer_text: str | None = None
    stats_summary: dict[str, Any] = field(default_factory=dict)
    cannot_answer: bool = False
    missing: str | None = None


def classify_intent(
    question: str,
    requested_mode: Literal["auto", "direct", "investigation"] = "auto",
) -> AnalysisMode:
    """Classify a question as ``direct`` or ``investigation``."""
    if requested_mode in ("direct", "investigation"):
        return requested_mode
    if _INVESTIGATION_RE.search(question or ""):
        return "investigation"
    return "direct"


def _quote(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def _pick_primary_table(question: str, profile: DatabaseProfile) -> TableProfile | None:
    if not profile.tables:
        return None
    q_low = question.lower()
    for t in profile.tables:
        if t.name.lower() in q_low and t.row_count > 0:
            return t
    non_empty = [t for t in profile.tables if t.row_count > 0]
    if non_empty:
        return max(non_empty, key=lambda t: t.row_count)
    return profile.tables[0]


def _pick_metric_column(question: str, table: TableProfile) -> str | None:
    q_low = question.lower()
    numeric_cols = [
        c for c in table.columns
        if not _ID_COL_RE.search(c.name)
        and any(k in (c.col_type or "").upper() for k in ("INT", "REAL", "FLOA", "DOUB", "NUM", "DEC"))
    ]
    if not numeric_cols:
        numeric_cols = [
            c for c in table.columns
            if not _ID_COL_RE.search(c.name) and isinstance(c.min_value, (int, float))
        ]
    for c in numeric_cols:
        if c.name.lower() in q_low or c.name.lower().replace("_", " ") in q_low:
            return c.name
    for c in numeric_cols:
        if _METRIC_PREF_RE.search(c.name):
            return c.name
    return numeric_cols[0].name if numeric_cols else None


def _pick_date_column(table: TableProfile) -> str | None:
    for c in table.columns:
        if _DATE_COL_RE.search(c.name):
            return c.name
    return None


def _pick_dimensions(question: str, table: TableProfile, limit: int = 2) -> list[str]:
    q_low = question.lower()
    cats = [
        c for c in table.columns
        if not _DATE_COL_RE.search(c.name)
        and not _ID_COL_RE.search(c.name)
        and c.top_values
    ]
    # Prefer columns explicitly named in the question, then moderate-cardinality ones.
    cats.sort(key=lambda c: (0 if c.name.lower() in q_low else 1, -len(c.top_values)))
    return [c.name for c in cats[:limit]]


_PYTHON_ANALYSIS_TEMPLATE = '''
df_ts = DATASETS.get("step_1", {})
df_dim = DATASETS.get("step_2", {})
df_num = DATASETS.get("step_3", {})

summary = {"findings": [], "anomalies": [], "drivers": [], "correlations": []}
out_cols = ["dimension", "segment", "metric_value", "change", "pct_change"]
out_rows = []

ts_cols = df_ts.get("columns", [])
ts_rows = df_ts.get("rows", [])
if ts_rows and len(ts_cols) >= 2:
    frame = pd.DataFrame(ts_rows, columns=ts_cols)
    val_col = ts_cols[1]
    frame[val_col] = pd.to_numeric(frame[val_col], errors="coerce")
    frame = frame.dropna(subset=[val_col])
    if len(frame) >= 1:
        vals = frame[val_col].to_numpy(dtype=float)
        mean_v = float(np.mean(vals))
        std_v = float(np.std(vals, ddof=0))
        summary["series_mean"] = round(mean_v, 4)
        summary["series_std"] = round(std_v, 4)
        summary["period_count"] = int(len(frame))
        for i in range(len(frame)):
            p = str(frame.iloc[i, 0])
            v = float(frame.iloc[i][val_col])
            prev = float(frame.iloc[i - 1][val_col]) if i > 0 else None
            delta = (v - prev) if prev is not None else None
            pct = (delta / prev * 100.0) if (prev not in (None, 0.0)) else None
            z = ((v - mean_v) / std_v) if std_v > 0 else 0.0
            if abs(z) >= 1.5:
                summary["anomalies"].append({
                    "period": p, "value": round(v, 4), "z_score": round(z, 2)
                })
            out_rows.append([
                "period", p, round(v, 4),
                round(delta, 4) if delta is not None else None,
                round(pct, 2) if pct is not None else None,
            ])

dim_cols = df_dim.get("columns", [])
dim_rows = df_dim.get("rows", [])
if dim_rows and len(dim_cols) >= 3:
    dframe = pd.DataFrame(dim_rows, columns=dim_cols)
    p_col, s_col, m_col = dim_cols[0], dim_cols[1], dim_cols[2]
    dframe[m_col] = pd.to_numeric(dframe[m_col], errors="coerce").fillna(0.0)
    periods = list(dict.fromkeys(dframe[p_col].astype(str).tolist()))
    if len(periods) >= 2:
        p_prev, p_curr = periods[-2], periods[-1]
        g_prev = dframe[dframe[p_col].astype(str) == p_prev].groupby(s_col)[m_col].sum()
        g_curr = dframe[dframe[p_col].astype(str) == p_curr].groupby(s_col)[m_col].sum()
        segs = sorted(set(g_prev.index) | set(g_curr.index))
        deltas = []
        for seg in segs:
            v0 = float(g_prev.get(seg, 0.0))
            v1 = float(g_curr.get(seg, 0.0))
            d = v1 - v0
            pct = (d / v0 * 100.0) if v0 != 0.0 else None
            deltas.append((seg, v1, d, pct))
        deltas.sort(key=lambda x: -abs(x[2]))
        for seg, v1, d, pct in deltas[:8]:
            summary["drivers"].append({
                "dimension": s_col, "segment": str(seg),
                "from_period": p_prev, "to_period": p_curr,
                "current": round(v1, 4), "delta": round(d, 4),
                "pct_change": round(pct, 2) if pct is not None else None,
            })
            out_rows.append([
                s_col, str(seg), round(v1, 4), round(d, 4),
                round(pct, 2) if pct is not None else None,
            ])

num_cols = df_num.get("columns", [])
num_rows = df_num.get("rows", [])
if num_rows and len(num_cols) >= 2 and stats is not None:
    nframe = pd.DataFrame(num_rows, columns=num_cols).apply(pd.to_numeric, errors="coerce").dropna()
    if len(nframe) >= 3:
        c0, c1 = num_cols[0], num_cols[1]
        x = nframe[c0].to_numpy(dtype=float)
        y = nframe[c1].to_numpy(dtype=float)
        if np.std(x) > 0 and np.std(y) > 0:
            r_val, p_val = stats.pearsonr(x, y)
            summary["correlations"].append({
                "x": c0, "y": c1, "r": round(float(r_val), 4), "p_value": round(float(p_val), 6)
            })

# Optional significance test when exactly two segments exist in step_2 or step_1.
if stats is not None and dim_rows and len(dim_cols) >= 3:
    dframe2 = pd.DataFrame(dim_rows, columns=dim_cols)
    p_col, s_col, m_col = dim_cols[0], dim_cols[1], dim_cols[2]
    dframe2[m_col] = pd.to_numeric(dframe2[m_col], errors="coerce").dropna()
    unique_segs = list(dict.fromkeys(dframe2[s_col].astype(str).tolist()))
    if len(unique_segs) == 2:
        g_a = dframe2[dframe2[s_col].astype(str) == unique_segs[0]][m_col].to_numpy(dtype=float)
        g_b = dframe2[dframe2[s_col].astype(str) == unique_segs[1]][m_col].to_numpy(dtype=float)
        if len(g_a) >= 2 and len(g_b) >= 2:
            t_stat, p_val = stats.ttest_ind(g_a, g_b, equal_var=False)
            if not (np.isnan(t_stat) or np.isnan(p_val)):
                summary.setdefault("tests", []).append({
                    "test": "welch_t_test",
                    "groups": [unique_segs[0], unique_segs[1]],
                    "t_stat": round(float(t_stat), 4),
                    "p_value": round(float(p_val), 6),
                })

result = {"columns": out_cols, "rows": out_rows, "summary": summary}
'''


def _extract_entity_filters(question: str, table: TableProfile) -> list[str]:
    """Build safe equality filters when ``question`` names known low-cardinality values."""
    q_low = (question or "").lower()
    clauses: list[str] = []
    for col in table.columns:
        if _ID_COL_RE.search(col.name) or not col.top_values:
            continue
        for val, _ in col.top_values:
            sval = str(val).strip()
            if len(sval) < 2:
                continue
            if re.search(rf"\b{re.escape(sval.lower())}\b", q_low):
                esc = sval.replace("'", "''")
                clauses.append(f"{_quote(col.name)} = '{esc}'")
                break
    return clauses


def _heuristic_sql_steps(question: str, profile: DatabaseProfile) -> list[tuple[str, str, str]]:
    table = _pick_primary_table(question, profile)
    if table is None:
        return []

    qt = _quote(table.name)
    metric = _pick_metric_column(question, table)
    date_col = _pick_date_column(table)
    dims = _pick_dimensions(question, table, limit=2)
    entity_filters = _extract_entity_filters(question, table)

    metric_expr = f"SUM({_quote(metric)})" if metric else "COUNT(*)"
    metric_alias = f"total_{metric}" if metric else "row_count"

    planned_sql: list[tuple[str, str, str]] = []
    base_where = list(entity_filters)

    if date_col:
        qd = _quote(date_col)
        w_parts = [*base_where, f"{qd} IS NOT NULL"]
        where_sql = " WHERE " + " AND ".join(w_parts)
        planned_sql.append((
            "step_1",
            f"Aggregate {metric_alias} by month",
            (f"SELECT strftime('%Y-%m', {qd}) AS period, {metric_expr} AS {metric_alias}, COUNT(*) AS n "
            f"FROM {qt}{where_sql} GROUP BY period ORDER BY period"),
        ))
        if dims:
            qdim = _quote(dims[0])
            w2 = " WHERE " + " AND ".join([*w_parts, f"{qdim} IS NOT NULL"])
            planned_sql.append((
                "step_2",
                f"Break down {metric_alias} by {dims[0]} and month",
                (f"SELECT strftime('%Y-%m', {qd}) AS period, {qdim} AS {dims[0]}, {metric_expr} AS {metric_alias} "
                f"FROM {qt}{w2} GROUP BY period, {qdim} ORDER BY period, {metric_alias} DESC"),
            ))
    elif dims:
        qdim = _quote(dims[0])
        w_sql = " WHERE " + " AND ".join([*base_where, f"{qdim} IS NOT NULL"])
        planned_sql.append((
            "step_1",
            f"Aggregate {metric_alias} by {dims[0]}",
            (f"SELECT {qdim} AS {dims[0]}, {metric_expr} AS {metric_alias}, COUNT(*) AS n "
            f"FROM {qt}{w_sql} GROUP BY {qdim} ORDER BY {metric_alias} DESC"),
        ))
    else:
        w_sql = (" WHERE " + " AND ".join(base_where)) if base_where else ""
        planned_sql.append((
            "step_1",
            f"Summarize {table.name}",
            "SELECT COUNT(*) AS row_count"
            + (f", {metric_expr} AS {metric_alias}, AVG({_quote(metric)}) AS avg_{metric}" if metric else "")
            + f" FROM {qt}{w_sql}",
        ))

    num_cols = [
        c.name for c in table.columns
        if not _ID_COL_RE.search(c.name)
        and (
            any(k in (c.col_type or "").upper() for k in ("INT", "REAL", "FLOA", "DOUB", "NUM", "DEC"))
            or isinstance(c.min_value, (int, float))
        )
    ]
    if len(num_cols) >= 2:
        sel_cols = ", ".join(_quote(c) for c in num_cols[:4])
        w_num = (" WHERE " + " AND ".join(base_where)) if base_where else ""
        planned_sql.append((
            "step_3",
            f"Extract numeric variables from {table.name}",
            f"SELECT {sel_cols} FROM {qt}{w_num} LIMIT 2000",
        ))
    return planned_sql


def _build_plan_prompt(
    question: str,
    schema: str,
    profile: DatabaseProfile,
    knowledge_block: str,
    conversation_context: str | None,
    allow_sample_values: bool,
) -> str:
    prof_txt = format_profile_for_prompt(profile, include_values=allow_sample_values)
    extras = [p.strip() for p in (prof_txt, knowledge_block, conversation_context) if p and p.strip()]
    extra_block = "\n\n".join(extras)
    return (
        "You are an autonomous data analyst planning a multi-step SQLite + Python investigation.\n"
        "Return ONLY valid JSON matching ONE of these schemas:\n"
        '1) Answerable: {"analysis_type": "variance_driver|trend_anomaly|correlation|ab_significance|cohort_retention|segment_breakdown", '
        '"sql_steps": [{"step_id": "step_1", "title": "...", "sql": "SELECT ..."}], '
        '"python_code": "optional python using DATASETS, pd, np, stats setting result={columns, rows, summary}"}\n'
        '2) Unanswerable (schema lacks required table/column/concept): {"cannot_answer": true, "missing": "<missing concept or column>"}\n\n'
        "Rules:\n"
        "- Include 1 to 3 read-only SQLite SELECT queries using JOINs across FK relationships where needed.\n"
        "- Preserve ALL entity/date filters mentioned in the question (for example WHERE city = 'Pune').\n"
        "- Put time series / main trend in step_1 and period x segment breakdown in step_2 when analyzing change.\n"
        "- NEVER substitute unrelated columns for missing domain metrics (for example do not query amount for customer satisfaction); return cannot_answer instead.\n\n"
        f"Schema:\n{schema.strip()}\n\n"
        + (f"Context:\n{extra_block}\n\n" if extra_block else "")
        + f"Question: {question.strip()}\n"
    )


def _parse_llm_plan(reply: str) -> tuple[list[tuple[str, str, str]], str | None, bool, str | None]:
    """Parse structured JSON investigation plan (or cannot_answer abstention) returned by an LLM."""
    text = (reply or "").strip()
    if not text:
        return [], None, False, None
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL | re.IGNORECASE)
    raw_json = fence.group(1) if fence else None
    if raw_json is None:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            raw_json = text[start : end + 1]
    if not raw_json:
        return [], None, False, None
    try:
        obj = json.loads(raw_json)
    except ValueError:
        return [], None, False, None
    if not isinstance(obj, dict):
        return [], None, False, None

    if bool(obj.get("cannot_answer")):
        missing = str(obj.get("missing") or obj.get("reason") or "required column or concept").strip()
        return [], None, True, missing or "required column or concept"

    raw_steps = obj.get("sql_steps")
    if not isinstance(raw_steps, list):
        return [], None, False, None

    sql_steps: list[tuple[str, str, str]] = []
    for idx, item in enumerate(raw_steps[:3]):
        if not isinstance(item, dict):
            continue
        sql = str(item.get("sql") or "").strip()
        if not sql or not re.match(r"^\s*(SELECT|WITH)\b", sql, re.IGNORECASE):
            continue
        sid = str(item.get("step_id") or f"step_{idx + 1}").strip() or f"step_{idx + 1}"
        title = str(item.get("title") or f"Analytical extraction {idx + 1}").strip()
        sql_steps.append((sid, title, sql))

    py_code_raw = obj.get("python_code")
    py_code: str | None = None
    if isinstance(py_code_raw, str) and py_code_raw.strip():
        try:
            validate_python_ast(py_code_raw)
            py_code = py_code_raw.strip()
        except (SandboxSecurityError, RecursionError, ValueError):
            py_code = None

    return sql_steps, py_code, False, None


def _execute_steps(
    planned_sql: list[tuple[str, str, str]],
    db_path: Path,
    profile: DatabaseProfile,
    timeout_s: float,
) -> tuple[list[AnalysisStep], dict[str, dict[str, Any]]]:
    steps: list[AnalysisStep] = []
    datasets: dict[str, dict[str, Any]] = {}
    for step_id, title, sql in planned_sql:
        active_sql = sql
        r = execute_isolated(active_sql, db_path, timeout_s=timeout_s)
        if not r.ok or not r.rows:
            rep_sql, _, _ = _try_literal_case_repair(active_sql, db_path, profile)
            if rep_sql and rep_sql != active_sql:
                r_rep = execute_isolated(rep_sql, db_path, timeout_s=timeout_s)
                if r_rep.ok and r_rep.rows:
                    active_sql = rep_sql
                    r = r_rep
        st = AnalysisStep(
            step_id=step_id,
            title=title,
            kind="sql",
            sql=active_sql,
            status=r.status,
            columns=r.columns,
            rows=r.rows,
            row_count=len(r.rows),
            error=r.error,
            elapsed_ms=r.elapsed_ms,
        )
        steps.append(st)
        if r.ok:
            datasets[step_id] = {
                "columns": list(r.columns),
                "rows": [list(row) for row in r.rows],
            }
    return steps, datasets


def _finalize_investigation(
    planned_sql: list[tuple[str, str, str]],
    steps: list[AnalysisStep],
    datasets: dict[str, dict[str, Any]],
    custom_py: str | None = None,
) -> InvestigationResult:
    py_code_used = custom_py or _PYTHON_ANALYSIS_TEMPLATE.strip()
    py_res = run_python_sandbox(py_code_used, datasets)
    if custom_py and (not py_res.ok or not py_res.rows):
        py_code_used = _PYTHON_ANALYSIS_TEMPLATE.strip()
        py_res = run_python_sandbox(py_code_used, datasets)

    py_step = AnalysisStep(
        step_id="step_py",
        title="Statistical variance, anomaly & correlation analysis",
        kind="python",
        code=py_code_used,
        status="ok" if py_res.ok else "error",
        columns=py_res.columns,
        rows=py_res.rows,
        row_count=len(py_res.rows),
        summary=py_res.summary,
        error=py_res.error,
        elapsed_ms=py_res.elapsed_ms,
    )
    steps.append(py_step)

    primary_sql = planned_sql[0][2] if planned_sql else ""
    if steps and steps[0].sql:
        primary_sql = steps[0].sql
    if py_res.ok and py_res.rows:
        out_cols, out_rows = py_res.columns, py_res.rows
    elif steps and steps[0].status == "ok":
        out_cols, out_rows = steps[0].columns, steps[0].rows
    else:
        out_cols, out_rows = (), ()

    answer_text = f"{len(out_rows):,} analytical findings" if out_rows else None
    return InvestigationResult(
        steps=steps,
        primary_sql=primary_sql,
        columns=out_cols,
        rows=out_rows,
        answer_text=answer_text,
        stats_summary=py_res.summary if py_res.ok else {},
    )


def rerun_saved_investigation(
    db_path: str | Path,
    question: str,
    saved_steps: list[dict],
    profile: DatabaseProfile,
    timeout_s: float = 5.0,
) -> InvestigationResult:
    """Deterministically replay a saved investigation's SQL + Python steps without LLM drift."""
    planned_sql = [
        (
            str(st.get("step_id") or f"step_{i + 1}"),
            str(st.get("title") or f"Step {i + 1}"),
            str(st["sql"]),
        )
        for i, st in enumerate(saved_steps)
        if st.get("kind") == "sql" and st.get("sql")
    ]
    if not planned_sql:
        return run_investigation(db_path, question, profile, timeout_s=timeout_s)

    custom_py: str | None = None
    for st in saved_steps:
        if st.get("kind") == "python" and isinstance(st.get("code"), str) and st["code"].strip():
            try:
                validate_python_ast(st["code"])
                custom_py = st["code"].strip()
            except (SandboxSecurityError, RecursionError, ValueError):
                custom_py = None
            break

    steps, datasets = _execute_steps(planned_sql, Path(db_path), profile, timeout_s)
    return _finalize_investigation(planned_sql, steps, datasets, custom_py=custom_py)


def run_investigation(
    db_path: str | Path,
    question: str,
    profile: DatabaseProfile,
    timeout_s: float = 5.0,
    *,
    writer: SQLWriter | None = None,
    schema: str | None = None,
    knowledge_block: str = "",
    conversation_context: str | None = None,
    prompt_style: str = "standard_v1",  # a version from verdict.engine.prompts
    allow_sample_values: bool = False,
    cancel_event: threading.Event | None = None,
    deadline: float | None = None,
) -> InvestigationResult:
    """Execute a multi-step read-only SQL + Python statistical investigation."""
    db_path = Path(db_path)
    planned_sql: list[tuple[str, str, str]] = []
    custom_py: str | None = None

    if writer is not None and schema:
        plan_prompt = _build_plan_prompt(
            question, schema, profile, knowledge_block, conversation_context, allow_sample_values
        )
        try:
            replies = _call_writer(writer, plan_prompt, 1, cancel_event=cancel_event, deadline=deadline)
            if replies:
                planned_sql, custom_py, abstained, missing = _parse_llm_plan(replies[0])
                if abstained:
                    return InvestigationResult(cannot_answer=True, missing=missing)
        except Exception as e:  # noqa: BLE001  (a planning failure falls back to the direct answer)
            log.debug("investigation planning failed: %s", type(e).__name__)
            planned_sql, custom_py = [], None

    steps: list[AnalysisStep] = []
    datasets: dict[str, dict[str, Any]] = {}
    if planned_sql:
        steps, datasets = _execute_steps(planned_sql, db_path, profile, timeout_s)
        if not any(st.status == "ok" and st.rows for st in steps):
            # Planned SQL failed or yielded zero data -> fall back to heuristic SQL extraction.
            planned_sql = []
            custom_py = None

    if not planned_sql:
        planned_sql = _heuristic_sql_steps(question, profile)
        if not planned_sql:
            return InvestigationResult()
        steps, datasets = _execute_steps(planned_sql, db_path, profile, timeout_s)

    return _finalize_investigation(planned_sql, steps, datasets, custom_py=custom_py)
