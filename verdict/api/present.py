"""Turn engine objects into the JSON the frontend reads (docs/API.md)."""

from __future__ import annotations

import base64
import math
import re

from verdict.engine.ask import Answer
from verdict.engine.lineage import lineage
from verdict.verifier.types import ExecutionResult

#: Rows sent in one response. The verifier keeps up to 10,000; a table that
#: long is not readable on screen, and the evidence view only needs a preview.
MAX_ROWS = 500
PREVIEW_ROWS = 5

_DATE_TOKEN_RE = re.compile(r"(^|_)(date|time|year|month|day|period|week|quarter|dt|at|on)(_|$)", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"^\d{4}(-\d{2}(-\d{2})?)?")


def _is_num(v) -> bool:
    return not isinstance(v, bool) and isinstance(v, (int, float))


def infer_chart_spec(columns, rows, title: str = "") -> dict | None:
    """Deterministically infer line, bar, or scatter chart spec from result shape/types."""
    cols = [str(c) for c in (columns or ())]
    row_list = [list(r) for r in (rows or ())]
    if len(cols) < 2 or len(row_list) < 2:
        return None

    col_kinds: list[str] = []
    for j, cname in enumerate(cols):
        vals = [r[j] for r in row_list[:200] if j < len(r) and r[j] is not None]
        if not vals:
            col_kinds.append("empty")
            continue
        if all(_is_num(v) for v in vals):
            if _DATE_TOKEN_RE.search(cname) and all(isinstance(v, int) and 1900 <= v <= 2100 for v in vals):
                col_kinds.append("date")
            elif _DATE_TOKEN_RE.search(cname) and all(isinstance(v, int) for v in vals):
                col_kinds.append("category")
            else:
                col_kinds.append("numeric")
        elif _DATE_TOKEN_RE.search(cname) or all(isinstance(v, str) and bool(_ISO_DATE_RE.match(v)) for v in vals):
            col_kinds.append("date")
        else:
            col_kinds.append("category")

    num_cols = [cols[j] for j, k in enumerate(col_kinds) if k == "numeric"]
    date_cols = [cols[j] for j, k in enumerate(col_kinds) if k == "date"]
    cat_cols = [cols[j] for j, k in enumerate(col_kinds) if k == "category"]

    if not num_cols:
        return None

    if date_cols:
        x_key = date_cols[0]
        y_keys = num_cols[:3]
        x_idx = cols.index(x_key)
        ordered = sorted(row_list[:100], key=lambda r: str(r[x_idx] or ""))
        points = [
            {cols[j]: json_value(r[j]) if j < len(r) else None for j in range(len(cols))}
            for r in ordered
        ]
        return {
            "type": "line",
            "title": title or f"{', '.join(y_keys)} over {x_key}",
            "x_key": x_key,
            "y_keys": y_keys,
            "x_label": x_key,
            "y_label": y_keys[0],
            "points": points,
        }

    if cat_cols:
        x_key = cat_cols[0]
        y_keys = num_cols[:3]
        points = [
            {cols[j]: json_value(r[j]) if j < len(r) else None for j in range(len(cols))}
            for r in row_list[:20]
        ]
        return {
            "type": "bar",
            "title": title or f"{', '.join(y_keys)} by {x_key}",
            "x_key": x_key,
            "y_keys": y_keys,
            "x_label": x_key,
            "y_label": y_keys[0],
            "points": points,
        }

    if len(num_cols) >= 2 and len(row_list) >= 3:
        x_key, y_key = num_cols[0], num_cols[1]
        points = [
            {cols[j]: json_value(r[j]) if j < len(r) else None for j in range(len(cols))}
            for r in row_list[:200]
        ]
        return {
            "type": "scatter",
            "title": title or f"{y_key} vs {x_key}",
            "x_key": x_key,
            "y_keys": [y_key],
            "x_label": x_key,
            "y_label": y_key,
            "points": points,
        }

    return None


def json_value(v):
    """Make one SQLite value safe for JSON."""
    if isinstance(v, bytes):
        return "base64:" + base64.b64encode(v).decode("ascii")
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    return v


def json_rows(rows, limit: int = MAX_ROWS) -> list[list]:
    return [[json_value(v) for v in row] for row in list(rows)[:limit]]


def format_value(v) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, int):
        return f"{v:,}"
    if isinstance(v, float):
        return f"{v:,.0f}" if v.is_integer() else f"{v:,.2f}"
    return str(v)


def answer_text(columns, rows) -> str | None:
    """One line for the answer card: the value itself, or the row count."""
    if not columns:
        return None
    if len(rows) == 1 and len(columns) == 1:
        return format_value(rows[0][0])
    if len(rows) == 1:
        return ", ".join(f"{c}: {format_value(v)}" for c, v in zip(columns, rows[0]))
    return f"{len(rows):,} rows"


def result_json(r: ExecutionResult) -> dict:
    return {
        "status": r.status,
        "columns": list(r.columns),
        "rows": json_rows(r.rows),
        "row_count": len(r.rows),
        "truncated": r.truncated or len(r.rows) > MAX_ROWS,
        "error": r.error,
        "elapsed_ms": round(r.elapsed_ms, 1),
    }


def suggest_followups(a: Answer, profile=None) -> list[str]:
    """Generate up to 3 deterministic schema-grounded follow-up questions."""
    if a.verdict == "reject" or profile is None or not getattr(profile, "tables", None):
        return []

    lin = lineage(a.sql) if a.sql else None
    used_cols = {str(c).lower().split(".")[-1] for c in (lin.get("columns", []) if lin else [])}
    used_cols |= {str(c).lower() for c in (a.columns or ())}
    used_tables = [str(t).lower() for t in (lin.get("tables", []) if lin else [])]

    all_tables = list(profile.tables)
    target_tables = [t for t in all_tables if t.name.lower() in used_tables] or all_tables[:2]

    suggestions: list[str] = []

    def _is_id(name: str) -> bool:
        low = name.lower()
        return low == "id" or low.endswith("_id")

    def _is_date_col(col) -> bool:
        if _DATE_TOKEN_RE.search(col.name):
            return True
        return isinstance(col.min_value, str) and bool(_ISO_DATE_RE.match(col.min_value))

    def _is_numeric_col(col) -> bool:
        t = (col.col_type or "").upper()
        return any(k in t for k in ("INT", "REAL", "FLOA", "DOUB", "NUM", "DEC"))

    # 1. Unused low-cardinality categorical breakdown
    for tbl in target_tables:
        for col in tbl.columns:
            if _is_id(col.name) or _is_date_col(col) or col.name.lower() in used_cols:
                continue
            if 2 <= col.distinct_count <= 25 and not _is_numeric_col(col):
                suggestions.append(f"Break this down by {col.name}")
                break
        if suggestions:
            break

    # 2. Trend over detected unused date column
    for tbl in target_tables:
        for col in tbl.columns:
            if col.name.lower() in used_cols:
                continue
            if _is_date_col(col):
                suggestions.append(f"Plot monthly trend over {col.name}")
                break
        if len(suggestions) >= 2:
            break

    # 3. Root-cause investigation or cross-table comparison
    if getattr(a, "analysis_mode", "direct") != "investigation":
        metric = None
        for tbl in target_tables:
            for col in tbl.columns:
                if _is_numeric_col(col) and not _is_id(col.name):
                    metric = col.name
                    break
            if metric:
                break
        suggestions.append(f"Why did {metric or (target_tables[0].name if target_tables else 'this metric')} change over time?")
    elif len(all_tables) > 1:
        other = next((t.name for t in all_tables if t.name.lower() not in used_tables), all_tables[0].name)
        suggestions.append(f"Compare segments across {other}")

    seen: set[str] = set()
    out: list[str] = []
    for item in suggestions:
        k = item.lower()
        if k not in seen:
            seen.add(k)
            out.append(item)
        if len(out) == 3:
            break
    return out


def ask_response(
    a: Answer, *, ask_id: str, database_id: str, model_id: str, model_label: str,
    latency_ms: int, created_at: str, tested_trust: dict | None,
    thread_id: str | None = None, parent_ask_id: str | None = None,
) -> dict:
    g = a.grouping
    group_of = {i: gi for gi, grp in enumerate(g.groups) for i in grp.members}

    attempts = []
    for i, att in enumerate(a.attempts):
        r = g.results[i] if i < len(g.results) else None
        attempts.append({
            "index": i,
            "kind": att.kind,                         # sql, cannot_answer, empty
            "sql": att.sql or None,
            "status": r.status if r is not None else None,
            "error": (r.error or None) if r is not None and not r.ok else None,
            "group": group_of.get(i),                 # index into groups, or null
        })

    not_in_data = any(r.code == "not_in_data" for r in a.reasons)
    show_tables_avail = a.tables if (not_in_data or a.missing is not None) else None
    show_steps = [st.to_dict(MAX_ROWS) for st in getattr(a, "steps", [])]

    # Pick best dataset for auto-charting: primary answer or investigation step_1 time series.
    chart = None
    if a.analysis_mode == "investigation" and show_steps:
        step1 = next((s for s in show_steps if s.get("step_id") == "step_1" and s.get("status") == "ok"), None)
        if step1:
            chart = infer_chart_spec(step1["columns"], step1["rows"], title=step1.get("title", ""))
    if chart is None and a.columns and a.rows:
        chart = infer_chart_spec(a.columns, a.rows, title=a.question)

    ans_txt = a.answer_text_override if getattr(a, "answer_text_override", None) else (
        answer_text(a.columns, a.rows) if a.sql else None
    )

    return {
        "ask_id": ask_id,
        "thread_id": thread_id or getattr(a, "thread_id", None) or ask_id,
        "parent_ask_id": parent_ask_id if parent_ask_id is not None else getattr(a, "parent_ask_id", None),
        "question": a.question,
        "database_id": database_id,
        "analysis_mode": getattr(a, "analysis_mode", "direct"),
        "level": a.verdict,
        "reasons": [{"code": r.code, "text": r.text} for r in a.reasons],
        "answer_text": ans_txt,
        "columns": list(a.columns),
        "rows": json_rows(a.rows),
        "row_count": len(a.rows),
        "sql": a.sql or None,
        "groups": [
            {
                "size": grp.size,
                "sql": grp.sqls[0],
                "columns": list(grp.result.columns),
                "preview": json_rows(grp.result.rows, PREVIEW_ROWS),
                "row_count": len(grp.result.rows),
                "empty": grp.is_empty_answer,
            }
            for grp in g.groups
        ],
        "attempts": attempts,
        "n_attempts": g.n_attempts,
        "n_cannot_answer": g.n_cannot_answer,
        "n_failed": g.n_failed,
        "checks": [c.to_dict() for c in a.checks],
        "options": None if a.options is None else [
            {
                "label": o.label, "sql": o.sql, "columns": list(o.columns),
                "rows": json_rows(o.rows), "size": o.size,
                "answer_text": answer_text(o.columns, o.rows),
            }
            for o in a.options
        ],
        "missing": a.missing,
        "tables_available": show_tables_avail,
        "knowledge_used": a.knowledge_used,
        "lineage": lineage(a.sql) if a.sql else None,
        "tested_trust": tested_trust,
        "agreement_level": a.level,
        "model": model_id,
        "model_label": model_label,
        "latency_ms": latency_ms,
        "created_at": created_at,
        "review_id": None,
        "review_status": None,
        "chosen_option": None,
        "flagged": False,
        "flag_note": None,
        "repair_attempts": getattr(a, "repair_attempts", 0),
        "repair_notes": list(getattr(a, "repair_notes", [])),
        "sanity": a.sanity.to_dict() if getattr(a, "sanity", None) is not None else None,
        "steps": show_steps,
        "chart": chart,
        "narrative": a.narrative.to_dict() if getattr(a, "narrative", None) is not None else None,
        "suggested_followups": suggest_followups(a, getattr(a, "profile", None)),
    }
