"""Versioned migrations for the app database, tracked in ``schema_migrations``.

PostgreSQL: ordered SQL files in ``migrations/postgres/NNNN_name.sql``.
SQLite: ordered Python steps in ``SQLITE_MIGRATIONS`` below (same versions).

Each migration runs once, in its own transaction, together with the row that
records it. A file changed after it was applied is refused (its checksum no
longer matches): add a new migration instead. Concurrent migrators wait on a
PostgreSQL advisory lock, so two processes starting at once cannot race.

Production: run ``verdict-migrate`` (or ``python -m verdict.store.migrate``) as
the role that owns the tables, optionally with ``--grant-runtime ROLE``, then
start the API as the DML-only role with ``VERDICT_APP_DB_MIGRATE=off``. The API
then refuses to start while migrations are pending.

0001 is the schema as it was before migrations existed. It is idempotent
(CREATE ... IF NOT EXISTS), so a database made earlier adopts it safely.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import os
import re
import sqlite3
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

MIGRATIONS_DIR = Path(__file__).with_name("migrations")

#: Advisory-lock key held while migrating (session-level).
MIGRATE_LOCK = 0x5645_4D47  # "VEMG"

_TABLE_DDL = (
    "CREATE TABLE IF NOT EXISTS schema_migrations ("
    " version TEXT PRIMARY KEY, name TEXT NOT NULL, checksum TEXT NOT NULL, applied_at TEXT NOT NULL)"
)
_FILE = re.compile(r"^(\d{4})_([a-z0-9_]+)\.sql$")


class MigrationError(RuntimeError):
    """A migration cannot be applied safely (changed after applying, or failed)."""


@dataclass(frozen=True)
class PgMigration:
    version: str
    name: str
    sql: str

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.sql.replace("\r\n", "\n").encode("utf-8")).hexdigest()


def postgres_migrations() -> list[PgMigration]:
    out = []
    for path in sorted((MIGRATIONS_DIR / "postgres").glob("*.sql")):
        m = _FILE.match(path.name)
        if m is None:
            raise MigrationError(f"bad migration file name: {path.name} (want NNNN_name.sql)")
        out.append(PgMigration(m.group(1), m.group(2), path.read_text(encoding="utf-8")))
    versions = [m.version for m in out]
    if len(set(versions)) != len(versions):
        raise MigrationError(f"duplicate migration versions: {versions}")
    return out


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# -- PostgreSQL ------------------------------------------------------------------

def pending_postgres(dsn: str) -> list[str]:
    """Versions not yet applied (all of them if the table does not exist)."""
    import psycopg

    wanted = [m.version for m in postgres_migrations()]
    with psycopg.connect(dsn) as conn:
        row = conn.execute("SELECT to_regclass('schema_migrations') IS NOT NULL").fetchone()   # as created
        if not row or not row[0]:
            return wanted
        done = {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
    return [v for v in wanted if v not in done]


def migrate_postgres(dsn: str) -> list[str]:
    """Apply pending migrations; returns the versions applied now."""
    import psycopg

    applied_now: list[str] = []
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("SELECT pg_advisory_lock(%s)", (MIGRATE_LOCK,))
        try:
            conn.execute(_TABLE_DDL)
            done = {r[0]: r[1] for r in conn.execute("SELECT version, checksum FROM schema_migrations")}
            for m in postgres_migrations():
                if m.version in done:
                    if done[m.version] != m.checksum:
                        raise MigrationError(
                            f"migration {m.version}_{m.name} changed after it was applied; "
                            "add a new migration instead of editing an applied one"
                        )
                    continue
                with conn.transaction():
                    conn.execute(m.sql)
                    conn.execute(
                        "INSERT INTO schema_migrations (version, name, checksum, applied_at)"
                        " VALUES (%s, %s, %s, %s)", (m.version, m.name, m.checksum, _now()),
                    )
                applied_now.append(m.version)
        finally:
            # The server releases the lock itself if the connection dropped; never mask the real error.
            if not conn.closed:
                with contextlib.suppress(psycopg.Error):
                    conn.execute("SELECT pg_advisory_unlock(%s)", (MIGRATE_LOCK,))
    return applied_now


# -- SQLite ----------------------------------------------------------------------

def _sqlite_0001_baseline(con: sqlite3.Connection) -> None:
    from verdict.store.db import _ADDED_COLUMNS, _TENANT_INDEXES, SCHEMA, Store

    con.executescript(SCHEMA)
    for table, cols in _ADDED_COLUMNS.items():
        have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        for name, typ in cols:
            if name not in have:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {typ}")
    con.executescript(_TENANT_INDEXES)
    Store._backfill_orgs(con)


_SQLITE_0002 = """
CREATE TABLE IF NOT EXISTS tenant_profiles (
    id TEXT PRIMARY KEY, org_id TEXT NOT NULL, version INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('draft', 'approved', 'active', 'retired')),
    config TEXT NOT NULL, config_sha256 TEXT NOT NULL, notes TEXT,
    created_by TEXT, created_at TEXT NOT NULL,
    evaluation_id TEXT, evaluated_config_sha256 TEXT, evaluation_summary TEXT,
    approved_by TEXT, approved_at TEXT, activated_by TEXT, activated_at TEXT,
    UNIQUE (org_id, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS tenant_profiles_one_active ON tenant_profiles (org_id) WHERE status = 'active';
CREATE TABLE IF NOT EXISTS connections (
    id TEXT PRIMARY KEY, org_id TEXT NOT NULL, name TEXT NOT NULL, engine TEXT NOT NULL,
    secret TEXT NOT NULL, key_id TEXT NOT NULL, created_by TEXT, created_at TEXT NOT NULL,
    last_tested_at TEXT, last_test_ok INTEGER,
    UNIQUE (org_id, name)
);
CREATE TABLE IF NOT EXISTS audit_events (
    id TEXT PRIMARY KEY, org_id TEXT, actor TEXT, action TEXT NOT NULL, target TEXT,
    detail TEXT NOT NULL, request_id TEXT, at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS audit_events_org_at ON audit_events (org_id, at);
CREATE TRIGGER IF NOT EXISTS audit_events_no_update BEFORE UPDATE ON audit_events
BEGIN SELECT RAISE(ABORT, 'audit events cannot be changed'); END;
"""


def _sqlite_0002_enterprise(con: sqlite3.Connection) -> None:
    con.executescript(_SQLITE_0002)


# Audit events are deleted only by the retention purge (Store.purge_audit_events):
# inside one transaction it sets audit_retention.purge_before to its cutoff,
# deletes, and clears it; a delete of a row not older than that is refused. The
# purge keeps at least min_days (default 30). Same table as PostgreSQL's 0003.
_SQLITE_0003 = """
CREATE TABLE IF NOT EXISTS audit_retention (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    min_days INTEGER NOT NULL DEFAULT 30 CHECK (min_days >= 0),
    purge_before TEXT
);
INSERT OR IGNORE INTO audit_retention (id, min_days) VALUES (1, 30);
DROP TRIGGER IF EXISTS audit_events_no_delete;
CREATE TRIGGER audit_events_no_delete BEFORE DELETE ON audit_events
WHEN NOT (OLD.at < COALESCE((SELECT purge_before FROM audit_retention WHERE id = 1), ''))
BEGIN SELECT RAISE(ABORT, 'audit events are deleted only by the retention purge'); END;
"""


def _sqlite_0003_audit_purge(con: sqlite3.Connection) -> None:
    con.executescript(_SQLITE_0003)


def _sqlite_0004_sso(con: sqlite3.Connection) -> None:
    from verdict.store.sso import sqlite_0004_sso

    sqlite_0004_sso(con)


def _sqlite_0005_documents(con: sqlite3.Connection) -> None:
    from verdict.store.documents import sqlite_0005_documents

    sqlite_0005_documents(con)


#: (version, name, step). Keep the versions in step with the PostgreSQL files.
SQLITE_MIGRATIONS: list[tuple[str, str, Callable[[sqlite3.Connection], None]]] = [
    ("0001", "baseline", _sqlite_0001_baseline),
    ("0002", "enterprise", _sqlite_0002_enterprise),
    ("0003", "audit_purge", _sqlite_0003_audit_purge),
    ("0004", "sso", _sqlite_0004_sso),
    ("0005", "documents", _sqlite_0005_documents),
]


def migrate_sqlite(con: sqlite3.Connection) -> list[str]:
    """Apply pending SQLite migrations on ``con``; returns the versions applied now."""
    con.execute(_TABLE_DDL)
    done = {r[0] for r in con.execute("SELECT version FROM schema_migrations")}
    applied_now = []
    for version, name, step in SQLITE_MIGRATIONS:
        if version in done:
            continue
        step(con)
        con.execute(
            "INSERT INTO schema_migrations (version, name, checksum, applied_at) VALUES (?, ?, ?, ?)",
            (version, name, f"python:{step.__name__}", _now()),
        )
        con.commit()
        applied_now.append(version)
    return applied_now


# -- CLI -------------------------------------------------------------------------

def _where(url: str) -> str:
    """Where the database is, without credentials (for messages)."""
    from verdict.redact import redact
    from verdict.store.db import is_postgres_url

    if is_postgres_url(url):
        from psycopg.conninfo import conninfo_to_dict

        try:
            info = conninfo_to_dict(url)
        except Exception:  # noqa: BLE001  (an unreadable string: say so, never echo it)
            return "postgresql (unreadable connection string)"
        return f"postgresql {info.get('host', 'local socket')}/{info.get('dbname', '')}"
    return redact(f"sqlite {url.removeprefix('sqlite:///') or 'data/app.db'}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="verdict-migrate", description=__doc__.split("\n\n")[0])
    p.add_argument("--url", default=os.environ.get("VERDICT_APP_DB_URL", ""),
                   help="app database URL (default: $VERDICT_APP_DB_URL; empty means SQLite data/app.db)")
    p.add_argument("--status", action="store_true", help="list pending migrations; exit 3 if any")
    p.add_argument("--grant-runtime", metavar="ROLE",
                   help="after migrating, give ROLE row read/write rights only (PostgreSQL)")
    args = p.parse_args(argv)
    url = args.url.strip()
    from verdict.redact import redact

    try:
        from verdict.store.db import is_postgres_url

        if is_postgres_url(url):
            if args.status:
                pending = pending_postgres(url)
            else:
                applied = migrate_postgres(url)
                print(f"{_where(url)}: applied {', '.join(applied) or 'nothing'}; up to date")
                if args.grant_runtime:
                    from verdict.store.postgres import grant_runtime_role

                    grant_runtime_role(url, args.grant_runtime)
                    print(f"granted row read/write to role {args.grant_runtime}")
                return 0
        else:
            if args.grant_runtime:
                p.error("--grant-runtime is for PostgreSQL")
            from verdict.store.db import default_path

            path = Path(url.removeprefix("sqlite:///")) if url else default_path()
            if args.status:          # read-only: never creates the file or the table
                done: set[str] = set()
                if path.exists():
                    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as con:
                        if con.execute("SELECT 1 FROM sqlite_master WHERE name = 'schema_migrations'").fetchone():
                            done = {r[0] for r in con.execute("SELECT version FROM schema_migrations")}
                pending = [v for v, _, _ in SQLITE_MIGRATIONS if v not in done]
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                with sqlite3.connect(path) as con:
                    applied = migrate_sqlite(con)
                print(f"{_where(url)}: applied {', '.join(applied) or 'nothing'}; up to date")
                return 0
        print(f"{_where(url)}: pending {', '.join(pending)}" if pending else f"{_where(url)}: up to date")
        return 3 if pending else 0
    except Exception as e:  # noqa: BLE001  (CLI: report any failure, credentials removed)
        print(f"migration failed: {redact(f'{type(e).__name__}: {e}')}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
