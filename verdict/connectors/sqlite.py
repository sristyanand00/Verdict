"""Default read-only SQLite connector delegating to Verdict's isolated verifier & profiler."""

from __future__ import annotations

from pathlib import Path

from verdict.engine.profiler import profile_database, profile_to_dict
from verdict.engine.schema import describe_schema
from verdict.verifier.pool import execute_isolated
from verdict.verifier.types import ExecutionResult


class SQLiteConnector:
    engine = "sqlite"

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)

    def execute(self, sql: str, timeout_s: float = 5.0) -> ExecutionResult:
        return execute_isolated(sql, self.db_path, timeout_s=timeout_s)

    def describe_schema(self, sample_rows: int = 0) -> str:
        return describe_schema(self.db_path)

    def profile(self) -> dict:
        return profile_to_dict(profile_database(self.db_path), database_id=self.db_path.stem)
