"""Common protocol for read-only analytical database connectors."""

from __future__ import annotations

from typing import Protocol

from verdict.verifier.types import ExecutionResult


class DatabaseConnector(Protocol):
    engine: str

    def execute(self, sql: str, timeout_s: float = 5.0) -> ExecutionResult:
        """Execute one read-only SELECT query and return an ExecutionResult."""
        ...

    def describe_schema(self, sample_rows: int = 0) -> str:
        """Return schema representation (compact or DDL) without unsafe side effects."""
        ...

    def profile(self) -> dict:
        """Return serialized table/column metadata and join relationships."""
        ...
