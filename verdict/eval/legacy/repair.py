"""Autonomous Inspect-Plan-Repair loop (bounded to max 3 iterations).

When SQL generation fails, times out, returns empty / filtered 0, or fails
deterministic sanity checks, this module runs targeted read-only probe queries
to diagnose the mismatch (for example case mismatch like 'laptop' vs 'Laptop',
or missing column names) and repairs the SQL automatically.
"""

from __future__ import annotations

import difflib
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import sqlglot
from sqlglot import exp

from verdict.engine.generate import Attempt, generate_attempts
from verdict.engine.llm import SQLWriter
from verdict.engine.profiler import DatabaseProfile, format_profile_for_prompt
from verdict.engine.sqltext import SQL_PARSE_ERRORS
from verdict.eval.legacy.group import Grouping, group_from_results, run_and_group
from verdict.eval.legacy.sanity import SanityReport, check_sanity
from verdict.eval.legacy.split import find_split
from verdict.verifier.execute import execute_query
from verdict.verifier.pool import execute_isolated

log = logging.getLogger(__name__)

DEFAULT_MAX_REPAIR_ITERS = 3
DEFAULT_REPAIR_ATTEMPTS = 4



def _looks_empty(group) -> bool:
    """Empty, only NULL, or 0 from a filtered COUNT: worth a repair attempt."""
    return bool(group.is_empty_answer or getattr(group, "is_zero_filtered_count", False))


def max_repair_iters() -> int:
    try:
        return max(0, min(5, int(os.environ.get("VERDICT_REPAIR_MAX_ITERS", DEFAULT_MAX_REPAIR_ITERS))))
    except ValueError:
        return DEFAULT_MAX_REPAIR_ITERS


def max_repair_attempts() -> int:
    try:
        return max(1, min(8, int(os.environ.get("VERDICT_REPAIR_ATTEMPTS", DEFAULT_REPAIR_ATTEMPTS))))
    except ValueError:
        return DEFAULT_REPAIR_ATTEMPTS


@dataclass
class RepairOutcome:
    attempts: list[Attempt]
    grouping: Grouping
    sanity: SanityReport | None
    repair_attempts: int = 0
    repair_notes: list[str] = field(default_factory=list)


def _quote(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def _table_alias_map(tree: exp.Expr) -> dict[str, str]:
    out: dict[str, str] = {}
    for t in tree.find_all(exp.Table):
        if t.name:
            out[t.alias_or_name] = t.name
    return out


def _resolve_table(col: exp.Column, aliases: dict[str, str], profile: DatabaseProfile) -> str | None:
    if col.table:
        return aliases.get(col.table, col.table)
    cname = col.name.lower()
    matches = [t.name for t in profile.tables if any(c.name.lower() == cname for c in t.columns)]
    return matches[0] if len(matches) == 1 else (matches[0] if matches else None)


def _probe_column_values(
    db_path: Path, table: str, column: str, needle: str, timeout_s: float = 2.0
) -> tuple[list[str], str | None]:
    """Read-only probe for distinct column values and exact case/whitespace match."""
    qt, qc = _quote(table), _quote(column)
    # 1. Exact case-insensitive / trimmed match
    r_exact = execute_query(
        f"SELECT DISTINCT CAST({qc} AS TEXT) FROM {qt} "
        f"WHERE LOWER(TRIM(CAST({qc} AS TEXT))) = LOWER(TRIM('{needle.replace(chr(39), chr(39) * 2)}')) "
        f"LIMIT 5",
        db_path, timeout_s=timeout_s, use_first_pass_filter=False,
    )
    exact_match = str(r_exact.rows[0][0]) if r_exact.ok and r_exact.rows else None

    # 2. Sample distinct values (top 20)
    r_sample = execute_query(
        f"SELECT DISTINCT CAST({qc} AS TEXT) FROM {qt} WHERE {qc} IS NOT NULL LIMIT 20",
        db_path, timeout_s=timeout_s, use_first_pass_filter=False,
    )
    samples = [str(r[0]) for r in r_sample.rows] if r_sample.ok else []
    if exact_match is None and samples:
        close = difflib.get_close_matches(needle.lower(), [s.lower() for s in samples], n=1, cutoff=0.75)
        if close:
            exact_match = next(s for s in samples if s.lower() == close[0])
    return samples, exact_match


def _try_literal_case_repair(
    sql: str, db_path: Path, profile: DatabaseProfile
) -> tuple[str | None, list[str], list[str]]:
    """Inspect WHERE string literals and rewrite case/fuzzy mismatches locally.

    Returns (repaired_sql_or_None, repair_notes, diagnostic_probe_lines).
    """
    try:
        tree = sqlglot.parse_one(sql, read="sqlite")
    except SQL_PARSE_ERRORS:
        return None, [], []
    if tree is None:
        return None, [], []

    aliases = _table_alias_map(tree)
    notes: list[str] = []
    probes: list[str] = []
    changed = False

    def _rewrite_literal_node(col: exp.Column, lit: exp.Literal, wildcard_like: bool = False) -> bool:
        raw_val = str(lit.this)
        if wildcard_like:
            prefix = "%" if raw_val.startswith("%") else ""
            suffix = "%" if raw_val.endswith("%") else ""
            core = raw_val.strip("%_")
            if not core:
                return False
            needle = core
        else:
            prefix = ""
            suffix = ""
            needle = raw_val

        table = _resolve_table(col, aliases, profile)
        if not table:
            return False
        samples, match = _probe_column_values(db_path, table, col.name, needle)
        if samples:
            probes.append(f"{table}.{col.name} distinct sample values: {samples[:15]}")
        new_val = f"{prefix}{match}{suffix}" if match else raw_val
        if match and new_val != raw_val:
            lit.set("this", new_val)
            notes.append(f"Matched {table}.{col.name} value {raw_val!r} -> {new_val!r}")
            return True
        return False

    for cmp_node in tree.find_all(exp.EQ, exp.NEQ):
        col = cmp_node.left if isinstance(cmp_node.left, exp.Column) else (
            cmp_node.right if isinstance(cmp_node.right, exp.Column) else None
        )
        lit = cmp_node.right if isinstance(cmp_node.right, exp.Literal) else (
            cmp_node.left if isinstance(cmp_node.left, exp.Literal) else None
        )
        if col is not None and lit is not None and lit.is_string and _rewrite_literal_node(col, lit):
            changed = True

    for in_node in tree.find_all(exp.In):
        if not isinstance(in_node.this, exp.Column):
            continue
        col = in_node.this
        for item in in_node.expressions:
            if isinstance(item, exp.Literal) and item.is_string and _rewrite_literal_node(col, item):
                changed = True

    for like_node in tree.find_all(exp.Like, exp.ILike):
        if (isinstance(like_node.this, exp.Column) and isinstance(like_node.expression, exp.Literal)
                and like_node.expression.is_string
                and _rewrite_literal_node(like_node.this, like_node.expression, wildcard_like=True)):
            changed = True

    if not changed:
        return None, notes, probes
    return tree.sql(dialect="sqlite"), notes, probes


def _build_diagnostic_hint(
    attempts: list[Attempt],
    grouping: Grouping,
    sanity: SanityReport | None,
    profile: DatabaseProfile,
    probes: list[str],
    allow_sample_values: bool,
) -> str:
    lines = ["Previous SQL attempts needed repair:"]
    errors = [
        (attempts[i].sql, r.error)
        for i, r in enumerate(grouping.results)
        if r is not None and not r.ok and r.error
    ]
    for bad_sql, err in errors[:2]:
        lines.append(f"- Failed SQL: {bad_sql}")
        lines.append(f"  Error: {err}")
        # Suggest close column/table names if missing identifier
        for t in profile.tables:
            cols = [c.name for c in t.columns]
            for token in err.split():
                clean_tok = token.strip(".:'\",")
                close = difflib.get_close_matches(clean_tok, cols, n=3, cutoff=0.6)
                if close:
                    lines.append(f"  Did you mean column in {t.name}: {', '.join(close)}?")

    if grouping.top is not None and _looks_empty(grouping.top):
        lines.append(f"- Query returned empty or 0: {grouping.top.sqls[0]}")
        lines.append("  Check exact filter value casing/spelling or use LOWER(col) = LOWER('...').")

    if sanity and not sanity.ok:
        for w in sanity.warnings:
            lines.append(f"- Sanity check warning: {w}")

    if allow_sample_values and probes:
        lines.append("- Probed column values:")
        lines.extend(f"  {p}" for p in probes[:4])
    elif allow_sample_values:
        lines.append(format_profile_for_prompt(profile, include_values=True))

    lines.append("Write a corrected SQLite SELECT query that resolves these issues.")
    return "\n".join(lines)


def repair_if_needed(
    *,
    db_path: str | Path,
    question: str,
    writer: SQLWriter,
    schema: str,
    attempts: list[Attempt],
    grouping: Grouping,
    knowledge_block: str,
    profile: DatabaseProfile,
    prompt_style: str = "standard_v1",  # a version from verdict.engine.prompts
    allow_sample_values: bool = False,
    profile_context: str | None = None,
    conversation_context: str | None = None,
    max_iters: int | None = None,
    cancel_event: threading.Event | None = None,
    deadline: float | None = None,
) -> RepairOutcome:
    """Run bounded self-healing if the first pass failed, returned empty/0, or failed sanity checks."""
    db_path = Path(db_path)
    limit = max_repair_iters() if max_iters is None else max_iters

    top = grouping.top
    sanity = check_sanity(top.sqls[0], top.result, db_path) if top is not None else None

    # Do not repair genuine unanswerable refusals or genuine 2-meaning ambiguity splits.
    if grouping.n_cannot_answer > grouping.n_attempts // 2:
        return RepairOutcome(attempts, grouping, sanity)
    if find_split(grouping) is not None:
        return RepairOutcome(attempts, grouping, sanity)

    needs_repair = (
        top is None
        or _looks_empty(top)
        or (sanity is not None and sanity.should_repair)
    )
    if not needs_repair or limit <= 0:
        return RepairOutcome(attempts, grouping, sanity)

    cur_attempts = attempts
    cur_grouping = grouping
    cur_sanity = sanity
    latest_attempts = attempts
    latest_grouping = grouping
    latest_sanity = sanity
    notes: list[str] = []
    repair_count = 0
    seen_sql_sets: set[tuple[str, ...]] = {
        tuple(sorted(a.sql for a in attempts if a.sql))
    }

    for it in range(limit):
        if cancel_event is not None and cancel_event.is_set():
            break
        if deadline is not None and time.monotonic() >= deadline:
            break

        top_cur = latest_grouping.top
        # Step 1: Deterministic local probe & literal case repair on empty / filtered 0 queries.
        probes: list[str] = []
        if top_cur is not None and _looks_empty(top_cur):
            rep_sql, lit_notes, probes = _try_literal_case_repair(top_cur.sqls[0], db_path, profile)
            if rep_sql:
                # Execute repaired SQL once (not 8x), then re-map only broken matching attempts cleanly.
                rep_res = execute_isolated(rep_sql, db_path)
                if rep_res.ok:
                    broken_sqls = set(top_cur.sqls)
                    repaired_attempts: list[Attempt] = []
                    repaired_results = list(cur_grouping.results)
                    for idx, att in enumerate(cur_attempts):
                        if att.kind == "sql" and att.sql in broken_sqls:
                            repaired_attempts.append(
                                Attempt("sql", sql=rep_sql, raw=f"```sql\n{rep_sql}\n```")
                            )
                            repaired_results[idx] = rep_res
                        else:
                            repaired_attempts.append(att)
                    rep_group = group_from_results(repaired_attempts, repaired_results)
                    rep_top = rep_group.top
                    if rep_top is not None and not _looks_empty(rep_top):
                        rep_sanity = check_sanity(rep_top.sqls[0], rep_top.result, db_path)
                        notes.extend(lit_notes)
                        repair_count += 1
                        cur_attempts, cur_grouping, cur_sanity = repaired_attempts, rep_group, rep_sanity
                        latest_attempts, latest_grouping, latest_sanity = repaired_attempts, rep_group, rep_sanity
                        if not rep_sanity.should_repair:
                            break
                        continue

        # Step 2: LLM-guided inspect-plan-repair regeneration (capped to avoid 8x3x overload).
        if deadline is not None and (deadline - time.monotonic()) < 1.0:
            break
        repair_n = min(max_repair_attempts(), max(1, cur_grouping.n_attempts))
        diag_hint = _build_diagnostic_hint(
            latest_attempts, latest_grouping, latest_sanity, profile, probes, allow_sample_values
        )
        combined_knowledge = "\n\n".join(p for p in (knowledge_block, diag_hint) if p)
        try:
            new_attempts = generate_attempts(
                writer,
                schema,
                question,
                n=repair_n,
                knowledge=combined_knowledge,
                style=prompt_style,
                profile_context=profile_context,
                conversation_context=conversation_context,
                cancel_event=cancel_event,
                deadline=deadline,
            )
        except Exception as e:  # noqa: BLE001  (repair is optional; a writer failure ends it)
            log.debug("repair attempt failed: %s", type(e).__name__)
            break

        sig = tuple(sorted(a.sql for a in new_attempts if a.sql))
        if not sig or sig in seen_sql_sets:
            # Model repeated identical broken/empty SQL -> stop looping.
            break
        seen_sql_sets.add(sig)

        repair_count += 1
        new_grouping = run_and_group(new_attempts, db_path)
        new_top = new_grouping.top
        new_sanity = check_sanity(new_top.sqls[0], new_top.result, db_path) if new_top is not None else None
        latest_attempts, latest_grouping, latest_sanity = new_attempts, new_grouping, new_sanity

        # Keep new result only if it improved over the best result seen so far.
        improved = (
            (cur_grouping.top is None and new_top is not None)
            or (
                cur_grouping.top is not None
                and _looks_empty(cur_grouping.top)
                and new_top is not None
                and not _looks_empty(new_top)
            )
            or (
                new_top is not None
                and new_sanity is not None
                and new_sanity.ok
                and (cur_sanity is None or not cur_sanity.ok)
            )
        )
        if improved:
            notes.append(f"Auto-repaired query on iteration {it + 1}.")
            cur_attempts, cur_grouping, cur_sanity = new_attempts, new_grouping, new_sanity
            if new_top is not None and not _looks_empty(new_top) and new_sanity is not None and not new_sanity.should_repair:
                break

    return RepairOutcome(
        attempts=cur_attempts,
        grouping=cur_grouping,
        sanity=cur_sanity,
        repair_attempts=repair_count,
        repair_notes=notes,
    )
