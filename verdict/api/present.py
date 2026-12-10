"""Turn engine objects into the JSON the frontend reads (docs/API.md)."""

from __future__ import annotations

import base64
import math
import re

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
        return ", ".join(f"{c}: {format_value(v)}" for c, v in zip(columns, rows[0], strict=False))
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


# -- answers from the trust engine (/api/ask) ------------------------------------------------

#: The product's levels, as the frontend has always shown them.
LEVEL_OF_DECISION = {"ALLOW": "trusted", "REVIEW": "review", "BLOCK": "reject"}
_CHECK_STATUS = {"passed": "pass", "failed": "fail", "skipped": "off"}
CHECK_LABELS = {
    "read_only_sql": "Read-only query", "allowed_functions": "Allowed functions",
    "authorized_tables": "Permitted tables", "authorized_columns": "Permitted columns",
    "joins": "Approved joins", "query_bounds": "Row limit", "tautologies": "No always-true conditions",
    "contract_expression": "Approved metric formula", "contract_filters": "Required filters",
    "contract_dimensions": "Approved breakdowns", "execution_ok": "Query ran",
    "non_empty_result": "Has rows", "complete_result": "Complete result", "analyst_plan": "Analyst plan",
    "reads_data": "Reads the data", "zero_result": "Not a suspicious zero",
    "approved_metrics": "Approved metrics", "challenger_view": "Independent reading",
    "challenger_review": "Challenger agrees", "verifier_supported": "Verifier supports it",
    "numbers_grounded": "Numbers in the data", "verifier_consistent": "Verifier consistent",
    "known_numbers": "Matches approved answers", "concept_in_schema": "Asked about data that exists",
}


def check_json(c) -> dict:
    """A trust check in the shape the frontend lists checks (key, name, status pass/fail/off, detail)."""
    label = CHECK_LABELS.get(c.name) or c.name.replace("invariant:", "Invariant: ").replace("_", " ")
    return {"key": c.name, "name": label, "status": _CHECK_STATUS[c.status], "detail": c.detail,
            "category": c.category, "severity": c.severity if c.status == "failed" else None}


def trust_ask_response(
    run, *, ask_id: str, question: str, database_id: str, model_id: str, model_label: str,
    latency_ms: int, created_at: str, thread_id: str | None, parent_ask_id: str | None,
    tested_trust: dict | None = None, options: list[dict] | None = None,
) -> dict:
    """An /api/ask answer from a trust run (verdict/api/trustflow.py). Keeps the
    fields the frontend and the review queue read, and adds the decision, the
    receipt and the agents' readings. A BLOCK releases no rows. With ``options``
    (the analyst and the challenger read the question two ways) neither is shown
    as the answer; the person chooses."""
    res = run.result
    d = res.decision
    plan = res.plan
    ex = res.execution
    shown = d.decision != "BLOCK" and ex is not None and ex.ok and not options
    columns = list(ex.columns) if shown else []
    rows = ex.rows if shown else ()
    failed_checks = [c for c in d.checks if c.status == "failed"]
    if d.decision == "ALLOW":
        reasons = [{"code": "checks", "text": f"All {len(d.checks)} checks passed."}]
    else:
        reasons = [{"code": c.name, "text": c.detail or CHECK_LABELS.get(c.name, c.name)} for c in failed_checks]
        reasons += [{"code": n, "text": f"{CHECK_LABELS.get(n, n)}: not run"} for n in d.missing]
        if options:
            reasons.insert(0, {"code": "two_meanings", "text": "The analyst and the independent challenger read "
                               "the question two ways. Choose the one you meant."})
    summary = res.verifier.answer_summary if res.verifier and shown else None
    clarification = plan.clarification_question if plan and plan.needs_clarification else None
    sql = plan.sql if plan and plan.sql and d.decision != "BLOCK" and not options else None
    used = [r.contract.metric_id for r in run.ctx.contracts if plan and r.contract.metric_id in plan.metric_ids]
    return {
        "ask_id": ask_id,
        "thread_id": thread_id or ask_id,
        "parent_ask_id": parent_ask_id,
        "question": question,
        "database_id": database_id,
        "analysis_mode": "direct",
        "decision": d.decision,
        "level": LEVEL_OF_DECISION[d.decision],
        "reasons": reasons,
        "answer_text": answer_text(columns, rows) if shown else None,
        "summary": summary,
        "interpretation": plan.interpretation if plan else None,
        "metric_ids": list(plan.metric_ids) if plan else [],
        "assumptions": list(plan.assumptions) if plan else [],
        "clarification_question": clarification,
        "columns": columns,
        "rows": json_rows(rows),
        "row_count": len(rows),
        "sql": sql,
        "checks": [check_json(c) for c in d.checks],
        "receipt_id": run.receipt["id"],
        "approval_status": run.receipt["approval_status"],
        "trust": {
            "decision": d.decision,
            "rules_version": d.rules_version,
            "missing": list(d.missing),
            "challenger_view": res.challenger_view.model_dump() if res.challenger_view else None,
            "challenger_review": res.challenger_review.model_dump() if res.challenger_review else None,
            "verifier": res.verifier.model_dump() if res.verifier else None,
            "calls": [{**{k: getattr(c, k) for k in ("agent", "provider", "prompt_version", "ok", "error")},
                       "seconds": round(max(0.0, c.finished_at - c.started_at), 2)}
                      for c in res.calls],
            "dropped_contracts": list(res.dropped_contracts),
        },
        # Kept so older screens and saved answers still read: there are no
        # attempts to group any more (one analyst, checked), and no options.
        "groups": [], "attempts": [], "n_attempts": 1, "n_cannot_answer": 0,
        "n_failed": 0 if ex is not None and ex.ok else 1,
        "options": None if not options else [
            {"label": o["label"], "sql": o["sql"], "columns": o["columns"], "rows": json_rows(o["rows"]),
             "size": 1, "answer_text": answer_text(o["columns"], o["rows"]), "decision": o["decision"],
             "reading": o["reading"]}
            for o in options
        ],
        "missing": None, "tables_available": None,
        "knowledge_used": used + [p.text.split(":")[0] for p in run.ctx.passages if p.document_id == "meaning"],
        "lineage": lineage(sql) if sql else None,
        "tested_trust": tested_trust,
        "agreement_level": None,
        "model": model_id,
        "model_label": model_label,
        "latency_ms": latency_ms,
        "created_at": created_at,
        "review_id": None, "review_status": None, "chosen_option": None,
        "flagged": False, "flag_note": None,
        "repair_attempts": 0, "repair_notes": [], "sanity": None, "steps": [],
        "chart": infer_chart_spec(columns, json_rows(rows), title=question) if shown and rows else None,
        "narrative": {"summary": summary, "bullets": list(plan.assumptions) if plan else [], "citations": []}
        if summary else None,
        "suggested_followups": [],
    }
