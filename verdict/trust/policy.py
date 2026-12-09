"""Data policy and the SQL policy validator (on the AST, never on text).

    perms = policy.resolve(roles={"member"}, schema=tables)
    report = check_policy(sql, PolicyInputs(schema, perms, approved_joins, max_rows=1000), "sqlite")
    report.executable          # False when any check failed with severity "block"

Data policy (per org and database; ``DataPolicy()`` allows every table and column)
    tables              per-table rules: which org roles may read the table, and
                        restricted columns readable only by listed roles
    default_allow       whether a table without a rule is readable
    approved_joins      "orders.customer_id = customers.customer_id", ...; when
                        empty, the database's known relationships are used
    max_rows            the row cap of every result
    allow_cross_join    cross joins are refused unless this is set

Checks (category, severity of a failure)
    read_only_sql       policy, block   one SELECT; no write, DDL, blocked function
    allowed_functions   policy, block   only functions on ALLOWED_SQL_FUNCTIONS (an
                        allowlist: aggregates, arithmetic, text, dates, conditionals,
                        window functions); no table functions (json_each,
                        pragma_table_info, table_to_xml, current_setting, ...)
    authorized_tables   permission, block   real tables only (lexical CTE scope),
                        no schema.table, every table permitted
    authorized_columns  permission, block   every column read, after * is expanded
                        and aliases, CTEs and subqueries are resolved, is permitted;
                        a column that cannot be resolved is refused (fail closed)
    joins               policy, block for a cross join: no ON, CROSS JOIN, or an ON
                        whose top-level AND parts hold no equality of two columns from
                        different sources (ON TRUE, ON NOT (a = b), ON a = b OR 1 = 1);
                        review for an equality that is not an approved relationship
                        (also through a CTE or USING), or one through a computed column
    query_bounds        policy, review   LIMIT / FETCH above the cap, not a positive
                        number; the executor caps rows in the database regardless

Name resolution uses sqlglot's qualify and scope analysis, so * , aliases,
derived tables, CTE scoping and correlated subqueries are handled the way the
database itself resolves them.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

import sqlglot
from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator
from sqlglot import exp
from sqlglot.errors import OptimizeError, ParseError
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import Scope, traverse_scope

from verdict.engine.trust import Check, failed, passed
from verdict.rbac import ORG_ROLES
from verdict.verifier.safety import read_only_problem

DEFAULT_MAX_ROWS = 1000

#: Functions agent SQL may call (sqlglot's names, both dialects). An allowlist:
#: the verifier's deny-list cannot name every function that reads files,
#: settings, catalogs or other tables (table_to_xml, current_setting,
#: pragma_table_info, json_each, ...).
ALLOWED_SQL_FUNCTIONS = frozenset({
    # aggregates
    "sum", "avg", "count", "min", "max", "total", "stddev", "variance", "median", "group_concat",
    # arithmetic
    "abs", "round", "ceil", "floor", "sqrt", "power", "mod", "ln", "log", "exp", "sign",
    # text
    "lower", "upper", "trim", "length", "substring", "replace", "str_position", "concat", "left", "right",
    "split_part",
    # dates and times
    "date", "datetime", "strftime", "julianday", "date_trunc", "timestamp_trunc", "extract", "date_part",
    "to_char", "time_to_str", "ts_or_ds_to_timestamp", "age", "current_date", "current_timestamp",
    # conditionals and types
    "coalesce", "nullif", "if", "case", "greatest", "least", "cast", "trycast",
    # window functions
    "row_number", "rank", "dense_rank", "lag", "lead", "first_value", "last_value", "ntile",
    "percent_rank", "cume_dist",
})


def called_functions(tree: exp.Expr) -> set[str]:
    """Names of functions called in ``tree`` (AND/OR and predicates are operators, not calls)."""
    names = set()
    for node in tree.find_all(exp.Func):
        if isinstance(node, (exp.Connector, exp.Predicate)):
            continue
        names.add(str(node.name if isinstance(node, exp.Anonymous) else node.sql_name()).lower())
    return names


# -- the policy ----------------------------------------------------------------------

class TableRule(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    #: org roles that may read the table; empty means every member
    roles: tuple[str, ...] = ()
    #: column -> the only org roles that may read it (empty tuple: nobody)
    restricted_columns: dict[str, tuple[str, ...]] = Field(default_factory=dict)


class DataPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tables: dict[str, TableRule] = Field(default_factory=dict)
    default_allow: bool = True
    approved_joins: tuple[str, ...] = ()
    max_rows: int = Field(default=DEFAULT_MAX_ROWS, ge=1, le=10_000)
    allow_cross_join: bool = False

    @field_validator("tables")
    @classmethod
    def _known_roles(cls, v: dict[str, TableRule]) -> dict[str, TableRule]:
        lowered = [t.lower() for t in v]
        if len(set(lowered)) != len(lowered):
            raise ValueError("a table is listed twice (names are compared case-blind)")
        for table, rule in v.items():
            cols = [c.lower() for c in rule.restricted_columns]
            if len(set(cols)) != len(cols):
                raise ValueError(f"{table}: a restricted column is listed twice (case-blind)")
            named = set(rule.roles) | {r for who in rule.restricted_columns.values() for r in who}
            unknown = sorted(named - set(ORG_ROLES))
            if unknown:
                raise ValueError(f"{table}: unknown role {', '.join(unknown)} (roles: {', '.join(ORG_ROLES)})")
        return v

    @field_validator("approved_joins")
    @classmethod
    def _joins_parse(cls, v: tuple[str, ...], info: ValidationInfo) -> tuple[str, ...]:
        """Parsed in the database's dialect when the caller gives it
        (``model_validate(data, context={"dialect": "bigquery"})``)."""
        dialect = info.context.get("dialect") if isinstance(info.context, Mapping) else None
        for j in v:
            parse_join(j, dialect)
        return v

    def resolve(self, roles: Iterable[str], schema: Mapping[str, Iterable[str]]) -> Permissions:
        """The tables and columns ``roles`` may read in ``schema`` (names lower-cased)."""
        roles = set(roles)
        rules = {t.lower(): r for t, r in self.tables.items()}
        out: dict[str, frozenset[str]] = {}
        for table, cols in schema.items():
            rule = rules.get(table.lower())
            if rule is None:
                if self.default_allow:
                    out[table.lower()] = frozenset(c.lower() for c in cols)
                continue
            if rule.roles and not roles & set(rule.roles):
                continue
            hidden = {c.lower() for c, who in rule.restricted_columns.items() if not roles & set(who)}
            out[table.lower()] = frozenset(c.lower() for c in cols if c.lower() not in hidden)
        return Permissions(out)


@dataclass(frozen=True)
class Permissions:
    #: table -> readable columns (lower-case)
    tables: Mapping[str, frozenset[str]]

    def visible_schema(self, schema: Mapping[str, Iterable[str]]) -> dict[str, list[str]]:
        """``schema`` cut down to what may be read, keeping the original spelling."""
        return {t: [c for c in cols if c.lower() in self.tables[t.lower()]]
                for t, cols in schema.items() if t.lower() in self.tables}


def parse_join(text: str, dialect: str | None = None) -> frozenset[tuple[str, str]]:
    """``"a.x = b.y"`` -> {("a", "x"), ("b", "y")}, read in ``dialect`` (the
    database's; None is sqlglot's generic one). Raises ValueError."""
    try:
        node = sqlglot.parse_one(f"SELECT 1 WHERE {text}", read=dialect).args["where"].this
    except (ParseError, KeyError, AttributeError):
        raise ValueError(f"not a join condition: {text}") from None
    if not (isinstance(node, exp.EQ) and isinstance(node.left, exp.Column) and isinstance(node.right, exp.Column)
            and node.left.table and node.right.table):
        raise ValueError(f"write a join as table.column = table.column: {text}")
    return frozenset({(node.left.table.lower(), node.left.name.lower()),
                      (node.right.table.lower(), node.right.name.lower())})


# -- the validator --------------------------------------------------------------------

@dataclass(frozen=True)
class PolicyInputs:
    schema: Mapping[str, Iterable[str]]        # the whole database: {table: columns}
    permissions: Permissions
    approved_joins: frozenset[frozenset[tuple[str, str]]] = frozenset()
    max_rows: int = DEFAULT_MAX_ROWS
    allow_cross_join: bool = False


@dataclass(frozen=True)
class PolicyReport:
    sql: str
    checks: tuple[Check, ...]
    #: the parsed query with every column qualified (None when it could not be)
    tree: exp.Expr | None = None
    tables: frozenset[str] = frozenset()
    columns: frozenset[tuple[str, str]] = frozenset()
    max_rows: int = DEFAULT_MAX_ROWS
    notes: tuple[str, ...] = field(default=())

    @property
    def executable(self) -> bool:
        return not any(c.status == "failed" and c.severity == "block" for c in self.checks)


def sqlglot_schema(schema: Mapping[str, Iterable[str]]) -> dict[str, object]:
    return {t: dict.fromkeys(cols, "TEXT") for t, cols in schema.items()}


def source_table(scope: Scope, alias: str) -> exp.Table | Scope | None:
    """What ``alias`` names in ``scope``, looking outwards (correlated subqueries)."""
    s: Scope | None = scope
    while s is not None:
        src = s.sources.get(alias)
        if src is not None:
            return src
        s = s.parent
    return None


def base_tables(tree: exp.Expr) -> set[str]:
    """Real tables read anywhere in ``tree``; a CTE or derived table is not one."""
    out = set()
    for scope in traverse_scope(tree):
        for src in scope.sources.values():
            if isinstance(src, exp.Table) and src.name:
                out.add(src.name.lower())
    return out


def base_columns(tree: exp.Expr) -> set[tuple[str, str]]:
    """(table, column) of every real column read; ``tree`` must be qualified."""
    out = set()
    for scope in traverse_scope(tree):
        for col in scope.columns:
            src = source_table(scope, col.table)
            if isinstance(src, exp.Table):
                out.add((src.name.lower(), col.name.lower()))
    return out


def lineage_column(scope: Scope, col: exp.Column, depth: int = 0) -> tuple[str, str] | None:
    """The real (table, column) behind ``col``, through CTEs and derived tables
    that pass a column on unchanged; None when it is computed (or unknown)."""
    src = source_table(scope, col.table)
    if isinstance(src, exp.Table):
        return (src.name.lower(), col.name.lower())
    if isinstance(src, Scope) and depth < 8:
        for sel in getattr(src.expression, "selects", []):
            if sel.alias_or_name.lower() == col.name.lower():
                inner = sel.this if isinstance(sel, exp.Alias) else sel
                return lineage_column(src, inner, depth + 1) if isinstance(inner, exp.Column) else None
    return None


def _top_and(node: exp.Expr) -> list[exp.Expr]:
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.And):
        return _top_and(node.left) + _top_and(node.right)
    return [node]


def _join_pairs(scope: Scope, join: exp.Join, inputs: PolicyInputs) -> list[frozenset | str] | None:
    """Column pairs the join matches on: a frozenset of two (table, column) per
    equality, a string for one that cannot be traced to real columns. None when
    there is no equality of two columns from different sources (a cross join)."""
    out: list[frozenset | str] = []
    using = join.args.get("using") or []
    if using:
        right = join.this.alias_or_name
        others = [a for a, s in scope.sources.items() if a != right and isinstance(s, exp.Table)]
        for ident in using:
            name = ident.name
            r = lineage_column(scope, exp.column(name, table=right))
            matches = [lineage_column(scope, exp.column(name, table=a)) for a in others]
            matches = [m for m in matches if m and m[1] in {c.lower() for c in inputs.schema.get(m[0], [])}]
            out += [frozenset({r, m}) for m in matches if r] or [f"USING ({name})"]
        return out
    on = join.args.get("on")
    if on is None:
        return None
    for part in _top_and(on):
        if not (isinstance(part, exp.EQ) and isinstance(part.left, exp.Column) and isinstance(part.right, exp.Column)):
            continue
        a, b = source_table(scope, part.left.table), source_table(scope, part.right.table)
        if a is None or b is None or a is b:
            continue
        la, lb = lineage_column(scope, part.left), lineage_column(scope, part.right)
        out.append(frozenset({la, lb}) if la and lb else part.sql())
    return out or None


def _check_joins(tree: exp.Expr, inputs: PolicyInputs) -> Check:
    unapproved, cross = [], []
    for scope in traverse_scope(tree):
        for join in scope.expression.args.get("joins") or []:
            kind = (join.args.get("kind") or "").upper()
            pairs = None if kind == "CROSS" else _join_pairs(scope, join, inputs)
            if pairs is None:
                on = join.args.get("on")
                cross.append(join.this.sql() + (f" ON {on.sql()}" if on is not None else ""))
                continue
            for p in pairs:
                if isinstance(p, str):
                    unapproved.append(f"{p} (through a computed column)")
                elif p not in inputs.approved_joins:
                    unapproved.append(" = ".join(f"{t}.{c}" for t, c in sorted(p)))
    if cross and not inputs.allow_cross_join:
        return failed("joins", "policy", f"cross join (no column equality): {', '.join(cross)}", "block")
    if unapproved:
        return failed("joins", "policy", f"not an approved relationship: {', '.join(sorted(set(unapproved)))}")
    return passed("joins", "policy")


def row_limit(tree: exp.Expr) -> int | str | None:
    """The query's own top-level row limit: a number, None (no limit), or a
    string saying why it is not a usable number."""
    limit = tree.args.get("limit")
    fetch = tree.args.get("fetch")
    if limit is None and fetch is None:
        return None
    # sqlglot keeps FETCH FIRST n ROWS under "limit" (as exp.Fetch) in some versions, "fetch" in others
    clause = limit if limit is not None else fetch
    if isinstance(clause, exp.Fetch):
        options = clause.args.get("limit_options")
        if options is not None and options.args.get("percent"):
            return "the limit is a percentage"
        node = clause.args.get("count")
    else:
        node = clause.expression if isinstance(clause, exp.Limit) else None
    if isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal):
        return "the limit is negative"
    if not isinstance(node, exp.Literal) or node.is_string:
        return "the limit is not a plain number"
    n = int(float(node.this))
    return n if n > 0 else "the limit is not positive"


def _check_bounds(tree: exp.Expr, max_rows: int) -> Check:
    n = row_limit(tree)
    if n is None:
        return passed("query_bounds", "policy", f"results are capped at {max_rows} rows")
    if isinstance(n, str):
        return failed("query_bounds", "policy", f"{n}; results are capped at {max_rows} rows")
    if n > max_rows:
        return failed("query_bounds", "policy", f"LIMIT {n} is above the cap of {max_rows} rows")
    return passed("query_bounds", "policy", f"LIMIT {n}")


def check_policy(sql: str, inputs: PolicyInputs, dialect: str) -> PolicyReport:
    checks: list[Check] = []

    def done(tree=None, tables=frozenset(), columns=frozenset()) -> PolicyReport:
        return PolicyReport(sql, tuple(checks), tree, frozenset(tables), frozenset(columns), inputs.max_rows)

    problem = read_only_problem(sql, read=dialect)
    if problem:
        checks.append(failed("read_only_sql", "policy", problem, "block"))
        return done()
    checks.append(passed("read_only_sql", "policy"))
    tree = sqlglot.parse_one(sql, read=dialect)

    not_allowed = sorted(called_functions(tree) - ALLOWED_SQL_FUNCTIONS)
    table_functions = [t.sql(dialect=dialect) for t in tree.find_all(exp.Table)
                       if not isinstance(t.this, exp.Identifier)]
    if not_allowed or table_functions:
        what = ([f"function not allowed: {', '.join(not_allowed)}"] if not_allowed else []) + \
               ([f"table function not allowed: {', '.join(table_functions)}"] if table_functions else [])
        checks.append(failed("allowed_functions", "policy", "; ".join(what), "block"))
        return done()
    checks.append(passed("allowed_functions", "policy"))

    qualified_names = [t.sql(dialect=dialect) for t in tree.find_all(exp.Table)
                       if t.args.get("db") or t.args.get("catalog")]
    if qualified_names:
        checks.append(failed("authorized_tables", "permission",
                             f"write table names alone, not {', '.join(qualified_names)}", "block"))
        return done()
    try:
        tables = base_tables(tree)
    except Exception:  # noqa: BLE001  (a query sqlglot cannot scope is refused)
        checks.append(failed("authorized_tables", "permission", "the query's tables could not be resolved", "block"))
        return done()
    # One message for "does not exist" and "not yours": the caller cannot probe which hidden tables exist.
    refused = sorted(tables - set(inputs.permissions.tables))
    if refused:
        checks.append(failed("authorized_tables", "permission",
                             f"unknown or not permitted: {', '.join(refused)}", "block"))
        return done(tables=tables)
    checks.append(passed("authorized_tables", "permission"))

    try:
        qtree = qualify(tree.copy(), schema=sqlglot_schema(inputs.schema), dialect=dialect,
                        validate_qualify_columns=True, quote_identifiers=False)
        columns = base_columns(qtree)
    except (OptimizeError, ParseError, KeyError) as e:
        checks.append(failed("authorized_columns", "permission",
                             f"columns could not be resolved: {str(e).splitlines()[0]}", "block"))
        return done(tables=tables)
    denied = sorted(f"{t}.{c}" for t, c in columns if c not in inputs.permissions.tables.get(t, frozenset()))
    if denied:
        checks.append(failed("authorized_columns", "permission", f"not permitted: {', '.join(denied)}", "block"))
    else:
        checks.append(passed("authorized_columns", "permission"))
    checks.append(_check_joins(qtree, inputs))
    checks.append(_check_bounds(qtree, inputs.max_rows))
    return done(qtree, tables, columns)
