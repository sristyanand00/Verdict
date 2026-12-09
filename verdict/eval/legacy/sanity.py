"""Deterministic automated sanity checks on executed SQL answers.

Catches silent logical mistakes that agreement alone misses:
  1. Empty results, all-NULL outputs, or filtered COUNT queries returning 0.
  2. Accidental join fan-out (Cartesian joins or N:M row multiplication under SUM/AVG).
  3. Domain range invariants (e.g. percentages in [0, 100], non-negative counts).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import sqlglot
from sqlglot import exp

from verdict.engine.sqltext import SQL_PARSE_ERRORS
from verdict.verifier.execute import execute_query
from verdict.verifier.perturb import verify_data_sensitivity
from verdict.verifier.types import ExecutionResult

_PCT_NAME_RE = re.compile(r"(pct|percent|percentage|share_pct)", re.IGNORECASE)
_COUNT_NAME_RE = re.compile(r"^(count|cnt|n|num_|total_count|row_count)", re.IGNORECASE)


@dataclass(frozen=True)
class SanityCheck:
    key: str
    status: Literal["pass", "warn", "fail"]
    detail: str

    def to_dict(self) -> dict:
        return {"key": self.key, "status": self.status, "detail": self.detail}


@dataclass(frozen=True)
class SanityReport:
    ok: bool
    warnings: list[str] = field(default_factory=list)
    checks: list[SanityCheck] = field(default_factory=list)
    should_repair: bool = False

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "warnings": list(self.warnings),
            "checks": [c.to_dict() for c in self.checks],
        }


def _quote(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def _is_filtered_zero_count(tree: exp.Expr | None, rows: tuple[tuple, ...]) -> bool:
    if not rows or len(rows) != 1 or tree is None:
        return False
    if not all(not isinstance(v, bool) and isinstance(v, (int, float)) and v == 0 for v in rows[0]):
        return False
    has_filter = tree.find(exp.Where) is not None or tree.find(exp.Having) is not None
    if not has_filter:
        return False
    return tree.find(exp.Count) is not None or any(
        isinstance(fn, exp.Anonymous) and str(fn.this).upper() == "TOTAL"
        for fn in tree.find_all(exp.Anonymous)
    )


def _check_join_fanout(
    tree: exp.Select, db_path: Path, timeout_s: float
) -> SanityCheck:
    joins = list(tree.args.get("joins") or [])
    if not joins:
        return SanityCheck("join_fanout", "pass", "Single-table query; no join fan-out possible.")

    # Check for missing or trivial join conditions (Cartesian joins).
    for j in joins:
        kind = (j.kind or "").upper()
        if j.args.get("natural"):
            continue
        on = j.args.get("on")
        using = j.args.get("using")
        if kind == "CROSS" or (on is None and using is None) or isinstance(on, exp.Boolean):
            return SanityCheck(
                "join_fanout", "fail",
                "Join is missing a real ON or USING condition (Cartesian product).",
            )
        if isinstance(on, exp.EQ) and on.left.sql(dialect="sqlite") == on.right.sql(dialect="sqlite"):
            return SanityCheck(
                "join_fanout", "fail",
                f"Trivial join condition ({on.sql(dialect='sqlite')}) creates a Cartesian product.",
            )

    from_expr = tree.args.get("from_") or tree.args.get("from")
    if from_expr is None or not isinstance(from_expr.this, exp.Table):
        return SanityCheck("join_fanout", "pass", "Join conditions present.")

    base_table = from_expr.this
    # Only compare join multiplicity when aggregating with SUM/AVG without DISTINCT
    # or when joining multiple tables without a GROUP BY.
    aggs = list(tree.find_all(exp.Sum, exp.Avg))
    has_distinct_agg = any(isinstance(a.this, exp.Distinct) for a in aggs)
    has_group = tree.args.get("group") is not None
    if not aggs or has_distinct_agg:
        return SanityCheck("join_fanout", "pass", "Join conditions checked.")

    # Build lightweight count queries for base table and joined tables.
    base_name = base_table.name
    base_alias = base_table.alias_or_name
    base_sql = f"SELECT COUNT(*) FROM {_quote(base_name)}"

    # Reconstruct FROM + JOINs cleanly without WHERE/GROUP/LIMIT.
    joined_sel = exp.Select(expressions=[exp.Count(this=exp.Star())])
    joined_sel.set("from_", from_expr.copy())
    joined_sel.set("joins", [j.copy() for j in joins])
    if tree.args.get("with"):
        joined_sel.set("with", tree.args["with"].copy())
    joined_sql = joined_sel.sql(dialect="sqlite")

    r_base = execute_query(base_sql, db_path, timeout_s=min(timeout_s, 3.0), use_first_pass_filter=False)
    r_join = execute_query(joined_sql, db_path, timeout_s=min(timeout_s, 3.0), use_first_pass_filter=False)
    if not (r_base.ok and r_join.ok and r_base.rows and r_join.rows):
        return SanityCheck("join_fanout", "pass", "Join conditions present.")

    base_n = int(r_base.rows[0][0] or 0)
    join_n = int(r_join.rows[0][0] or 0)

    # Also measure max single table size among joined tables.
    max_table_n = base_n
    for j in joins:
        if isinstance(j.this, exp.Table) and j.this.name:
            rt = execute_query(
                f"SELECT COUNT(*) FROM {_quote(j.this.name)}",
                db_path, timeout_s=min(timeout_s, 2.0), use_first_pass_filter=False,
            )
            if rt.ok and rt.rows:
                max_table_n = max(max_table_n, int(rt.rows[0][0] or 0))

    # Flag if joined rows exceed ALL constituent tables significantly (N:M fan-out)
    # or if ungrouped SUM/AVG references base table columns after row multiplication.
    if max_table_n > 0 and join_n > max_table_n * 1.5 and not has_group:
        return SanityCheck(
            "join_fanout", "fail",
            f"Join multiplied rows to {join_n:,} (largest table has {max_table_n:,}), risking inflated aggregates.",
        )

    aliases = {t.alias_or_name: t.name for t in tree.find_all(exp.Table) if t.name}
    if not has_group and base_n > 0 and join_n > base_n * 1.1:
        summed_tables = {
            aliases.get(c.table, c.table)
            for a in aggs
            for c in a.find_all(exp.Column)
            if c.table
        }
        if base_name in summed_tables or base_alias in summed_tables:
            return SanityCheck(
                "join_fanout", "warn",
                f"Join increased row count from {base_n:,} to {join_n:,} while aggregating {base_name}.",
            )

    return SanityCheck("join_fanout", "pass", f"Join row count checked ({join_n:,} joined rows).")


def _check_ranges(
    tree: exp.Expr | None, columns: tuple[str, ...], rows: tuple[tuple, ...]
) -> SanityCheck:
    if not rows or not columns:
        return SanityCheck("range_invariants", "pass", "No values to range-check.")

    projections = list(tree.expressions) if isinstance(tree, exp.Select) else []
    issues: list[str] = []

    for idx, col_name in enumerate(columns):
        proj = projections[idx] if idx < len(projections) else None
        proj_sql = proj.sql(dialect="sqlite").lower() if proj is not None else ""
        is_count = bool(_COUNT_NAME_RE.search(col_name)) or (
            proj is not None and proj.find(exp.Count) is not None and not _PCT_NAME_RE.search(col_name)
        )
        is_pct = bool(_PCT_NAME_RE.search(col_name)) or ("* 100" in proj_sql or "100 *" in proj_sql or "100.0 *" in proj_sql)

        for row in rows[:500]:
            if idx >= len(row):
                continue
            val = row[idx]
            if val is None or isinstance(val, bool) or not isinstance(val, (int, float)):
                continue
            if is_pct and (val < -0.01 or val > 100.01):
                issues.append(f"Percentage column '{col_name}' has out-of-range value {val}.")
                break
            if is_count and val < 0:
                issues.append(f"Count column '{col_name}' has negative value {val}.")
                break

    if issues:
        return SanityCheck("range_invariants", "fail", " ".join(issues))
    return SanityCheck("range_invariants", "pass", "Range and sign invariants passed.")


def check_sanity(
    sql: str,
    result: ExecutionResult,
    db_path: str | Path,
    timeout_s: float = 5.0,
) -> SanityReport:
    """Run deterministic sanity checks on one executed SQL query."""
    if not result.ok:
        return SanityReport(
            ok=False,
            warnings=[result.error or f"Query {result.status}"],
            checks=[SanityCheck("execution", "fail", result.error or result.status)],
            should_repair=True,
        )

    tree = None
    try:
        tree = sqlglot.parse_one(sql, read="sqlite")
    except SQL_PARSE_ERRORS:
        tree = None

    checks: list[SanityCheck] = []
    warnings: list[str] = []
    should_repair = False

    # 1. Empty / NULL / filtered zero count
    rows = result.rows
    if not rows or all(v is None for row in rows for v in row):
        msg = "Query returned no non-null values."
        checks.append(SanityCheck("non_empty", "fail", msg))
        warnings.append(msg)
        should_repair = True
    elif _is_filtered_zero_count(tree, rows):
        msg = "Filtered COUNT query returned 0 (check filter literals)."
        checks.append(SanityCheck("non_empty", "fail", msg))
        warnings.append(msg)
        should_repair = True
    else:
        checks.append(SanityCheck("non_empty", "pass", f"Returned {len(rows)} row(s) with values."))

    # 2. Join fan-out check
    select = tree if isinstance(tree, exp.Select) else (tree.find(exp.Select) if tree else None)
    if select is not None:
        jf = _check_join_fanout(select, Path(db_path), timeout_s)
        checks.append(jf)
        if jf.status in ("fail", "warn"):
            warnings.append(jf.detail)
        if jf.status == "fail":
            should_repair = True

    # 3. Range invariants
    rc = _check_ranges(select, result.columns, rows)
    checks.append(rc)
    if rc.status == "fail":
        warnings.append(rc.detail)
        should_repair = True

    # 4. Anti-memorization & synthetic-data sensitivity check
    pq = verify_data_sensitivity(sql, Path(db_path), baseline=result, timeout_s=min(timeout_s, 2.0))
    if not pq.grounded and pq.status == "fail":
        checks.append(SanityCheck("grounding", "fail", pq.detail))
        warnings.append(pq.detail)
        should_repair = True

    ok = all(c.status == "pass" for c in checks)
    return SanityReport(ok=ok, warnings=warnings, checks=checks, should_repair=should_repair)
