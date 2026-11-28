"""Optional read-only DuckDB connector for Parquet, CSV, and .duckdb files."""

from __future__ import annotations

import importlib
import threading
import time
from pathlib import Path

import sqlglot

from verdict.verifier.execute import MAX_ROWS
from verdict.verifier.safety import looks_dangerous
from verdict.verifier.types import ExecutionResult


def duckdb_available() -> bool:
    try:
        importlib.import_module("duckdb")
        return True
    except Exception:
        return False


def _transpile_to_duckdb(sql: str) -> str:
    try:
        return sqlglot.transpile(sql, read="sqlite", write="duckdb")[0]
    except Exception:
        return sql


class DuckDBConnector:
    """Read-only analytical connector backed by DuckDB when installed."""

    engine = "duckdb"

    def __init__(self, path: str | Path, table_name: str = "data"):
        self.path = Path(path)
        self.table_name = table_name

    def _connect(self, duckdb_mod):
        suffix = self.path.suffix.lower()
        if suffix == ".duckdb":
            return duckdb_mod.connect(str(self.path), read_only=True)
        con = duckdb_mod.connect(database=":memory:")
        quoted = '"' + self.table_name.replace('"', '""') + '"'
        escaped_path = str(self.path.resolve()).replace("'", "''")
        if suffix == ".parquet":
            con.execute(f"CREATE VIEW {quoted} AS SELECT * FROM read_parquet('{escaped_path}')")
        elif suffix == ".csv":
            con.execute(f"CREATE VIEW {quoted} AS SELECT * FROM read_csv_auto('{escaped_path}')")
        return con

    def execute(self, sql: str, timeout_s: float = 5.0) -> ExecutionResult:
        start = time.perf_counter()

        def ms() -> float:
            return round((time.perf_counter() - start) * 1000, 2)

        if looks_dangerous(sql):
            return ExecutionResult(status="blocked", error="rejected by read-only AST filter", elapsed_ms=ms())

        try:
            duckdb_mod = importlib.import_module("duckdb")
        except Exception:
            return ExecutionResult(
                status="error",
                error="duckdb is not installed; install duckdb to query Parquet or .duckdb files directly.",
                elapsed_ms=ms(),
            )

        duck_sql = _transpile_to_duckdb(sql)
        try:
            con = self._connect(duckdb_mod)
            timer = threading.Timer(max(0.1, float(timeout_s)), con.interrupt)
            timer.daemon = True
            timer.start()
            try:
                cur = con.execute(duck_sql)
                if cur.description is None:
                    return ExecutionResult(status="error", error="no result set", elapsed_ms=ms())
                cols = tuple(d[0] for d in cur.description)
                rows = tuple(tuple(r) for r in cur.fetchmany(MAX_ROWS))
                truncated = len(rows) == MAX_ROWS and cur.fetchone() is not None
                return ExecutionResult(status="ok", columns=cols, rows=rows, truncated=truncated, elapsed_ms=ms())
            finally:
                timer.cancel()
                con.close()
        except Exception as e:
            msg = f"{type(e).__name__}: {e}"
            status = "timeout" if "interrupt" in msg.lower() else "error"
            return ExecutionResult(status=status, error=msg, elapsed_ms=ms())

    def _table_names(self) -> list[str]:
        if self.path.suffix.lower() != ".duckdb":
            return [self.table_name]
        try:
            duckdb_mod = importlib.import_module("duckdb")
            con = self._connect(duckdb_mod)
            try:
                cur = con.execute("SHOW TABLES")
                rows = cur.fetchmany(MAX_ROWS) if hasattr(cur, "fetchmany") else cur.fetchall()
            finally:
                con.close()
            names = [str(r[0]) for r in rows if r and r[0]]
            return names or [self.table_name]
        except Exception:
            return [self.table_name]

    def describe_schema(self, sample_rows: int = 0) -> str:
        lines: list[str] = []
        for tname in self._table_names():
            qt = '"' + tname.replace('"', '""') + '"'
            res = self.execute(f"SELECT * FROM {qt} LIMIT 0")
            if res.ok:
                cols = ", ".join(res.columns)
                lines.append(f"{tname}({cols})")
        return "\n".join(lines)

    def profile(self) -> dict:
        tables = []
        for tname in self._table_names():
            qt = '"' + tname.replace('"', '""') + '"'
            res = self.execute(f"SELECT * FROM {qt} LIMIT 0")
            if not res.ok:
                continue
            cnt_res = self.execute(f"SELECT COUNT(*) FROM {qt}")
            row_count = int(cnt_res.rows[0][0]) if cnt_res.ok and cnt_res.rows else 0
            tables.append({
                "name": tname,
                "row_count": row_count,
                "columns": [
                    {
                        "name": c,
                        "type": "UNKNOWN",
                        "null_pct": 0.0,
                        "distinct_count": 0,
                        "min": None,
                        "max": None,
                        "top_values": [],
                    }
                    for c in res.columns
                ],
            })
        return {
            "database_id": self.path.stem,
            "hash": "",
            "tables": tables,
            "relationships": [],
        }
