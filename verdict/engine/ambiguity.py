"""Spot questions that have two meanings, and label each meaning.

    find_split(grouping) -> [group_a, group_b] or None
    label_meanings(sql_a, sql_b) -> ("uses freight_value", "without freight_value")

"What was our revenue in 2017?" can mean product price only, or price plus
freight. When the attempts split into two big groups with different answers,
that is usually the question being read two ways, not the model being random.
Verdict then shows both answers and lets the analyst pick, instead of
choosing one silently.

The rule (plan section 7): the two largest groups each hold at least 3 of 8
attempts. With a different number of attempts the same share is used.

Labels come from comparing the two SQL queries, not from asking a model, so
they work offline and cannot invent anything: they only name columns,
conditions and functions that differ between the two queries.
"""

from __future__ import annotations

import math

from verdict.engine.group import AnswerGroup, Grouping

#: Share of attempts each of the two groups must hold to count as a split.
SPLIT_MIN_SHARE = 3 / 8

MAX_LABEL_CHARS = 80


def split_min_size(n: int) -> int:
    """Smallest group size that counts towards a split, for n attempts."""
    return max(2, math.ceil(SPLIT_MIN_SHARE * n - 1e-9))


def find_split(grouping: Grouping) -> list[AnswerGroup] | None:
    """Return the two big groups if the attempts split into two meanings."""
    groups = [g for g in grouping.groups if not g.is_empty_answer]
    if len(groups) < 2 or grouping.n_attempts == 0:
        return None
    need = split_min_size(grouping.n_attempts)
    a, b = groups[0], groups[1]
    if a.size >= need and b.size >= need:
        return [a, b]
    return None


def _flatten_and(cond) -> list:
    from sqlglot import exp

    if cond is None:
        return []
    if isinstance(cond, exp.And):
        return _flatten_and(cond.left) + _flatten_and(cond.right)
    if isinstance(cond, exp.Paren):
        return _flatten_and(cond.this) if isinstance(cond.this, exp.And) else [cond]
    return [cond]


def _features(sql: str) -> dict[str, set[str]] | None:
    """The parts of a query worth naming in a label. None if it cannot be read."""
    try:
        import sqlglot
        from sqlglot import exp

        tree = sqlglot.parse_one(sql, read="sqlite")
    except Exception:
        return None
    if tree is None:
        return None

    columns = {c.name for c in tree.find_all(exp.Column) if c.name}
    conditions: set[str] = set()
    for where in tree.find_all(exp.Where):
        for p in _flatten_and(where.this):
            conditions.add(p.sql(dialect="sqlite"))

    having: set[str] = set()
    for hav in tree.find_all(exp.Having):
        for p in _flatten_and(hav.this):
            having.add(p.sql(dialect="sqlite"))

    functions = {f.key.upper() for f in tree.find_all(exp.AggFunc)}
    if any(d for d in tree.find_all(exp.Distinct)):
        functions.add("DISTINCT")

    joins: set[str] = set()
    for j in tree.find_all(exp.Join):
        side = (j.side or "").upper()
        kind = (j.kind or "").upper()
        jtype = f"{side} JOIN" if side else (f"{kind} JOIN" if kind else "INNER JOIN")
        target = j.this.name if isinstance(j.this, exp.Table) and j.this.name else ""
        joins.add(f"{jtype} {target}".strip())

    group_by = {
        g.sql(dialect="sqlite")
        for grp in tree.find_all(exp.Group)
        for g in grp.expressions
    }
    limits = {
        lim.expression.sql(dialect="sqlite")
        for lim in tree.find_all(exp.Limit)
        if lim.expression is not None
    }
    arith_types = (exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Mod, exp.Case)
    expressions = {e.sql(dialect="sqlite") for e in tree.find_all(*arith_types)}
    order_by = {
        o.sql(dialect="sqlite")
        for ord_node in tree.find_all(exp.Order)
        for o in ord_node.expressions
    }

    return {
        "columns": columns,
        "conditions": conditions,
        "having": having,
        "functions": functions,
        "joins": joins,
        "group_by": group_by,
        "limits": limits,
        "expressions": expressions,
        "order_by": order_by,
    }


def _extra(own: dict[str, set[str]], other: dict[str, set[str]]) -> dict[str, list[str]]:
    """Features that ``own`` has and ``other`` does not."""
    conds = sorted(own["conditions"] - other["conditions"])
    having = sorted(own["having"] - other["having"])
    joins = sorted(own["joins"] - other["joins"])
    group_by = sorted(own["group_by"] - other["group_by"])
    limits = sorted(own["limits"] - other["limits"])
    # A condition/having/group_by already names its columns; do not name them twice.
    mentioned = " ".join(conds + having + group_by).lower()
    cols = sorted(c for c in own["columns"] - other["columns"] if c.lower() not in mentioned)
    funcs = sorted(own["functions"] - other["functions"])
    # Only surface arithmetic expressions if no simpler column/filter/clause difference exists.
    exprs: list[str] = []
    if not (cols or conds or having or funcs or joins or group_by or limits):
        exprs = sorted(own["expressions"] - other["expressions"])
    orders: list[str] = []
    if not (cols or conds or having or funcs or joins or group_by or limits or exprs):
        orders = sorted(own["order_by"] - other["order_by"])
    return {
        "columns": cols,
        "conditions": conds,
        "having": having,
        "functions": funcs,
        "joins": joins,
        "group_by": group_by,
        "limits": limits,
        "expressions": exprs,
        "order_by": orders,
    }


def _describe(own: dict[str, set[str]], other: dict[str, set[str]]) -> list[str]:
    """Plain phrases for what ``own`` has and ``other`` does not."""
    d = _extra(own, other)
    parts = []
    if d["columns"]:
        parts.append("uses " + ", ".join(d["columns"]))
    if d["joins"]:
        parts.append("uses " + ", ".join(d["joins"]))
    if d["conditions"]:
        parts.append("only where " + " and ".join(d["conditions"]))
    if d["group_by"]:
        parts.append("grouped by " + ", ".join(d["group_by"]))
    if d["having"]:
        parts.append("having " + " and ".join(d["having"]))
    if d["functions"]:
        parts.append("with " + ", ".join(d["functions"]))
    if d["limits"]:
        parts.append("limit " + ", ".join(d["limits"]))
    if d["expressions"]:
        parts.append("uses " + ", ".join(d["expressions"]))
    if d["order_by"]:
        parts.append("ordered by " + ", ".join(d["order_by"]))
    return parts


def _describe_missing(own: dict[str, set[str]], other: dict[str, set[str]]) -> list[str]:
    """Plain phrases for the query that lacks what ``own`` has."""
    d = _extra(own, other)
    parts = []
    if d["columns"]:
        parts.append("without " + ", ".join(d["columns"]))
    if d["joins"]:
        parts.append("without " + ", ".join(d["joins"]))
    if d["conditions"]:
        parts.append("does not filter on " + " and ".join(d["conditions"]))
    if d["group_by"]:
        parts.append("not grouped by " + ", ".join(d["group_by"]))
    if d["having"]:
        parts.append("without having " + " and ".join(d["having"]))
    if d["functions"]:
        parts.append("without " + ", ".join(d["functions"]))
    if d["limits"]:
        parts.append("without limit " + ", ".join(d["limits"]))
    if d["expressions"]:
        parts.append("without " + ", ".join(d["expressions"]))
    if d["order_by"]:
        parts.append("not ordered by " + ", ".join(d["order_by"]))
    return parts


def _short(text: str) -> str:
    text = text[0].upper() + text[1:] if text else text
    return text if len(text) <= MAX_LABEL_CHARS else text[: MAX_LABEL_CHARS - 3].rstrip() + "..."


def label_meanings(sql_a: str, sql_b: str) -> tuple[str, str]:
    """Short labels saying how the two queries differ."""
    fa, fb = _features(sql_a), _features(sql_b)
    if fa is None or fb is None:
        return "Meaning A", "Meaning B"

    a_parts, b_parts = _describe(fa, fb), _describe(fb, fa)
    if a_parts and b_parts:
        return _short("; ".join(a_parts)), _short("; ".join(b_parts))
    if a_parts:
        return _short("; ".join(a_parts)), _short("; ".join(_describe_missing(fa, fb)))
    if b_parts:
        return _short("; ".join(_describe_missing(fb, fa))), _short("; ".join(b_parts))
    return "Meaning A", "Meaning B"
