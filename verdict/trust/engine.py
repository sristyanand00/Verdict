"""All deterministic checks for one candidate query.

    inputs = TrustInputs.from_policy(schema, policy, roles, contracts, dialect, relationships,
                                     unique_keys=normalize_keys(profile_keys))
    ev = evaluate_sql(sql, inputs, declared_metric_ids, run)
    decide(ev.checks, required_checks(ev.uses_metrics, ev.required_extra))

1. policy: read-only, permitted tables and columns, joins, bounds (block / review)
2. semantics: approved contract expression, required filters, dimensions; tautologies;
   grain (no join repeats the rows a metric adds up; verdict/trust/grain.py)
3. execution, only if nothing blocked: isolated, read-only, timed out, row-capped
4. invariants of the contracts used, on the returned rows

The agent pipeline runs the same steps around its agents (verdict/agents/
pipeline.py); the mutation suite and the verification API call evaluate_sql.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from sqlglot import exp

from verdict.engine.contracts import SemanticContract
from verdict.engine.trust import Check, failed, passed
from verdict.trust.execute import execute_permitted
from verdict.trust.grain import UniqueKeys, check_grain
from verdict.trust.invariants import check_invariants
from verdict.trust.policy import (
    DataPolicy,
    Permissions,
    PolicyInputs,
    PolicyReport,
    check_policy,
    parse_join,
)
from verdict.trust.semantic import SemanticReport, check_semantics
from verdict.verifier.types import ExecutionResult


@dataclass(frozen=True)
class TrustInputs:
    schema: Mapping[str, Sequence[str]]           # the whole database
    permissions: Permissions
    contracts: tuple[SemanticContract, ...]       # approved, available to the caller
    dialect: str
    approved_joins: frozenset = frozenset()
    max_rows: int = 1000
    allow_cross_join: bool = False
    #: table -> unique column sets (primary keys, unique constraints); None when
    #: the database's keys are not known (the grain check is then skipped)
    unique_keys: UniqueKeys | None = None

    @classmethod
    def from_policy(
        cls, schema: Mapping[str, Sequence[str]], policy: DataPolicy, roles: Iterable[str],
        contracts: Sequence[SemanticContract], dialect: str, relationships: Iterable[str] = (),
        unique_keys: UniqueKeys | None = None,
    ) -> TrustInputs:
        """``relationships``: "a.x = b.y" joins known for the database (used when the
        policy lists no approved joins), read in ``dialect``. ``unique_keys``: see
        verdict/trust/grain.py (``normalize_keys`` of a profile's keys)."""
        joins = policy.approved_joins or tuple(relationships)
        return cls(schema, policy.resolve(roles, schema), tuple(contracts), dialect,
                   frozenset(parse_join(j, dialect) for j in joins), policy.max_rows, policy.allow_cross_join,
                   unique_keys)

    def policy_inputs(self) -> PolicyInputs:
        return PolicyInputs(self.schema, self.permissions, self.approved_joins, self.max_rows,
                            self.allow_cross_join)


@dataclass
class Evaluation:
    policy: PolicyReport
    semantic: SemanticReport | None = None
    execution: ExecutionResult | None = None
    checks: list[Check] = field(default_factory=list)

    @property
    def uses_metrics(self) -> bool:
        return bool(self.semantic and self.semantic.used)

    @property
    def required_extra(self) -> tuple[str, ...]:
        """Checks required for ALLOW besides ``required_checks(uses_metrics)``: the
        grain check, when it could decide (the database's keys are known)."""
        return tuple(c.name for c in self.checks if c.name == "grain" and c.status != "skipped")[:1]


def assess(sql: str, inputs: TrustInputs, declared: Iterable[str]) -> Evaluation:
    """Steps 1-2: everything decided before the query runs."""
    report = check_policy(sql, inputs.policy_inputs(), inputs.dialect)
    ev = Evaluation(report, checks=list(report.checks))
    if report.tree is not None:
        ev.semantic = check_semantics(report.tree, inputs.contracts, declared, inputs.schema)
        ev.checks += ev.semantic.checks
        if ev.semantic.used:
            ev.checks.append(check_grain(ev.semantic.matches, inputs.contracts, inputs.unique_keys))
    return ev


def _filtered_zero_count(tree: exp.Expr | None, rows: tuple) -> bool:
    """One row of zeros from a COUNT / TOTAL with a filter: a filter on a value the
    data does not use ('female' where the data says 'F') gives the same 0."""
    if tree is None or len(rows) != 1 or not rows[0]:
        return False
    if not all(not isinstance(v, bool) and isinstance(v, (int, float)) and v == 0 for v in rows[0]):
        return False
    if tree.find(exp.Where) is None and tree.find(exp.Having) is None:
        return False
    return tree.find(exp.Count) is not None or any(
        isinstance(f, exp.Anonymous) and str(f.this).upper() == "TOTAL" for f in tree.find_all(exp.Anonymous))


def execution_checks(r: ExecutionResult, report: PolicyReport | None = None) -> list[Check]:
    if r.status == "blocked":
        return [failed("execution_ok", "execution", f"the database refused it: {r.error}", "block")]
    if not r.ok:
        return [failed("execution_ok", "execution", f"{r.status}: {r.error or ''}".strip())]
    out = [passed("execution_ok", "execution", f"{len(r.rows)} rows")]
    out.append(passed("non_empty_result", "execution") if r.rows
               else failed("non_empty_result", "execution", "the query returned no rows"))
    if report is not None and not report.tables:
        out.append(failed("reads_data", "execution", "the query reads no table, so the answer is not from the data"))
    if report is not None and _filtered_zero_count(report.tree, r.rows):
        out.append(failed("zero_result", "execution",
                          "the answer is 0; a filter on a value the data does not use also gives 0"))
    if r.truncated:
        out.append(failed("complete_result", "execution",
                          f"the result was cut at {len(r.rows)} rows, so it may be incomplete"))
    return out


def run_assessed(ev: Evaluation, inputs: TrustInputs, run: Callable[[str], ExecutionResult]) -> Evaluation:
    """Steps 3-4: run the query if the policy allows, then its invariants."""
    if not ev.policy.executable:
        return ev
    ev.execution = execute_permitted(ev.policy, run, inputs.dialect)
    ev.checks += execution_checks(ev.execution, ev.policy)
    if ev.semantic is not None and ev.execution.ok:
        used = [c for c in inputs.contracts if c.metric_id in ev.semantic.used]
        ev.checks += check_invariants(used, ev.semantic.metric_columns, ev.execution)
    return ev


def evaluate_sql(
    sql: str, inputs: TrustInputs, declared: Iterable[str], run: Callable[[str], ExecutionResult],
) -> Evaluation:
    return run_assessed(assess(sql, inputs, declared), inputs, run)
