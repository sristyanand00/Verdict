"""Semantic contracts: approved, versioned definitions of business metrics.

    metric_id: net_revenue
    description: Revenue recognized for delivered orders
    expression: SUM(item_total - discounts + freight)
    required_filters:
      - order_status = 'delivered'
    grain: order_line          # a label, or the key of one row: orders.order_id
    owner: Finance

A contract is checked before it is stored, and again against the database's
current schema before it is approved; only approved contracts reach live
queries (``Store.approved_contracts``). Versions are assigned by the store:
saving a metric again makes the next draft, and approving it supersedes the
version approved before.

Checks are on the parsed SQL (sqlglot), not on text patterns:

* ``expression`` must parse as exactly one SELECT expression and nothing else,
  so "x FROM t WHERE ..." or "x; DROP ..." cannot ride along. No alias, no
  subquery, no ``*`` except in COUNT(*), no write/DDL node and no function the
  verifier blocks; it must use a column, or be a COUNT(*) anchored by a
  required filter.
* each ``required_filters`` entry must parse as one boolean condition (a
  comparison, IN, BETWEEN, IS, LIKE, or AND/OR/NOT of those) over at least one
  column, with no subquery and no aggregate.
* ``dimensions`` are column references.
* ``grain`` is a label (``order_line``) or the columns that identify one row
  of what the metric counts (``orders.order_id``; several, comma-separated);
  the grain check (verdict/trust/grain.py) uses the table of a key grain.
* ``schema_problems`` checks every referenced column exists.

Dialect: every expression is parsed in the SQL dialect of the database the
contract belongs to (the dialect the trust engine reads queries in), so
Postgres ``amount::numeric`` or BigQuery backticks are understood. Pass it as
``validate_contract(data, tables, dialect="postgres")``; the contract keeps it
(``contract.dialect``) for its parsed forms. Without one, sqlglot's generic
dialect is used, as before.

Phase 3's semantic validator compares generated SQL with these parsed forms
(``parsed_expression``, ``parsed_filters``), not with the text.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from typing import Annotated, Any, Literal

import sqlglot
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from sqlglot import exp

from verdict.verifier.safety import _DISALLOWED_NODES

_IDENT = r"^[a-z][a-z0-9_]{0,62}$"
_LABEL = re.compile(_IDENT)

#: The only functions a contract may use (sqlglot's names). An allowlist, not
#: the verifier's denylist: a contract is spliced into queries and prompts, so
#: anything that reads settings, files or other rows, or generates rows, stays
#: out. Time-relative functions (CURRENT_DATE, NOW) are out too: a required
#: filter is a fixed definition; the time window comes from the question.
ALLOWED_FUNCTIONS = frozenset({
    "sum", "avg", "count", "min", "max",
    "coalesce", "nullif", "abs", "round", "cast", "case", "if",
    "lower", "upper", "trim", "length", "substring",
    "date", "strftime", "date_trunc", "extract",
})
MAX_IMPORT = 200

#: Store metadata that an export adds and an import ignores.
EXPORT_META = ("version", "status", "database_id", "created_by", "created_at", "approved_by", "approved_at")
EXPORT_FORMAT_VERSION = 1


class ContractError(ValueError):
    """Contracts that cannot be used. ``problems``: one line each."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


def _dialect_of(info: ValidationInfo | None) -> str | None:
    ctx = info.context if info is not None else None
    return ctx.get("dialect") if isinstance(ctx, Mapping) else None


def _double_quote_is_identifier(dialect: str | None) -> bool:
    """Whether "x" names a column in ``dialect`` (in BigQuery it is a string)."""
    return '"' in sqlglot.Dialect.get_or_raise(dialect).tokenizer_class.IDENTIFIERS


def _parse_select(text: str, dialect: str | None = None) -> exp.Select:
    """``text`` must parse as exactly one plain SELECT. Raises ValueError otherwise."""
    try:
        trees = [t for t in sqlglot.parse(text, read=dialect) if t is not None]
    except sqlglot.errors.ParseError as e:
        raise ValueError(f"could not be parsed: {str(e).splitlines()[0]}") from None
    if len(trees) != 1 or not isinstance(trees[0], exp.Select):
        raise ValueError("must be a single SQL expression")
    tree = trees[0]
    if any(tree.find(n) is not None for n in _DISALLOWED_NODES):
        raise ValueError("contains a write, DDL or transaction command")
    if any(n.comments for n in tree.walk()):
        raise ValueError("must not contain comments")         # "-- ..." would cut off spliced SQL
    if tree.find(exp.Placeholder, exp.Parameter) is not None:
        raise ValueError("must not contain parameters such as ? or :name")
    if tree.find(exp.Window) is not None:
        raise ValueError("must not use window functions (OVER)")
    blocked = sorted(_called_functions(tree) - ALLOWED_FUNCTIONS)
    if blocked:
        raise ValueError(f"function not allowed: {', '.join(blocked)}")
    for col in tree.find_all(exp.Column):
        if col.args.get("db") or col.args.get("catalog"):
            raise ValueError(f"use column or table.column, not {col.sql()}")
    return tree


def _called_functions(tree: exp.Expr) -> set[str]:
    """Names of the functions called in ``tree``. sqlglot models AND/OR (and a
    few predicates) as functions too; those are operators here, not calls."""
    names = set()
    for node in tree.find_all(exp.Func):
        if isinstance(node, (exp.Connector, exp.Predicate)):
            continue
        name = node.name if isinstance(node, exp.Anonymous) else node.sql_name()
        names.add(str(name or "").lower())
    return names


def _only(tree: exp.Select, allowed: set[str]) -> None:
    extra = sorted(k for k, v in tree.args.items() if v and k not in allowed)
    if extra:
        raise ValueError(f"must be a single SQL expression (found {', '.join(extra)})")


def _no_subquery(node: exp.Expr) -> None:
    if node.find(exp.Select, exp.Subquery) is not None:
        raise ValueError("must not contain a subquery")


def _need_column(node: exp.Expr) -> None:
    if node.find(exp.Column) is None:
        raise ValueError("must use at least one column")


def parse_expression(text: str, dialect: str | None = None) -> exp.Expr:
    tree = _parse_select(f"SELECT {text}", dialect)
    _only(tree, {"expressions"})
    if len(tree.expressions) != 1:
        raise ValueError("must be a single SQL expression")
    node = tree.expressions[0]
    if isinstance(node, exp.Alias):
        raise ValueError("must not have an alias (the metric_id names it)")
    if any(not isinstance(s.parent, exp.Count) for s in node.find_all(exp.Star)):
        raise ValueError("must not use * (except in COUNT(*))")
    _no_subquery(node)
    if node.find(exp.Column) is None and not _is_count_star(node):
        raise ValueError("must use at least one column (or be exactly COUNT(*))")
    return node


def _is_count_star(node: exp.Expr) -> bool:
    return isinstance(node, exp.Count) and isinstance(node.this, exp.Star)


def _is_condition(node: exp.Expr) -> bool:
    if isinstance(node, (exp.Paren, exp.Not)):
        return _is_condition(node.this)
    if isinstance(node, exp.Connector):          # AND / OR
        return _is_condition(node.left) and _is_condition(node.right)
    return isinstance(node, exp.Predicate)       # =, <>, <, IN, BETWEEN, IS, LIKE, ...


def parse_filter(text: str, dialect: str | None = None) -> exp.Expr:
    tree = _parse_select(f"SELECT 1 WHERE {text}", dialect)
    _only(tree, {"expressions", "where"})
    node = tree.args["where"].this
    if not _is_condition(node):
        raise ValueError("must be a condition such as order_status = 'delivered'")
    _no_subquery(node)
    _need_column(node)
    if node.find(exp.AggFunc) is not None:
        raise ValueError("must not use an aggregate such as SUM or COUNT")
    for pred in _predicates(node):
        if pred.find(exp.Column) is None:
            raise ValueError(f"part '{pred.sql()}' does not use a column, so it is always true or always false")
        if isinstance(pred, exp.Binary) and pred.left == pred.right:
            raise ValueError(f"part '{pred.sql()}' compares a value with itself")
    for col in node.find_all(exp.Column) if _double_quote_is_identifier(dialect) else []:
        if col.this.args.get("quoted") and not col.table:
            raise ValueError(f'"{col.name}" names a column; write \'{col.name}\' for text '
                             f'(or table."{col.name}" for the column)')
    return node


def _predicates(node: exp.Expr) -> list[exp.Expr]:
    """The comparisons inside AND / OR / NOT / parentheses."""
    if isinstance(node, (exp.Paren, exp.Not)):
        return _predicates(node.this)
    if isinstance(node, exp.Connector):
        return _predicates(node.left) + _predicates(node.right)
    return [node]


def parse_column(text: str, dialect: str | None = None) -> exp.Column:
    tree = _parse_select(f"SELECT {text}", dialect)
    _only(tree, {"expressions"})
    if len(tree.expressions) != 1 or not isinstance(tree.expressions[0], exp.Column):
        raise ValueError("must be a column, such as orders.order_status")
    if isinstance(tree.expressions[0].this, exp.Star):
        raise ValueError("must be a column, not *")
    return tree.expressions[0]


def _canonical(node: exp.Expr) -> str:
    """Comparable text: keywords normalized, and ``'x' = col`` written as ``col = 'x'``."""

    def column_first(n: exp.Expr) -> exp.Expr:
        if isinstance(n, (exp.EQ, exp.NEQ)) and not isinstance(n.left, exp.Column) \
                and isinstance(n.right, exp.Column):
            return n.__class__(this=n.right.copy(), expression=n.left.copy())
        return n

    return node.transform(column_first).sql(normalize=True)


class Range(BaseModel):
    """The metric's value is within [min, max] (a rate in [0, 1], a count >= 0)."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["range"]
    min: float | None = None
    max: float | None = None

    @model_validator(mode="after")
    def _bounds(self) -> Range:
        if self.min is None and self.max is None:
            raise ValueError("range needs min, max or both")
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("range min is above max")
        return self


class AtMost(BaseModel):
    """The metric's value is at most another metric's, in the same row
    (delivered orders <= all orders)."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["at_most"]
    other_metric: str = Field(pattern=_IDENT)


class SumOf(BaseModel):
    """The metric equals the sum of ``parts`` minus the sum of ``minus`` (other
    metrics in the same row), within ``tolerance``: a fraction of the larger
    absolute value (0.001 = 0.1%). net_revenue: parts [gross], minus [discounts]."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["sum_of"]
    parts: list[Annotated[str, Field(pattern=_IDENT)]] = Field(min_length=1, max_length=10)
    minus: list[Annotated[str, Field(pattern=_IDENT)]] = Field(default_factory=list, max_length=10)
    tolerance: float = Field(default=0.001, ge=0, le=0.5)

    @model_validator(mode="after")
    def _ids(self) -> SumOf:
        ids = [*self.parts, *self.minus]
        if len(set(ids)) != len(ids):
            raise ValueError("sum_of lists a metric twice")
        if len(ids) < 2:
            raise ValueError("sum_of needs at least two metrics")
        return self


Invariant = Annotated[Range | AtMost | SumOf, Field(discriminator="kind")]


class SemanticContract(BaseModel):
    """One metric's approved meaning. Unknown fields are refused."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, frozen=True)

    metric_id: str = Field(pattern=_IDENT, min_length=2)
    description: str = Field(min_length=3, max_length=2000)
    expression: str = Field(min_length=1, max_length=4000)
    required_filters: list[str] = Field(default_factory=list, max_length=25)
    dimensions: list[str] = Field(default_factory=list, max_length=50)
    #: a label (order_line), or the column(s) identifying one row: orders.order_id
    grain: str = Field(min_length=1, max_length=400)
    owner: str = Field(min_length=1, max_length=200)
    #: rules this metric's values must satisfy in every result (verdict/trust/invariants.py)
    invariants: list[Invariant] = Field(default_factory=list, max_length=10)

    #: the SQL dialect the contract was validated in (None: sqlglot's generic one)
    _dialect: str | None = PrivateAttr(default=None)

    @property
    def dialect(self) -> str | None:
        return self._dialect

    @field_validator("expression")
    @classmethod
    def _check_expression(cls, v: str, info: ValidationInfo) -> str:
        parse_expression(v, _dialect_of(info))
        return v

    @field_validator("grain")
    @classmethod
    def _check_grain(cls, v: str, info: ValidationInfo) -> str:
        if _LABEL.match(v):
            return v
        try:
            _grain_columns(v, _dialect_of(info))
        except ValueError as e:
            raise ValueError(f"write a label (order_line) or table.column[, table.column]: {e}") from None
        return v

    @field_validator("required_filters")
    @classmethod
    def _check_filters(cls, v: list[str], info: ValidationInfo) -> list[str]:
        seen: set[str] = set()
        for i, f in enumerate(v):
            try:
                key = _canonical(parse_filter(f.strip(), _dialect_of(info)))
            except ValueError as e:
                raise ValueError(f"required_filters[{i}] {e}") from None
            if key in seen:
                raise ValueError(f"required_filters[{i}] repeats an earlier filter")
            seen.add(key)
        return [f.strip() for f in v]

    @field_validator("dimensions")
    @classmethod
    def _check_dimensions(cls, v: list[str], info: ValidationInfo) -> list[str]:
        for i, d in enumerate(v):
            try:
                parse_column(d.strip(), _dialect_of(info))
            except ValueError as e:
                raise ValueError(f"dimensions[{i}] {e}") from None
        if len({d.strip().lower() for d in v}) != len(v):
            raise ValueError("dimensions repeat a column")
        return [d.strip() for d in v]

    @model_validator(mode="after")
    def _count_star_needs_a_filter(self, info: ValidationInfo) -> SemanticContract:
        """COUNT(*) alone does not say what is counted: a filter must anchor it."""
        self._dialect = _dialect_of(info)
        if self.parsed_expression().find(exp.Column) is None and not self.required_filters:
            raise ValueError("expression COUNT(*) needs a required filter that says what is counted")
        for inv in self.invariants:
            others = [inv.other_metric] if isinstance(inv, AtMost) else \
                [*getattr(inv, "parts", []), *getattr(inv, "minus", [])]
            if self.metric_id in others:
                raise ValueError(f"invariant {inv.kind} refers to the metric itself")
        return self

    # -- parsed forms, for the semantic validator --------------------------------

    def parsed_expression(self) -> exp.Expr:
        return parse_expression(self.expression, self._dialect)

    def parsed_filters(self) -> list[exp.Expr]:
        return [parse_filter(f, self._dialect) for f in self.required_filters]

    def parsed_dimensions(self) -> list[exp.Column]:
        return [parse_column(d, self._dialect) for d in self.dimensions]

    def grain_key(self) -> list[tuple[str, str]] | None:
        """The grain as (table, column) pairs, lower-cased; None for a label grain."""
        if _LABEL.match(self.grain):
            return None
        return _grain_columns(self.grain, self._dialect)

    def columns(self) -> set[tuple[str | None, str]]:
        """Every (table or None, column) the contract refers to, lower-cased."""
        nodes: list[exp.Expr] = [self.parsed_expression(), *self.parsed_filters(), *self.parsed_dimensions()]
        out = set()
        for n in nodes:
            for c in ([n] if isinstance(n, exp.Column) else n.find_all(exp.Column)):
                out.add(((c.table or None) and c.table.lower(), c.name.lower()))
        return out | set(self.grain_key() or [])


def _grain_columns(text: str, dialect: str | None) -> list[tuple[str, str]]:
    """``orders.order_id, orders.line_no`` -> [("orders", "order_id"), ("orders", "line_no")]."""
    tree = _parse_select(f"SELECT {text}", dialect)
    _only(tree, {"expressions"})
    out = []
    for node in tree.expressions:
        if not isinstance(node, exp.Column) or not node.table or isinstance(node.this, exp.Star):
            raise ValueError(f"{node.sql()} is not table.column")
        out.append((node.table.lower(), node.name.lower()))
    if len({t for t, _ in out}) != 1:
        raise ValueError("every grain column must be of one table")
    return out


def schema_problems(contract: SemanticContract, tables: Mapping[str, Iterable[str]]) -> list[str]:
    """Columns the contract uses that the database does not have, or that need a
    table name because several tables have them (names compared case-blind)."""
    cols = {t.lower(): {c.lower() for c in cs} for t, cs in tables.items()}
    problems = []
    for table, col in sorted(contract.columns(), key=lambda tc: (tc[0] or "", tc[1])):
        if table is not None:
            if table not in cols:
                problems.append(f"unknown table: {table}")
            elif col not in cols[table]:
                problems.append(f"unknown column: {table}.{col}")
            continue
        owners = sorted(t for t, cs in cols.items() if col in cs)
        if not owners:
            problems.append(f"unknown column: {col}")
        elif len(owners) > 1:
            problems.append(f"ambiguous column: {col} is in {', '.join(owners)}; write table.{col}")
    return problems


def validate_contract(
    data: Any, tables: Mapping[str, Iterable[str]] | None = None, dialect: str | None = None,
) -> SemanticContract:
    """A SemanticContract from ``data``, or ContractError listing every problem.
    ``dialect``: the database's SQL dialect (None: sqlglot's generic one)."""
    try:
        c = SemanticContract.model_validate(data, context={"dialect": dialect})
    except ValidationError as e:
        raise ContractError([
            f"{'.'.join(str(p) for p in err['loc']) or 'contract'}: {err['msg'].removeprefix('Value error, ')}"
            for err in e.errors()
        ]) from None
    if tables is not None:
        problems = schema_problems(c, tables)
        if problems:
            raise ContractError(problems)
    return c


# -- export / import ---------------------------------------------------------------

def export_contracts(rows: Iterable[Mapping[str, Any]], fmt: Literal["yaml", "json"] = "yaml") -> str:
    """Stored contract rows (Store.list_contracts) as one reviewable document."""
    doc = {
        "verdict_contracts": EXPORT_FORMAT_VERSION,
        "contracts": [
            {**r["contract"], **{k: r.get(k) for k in EXPORT_META if r.get(k) is not None}}
            for r in rows
        ],
    }
    if fmt == "json":
        return json.dumps(doc, indent=2, ensure_ascii=False)
    import yaml

    return yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)


def parse_contracts(
    text: str, fmt: Literal["yaml", "json"] = "yaml", tables: Mapping[str, Iterable[str]] | None = None,
    dialect: str | None = None,
) -> list[SemanticContract]:
    """Contracts from an exported document. All valid, or ContractError for all problems.

    Store metadata (version, status, approvals) is ignored: imported contracts
    become new drafts that still need approval. YAML is read with safe_load and
    without aliases (``&a`` / ``*a``), so a small document cannot expand into
    a huge one; at most MAX_IMPORT contracts.
    """
    import yaml

    try:
        doc = json.loads(text) if fmt == "json" else _load_yaml(text)
    except (ValueError, yaml.YAMLError) as e:
        raise ContractError([f"the document could not be read as {fmt}: {e.__class__.__name__}"]) from None
    items = doc.get("contracts") if isinstance(doc, dict) else None
    if not isinstance(items, list) or not items:
        raise ContractError(["the document has no 'contracts' list"])
    fmt_version = doc.get("verdict_contracts", EXPORT_FORMAT_VERSION)
    if fmt_version != EXPORT_FORMAT_VERSION:
        raise ContractError([f"unsupported verdict_contracts version: {fmt_version!r}"])
    if len(items) > MAX_IMPORT:
        raise ContractError([f"at most {MAX_IMPORT} contracts per import; this has {len(items)}"])
    out, problems = [], []
    ids: set[str] = set()
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            problems.append(f"contracts[{i}]: not a mapping")
            continue
        data = {k: v for k, v in item.items() if k not in EXPORT_META}
        try:
            c = validate_contract(data, tables, dialect)
        except ContractError as e:
            problems += [f"contracts[{i}] {p}" for p in e.problems]
            continue
        if c.metric_id in ids:
            problems.append(f"contracts[{i}]: metric_id {c.metric_id} appears twice")
        ids.add(c.metric_id)
        out.append(c)
    if problems:
        raise ContractError(problems)
    return out


def _load_yaml(text: str) -> Any:
    import yaml

    class NoAliasLoader(yaml.SafeLoader):
        def compose_node(self, parent, index):
            if self.check_event(yaml.AliasEvent):
                raise yaml.YAMLError("aliases are not allowed")
            return super().compose_node(parent, index)

    return yaml.load(text, Loader=NoAliasLoader)  # noqa: S506  (a SafeLoader subclass: no Python tags, no aliases)
