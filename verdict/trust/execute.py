"""Restricted execution: only SQL whose policy report allows it, with a row cap.

    result = execute_permitted(report, run, dialect)

``run`` is the isolated, read-only runner for the database (``api.deps.run_sql``):

* SQLite: a child process with a read-only connection and authorizer, killed
  (terminate, then kill) when it overruns the time limit, so a timed-out
  query leaves no work behind (verifier/pool.py);
* PostgreSQL: ``SET TRANSACTION READ ONLY`` and ``statement_timeout`` under the
  customer's least-privilege role; the server cancels an overrunning query.

Here the policy is applied once more, right before running: the report must
allow execution and the SQL must still pass the read-only check. The row cap
is applied in the database, not after: a query without its own small enough
limit runs with ``LIMIT max_rows + 1`` (set on the query when it has no
limit, so ORDER BY still applies; otherwise around it as a subquery). The
extra row tells a cut result from a complete one; the result is cut to the cap
and marked truncated.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

import sqlglot
from sqlglot import exp

from verdict.trust.policy import PolicyReport, row_limit
from verdict.verifier.safety import read_only_problem
from verdict.verifier.types import ExecutionResult


class ExecutionRefused(PermissionError):
    """The SQL did not pass the policy, so it is not run."""


def execute_permitted(
    report: PolicyReport, run: Callable[[str], ExecutionResult], dialect: str,
) -> ExecutionResult:
    if not report.executable:
        raise ExecutionRefused("the policy check did not allow this query")
    problem = read_only_problem(report.sql, read=dialect)
    if problem:
        raise ExecutionRefused(problem)
    result = run(bounded_sql(report.sql, report.max_rows, dialect))
    if result.ok and len(result.rows) > report.max_rows:
        result = replace(result, rows=result.rows[: report.max_rows], truncated=True)
    return result


def bounded_sql(sql: str, max_rows: int, dialect: str) -> str:
    """``sql`` with a row limit of at most ``max_rows + 1`` enforced by the database."""
    tree = sqlglot.parse_one(sql, read=dialect)
    n = row_limit(tree)
    if isinstance(n, int) and n <= max_rows:
        return sql                                              # already small enough: run as written
    cap = max_rows + 1
    if n is None and isinstance(tree, exp.Select):
        return tree.limit(cap).sql(dialect=dialect)             # keeps ORDER BY
    if not isinstance(tree, exp.Query):   # the policy admits only queries; never reached
        raise ValueError("only a query can be bounded")
    wrapped = exp.select("*").from_(tree.subquery("bounded")).limit(cap)
    return wrapped.sql(dialect=dialect)
