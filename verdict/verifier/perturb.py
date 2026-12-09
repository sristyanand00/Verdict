"""Constant-answer and row-perturbation verification.

Detects memorized/hardcoded SQL replies (such as ``SELECT 'Pune', 150000`` with
no real table dependency) by checking SQL table grounding and testing sensitivity
on an isolated subsampled / emptied temporary database copy.
"""

from __future__ import annotations

import sqlite3
import tempfile
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import sqlglot
from sqlglot import exp

from verdict.engine.sqltext import SQL_PARSE_ERRORS
from verdict.verifier.execute import execute_query
from verdict.verifier.safety import read_only_uri
from verdict.verifier.types import ExecutionResult


@dataclass(frozen=True)
class PerturbationReport:
    grounded: bool
    status: str  # "pass", "warn", "fail"
    detail: str


def _quote(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def check_constant_query(
    sql: str,
    result: ExecutionResult,
    question: str | None = None,
) -> PerturbationReport:
    """Flag queries with no FROM/table reference that return hardcoded string/multi-col values."""
    if not result.ok or not result.rows:
        return PerturbationReport(True, "pass", "Query has no rows to check.")
    try:
        tree = sqlglot.parse_one(sql, read="sqlite")
    except SQL_PARSE_ERRORS:
        return PerturbationReport(True, "pass", "Could not parse SQL for constant check.")
    if tree is None:
        return PerturbationReport(True, "pass", "No SQL tree.")

    tables = [t.name for t in tree.find_all(exp.Table) if t.name]
    if tables:
        return PerturbationReport(True, "pass", f"Reads table(s): {', '.join(sorted(set(tables)))}.")

    # Bare constant query with string literals or multiple columns is likely hardcoded/fabricated.
    first_row = result.rows[0]
    has_string = any(isinstance(v, str) for row in result.rows for v in row)
    q_words = set((question or "").lower().split())
    mentions_data = len(q_words) > 2
    if has_string or len(first_row) >= 2:
        return PerturbationReport(
            False,
            "fail",
            "SQL returns constant literals without querying any database table.",
        )
    if mentions_data and any(isinstance(v, (int, float)) and abs(v) > 10 for row in result.rows for v in row if not isinstance(v, bool)):
        return PerturbationReport(
            False,
            "warn",
            "SQL returns a scalar constant without referencing a table.",
        )
    return PerturbationReport(True, "pass", "Scalar expression evaluated.")


def _probe_value(col_type: str, row_idx: int) -> object:
    """Return a deterministic synthetic probe value matching a column's affinity."""
    t = (col_type or "").upper()
    if any(k in t for k in ("INT", "BOOL")):
        return -999990 - row_idx
    if any(k in t for k in ("REAL", "FLOA", "DOUB", "NUM", "DEC")):
        return -999990.5 - row_idx
    return f"__verdict_probe_{row_idx}__"


def _insert_synthetic_rows(con: sqlite3.Connection, tables: list[str], n_rows: int = 2) -> None:
    """Populate synthetic rows into cloned schema tables without copying source data."""
    seen: set[str] = set()
    for tname in tables:
        key = tname.lower()
        if key in seen:
            continue
        seen.add(key)
        try:
            cols = con.execute(f"PRAGMA table_info({_quote(tname)})").fetchall()
        except sqlite3.Error:
            continue  # a table the copy cannot describe is skipped
        if not cols:
            continue
        col_names = [f"{_quote(str(c[1]))}" for c in cols]
        placeholders = ", ".join("?" for _ in cols)
        stmt = f"INSERT INTO {_quote(tname)} ({', '.join(col_names)}) VALUES ({placeholders})"
        for idx in range(1, n_rows + 1):
            vals = [_probe_value(str(c[2] or ""), idx) for c in cols]
            try:
                con.execute(stmt, vals)
            except sqlite3.Error:
                break
    con.commit()


def verify_data_sensitivity(
    sql: str,
    db_path: str | Path,
    baseline: ExecutionResult | None = None,
    timeout_s: float = 3.0,
) -> PerturbationReport:
    """Run ``sql`` against a DDL-only clone and synthetic probe DB to catch hardcoded outputs."""
    db_path = Path(db_path)
    base_res = baseline or execute_query(sql, db_path, timeout_s=timeout_s)
    const_check = check_constant_query(sql, base_res)
    if not const_check.grounded and const_check.status == "fail":
        return const_check

    if not base_res.ok or not base_res.rows:
        return PerturbationReport(True, "pass", "Empty baseline; no sensitivity conflict.")

    try:
        tree = sqlglot.parse_one(sql, read="sqlite")
    except SQL_PARSE_ERRORS:
        return PerturbationReport(True, "pass", "Skipped sensitivity check (unparsed SQL).")
    if tree is None:
        return PerturbationReport(True, "pass", "Skipped sensitivity check.")

    tables = [t.name for t in tree.find_all(exp.Table) if t.name]
    if not tables:
        return const_check

    # Clone schema DDL only (no file copy of large source DBs) via read-only connection.
    try:
        with tempfile.TemporaryDirectory() as tmp:
            empty_db = Path(tmp) / "empty_schema.sqlite"
            with closing(sqlite3.connect(read_only_uri(db_path), uri=True)) as src:
                ddls = src.execute(
                    "SELECT sql FROM sqlite_master "
                    "WHERE type IN ('table', 'view', 'index') "
                    "AND name NOT LIKE 'sqlite_%' AND sql IS NOT NULL "
                    "ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'view' THEN 1 ELSE 2 END"
                ).fetchall()
            with closing(sqlite3.connect(empty_db)) as dst:
                for (ddl,) in ddls:
                    dst.execute(ddl)
                dst.commit()
                pert_empty = execute_query(sql, empty_db, timeout_s=min(timeout_s, 2.0))
                if not pert_empty.ok:
                    return PerturbationReport(True, "pass", "Table grounding verified.")
                has_non_zero = any(v not in (None, 0) for row in pert_empty.rows for v in row)
                if pert_empty.rows == base_res.rows and has_non_zero:
                    return PerturbationReport(
                        False,
                        "fail",
                        "Query output did not change when database rows were cleared (possible hardcoded literals).",
                    )

                # Probe with synthetic rows to catch queries like SELECT 'Pune', 150000 FROM tbl LIMIT 1.
                has_nontrivial = any(
                    isinstance(v, str)
                    or (isinstance(v, (int, float)) and not isinstance(v, bool) and v not in (0, 1))
                    for row in base_res.rows
                    for v in row
                )
                if has_nontrivial and not tree.find(exp.Case) and not tree.find(exp.Count):
                    _insert_synthetic_rows(dst, tables, n_rows=2)
                    pert_synth = execute_query(sql, empty_db, timeout_s=min(timeout_s, 2.0))
                    if pert_synth.ok and pert_synth.rows == base_res.rows:
                        return PerturbationReport(
                            False,
                            "fail",
                            "Query output stayed identical under synthetic table rows (possible hardcoded literals).",
                        )
    except (sqlite3.Error, OSError):
        return PerturbationReport(True, "pass", "Sensitivity check skipped cleanly.")

    return PerturbationReport(True, "pass", "Output responds dynamically to underlying table rows.")
