"""Read-only database connector interfaces and factory."""

from pathlib import Path

from verdict.connectors.base import DatabaseConnector
from verdict.connectors.duckdb import DuckDBConnector, duckdb_available
from verdict.connectors.postgres import PostgresConnector, postgres_available
from verdict.connectors.sqlite import SQLiteConnector


def get_connector(target: str | Path, **kwargs) -> DatabaseConnector:
    """Return a read-only connector for a SQLite file, Parquet/CSV/DuckDB path, or Postgres DSN."""
    s = str(target).strip()
    low = s.lower()
    kwargs_copy = dict(kwargs)
    explicit_engine = kwargs_copy.pop("engine", None)
    if low.startswith(("postgres://", "postgresql://")) or explicit_engine == "postgres":
        return PostgresConnector(s, **kwargs_copy)
    if low.endswith((".duckdb", ".parquet", ".csv")) and explicit_engine == "duckdb":
        return DuckDBConnector(s, **kwargs_copy)
    if low.endswith(".duckdb"):
        return DuckDBConnector(s, **kwargs_copy)
    return SQLiteConnector(target)


__all__ = [
    "DatabaseConnector",
    "DuckDBConnector",
    "PostgresConnector",
    "SQLiteConnector",
    "duckdb_available",
    "get_connector",
    "postgres_available",
]
