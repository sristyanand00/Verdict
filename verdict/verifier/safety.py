"""Execution safety: read-only connection, authorizer, AST pre-filter, deadline.

The security controls are the read-only URI (``mode=ro``) and the authorizer
callback. Both act inside SQLite, so they catch writes wherever they appear in
the statement, including inside CTEs and subqueries. The AST pre-filter parses
with ``sqlglot`` so valid read-only queries using ``REPLACE(...)`` or string
literals like ``'delete'`` / ``'drop'`` are never blocked, while writes, DDL,
and admin commands are rejected before opening a connection.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from urllib.parse import quote

import sqlglot
from sqlglot import exp

from verdict.engine.sqltext import SQL_PARSE_ERRORS

_DISALLOWED_NODES = tuple(
    cls for cls in (
        getattr(exp, "Insert", None),
        getattr(exp, "Update", None),
        getattr(exp, "Delete", None),
        getattr(exp, "Drop", None),
        getattr(exp, "Create", None),
        getattr(exp, "Alter", None),
        getattr(exp, "Command", None),
        getattr(exp, "Pragma", None),
        getattr(exp, "Attach", None),
        getattr(exp, "Detach", None),
        getattr(exp, "TruncateTable", None),
        getattr(exp, "Merge", None),
        getattr(exp, "Commit", None),
        getattr(exp, "Rollback", None),
        getattr(exp, "Transaction", None),
    )
    if cls is not None
)


_DANGEROUS_COMMANDS = frozenset({
    "VACUUM", "REPLACE", "REINDEX", "ANALYZE", "PRAGMA", "ATTACH", "DETACH",
    "DROP", "DELETE", "INSERT", "UPDATE", "CREATE", "ALTER", "TRUNCATE",
    "BEGIN", "END", "COMMIT", "ROLLBACK", "SAVEPOINT", "RELEASE",
    "EXEC", "EXECUTE", "CALL", "GRANT", "REVOKE", "LOAD", "INSTALL",
    "COPY", "UPSERT", "MERGE", "SET", "SHOW", "USE", "EXPLAIN",
})


def looks_dangerous(sql: str) -> bool:
    """Return True if ``sql`` parses as a non-read-only or mutating statement.

    Read-only queries containing string literals like ``'drop'`` or scalar
    functions like ``REPLACE(...)`` return False. Unparseable syntax errors and
    partial expression typos (e.g. ``SELEC name``) also return False so SQLite's
    read-only URI + strict authorizer handle them and genuine syntax errors report
    ``status='error'`` instead of ``'blocked'``.
    """
    text = (sql or "").strip()
    if not text:
        return False
    try:
        trees = sqlglot.parse(text, read="sqlite")
    except SQL_PARSE_ERRORS:
        return False
    non_empty = [t for t in trees if t is not None]
    if not non_empty:
        return False
    if len(non_empty) > 1:
        return True
    for tree in non_empty:
        if isinstance(tree, exp.Command):
            cmd = str(tree.this or "").strip().upper()
            if cmd in _DANGEROUS_COMMANDS:
                return True
            continue
        if isinstance(tree, exp.Query):
            if any(tree.find(node) is not None for node in _DISALLOWED_NODES):
                return True
            if any(sel.args.get("into") is not None for sel in tree.find_all(exp.Select)):
                return True
            continue
        if isinstance(tree, _DISALLOWED_NODES) or any(tree.find(node) is not None for node in _DISALLOWED_NODES):
            return True
    return False


#: Functions refused by read_only_problem. They read or write files, reach the
#: network, sleep, change settings, run a query given as text, or take locks.
#: A deny-list cannot be complete: the database role (read-only, no file or
#: superuser rights) is the real control for Postgres. This list is a second wall.
_BLOCKED_FUNCTIONS = frozenset({
    # Postgres
    "pg_sleep", "pg_sleep_for", "pg_sleep_until", "pg_read_file", "pg_read_binary_file",
    "pg_ls_dir", "pg_stat_file", "pg_ls_logdir", "pg_ls_waldir", "pg_ls_tmpdir",
    "lo_import", "lo_export", "lo_get", "lo_put", "lo_create", "lo_unlink", "lo_from_bytea",
    "set_config", "pg_terminate_backend", "pg_cancel_backend", "pg_reload_conf", "pg_rotate_logfile",
    "dblink", "dblink_exec", "dblink_connect", "dblink_send_query",
    "query_to_xml", "query_to_xml_and_xmlschema", "query_to_xmlschema", "cursor_to_xml",
    "pg_advisory_lock", "pg_advisory_xact_lock", "pg_try_advisory_lock",
    "nextval", "setval", "pg_notify", "pg_logical_emit_message",
    # DuckDB: file and network readers, environment
    "read_csv", "read_csv_auto", "read_parquet", "parquet_scan", "parquet_metadata", "parquet_schema",
    "read_json", "read_json_auto", "read_json_objects", "read_ndjson", "read_ndjson_objects",
    "read_text", "read_blob", "glob", "sniff_csv", "iceberg_scan", "delta_scan",
    "sqlite_scan", "sqlite_attach", "postgres_scan", "postgres_attach", "mysql_scan", "getenv",
    # SQLite extensions (the SQLite path is guarded by the authorizer as well)
    "load_extension", "readfile", "writefile", "edit", "fts3_tokenizer",
    # More Postgres: whole-table dumps, snapshots, statistics resets, dblink cursors
    "table_to_xml", "table_to_xml_and_xmlschema", "schema_to_xml", "database_to_xml",
    "pg_export_snapshot", "pg_stat_reset", "pg_stat_reset_shared", "dblink_open", "dblink_fetch",
    "dblink_get_result", "dblink_close", "dblink_disconnect",
    # Snowflake: re-reading other queries' results, external access
    "result_scan", "external_function",
    # BigQuery: queries on other systems
    "external_query",
    # Databricks: secrets, files, network, JVM reflection
    "secret", "read_files", "http_request", "java_method", "reflect", "try_reflect",
})

#: Function-name prefixes refused on any engine (Snowflake's SYSTEM$ functions can change state
#: or reveal account details; ML.* in BigQuery runs models over data).
_BLOCKED_PREFIXES = ("system$", "ml.")


def _function_names(tree: exp.Expr) -> set[str]:
    names = set()
    for node in tree.find_all(exp.Func):
        name = node.name if isinstance(node, exp.Anonymous) else node.sql_name()
        names.add(str(name or "").lower())
    return names


def read_only_problem(sql: str, read: str = "sqlite") -> str | None:
    """Why ``sql`` is refused, or None if it is one plain read-only query.

    Fail-closed, for engines that have no SQLite authorizer behind the filter
    (Postgres, DuckDB). Unlike ``looks_dangerous``, a query that cannot be
    parsed is refused, not passed on. Accepted: exactly one statement whose
    top level is a query (SELECT, WITH ... SELECT, UNION ...), with no write,
    DDL or transaction node anywhere inside it, no SELECT INTO, and no
    function from _BLOCKED_FUNCTIONS.
    """
    text = (sql or "").strip()
    if not text:
        return "empty query"
    try:
        trees = [t for t in sqlglot.parse(text, read=read) if t is not None]
    except SQL_PARSE_ERRORS:
        return "the query could not be parsed, so it is not run"
    if len(trees) != 1:
        return "only one statement is allowed" if trees else "empty query"
    tree = trees[0]
    if not isinstance(tree, exp.Query):
        return "only SELECT queries are allowed"
    if any(tree.find(node) is not None for node in _DISALLOWED_NODES):
        return "the query contains a write, DDL or transaction command"
    if any(sel.args.get("into") is not None for sel in tree.find_all(exp.Select)):
        return "SELECT INTO writes a table"
    if tree.find(exp.Lock) is not None:
        return "row locks (FOR UPDATE / FOR SHARE) are not allowed"
    names = _function_names(tree)
    blocked = sorted((names & _BLOCKED_FUNCTIONS) | {n for n in names if n.startswith(_BLOCKED_PREFIXES)})
    if blocked:
        return f"function not allowed: {', '.join(blocked)}"
    return None


# Layer 2: the SQLite driver refuses to open a writable handle.
def read_only_uri(db_path: str | Path, immutable: bool = True) -> str:
    """Build ``file:///C:/path/db.sqlite?mode=ro``.

    SQLite URIs need forward slashes and a leading slash. ``quote`` escapes
    spaces in the path but leaves ``/`` and ``:`` intact. ``immutable=1`` skips
    locking and is only safe for files that no other process writes to, such
    as the static benchmark databases.
    """
    p = Path(db_path).resolve().as_posix()
    if not p.startswith("/"):
        p = "/" + p
    uri = "file://" + quote(p, safe="/:")
    return uri + ("?mode=ro&immutable=1" if immutable else "?mode=ro")


# Layer 3: SQLite consults the authorizer for every operation while compiling
# the statement, so a write anywhere in the statement is refused before any
# data is touched.
_ALLOWED = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
    sqlite3.SQLITE_RECURSIVE,
}


def strict_authorizer(action, arg1, arg2, db_name, trigger_name):
    if action in _ALLOWED:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


# In-process deadline. SQLite calls the handler every `check_every` VM
# instructions; returning 1 aborts the statement with "interrupted".
# 1000 balances Python call overhead against how long a tight loop can run
# between checks.
def attach_deadline(con: sqlite3.Connection, timeout_s: float, check_every: int = 1000) -> None:
    deadline = time.perf_counter() + timeout_s
    con.set_progress_handler(lambda: 1 if time.perf_counter() > deadline else 0, check_every)


def open_safe_connection(
    db_path: str | Path, timeout_s: float | None = 5.0, immutable: bool = True
) -> sqlite3.Connection:
    """Open a read-only connection with the authorizer and deadline attached."""
    con = sqlite3.connect(read_only_uri(db_path, immutable), uri=True)
    con.set_authorizer(strict_authorizer)
    if timeout_s is not None:
        attach_deadline(con, timeout_s)
    return con
