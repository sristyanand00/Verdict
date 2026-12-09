"""The app database on PostgreSQL 16, with row-level security.

``PostgresStore`` inherits every method of ``Store`` (verdict/store/db.py):
the SQL there is written to run on both databases. This class replaces only
the plumbing:

* connections: a ``psycopg_pool.ConnectionPool`` (min/max size and the wait
  for a free connection are configurable). Every connection handed back is
  rolled back to idle and ``RESET ALL`` runs on it, and a connection is checked
  before it is lent again, so nothing a request set can reach the next one;
* placeholders: ``?`` becomes ``%s`` (and a literal ``%`` becomes ``%%``);
* rows: readable by name and by position, as ``sqlite3.Row`` is;
* transactions: ``_tx`` takes a transaction-scoped advisory lock, the
  counterpart of SQLite's ``BEGIN IMMEDIATE`` (one writer at a time, so a
  balance read in the transaction cannot change before it is written);
* scope: every transaction starts with ``set_config(..., is_local => true)``
  for ``app.current_org_id`` and ``app.platform_access`` from
  ``verdict.store.scope.current_scope()``. The RLS policies (migrations/
  postgres/0001_baseline.sql) read them. No scope means no tenant rows;
* schema: versioned migrations (verdict/store/migrate.py), applied here
  unless ``migrate=False``.

The application still checks ownership itself (user ids, org ids in the
route helpers); RLS is the second wall should a check be missed.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from typing import Any, overload

import psycopg
from psycopg_pool import ConnectionPool

from verdict.store.db import AuditRetentionRefused, Store
from verdict.store.scope import current_scope

#: Advisory-lock key for _tx: one writing transaction at a time.
_WRITE_LOCK = 0x5645_5244  # "VERD"

log = logging.getLogger(__name__)

#: Sessions open on this thread. A store method that opened a second session
#: while holding one would need two pooled connections per request, and enough
#: such requests at once could starve the pool; none does, and this says so if one starts.
_DEPTH = threading.local()


def _reset(conn: psycopg.Connection) -> None:
    """Run on every connection the pool takes back: nothing set by one request
    survives to the next. The org scope is transaction-local already (it ends
    at commit or rollback); RESET ALL also clears any session-level setting."""
    conn.autocommit = True
    try:
        conn.execute("RESET ALL")
    finally:
        conn.autocommit = False


class RLSBypassError(RuntimeError):
    """The database role would skip row-level security (superuser or BYPASSRLS)."""


class SchemaOutOfDateError(RuntimeError):
    """Migrations are pending and this process may not apply them (migrate=False)."""


class _Row(dict):
    """A row readable by column name (it is a dict) or by position."""

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, int):
            return list(self.values())[key]
        return super().__getitem__(key)


def _row_factory(cursor: psycopg.Cursor) -> Any:
    names = [c.name for c in cursor.description or ()]

    def make(values: Any) -> _Row:
        return _Row(zip(names, values, strict=True))

    return make


@lru_cache(maxsize=512)
def _pg_sql(sql: str) -> str:
    """SQLite placeholders to psycopg's: a ``?`` outside quotes becomes ``%s``,
    and every ``%`` is doubled (psycopg always parses, as args are always passed).

    Quote-aware for '...' literals and "..." identifiers. Not supported in Store
    SQL: comments containing ``?``, dollar-quoted strings, and PostgreSQL's JSONB
    ``?`` operators (use jsonb_exists() instead).
    """
    out, quote = [], ""
    for ch in sql:
        if quote:
            if ch == quote:
                quote = ""                  # a doubled '' or "" closes and reopens: same result
        elif ch in ("'", '"'):
            quote = ch
        if ch == "%":
            out.append("%%")
        elif ch == "?" and not quote:
            out.append("%s")
        else:
            out.append(ch)
    return "".join(out)


class _Connection:
    """The subset of the sqlite3.Connection API the Store methods use."""

    def __init__(self, raw: psycopg.Connection):
        self.raw = raw

    def execute(self, sql: str, args: tuple | list = ()) -> psycopg.Cursor:
        cur = self.raw.cursor()
        cur.execute(_pg_sql(sql), tuple(args))
        return cur


class PostgresStore(Store):
    integrity_errors = (psycopg.IntegrityError,)
    db_errors = (psycopg.Error,)

    def __init__(
        self, dsn: str, *, migrate: bool = True, allow_rls_bypass: bool = False,
        pool_min: int = 1, pool_max: int = 10, pool_timeout: float = 10.0,
    ):
        """Open (and by default create or update) the app schema at ``dsn``.

        ``pool_min``/``pool_max``: connections kept open / opened at most.
        ``pool_timeout``: seconds a request waits for a free connection before
        ``psycopg_pool.PoolTimeout`` (the API answers 503).

        Raises RLSBypassError if the role, or a role it belongs to, is a
        superuser or has BYPASSRLS, because row-level security would then
        protect nothing. Pass ``allow_rls_bypass=True`` only for maintenance
        scripts.

        Production: migrate once as the role that owns the tables, then run the
        app as a separate role with only DML rights (``grant_runtime_role``)
        and ``migrate=False``, so a bug in the app cannot ALTER a table or DROP
        a policy. Running as the owner also works (FORCE ROW LEVEL SECURITY
        applies the policies to it) and is the simple setup for development.
        """
        self.dsn = dsn
        self.path = None  # type: ignore[assignment]  # SQLite only
        with psycopg.connect(dsn) as raw:
            # The role itself, or any role it is a member of (SET ROLE could reach it).
            row = raw.execute(
                "SELECT COALESCE(bool_or(rolsuper OR rolbypassrls), false) FROM pg_roles"
                " WHERE pg_has_role(current_user, oid, 'MEMBER')"
            ).fetchone()
            if row and row[0] and not allow_rls_bypass:
                raise RLSBypassError(
                    "The app database role is a superuser or has BYPASSRLS, so row-level "
                    "security would not apply. Connect as an ordinary role that owns the tables."
                )
        if migrate:
            from verdict.store.migrate import migrate_postgres

            migrate_postgres(dsn)
        else:
            from verdict.store.migrate import pending_postgres

            pending = pending_postgres(dsn)
            if pending:
                raise SchemaOutOfDateError(
                    f"The app database needs migrations {', '.join(pending)}. Run `verdict-migrate` "
                    "as the role that owns the tables, then start the API."
                )
        if pool_min < 0 or pool_max < max(1, pool_min) or pool_timeout <= 0:
            raise ValueError("pool sizes must satisfy 0 <= min <= max, max >= 1, and the timeout > 0")
        self.pool: ConnectionPool = ConnectionPool(
            dsn, min_size=pool_min, max_size=pool_max, timeout=pool_timeout,
            kwargs={"row_factory": _row_factory}, reset=_reset,
            check=ConnectionPool.check_connection, name="verdict-app", open=True,
        )
        try:
            self.cleanup_expired_sessions()
        except BaseException:
            self.close()   # do not leave the pool's threads and connections behind
            raise

    # -- plumbing ----------------------------------------------------------------

    def close(self) -> None:
        """Close the pool (idempotent). The API calls this at shutdown."""
        if not self.pool.closed:
            self.pool.close()

    def pool_stats(self) -> dict[str, int]:
        stats = self.pool.get_stats()
        return {k: int(v) for k, v in stats.items() if isinstance(v, int)}

    @contextmanager
    def _session(self, *, commit: bool, lock: bool = False) -> Iterator[_Connection]:
        depth = getattr(_DEPTH, "n", 0)
        if depth:
            log.warning("nested app-store session on one thread (pool starvation risk)")
        _DEPTH.n = depth + 1
        try:
            with self.pool.connection() as raw:
                try:
                    con = _Connection(raw)
                    scope = current_scope()
                    # is_local => true: the scope lives only as long as this transaction.
                    con.execute(
                        "SELECT set_config('app.current_org_id', ?, true),"
                        " set_config('app.platform_access', ?, true)",
                        ((scope.org_id or "") if scope else "", "on" if scope and scope.platform else "off"),
                    )
                    if lock:
                        con.execute("SELECT pg_advisory_xact_lock(?)", (_WRITE_LOCK,))
                    yield con
                    if commit:
                        raw.commit()
                    else:
                        raw.rollback()
                except BaseException:
                    raw.rollback()
                    raise
        finally:
            _DEPTH.n = depth

    @contextmanager
    def _read(self) -> Iterator[_Connection]:
        with self._session(commit=False) as con:
            yield con

    @contextmanager
    def _write(self) -> Iterator[_Connection]:
        with self._session(commit=True) as con:
            yield con

    @contextmanager
    def _tx(self) -> Iterator[_Connection]:
        with self._session(commit=True, lock=True) as con:
            yield con

    def purge_audit_events(self, before: str) -> int:
        """Through audit_purge(), which runs as the table owner (migration 0003):
        this role cannot open the delete guard itself. Raises AuditRetentionRefused
        when ``before`` is newer than the owner's minimum retention."""
        try:
            with self._write() as con:
                row = con.execute("SELECT audit_purge(?) AS n", (before,)).fetchone()
        except psycopg.errors.RaiseException as e:
            if "kept at least" in str(e):
                raise AuditRetentionRefused(str(e).splitlines()[0]) from None
            raise
        if row is None:
            raise RuntimeError("audit_purge returned no row")
        return int(row["n"] if isinstance(row, dict) else row[0])

    def pending_migrations(self) -> list[str]:
        from verdict.store.migrate import pending_postgres

        return pending_postgres(self.dsn)

    def size_bytes(self) -> int:
        row = self._one("SELECT pg_database_size(current_database()) AS n")
        return int(row["n"]) if row else 0

    @overload
    @staticmethod
    def _row(r: None) -> None: ...
    @overload
    @staticmethod
    def _row(r: Any) -> dict: ...
    @staticmethod
    def _row(r: Any) -> dict | None:
        d = Store._row(r)
        if d is not None:
            d.pop("rowid", None)
        return d


def grant_runtime_role(owner_dsn: str, role: str) -> None:
    """Give ``role`` (which must exist, as a LOGIN role without BYPASSRLS) the
    rights the app needs on the tables ``owner_dsn``'s role owns: read and
    write rows, nothing else. Run after migrating, as the owner."""
    from psycopg import sql

    with psycopg.connect(owner_dsn) as raw:
        r = sql.Identifier(role)
        raw.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(r))
        raw.execute(sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {}").format(r))
        raw.execute(sql.SQL("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {}").format(r))
        # Tables and sequences later migrations create get the same rights.
        raw.execute(sql.SQL("ALTER DEFAULT PRIVILEGES IN SCHEMA public"
                            " GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {}").format(r))
        raw.execute(sql.SQL("ALTER DEFAULT PRIVILEGES IN SCHEMA public"
                            " GRANT USAGE, SELECT ON SEQUENCES TO {}").format(r))
        # It may read which migrations ran (the startup check), never change that record.
        raw.execute(sql.SQL("REVOKE INSERT, UPDATE, DELETE ON schema_migrations FROM {}").format(r))
        # Receipts are an audit record: the trigger refuses deletes; the role cannot even try.
        raw.execute(sql.SQL("REVOKE DELETE, TRUNCATE ON receipts FROM {}").format(r))
        # Audit events: written, never changed; deleted only through audit_purge(),
        # which runs as the owner and keeps the owner's minimum retention.
        raw.execute(sql.SQL("REVOKE UPDATE, DELETE, TRUNCATE ON audit_events FROM {}").format(r))
        raw.execute(sql.SQL("REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON audit_retention FROM {}").format(r))
        raw.execute(sql.SQL("GRANT EXECUTE ON FUNCTION audit_purge(text) TO {}").format(r))
