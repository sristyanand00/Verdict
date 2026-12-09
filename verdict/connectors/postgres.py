"""Optional read-only Postgres connector.

Postgres has no SQLite authorizer behind the AST filter, so the filter here
fails closed (``safety.read_only_problem``): a query that cannot be parsed,
more than one statement, anything that is not a plain query, or a blocked
function is refused before a connection opens. The query is checked again
after translation to Postgres, and a query that cannot be translated is
refused instead of being sent as typed. ``SET TRANSACTION READ ONLY`` and a
statement timeout follow. The real control is the database role: connect
with a role that can only SELECT (see docs/DEPLOYMENT.md).
"""

from __future__ import annotations

import contextlib
import importlib
import os
import time

import sqlglot

from verdict.engine.sqltext import SQL_PARSE_ERRORS
from verdict.redact import redact
from verdict.verifier.execute import MAX_ROWS
from verdict.verifier.safety import read_only_problem
from verdict.verifier.types import ExecutionResult, Status


def postgres_available() -> bool:
    try:
        importlib.import_module("psycopg")
    except (ImportError, OSError):   # not installed, or a broken native library
        return False
    return True


def _transpile_to_postgres(sql: str) -> str | None:
    """The query in Postgres syntax, or None if it cannot be translated."""
    try:
        out = sqlglot.transpile(sql, read="sqlite", write="postgres")
    except SQL_PARSE_ERRORS:
        return None
    return out[0] if len(out) == 1 else None


class PostgresConnector:
    """Read-only PostgreSQL analytical connector when psycopg and DSN are configured."""

    engine = "postgres"

    def __init__(self, dsn: str | None = None, dialect: str = "sqlite"):
        """``dialect``: the SQL dialect of the queries. "sqlite" (the provider's legacy
        database) translates to PostgreSQL first; "postgres" (a tenant connection, where
        the agents and the trust engine work in PostgreSQL) runs the query as validated."""
        self.dsn = dsn or os.environ.get("VERDICT_POSTGRES_DSN", "")
        self.dialect = dialect

    def execute(self, sql: str, timeout_s: float = 5.0) -> ExecutionResult:
        start = time.perf_counter()

        def ms() -> float:
            return round((time.perf_counter() - start) * 1000, 2)

        def blocked(why: str) -> ExecutionResult:
            return ExecutionResult(status="blocked", error=f"rejected by read-only filter: {why}", elapsed_ms=ms())

        problem = read_only_problem(sql, read=self.dialect)
        if problem:
            return blocked(problem)
        pg_sql = sql if self.dialect == "postgres" else _transpile_to_postgres(sql)
        if pg_sql is None:
            return blocked("the query could not be translated to PostgreSQL")
        problem = read_only_problem(pg_sql, read="postgres")
        if problem:
            return blocked(problem)
        if not self.dsn:
            return ExecutionResult(status="error", error="Postgres DSN is not configured.", elapsed_ms=ms())

        try:
            psycopg_mod = importlib.import_module("psycopg")
        except (ImportError, OSError):
            return ExecutionResult(
                status="error",
                error="psycopg is not installed; install psycopg to query PostgreSQL.",
                elapsed_ms=ms(),
            )

        timeout_ms = max(250, int(timeout_s * 1000))
        try:
            with psycopg_mod.connect(self.dsn) as con:
                with con.cursor() as cur:
                    cur.execute("SET TRANSACTION READ ONLY")
                    cur.execute(f"SET LOCAL statement_timeout = {timeout_ms}")
                    cur.execute(pg_sql)
                    if cur.description is None:
                        return ExecutionResult(status="error", error="no result set", elapsed_ms=ms())
                    cols = tuple(d[0] for d in cur.description)
                    rows = tuple(tuple(r) for r in cur.fetchmany(MAX_ROWS))
                    truncated = len(rows) == MAX_ROWS and cur.fetchone() is not None
                con.rollback()
            return ExecutionResult(status="ok", columns=cols, rows=rows, truncated=truncated, elapsed_ms=ms())
        except (psycopg_mod.Error, OSError) as e:
            msg = str(e)
            denied = "read-only" in msg.lower() or "permission denied" in msg.lower()
            timed = "statement timeout" in msg.lower() or "canceling statement" in msg.lower()
            status: Status = "blocked" if denied else ("timeout" if timed else "error")
            # a connection error can quote the DSN: credentials removed before it goes anywhere
            return ExecutionResult(status=status, error=redact(f"{type(e).__name__}: {msg}")[:500], elapsed_ms=ms())

    def describe_schema(self, sample_rows: int = 0) -> str:
        res = self.execute(
            "SELECT table_name, column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = 'public' ORDER BY table_name, ordinal_position"
        )
        if not res.ok:
            return ""
        grouped: dict[str, list[str]] = {}
        for tbl, col, dt in res.rows:
            grouped.setdefault(str(tbl), []).append(f"{col} {str(dt).upper()}")
        return "\n".join(f"{t}({', '.join(cols)})" for t, cols in grouped.items())

    def profile(self) -> dict:
        res = self.execute(
            "SELECT table_name, column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = 'public' ORDER BY table_name, ordinal_position"
        )
        tables: dict[str, list[dict]] = {}
        if res.ok:
            for tbl, col, dt in res.rows:
                tables.setdefault(str(tbl), []).append({
                    "name": str(col), "type": str(dt), "null_pct": 0.0,
                    "distinct_count": 0, "min": None, "max": None, "top_values": [],
                })

        row_counts: dict[str, int] = {}
        cnt_res = self.execute(
            "SELECT c.relname, GREATEST(0, COALESCE(CAST(c.reltuples AS BIGINT), 0)) "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'm')"
        )
        if cnt_res.ok:
            for row in cnt_res.rows:
                if len(row) >= 2:
                    with contextlib.suppress(TypeError, ValueError):
                        row_counts[str(row[0])] = max(0, int(row[1]))

        relationships: list[dict] = []
        fk_res = self.execute(
            "SELECT kcu.table_name, kcu.column_name, ccu.table_name, ccu.column_name "
            "FROM information_schema.table_constraints tc "
            "JOIN information_schema.key_column_usage kcu "
            "  ON tc.constraint_name = kcu.constraint_name AND tc.table_schema = kcu.table_schema "
            "JOIN information_schema.constraint_column_usage ccu "
            "  ON tc.constraint_name = ccu.constraint_name AND tc.table_schema = ccu.table_schema "
            "WHERE tc.constraint_type = 'FOREIGN KEY' AND tc.table_schema = 'public' "
            "ORDER BY kcu.table_name, kcu.column_name"
        )
        if fk_res.ok:
            for row in fk_res.rows:
                if len(row) >= 4:
                    relationships.append({
                        "from_table": str(row[0]),
                        "from_column": str(row[1]),
                        "to_table": str(row[2]),
                        "to_column": str(row[3]),
                        "source": "fk",
                    })

        # Primary keys and unique constraints, for the grain check. A table (or view)
        # missing here has unknown keys; any failure leaves every table unknown.
        from verdict.trust.keys import (
            POSTGRES_BASE_TABLES_SQL,
            POSTGRES_KEYS_SQL,
            postgres_unique_keys,
        )

        keys: dict[str, list[list[str]]] = {}
        key_res, base_res = self.execute(POSTGRES_KEYS_SQL), self.execute(POSTGRES_BASE_TABLES_SQL)
        if key_res.ok and base_res.ok:
            keys = postgres_unique_keys(key_res.rows, base_res.rows)

        return {
            "database_id": "postgres",
            "hash": "",
            "tables": [
                {"name": t, "row_count": row_counts.get(t, 0), "columns": cols,
                 **({"unique_keys": keys[t]} if t in keys else {})}
                for t, cols in tables.items()
            ],
            "relationships": relationships,
        }
