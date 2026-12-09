"""Grain: a join must not repeat the rows a metric aggregates (fan-out).

    check = check_grain(semantic_report, contracts, unique_keys)

The classic defect: ``SUM(orders.total)`` after ``JOIN order_items`` counts each
order once per item, so revenue is overcounted while every other check passes.

How it decides, for each contract the query uses (``SemanticReport.matches``
says which scope computes the metric):

1. The aggregates of the metric's projection. MIN, MAX and any aggregate over
   DISTINCT are not changed by repeated rows; SUM, COUNT, AVG and the rest are.
   Only the repeat-sensitive ones are checked.
2. The *anchor*: the FROM / JOIN sources whose columns those aggregates read (for
   COUNT(*), the source holding the contract's grain table when the grain is
   written as ``table.column``, else the FROM source).
3. A join cannot repeat anchor rows when it is many-to-one: starting from the
   anchor, a source is "reached" when its columns that are set equal (ON or
   WHERE, top-level AND) to columns of reached sources, or to a constant, cover
   a unique key of that source. Any source not reached can repeat anchor rows.
4. Unique keys of a source: the table's primary key and unique constraints
   (``unique_keys``, from the database's metadata); for a CTE or derived
   table, its GROUP BY columns, all its columns under SELECT DISTINCT, one row
   for an aggregate without GROUP BY, or the keys of a table it passes through
   unrepeated. A pre-aggregated child (``JOIN (SELECT order_id, SUM(...) ...
   GROUP BY order_id)``) is therefore safe.
5. When the anchor is itself a CTE / derived table that does not aggregate,
   the same test runs inside it, for the columns the metric reads from it.

Fail closed, but not noisy: when a source that could repeat rows is a table
whose keys are not known, the check is ``skipped`` with the reason, visible in
the receipt. Not known: a warehouse (keys not collected), a view, a database
profiled before keys were collected, and a table that declares no primary key
or unique constraint at all (tables loaded from CSV or Excel files): no
declaration says nobody declared one, not that no column is unique. A table
that declares keys is judged by them. It is not required then: requiring it would send
every metric question on such a database to review. When the keys are known it
always ends passed or failed, and ``Evaluation.required_extra`` makes it a
required check. A known fan-out is a failure (severity review) even when some
other source is unknown.

Limits: equalities are taken from top-level AND conditions only (an OR-ed join
condition is not proven many-to-one, so it can fail); keys are not traced
through UNION; a metric that reads columns of two sources at once (``SUM(o.x *
i.y)``) takes both as the anchor and does not check them against each other.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from sqlglot import exp
from sqlglot.optimizer.scope import Scope

from verdict.engine.contracts import SemanticContract
from verdict.engine.trust import Check, failed, passed, skipped

#: table (lower-case) -> its declared unique column sets (lower-case). A table
#: that is absent, or declares none (an empty tuple), has unknown keys.
UniqueKeys = Mapping[str, tuple[frozenset[str], ...]]

_MAX_DEPTH = 8
#: aggregates whose result does not change when input rows repeat
_REPEAT_SAFE = (exp.Min, exp.Max)


def normalize_keys(raw: Mapping[str, Iterable[Iterable[str]]] | None) -> dict[str, tuple[frozenset[str], ...]] | None:
    """``{"orders": [["order_id"]], ...}`` (a profile's ``unique_keys``) as UniqueKeys."""
    if raw is None:
        return None
    return {t.lower(): tuple(frozenset(c.lower() for c in key) for key in keys if key)
            for t, keys in raw.items()}


def _strip(node: exp.Expr) -> exp.Expr:
    while isinstance(node, (exp.Paren, exp.Alias)):
        node = node.this
    return node


def _flat_and(node: exp.Expr) -> list[exp.Expr]:
    node = _strip(node)
    if isinstance(node, exp.And):
        return _flat_and(node.left) + _flat_and(node.right)
    return [node]


def _aggregates(node: exp.Expr) -> list[exp.AggFunc]:
    """Aggregates in ``node`` that collapse rows (not window functions)."""
    return [a for a in node.find_all(exp.AggFunc) if not isinstance(a.parent, exp.Window)
            and a.find_ancestor(exp.Window) is None]


def _repeat_sensitive(agg: exp.AggFunc) -> bool:
    return not isinstance(agg, _REPEAT_SAFE) and not isinstance(agg.this, exp.Distinct)


def _from_alias(scope: Scope) -> str | None:
    q = scope.expression
    frm = q.args.get("from_") or q.args.get("from")
    return frm.this.alias_or_name if frm is not None else None


@dataclass
class _Finding:
    fans_out: list[str] = field(default_factory=list)     # sources known to repeat anchor rows
    unknown: list[str] = field(default_factory=list)      # sources whose keys are not known


def _bindings(scope: Scope) -> tuple[list[tuple[str, str, str, str]], set[tuple[str, str]]]:
    """Column equalities between two sources, and columns set equal to a constant,
    from the top-level AND parts of WHERE and every JOIN's ON."""
    q = scope.expression
    conds = [q.args["where"].this] if q.args.get("where") is not None else []
    conds += [j.args["on"] for j in q.args.get("joins") or [] if j.args.get("on") is not None]
    pairs, constants = [], set()
    for part in (p for c in conds for p in _flat_and(c)):
        if not isinstance(part, exp.EQ):
            continue
        left, right = _strip(part.left), _strip(part.right)
        if isinstance(left, exp.Column) and isinstance(right, exp.Column):
            if left.table and right.table and left.table != right.table:
                pairs.append((left.table.lower(), left.name.lower(), right.table.lower(), right.name.lower()))
        elif isinstance(left, exp.Column) and isinstance(right, exp.Literal) and left.table:
            constants.add((left.table.lower(), left.name.lower()))
        elif isinstance(right, exp.Column) and isinstance(left, exp.Literal) and right.table:
            constants.add((right.table.lower(), right.name.lower()))
    return pairs, constants


def _sources(scope: Scope) -> dict[str, exp.Table | Scope]:
    """FROM / JOIN sources of ``scope`` (not subqueries in WHERE or SELECT)."""
    return {alias.lower(): src for alias, (_node, src) in scope.selected_sources.items()}


def _reach(scope: Scope, anchors: set[str], keys: UniqueKeys, depth: int) -> tuple[set[str], set[str]]:
    """Sources reached many-to-one from ``anchors``, and the unreached ones whose keys are unknown."""
    sources = _sources(scope)
    pairs, constants = _bindings(scope)
    reached = set(anchors)
    known: dict[str, tuple[list[frozenset[str]], bool]] = {}
    changed = True
    while changed:
        changed = False
        for alias, src in sources.items():
            if alias in reached:
                continue
            if alias not in known:
                known[alias] = source_keys(src, keys, depth + 1)
            bound = {c for a, c in constants if a == alias}
            for a, ca, b, cb in pairs:
                if a == alias and b in reached:
                    bound.add(ca)
                elif b == alias and a in reached:
                    bound.add(cb)
            if any(k <= bound for k in known[alias][0]):
                reached.add(alias)
                changed = True
    unknown = {a for a in sources if a not in reached and not known.get(a, ([], True))[1]}
    return reached, unknown


def source_keys(src: exp.Table | Scope, keys: UniqueKeys, depth: int = 0) -> tuple[list[frozenset[str]], bool]:
    """Unique column sets of a FROM source (by output name), and whether that is known."""
    if isinstance(src, exp.Table):
        found = keys.get(src.name.lower())
        return (list(found), True) if found else ([], False)
    if depth > _MAX_DEPTH or not isinstance(src.expression, exp.Select):
        return [], False                       # UNION and the like: not traced
    q = src.expression
    outputs: dict[str, exp.Expr] = {s.alias_or_name.lower(): _strip(s) for s in q.selects}
    group = q.args.get("group")
    if group is not None:
        names = []
        for g in group.expressions:
            g_sql = _strip(g).sql()
            name = next((n for n, e in outputs.items() if e.sql() == g_sql), None)
            if name is None:
                return [], True                 # grouped by something it does not return
            names.append(name)
        return [frozenset(names)], True
    if any(_aggregates(s) for s in q.selects):
        return [frozenset()], True              # an aggregate without GROUP BY: one row
    if q.args.get("distinct") is not None:
        return [frozenset(outputs)], True
    # A pass-through: the keys of a source that no join in here repeats.
    sources = _sources(src)
    any_unknown = False
    for alias, inner in sources.items():
        reached, unknown = _reach(src, {alias}, keys, depth)
        if reached != set(sources):
            any_unknown = any_unknown or bool(unknown)
            continue
        inner_keys, known = source_keys(inner, keys, depth + 1)
        if not known:
            any_unknown = True
            continue
        passed_on: dict[str, str] = {}
        for name, e in outputs.items():
            if isinstance(e, exp.Column) and (e.table or "").lower() == alias:
                passed_on.setdefault(e.name.lower(), name)
        out = [frozenset(passed_on[c] for c in k) for k in inner_keys if k <= set(passed_on)]
        return out, True
    return [], not any_unknown


def _source_of(scope: Scope, col: exp.Column) -> str | None:
    alias = (col.table or "").lower()
    return alias if alias in _sources(scope) else None


def _fan_out(scope: Scope, anchors: set[str], keys: UniqueKeys, depth: int, out: _Finding,
             needed: Mapping[str, set[str]]) -> None:
    """Record in ``out`` the sources of ``scope`` (and of the CTEs / derived tables
    the anchor reads through) that can repeat anchor rows."""
    sources = _sources(scope)
    reached, unknown = _reach(scope, anchors, keys, depth)
    for alias, src in sources.items():
        if alias in reached:
            continue
        name = src.name if isinstance(src, exp.Table) else f"{alias} (a subquery)"
        (out.unknown if alias in unknown else out.fans_out).append(name)
    if depth >= _MAX_DEPTH:
        return
    for alias in anchors:
        inner = sources.get(alias)
        if not isinstance(inner, Scope) or not isinstance(inner.expression, exp.Select):
            continue
        q = inner.expression
        if q.args.get("group") is not None or q.args.get("distinct") is not None \
                or any(_aggregates(s) for s in q.selects):
            continue                           # pre-aggregated or de-duplicated: repeats stop here
        inner_needed: dict[str, set[str]] = {}
        for sel in q.selects:
            if sel.alias_or_name.lower() not in needed.get(alias, set()):
                continue
            value = _strip(sel)
            for c in [value] if isinstance(value, exp.Column) else list(value.find_all(exp.Column)):
                a = _source_of(inner, c)
                if a is not None:
                    inner_needed.setdefault(a, set()).add(c.name.lower())
        first = _from_alias(inner)
        inner_anchors = set(inner_needed) or ({first.lower()} if first else set())
        _fan_out(inner, inner_anchors, keys, depth + 1, out, inner_needed)


def _grain_table(contract: SemanticContract) -> str | None:
    key = contract.grain_key()
    return key[0][0] if key else None


def metric_fan_out(contract: SemanticContract, scope: Scope, projection: exp.Expr,
                   keys: UniqueKeys) -> tuple[str, _Finding] | None:
    """(the repeat-sensitive aggregate, what can repeat its rows), or None when
    nothing in the metric is sensitive to repeated rows."""
    sensitive = [a for a in _aggregates(projection) if _repeat_sensitive(a)]
    if not sensitive:
        return None
    needed: dict[str, set[str]] = {}
    for agg in sensitive:
        for c in agg.find_all(exp.Column):
            a = _source_of(scope, c)
            if a is not None:
                needed.setdefault(a, set()).add(c.name.lower())
    anchors = set(needed)
    if not anchors:                            # COUNT(*): the grain table, else the FROM source
        table = _grain_table(contract)
        anchors = {a for a, s in _sources(scope).items() if isinstance(s, exp.Table) and s.name.lower() == table}
        anchors = anchors or ({_from_alias(scope) or ""} - {""})
        anchors = {a.lower() for a in anchors}
    finding = _Finding()
    _fan_out(scope, anchors, keys, 0, finding, needed)
    return sensitive[0].sql(), finding


def check_grain(
    matches: Mapping[str, tuple[Scope, exp.Expr]],
    contracts: Sequence[SemanticContract],
    keys: UniqueKeys | None,
) -> Check:
    """One ``grain`` check over every used contract found in the query.
    ``matches``: metric_id -> (the scope computing it, its projection)."""
    if keys is None:
        return skipped("grain", "semantic", "unique keys of this database are not known, so join fan-out "
                                            "was not checked")
    by_id = {c.metric_id: c for c in contracts}
    problems, unknown, checked = [], [], []
    for metric_id, (scope, projection) in sorted(matches.items()):
        contract = by_id.get(metric_id)
        if contract is None:
            continue
        result = metric_fan_out(contract, scope, projection, keys)
        checked.append(metric_id)
        if result is None:
            continue
        agg, finding = result
        for name in sorted(set(finding.fans_out)):
            problems.append(f"{metric_id}: joining {name} repeats each {contract.grain} row once per matching "
                            f"{name} row (the join does not cover a unique key of {name}); "
                            f"{agg} would overcount")
        unknown += [f"{metric_id}: {name}" for name in sorted(set(finding.unknown))]
    if problems:
        return failed("grain", "semantic", "; ".join(problems))
    if unknown:
        return skipped("grain", "semantic", "unique keys not known, so these joins could repeat rows: "
                       + "; ".join(unknown))
    return passed("grain", "semantic", ", ".join(checked) if checked else "no metric to check")
