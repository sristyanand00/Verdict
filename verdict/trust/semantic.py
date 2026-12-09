"""Generated SQL checked against approved semantic contracts, on normalized ASTs.

    report = check_semantics(policy_report.tree, contracts, declared_metric_ids, schema)

Contracts are parsed in the dialect they were validated in (``contract.dialect``:
the database's, the same one the query is read in).

For each contract the query uses (declared by the analyst, or recognized by its
expression):

    contract_expression   the contract's expression appears in the query
    contract_filters      every required filter is applied to that metric
    contract_dimensions   it is grouped only by approved dimensions
    tautologies           (every query) no condition that is always true or false

Normal form (``canon``) makes equal meanings compare equal:

* columns become ``table.column`` of the real table, through aliases, CTEs and
  derived tables (a CTE's column is replaced by the expression that made it);
* ``a - b + c`` and ``a + c - b`` are the same multiset of signed terms;
  ``*``, ``AND``, ``OR`` operands are sorted; ``=``/``<>`` sides are sorted;
* ``5 < x`` is ``x > 5``; ``NOT (x = 1)`` is ``x <> 1``; ``IN ('a')`` is ``= 'a'``;
* string literals stay exact (``'delivered'`` is not ``'Delivered'``).

A required filter counts only as a top-level AND condition (WHERE, HAVING, or an
INNER JOIN's ON) of the scope that computes the metric or of a CTE / derived
table feeding it. Under an OR, in a LEFT JOIN's ON, or in an unrelated
subquery, it does not count.

All failures here are severity "review": a wrong meaning is for a person to
judge, not a safety block.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from sqlglot import exp
from sqlglot.optimizer.scope import Scope, build_scope, traverse_scope
from sqlglot.optimizer.simplify import simplify

from verdict.engine.contracts import SemanticContract
from verdict.engine.trust import Check, failed, passed
from verdict.trust.policy import source_table

ColumnResolver = Callable[[exp.Column], str]

_FLIP = {exp.GT: exp.LT, exp.LT: exp.GT, exp.GTE: exp.LTE, exp.LTE: exp.GTE}
_COMPLEMENT = {exp.GT: exp.LTE, exp.LTE: exp.GT, exp.GTE: exp.LT, exp.LT: exp.GTE,
               exp.EQ: exp.NEQ, exp.NEQ: exp.EQ}
_MAX_INLINE_DEPTH = 8


# -- normal form ------------------------------------------------------------------------

def _num(text: str) -> str:
    f = float(text)
    return str(int(f)) if f.is_integer() else repr(f)


def _strip(node: exp.Expr) -> exp.Expr:
    while isinstance(node, (exp.Paren, exp.Alias)):
        node = node.this
    return node


def _terms(node: exp.Expr, sign: int, col: ColumnResolver) -> list[str]:
    node = _strip(node)
    if isinstance(node, exp.Add):
        return _terms(node.left, sign, col) + _terms(node.right, sign, col)
    if isinstance(node, exp.Sub):
        return _terms(node.left, sign, col) + _terms(node.right, -sign, col)
    if isinstance(node, exp.Neg):
        return _terms(node.this, -sign, col)
    return [("+" if sign > 0 else "-") + canon(node, col)]


def _flat(node: exp.Expr, cls: type[exp.Binary]) -> list[exp.Expr]:
    node = _strip(node)
    if isinstance(node, cls):
        return _flat(node.left, cls) + _flat(node.right, cls)
    return [node]


def negate(node: exp.Expr) -> exp.Expr:
    """The logical opposite of a condition (ignoring NULLs)."""
    node = _strip(node)
    if isinstance(node, exp.Not):
        return _strip(node.this)
    if isinstance(node, exp.Binary):
        cls = _COMPLEMENT.get(type(node))
        if cls is not None:
            return cls(this=node.left.copy(), expression=node.right.copy())
    return exp.Not(this=node.copy())


def canon(node: exp.Expr, col: ColumnResolver) -> str:
    """The normal form of ``node`` (see the module docstring)."""
    node = _strip(node)
    if isinstance(node, exp.Column):
        return col(node)
    if isinstance(node, exp.Literal):
        return f"'{node.this}'" if node.is_string else _num(node.this)
    if isinstance(node, exp.Boolean):
        return "true" if node.this else "false"
    if isinstance(node, exp.Null):
        return "null"
    if isinstance(node, (exp.Add, exp.Sub, exp.Neg)):
        terms = sorted(_terms(node, 1, col))
        return terms[0][1:] if len(terms) == 1 and terms[0][0] == "+" else f"sum({','.join(terms)})"
    if isinstance(node, (exp.Mul, exp.And, exp.Or)):
        parts = sorted(canon(p, col) for p in _flat(node, type(node)))
        return f"{node.key}({','.join(parts)})"
    if isinstance(node, (exp.EQ, exp.NEQ)):
        return f"{node.key}({','.join(sorted([canon(node.left, col), canon(node.right, col)]))})"
    if isinstance(node, exp.Binary) and type(node) in _FLIP:
        left, right = _strip(node.left), _strip(node.right)
        if not isinstance(left, exp.Column) and isinstance(right, exp.Column):
            return f"{_FLIP[type(node)].key}({canon(right, col)},{canon(left, col)})"
        return f"{node.key}({canon(left, col)},{canon(right, col)})"
    if isinstance(node, exp.In) and not node.args.get("query"):
        values = node.expressions
        if len(values) == 1:
            return canon(exp.EQ(this=node.this.copy(), expression=values[0].copy()), col)
        return f"in({canon(node.this, col)},[{','.join(sorted(canon(v, col) for v in values))}])"
    if isinstance(node, exp.Not):
        inner = _strip(node.this)
        if isinstance(inner, exp.Not) or type(inner) in _COMPLEMENT:
            return canon(negate(inner), col)
        return f"not({canon(inner, col)})"
    parts = []
    for key in sorted(node.args):
        v = node.args[key]
        if v is None or v is False or v == []:
            continue
        if isinstance(v, exp.Expression):
            parts.append(f"{key}={canon(v, col)}")
        elif isinstance(v, list):
            parts.append(f"{key}=[{','.join(canon(x, col) for x in v if isinstance(x, exp.Expression))}]")
        else:
            parts.append(f"{key}={str(v).lower()}")
    return f"{node.key}({';'.join(parts)})"


def contract_resolver(schema: Mapping[str, Iterable[str]]) -> ColumnResolver:
    """Contract columns: ``table.column``; an unqualified column takes the one table
    that has it (contracts with an ambiguous column are refused when saved)."""
    owners: dict[str, list[str]] = {}
    for t, cols in schema.items():
        for c in cols:
            owners.setdefault(c.lower(), []).append(t.lower())

    def col(c: exp.Column) -> str:
        if c.table:
            return f"{c.table.lower()}.{c.name.lower()}"
        tables = owners.get(c.name.lower(), [])
        return f"{tables[0]}.{c.name.lower()}" if len(tables) == 1 else f"?.{c.name.lower()}"

    return col


def query_resolver(scope: Scope, depth: int = 0, lineage: set | None = None) -> ColumnResolver:
    """Query columns (of a qualified tree): ``table.column`` of the real table, or the
    expression a CTE / derived table computed under that name. ``lineage``, if
    given, collects the scopes inlined through (where the value was computed)."""

    def col(c: exp.Column) -> str:
        src = source_table(scope, c.table)
        if isinstance(src, exp.Table):
            return f"{src.name.lower()}.{c.name.lower()}"
        if isinstance(src, Scope) and depth < _MAX_INLINE_DEPTH:
            for sel in getattr(src.expression, "selects", []):
                if sel.alias_or_name.lower() == c.name.lower():
                    if lineage is not None:
                        lineage.add(src)
                    return canon(sel, query_resolver(src, depth + 1, lineage))
        return f"?.{c.name.lower()}"

    return col


def instance_resolver(c: exp.Column) -> str:
    """A column of a qualified tree as ``alias.column``: two instances of one table
    (a self-join, a CTE over the same table) stay different."""
    return f"{(c.table or '').lower()}.{c.name.lower()}"


def base_columns_of(node: exp.Expr, scope: Scope, depth: int = 0) -> set[str]:
    """Real ``table.column`` names ``node`` depends on, through CTEs and derived tables."""
    out: set[str] = set()
    for c in [node] if isinstance(node, exp.Column) else node.find_all(exp.Column):
        src = source_table(scope, c.table)
        if isinstance(src, exp.Table):
            out.add(f"{src.name.lower()}.{c.name.lower()}")
        elif isinstance(src, Scope) and depth < _MAX_INLINE_DEPTH:
            for sel in getattr(src.expression, "selects", []):
                if sel.alias_or_name.lower() == c.name.lower():
                    out |= base_columns_of(_strip(sel), src, depth + 1)
    return out


# -- scopes and conditions ----------------------------------------------------------------

def _feeding(scope: Scope) -> list[Scope]:
    """``scope`` and every CTE / derived table it reads from, transitively."""
    out, todo = [], [scope]
    while todo:
        s = todo.pop()
        if s in out:
            continue
        out.append(s)
        todo += [src for src in s.sources.values() if isinstance(src, Scope)]
        todo += list(getattr(s, "union_scopes", []) or [])
    return out


def _conjuncts(scope: Scope) -> list[exp.Expr]:
    """Top-level AND parts of the row filters: WHERE and INNER JOIN ... ON (not
    HAVING, which filters groups, nor an outer join's ON, which filters nothing)."""
    q = scope.expression
    conds = [q.args["where"].this] if q.args.get("where") is not None else []
    for j in q.args.get("joins") or []:
        side = (j.args.get("side") or "").upper()
        if j.args.get("on") is not None and side not in ("LEFT", "RIGHT", "FULL"):
            conds.append(j.args["on"])
    return [part for c in conds for part in _flat(c, exp.And)]


def _all_conditions(tree: exp.Expr) -> list[tuple[exp.Expr, Scope]]:
    out = []
    for scope in traverse_scope(tree):
        q = scope.expression
        for key in ("where", "having"):
            if q.args.get(key) is not None:
                out.append((q.args[key].this, scope))
        for j in q.args.get("joins") or []:
            if j.args.get("on") is not None:
                out.append((j.args["on"], scope))
    return out


# -- tautologies ------------------------------------------------------------------------

def _leaves(node: exp.Expr) -> list[exp.Expr]:
    node = _strip(node)
    if isinstance(node, (exp.And, exp.Or)):
        return _leaves(node.left) + _leaves(node.right)
    if isinstance(node, exp.Not):
        return _leaves(node.this)
    return [node]


def _number(node: exp.Expr) -> float | None:
    node = _strip(node)
    if isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal) and not node.this.is_string:
        return -float(node.this.this)
    if isinstance(node, exp.Literal) and not node.is_string:
        return float(node.this)
    return None


def _contradiction(parts: list[exp.Expr], col: ColumnResolver) -> str | None:
    """Why an AND of ``parts`` can never be true, or None: two different values
    for one column, or numeric bounds that leave nothing (x > 5 AND x < 3)."""
    equal: dict[str, set[str]] = {}
    low: dict[str, tuple[float, bool]] = {}     # column -> (bound, inclusive)
    high: dict[str, tuple[float, bool]] = {}
    for raw in parts:
        p = _strip(raw)
        if isinstance(p, exp.Between):
            lo, hi = _number(p.args["low"]), _number(p.args["high"])
            if lo is not None and hi is not None and lo > hi:
                return f"'{p.sql()}' has its bounds the wrong way round"
            continue
        if not isinstance(p, (exp.EQ, exp.GT, exp.GTE, exp.LT, exp.LTE)):
            continue
        cls: type[exp.Binary] = type(p)
        left, right = _strip(p.left), _strip(p.right)
        if not isinstance(left, exp.Column) and isinstance(right, exp.Column):
            left, right, cls = right, left, _FLIP.get(cls, cls)
        if not isinstance(left, exp.Column) or not isinstance(right, (exp.Literal, exp.Neg)):
            continue
        key = col(left)
        if cls is exp.EQ:
            equal.setdefault(key, set()).add(canon(right, col))
            n = _number(right)
            if n is not None:
                low[key] = max(low.get(key, (n, True)), (n, True))
                high[key] = min(high.get(key, (n, True)), (n, True))
            continue
        n = _number(right)
        if n is None:
            continue
        if cls in (exp.GT, exp.GTE):
            cand = (n, cls is exp.GTE)
            cur = low.get(key)
            low[key] = cand if cur is None or cand[0] > cur[0] or (cand[0] == cur[0] and not cand[1]) else cur
        else:
            cand = (n, cls is exp.LTE)
            cur = high.get(key)
            high[key] = cand if cur is None or cand[0] < cur[0] or (cand[0] == cur[0] and not cand[1]) else cur
    for key, values in equal.items():
        if len(values) > 1:
            return f"{key} cannot equal {' and '.join(sorted(values))} at once"
    for key in set(low) & set(high):
        (lo, lo_in), (hi, hi_in) = low[key], high[key]
        if lo > hi or (lo == hi and not (lo_in and hi_in)):
            return f"no value of {key} satisfies its bounds"
    return None


def tautology_problems(cond: exp.Expr, col: ColumnResolver = instance_resolver) -> list[str]:
    """Parts of ``cond`` that are always true or always false. Compare columns by
    instance (``instance_resolver``), so a self-join is not "x = x"."""
    problems = []
    for leaf in _leaves(cond):
        if leaf.find(exp.Column) is None and leaf.find(exp.Select) is None:
            problems.append(f"'{leaf.sql()}' does not depend on any column")
        elif isinstance(leaf, exp.Binary) and type(leaf) in _COMPLEMENT \
                and canon(leaf.left, col) == canon(leaf.right, col):
            problems.append(f"'{leaf.sql()}' compares a value with itself")
        elif isinstance(leaf, exp.Like) and isinstance(leaf.expression, exp.Literal) \
                and leaf.expression.is_string and set(leaf.expression.this) == {"%"}:
            problems.append(f"'{leaf.sql()}' matches every value")
    for raw in [cond, *cond.find_all(exp.Or, exp.And)]:
        node = _strip(raw)
        if not isinstance(node, (exp.Or, exp.And)):
            continue
        parts = _flat(node, type(node))
        forms = {canon(p, col) for p in parts}
        for p in parts:
            if canon(negate(p), col) in forms:
                kind = "always true" if isinstance(node, exp.Or) else "always false"
                problems.append(f"'{node.sql()}' is {kind} (it contains a condition and its opposite)")
                break
        if isinstance(node, exp.And):
            why = _contradiction(parts, col)
            if why:
                problems.append(f"'{node.sql()}' is always false ({why})")
    for leaf in _leaves(cond):
        if isinstance(leaf, exp.Between):
            why = _contradiction([leaf], col)
            if why:
                problems.append(why)
    try:
        folded = simplify(cond.copy())
    except Exception:  # noqa: BLE001  (simplify is a second opinion; failing to fold is fine)
        folded = None
    if isinstance(folded, exp.Boolean) and not problems:
        problems.append(f"'{cond.sql()}' is always {'true' if folded.this else 'false'}")
    return sorted(set(problems))


# -- the validator ------------------------------------------------------------------------

@dataclass(frozen=True)
class SemanticReport:
    checks: tuple[Check, ...]
    #: metric_id -> index of the result column that holds the metric
    metric_columns: Mapping[str, int] = field(default_factory=dict)
    used: tuple[str, ...] = ()
    #: metric_id -> (the scope that computes it, the projection holding it), for
    #: the grain check (verdict/trust/grain.py)
    matches: Mapping[str, tuple[Scope, exp.Expr]] = field(default_factory=dict)


#: Wrappers that leave a metric's value as it is (up to rounding / type).
_NEUTRAL = (exp.Round, exp.Cast)


def _unwrap(node: exp.Expr) -> exp.Expr:
    node = _strip(node)
    while isinstance(node, _NEUTRAL):
        node = _strip(node.this)
    return node


@dataclass(frozen=True)
class _Match:
    scope: Scope
    index: int | None          # the result column, for a top-level match in the outermost query
    returned: bool             # the metric is a projection as is (not inside another expression)
    lineage: frozenset         # scopes the value was computed through
    projection: exp.Expr       # the projection that holds it


def _match(scope: Scope, target: str) -> _Match | None:
    """Where ``target`` is in ``scope``'s projections: as a whole projection
    (optionally under ROUND / CAST), or only inside another expression."""
    nested: exp.Expr | None = None
    for i, sel in enumerate(getattr(scope.expression, "selects", [])):
        lineage: set = set()
        if canon(_unwrap(sel), query_resolver(scope, lineage=lineage)) == target:
            return _Match(scope, i, True, frozenset(lineage | {scope}), sel)
        col = query_resolver(scope)
        if nested is None and any(canon(n, col) == target for n in sel.walk() if isinstance(n, exp.Expression)):
            nested = sel
    return _Match(scope, None, False, frozenset({scope}), nested) if nested is not None else None


def check_semantics(
    tree: exp.Expr,
    contracts: Sequence[SemanticContract],
    declared: Iterable[str],
    schema: Mapping[str, Iterable[str]],
) -> SemanticReport:
    """``tree``: the qualified query (PolicyReport.tree). ``contracts``: approved
    contracts available to this caller. ``declared``: metric ids the plan says it uses."""
    root = build_scope(tree)
    if root is None:
        return SemanticReport((failed("tautologies", "semantic", "the query could not be analyzed"),))
    ccol = contract_resolver(schema)
    by_id = {c.metric_id: c for c in contracts}
    declared = set(declared) & set(by_id)
    scopes = list(traverse_scope(tree))

    # Which contracts apply: declared ones, plus any whose expression is in the
    # query. Recognition by expression only counts for an expression no other
    # contract shares (delivered_orders and all_orders can share COUNT(...) and
    # differ only in filters); a shared one applies only when declared.
    targets = {c.metric_id: canon(c.parsed_expression(), ccol) for c in contracts}
    shared = {t for t in targets.values() if list(targets.values()).count(t) > 1}
    found: dict[str, _Match] = {}
    for c in contracts:
        target = targets[c.metric_id]
        if target in shared and c.metric_id not in declared:
            continue
        for scope in [root, *[s for s in scopes if s is not root]]:
            match = _match(scope, target)
            if match is not None:
                found[c.metric_id] = match
                break
    used = sorted(declared | set(found))
    set_operation = tree.find(exp.Union, exp.Intersect, exp.Except) is not None

    checks: list[Check] = []
    if used:
        problems = [f"{m}: the approved expression is not in the query ({by_id[m].expression})"
                    for m in used if m not in found]
        # The metric must be what the query returns: a projection of the outermost
        # query as is (ROUND / CAST allowed), not inside another expression
        # (SUM(...) * 0, CASE WHEN ... THEN SUM(...) ...), nor only in a subquery.
        problems += [f"{m}: the query does not return the approved metric as is"
                     for m, f in found.items() if m in used and not (f.returned and f.scope is root)]
        checks.append(failed("contract_expression", "semantic", "; ".join(problems)) if problems
                      else passed("contract_expression", "semantic", ", ".join(used)))

        missing_filters, bad_dims = [], []
        if set_operation:
            missing_filters.append("the query combines results with UNION / INTERSECT / EXCEPT; "
                                   "each part's filters must be checked by a person")
        for m in used:
            c = by_id[m]
            hit = found.get(m)
            scope = hit.scope if hit else root
            # Filters count where the metric's value was computed: its own query
            # and the CTEs / derived tables it was inlined from (not a CTE joined
            # only to narrow some other row set).
            lineage = hit.lineage if hit and hit.returned else frozenset(_feeding(root))
            have = {canon(part, query_resolver(s)) for s in lineage for part in _conjuncts(s)}
            for f, parsed in zip(c.required_filters, c.parsed_filters(), strict=True):
                if canon(parsed, ccol) not in have:
                    missing_filters.append(f"{m}: {f}")
            if c.dimensions:
                allowed = {canon(d, ccol) for d in c.parsed_dimensions()}
                group = scope.expression.args.get("group")
                for g in group.expressions if group is not None else []:
                    for b in base_columns_of(_strip(g), scope):
                        if b not in allowed:
                            bad_dims.append(f"{m}: {b}")
        checks.append(failed("contract_filters", "semantic", "required filter missing or changed: "
                             + "; ".join(missing_filters)) if missing_filters
                      else passed("contract_filters", "semantic"))
        checks.append(failed("contract_dimensions", "semantic", "not an approved dimension: "
                             + "; ".join(sorted(set(bad_dims)))) if bad_dims
                      else passed("contract_dimensions", "semantic"))

    problems = []
    for cond, _scope in _all_conditions(tree):
        problems += tautology_problems(cond)
    checks.append(failed("tautologies", "semantic", "; ".join(sorted(set(problems)))) if problems
                  else passed("tautologies", "semantic"))

    metric_columns = {m: f.index for m, f in found.items() if f.returned and f.scope is root and f.index is not None}
    matches = {m: (f.scope, f.projection) for m, f in found.items()}
    return SemanticReport(tuple(checks), metric_columns, tuple(used), matches)
