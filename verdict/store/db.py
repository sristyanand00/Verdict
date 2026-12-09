"""The app's own database: data/app.db.

Holds everything Verdict remembers between requests:

    databases       uploaded databases (preloaded ones are listed in code)
    asks            every question asked, with its full verdict (the audit trail)
    review_items    the analyst's review queue
    meanings        "revenue = SUM(payment_value), delivered orders only"
    examples        approved question + SQL pairs, used as prompt examples
    known_numbers   approved answers that later answers must not contradict
    settings        current database, model, second model on/off

This file is separate from the user databases. Those are only ever opened
read-only through the verifier; this one is the only file Verdict writes to.

Each call opens its own short connection. FastAPI runs requests on several
threads, and SQLite connections must not be shared between threads.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import uuid
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar, overload

from verdict.config import REPO_ROOT
from verdict.rbac import APPROVER_ROLES
from verdict.rbac import ORG_ROLES as RBAC_ROLES
from verdict.store.documents import DocumentStoreMixin
from verdict.store.scope import system
from verdict.store.sso import SsoStoreMixin

SCHEMA = """
CREATE TABLE IF NOT EXISTS databases (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, path TEXT NOT NULL,
    source TEXT NOT NULL, tables_count INTEGER NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS asks (
    id TEXT PRIMARY KEY, database_id TEXT NOT NULL, question TEXT NOT NULL,
    model TEXT NOT NULL, level TEXT NOT NULL, answer_text TEXT,
    response TEXT NOT NULL, latency_ms INTEGER NOT NULL, created_at TEXT NOT NULL,
    flagged INTEGER NOT NULL DEFAULT 0, flag_note TEXT
);
CREATE INDEX IF NOT EXISTS asks_created ON asks(created_at);
CREATE TABLE IF NOT EXISTS review_items (
    id TEXT PRIMARY KEY, ask_id TEXT NOT NULL REFERENCES asks(id),
    source TEXT NOT NULL, status TEXT NOT NULL,
    final_sql TEXT, final_columns TEXT, final_rows TEXT, note TEXT,
    created_at TEXT NOT NULL, resolved_at TEXT
);
CREATE INDEX IF NOT EXISTS review_status ON review_items(status);
CREATE TABLE IF NOT EXISTS meanings (
    id TEXT PRIMARY KEY, database_id TEXT NOT NULL, term TEXT NOT NULL,
    definition TEXT NOT NULL, sql_hint TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS examples (
    id TEXT PRIMARY KEY, database_id TEXT NOT NULL, question TEXT NOT NULL,
    sql TEXT NOT NULL, columns TEXT NOT NULL, rows TEXT NOT NULL,
    from_review_id TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS known_numbers (
    id TEXT PRIMARY KEY, database_id TEXT NOT NULL, name TEXT NOT NULL,
    question TEXT NOT NULL, sql TEXT NOT NULL, columns TEXT NOT NULL,
    value TEXT NOT NULL, created_at TEXT NOT NULL,
    last_checked_at TEXT, last_ok INTEGER
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS orgs (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS contracts (
    id TEXT PRIMARY KEY, org_id TEXT NOT NULL, database_id TEXT NOT NULL, metric_id TEXT NOT NULL,
    version INTEGER NOT NULL, status TEXT NOT NULL, contract TEXT NOT NULL,
    created_by TEXT, created_at TEXT NOT NULL, approved_by TEXT, approved_at TEXT,
    UNIQUE (org_id, database_id, metric_id, version)
);
CREATE TABLE IF NOT EXISTS receipts (
    id TEXT PRIMARY KEY, org_id TEXT NOT NULL, user_id TEXT, ask_id TEXT,
    decision TEXT NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS receipts_org ON receipts(org_id, created_at);
CREATE TABLE IF NOT EXISTS data_policies (
    org_id TEXT NOT NULL, database_id TEXT NOT NULL, data_policy TEXT NOT NULL,
    updated_by TEXT, updated_at TEXT NOT NULL, PRIMARY KEY (org_id, database_id)
);
CREATE TABLE IF NOT EXISTS api_keys (
    id TEXT PRIMARY KEY, org_id TEXT NOT NULL, user_id TEXT NOT NULL, name TEXT NOT NULL,
    key_hash TEXT NOT NULL UNIQUE, prefix TEXT NOT NULL, created_by TEXT NOT NULL,
    created_at TEXT NOT NULL, revoked_at TEXT, last_used_at TEXT
);
CREATE TABLE IF NOT EXISTS evaluations (
    id TEXT PRIMARY KEY, org_id TEXT NOT NULL, user_id TEXT, suite TEXT NOT NULL,
    summary TEXT NOT NULL, cases TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS contracts_one_approved
    ON contracts(org_id, database_id, metric_id) WHERE status = 'approved';
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL COLLATE NOCASE UNIQUE,
    password_hash TEXT NOT NULL, role TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
    balance INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL, expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS credit_ledger (
    id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id), at TEXT NOT NULL,
    kind TEXT NOT NULL, amount INTEGER NOT NULL, balance_after INTEGER NOT NULL,
    ask_id TEXT, question TEXT, note TEXT
);
CREATE INDEX IF NOT EXISTS ledger_user ON credit_ledger(user_id, at);
CREATE TABLE IF NOT EXISTS saved (
    id TEXT PRIMARY KEY, user_id TEXT NOT NULL, ask_id TEXT NOT NULL, name TEXT NOT NULL,
    sql TEXT NOT NULL, level TEXT NOT NULL, last_value TEXT, last_run_at TEXT NOT NULL,
    changed INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ask_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ask_id TEXT NOT NULL, actor TEXT NOT NULL,
    action TEXT NOT NULL, detail TEXT, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_ask ON ask_events(ask_id);
CREATE TABLE IF NOT EXISTS ask_cache (
    key TEXT PRIMARY KEY, database_id TEXT NOT NULL, question TEXT NOT NULL,
    response TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS cache_db ON ask_cache(database_id);
CREATE TABLE IF NOT EXISTS knowledge_versions (
    database_id TEXT PRIMARY KEY, version INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS ask_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,
    kind TEXT NOT NULL, user_id TEXT, database_id TEXT, model TEXT,
    outcome TEXT NOT NULL, cache_hit INTEGER NOT NULL DEFAULT 0, level TEXT,
    n_attempts INTEGER, total_ms INTEGER, model_ms INTEGER,
    prompt_tokens INTEGER, completion_tokens INTEGER, ask_id TEXT
);
CREATE INDEX IF NOT EXISTS ask_log_created ON ask_log(created_at);
"""

#: Columns added after the first release. Old app.db files get them on open.
_ADDED_COLUMNS = {
    "asks": [("user_id", "TEXT"), ("thread_id", "TEXT"), ("parent_ask_id", "TEXT"), ("org_id", "TEXT")],
    "review_items": [("user_id", "TEXT"), ("org_id", "TEXT")],
    "databases": [("user_id", "TEXT"), ("org_id", "TEXT")],
    "users": [("org_id", "TEXT"), ("org_role", "TEXT NOT NULL DEFAULT 'owner'"),
              ("service", "INTEGER NOT NULL DEFAULT 0")],
    "meanings": [("org_id", "TEXT")],
    "examples": [("org_id", "TEXT")],
    "known_numbers": [("org_id", "TEXT")],
    "ask_log": [("org_id", "TEXT")],
    "ask_events": [("org_id", "TEXT")],
    "credit_ledger": [("org_id", "TEXT")],
    "ask_cache": [("org_id", "TEXT")],
    "receipts": [
        ("payload_sha256", "TEXT"),
        ("approval_status", "TEXT NOT NULL DEFAULT 'not_required'"),
        ("approved_by", "TEXT"),
        ("approved_at", "TEXT"),
        ("approval_note", "TEXT"),
    ],
    "saved": [
        ("database_id", "TEXT"),
        ("question", "TEXT"),
        ("analysis_mode", "TEXT NOT NULL DEFAULT 'direct'"),
        ("cadence", "TEXT NOT NULL DEFAULT 'manual'"),
        ("next_run_at", "TEXT"),
        ("baseline_mean", "REAL"),
        ("baseline_std", "REAL"),
        ("history", "TEXT"),
        ("anomaly_detected", "INTEGER NOT NULL DEFAULT 0"),
        ("anomaly_detail", "TEXT"),
        ("org_id", "TEXT"),
    ],
}

#: Tenant indexes, created after the org_id columns exist.
_TENANT_INDEXES = """
CREATE INDEX IF NOT EXISTS users_org ON users(org_id);
CREATE INDEX IF NOT EXISTS databases_org ON databases(org_id);
CREATE INDEX IF NOT EXISTS asks_org ON asks(org_id, created_at);
CREATE INDEX IF NOT EXISTS review_org ON review_items(org_id, status);
CREATE INDEX IF NOT EXISTS saved_org ON saved(org_id);
CREATE INDEX IF NOT EXISTS receipts_pending ON receipts(org_id, approval_status);
-- Receipts are an audit record: never deleted; content, decision, requester
-- and org never change; the approval fields change once, from 'pending'.
CREATE TRIGGER IF NOT EXISTS receipts_no_delete BEFORE DELETE ON receipts
BEGIN SELECT RAISE(ABORT, 'receipts cannot be deleted'); END;
DROP TRIGGER IF EXISTS receipts_immutable;
CREATE TRIGGER receipts_immutable BEFORE UPDATE ON receipts
WHEN NEW.id IS NOT OLD.id OR NEW.org_id IS NOT OLD.org_id OR NEW.user_id IS NOT OLD.user_id
  OR NEW.ask_id IS NOT OLD.ask_id OR NEW.decision IS NOT OLD.decision OR NEW.payload IS NOT OLD.payload
  OR NEW.payload_sha256 IS NOT OLD.payload_sha256 OR NEW.created_at IS NOT OLD.created_at
  OR OLD.approval_status != 'pending' OR NEW.approval_status NOT IN ('approved', 'rejected')
  OR NEW.approved_by IS NULL
BEGIN SELECT RAISE(ABORT, 'receipts are immutable'); END;
"""

class AuditRetentionRefused(ValueError):
    """The purge asked to delete audit events the database must still keep (the
    owner's minimum retention on PostgreSQL, migration 0003)."""


#: Account roles: "admin" is the provider (every org), "analyst" everyone else.
USER_ROLES = ("analyst", "admin")

#: Org roles (verdict/rbac.py says what each may do). An org's owner may change
#: the knowledge of any of its uploads; others only of the uploads they made.
ORG_ROLES = RBAC_ROLES

#: The org of a user, as a subquery that takes the user id. Rows are stamped
#: with the org of whoever made them, inside the same INSERT, so a caller
#: cannot pass the wrong org.
_ORG_OF_USER = "(SELECT org_id FROM users WHERE id = ?)"
_ORG_OF_DATABASE = "(SELECT org_id FROM databases WHERE id = ?)"
_ORG_OF_ASK = "(SELECT org_id FROM asks WHERE id = ?)"

#: Contract lifecycle. Only ``approved`` contracts reach live queries; approving
#: a version supersedes the one approved before it.
CONTRACT_STATUSES = ("draft", "approved", "superseded")
DECISIONS = ("ALLOW", "REVIEW", "BLOCK")
#: A REVIEW receipt starts "pending"; a person approves or rejects it once.
#: ALLOW and BLOCK need no approval (a BLOCK is final).
APPROVAL_STATUSES = ("pending", "approved", "rejected", "not_required")

#: Ledger kinds. "ask" and "arena" spend credits; the rest are the provider's
#: changes and refunds.
SPEND_KINDS = ("ask", "arena")


class EmailTaken(Exception):
    pass


class NotEnoughCredits(Exception):
    pass


def _must(row: dict | None, what: str = "row") -> dict:
    """A row that must exist: one just written, or an aggregate that always returns one."""
    if row is None:
        raise LookupError(f"{what} not found")
    return row


@overload
def _public_user(row: None) -> None: ...
@overload
def _public_user(row: dict) -> dict: ...
def _public_user(row: dict | None) -> dict | None:
    """A user as the API shows it: never the password hash."""
    if row is None:
        return None
    return {
        "id": row["id"], "name": row["name"], "email": row["email"], "role": row["role"],
        "active": bool(row["active"]), "created_at": row["created_at"],
        "org_id": row.get("org_id"), "org_role": row.get("org_role") or "owner",
        "service": bool(row.get("service")),
    }

#: Columns stored as JSON text, decoded on the way out.
_JSON_COLS = {"response", "final_columns", "final_rows", "columns", "rows", "value", "history",
              "contract", "payload", "data_policy", "summary", "cases", "config", "evaluation_summary"}


def default_path() -> Path:
    env = os.environ.get("VERDICT_APP_DB")
    return Path(env).expanduser().resolve() if env else REPO_ROOT / "data" / "app.db"


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def _dump(v: Any) -> str:
    # default=str keeps odd values (dates, bytes) from breaking a save.
    return json.dumps(v, default=str)


class Store(SsoStoreMixin, DocumentStoreMixin):
    """The app database. This class is the SQLite backend and the contract:
    every method's SQL is written to run unchanged on PostgreSQL, where
    ``PostgresStore`` (verdict/store/postgres.py) only replaces the plumbing
    (connections, transactions, schema, row-level security).

    Portable-SQL rules for methods here: ``?`` placeholders, no ``PRAGMA`` or
    SQLite functions, ``rowid`` only for ordering ties (PostgreSQL tables have
    a ``rowid`` identity column for this), rows read by column name or index,
    and transactions through ``_tx``/``_write``.
    """

    #: Errors the backend raises for a unique-constraint clash / any DB error.
    integrity_errors: tuple[type[Exception], ...] = (sqlite3.IntegrityError,)
    db_errors: tuple[type[Exception], ...] = (sqlite3.Error,)

    def close(self) -> None:
        """Release backend resources (the PostgreSQL pool). SQLite: nothing to do."""

    def pool_stats(self) -> dict[str, int]:
        """Connection-pool figures for /metrics; empty for SQLite."""
        return {}

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path else default_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        from verdict.store.migrate import migrate_sqlite

        with closing(self._connect()) as con, con:
            con.execute("PRAGMA journal_mode = WAL")
            # Schema changes are migrations (verdict/store/migrate.py): edit SCHEMA,
            # _ADDED_COLUMNS or _TENANT_INDEXES only together with a new migration.
            migrate_sqlite(con)
        self.cleanup_expired_sessions()

    @staticmethod
    def _backfill_orgs(con: sqlite3.Connection) -> None:
        """Give every account made before orgs existed an org of its own.

        One org per old account, not one shared default org: before orgs, an
        upload was visible only to its uploader, and a shared org would show
        every old account the others' uploads. Rows they made take their org.
        Knowledge on a preloaded database keeps org_id NULL: it belongs to the
        provider and is read by every org.
        """
        for (uid, name, created) in con.execute(
            "SELECT id, name, created_at FROM users WHERE org_id IS NULL"
        ).fetchall():
            oid = new_id("org")
            con.execute("INSERT INTO orgs (id, name, created_at) VALUES (?, ?, ?)",
                        (oid, f"{name}'s workspace", created))
            con.execute("UPDATE users SET org_id = ?, org_role = 'owner' WHERE id = ?", (oid, uid))
        con.execute("UPDATE users SET org_role = 'analyst' WHERE org_role = 'member'")   # old role name
        for table in ("databases", "asks", "review_items", "saved", "ask_log"):
            con.execute(
                f"UPDATE {table} SET org_id = (SELECT org_id FROM users u WHERE u.id = {table}.user_id)"
                " WHERE org_id IS NULL AND user_id IS NOT NULL"
            )
        for table in ("meanings", "examples", "known_numbers", "ask_cache"):
            con.execute(
                f"UPDATE {table} SET org_id = (SELECT org_id FROM databases d WHERE d.id = {table}.database_id)"
                " WHERE org_id IS NULL"
            )
        con.execute("UPDATE credit_ledger SET org_id = (SELECT org_id FROM users u WHERE u.id = credit_ledger.user_id)"
                    " WHERE org_id IS NULL")
        con.execute("UPDATE ask_events SET org_id = (SELECT org_id FROM asks a WHERE a.id = ask_events.ask_id)"
                    " WHERE org_id IS NULL")

    # -- plumbing ----------------------------------------------------------

    @contextmanager
    def _tx(self):
        """One write transaction that holds the write lock from its start.

        BEGIN IMMEDIATE makes a second writer wait, so a balance read inside
        the transaction cannot be changed by another request before the
        transaction writes the new balance.
        """
        con = self._connect()
        con.isolation_level = None
        try:
            con.execute("BEGIN IMMEDIATE")
            yield con
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
        finally:
            con.close()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path, timeout=10)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA busy_timeout = 10000")
        con.execute("PRAGMA foreign_keys = ON")
        return con

    @overload
    @staticmethod
    def _row(r: None) -> None: ...
    @overload
    @staticmethod
    def _row(r: sqlite3.Row) -> dict: ...
    @staticmethod
    def _row(r: sqlite3.Row | None) -> dict | None:
        if r is None:
            return None
        d = dict(r)
        for k in _JSON_COLS & d.keys():
            if d[k] is not None:
                d[k] = json.loads(d[k])
        return d

    @contextmanager
    def _read(self):
        """A connection for reads. Nothing is committed."""
        with closing(self._connect()) as con:
            yield con

    @contextmanager
    def _write(self):
        """A connection whose statements commit together at the end."""
        with closing(self._connect()) as con, con:
            yield con

    def _all(self, sql: str, args: tuple = ()) -> list[dict]:
        with self._read() as con:
            return [self._row(r) for r in con.execute(sql, args)]

    def _one(self, sql: str, args: tuple = ()) -> dict | None:
        with self._read() as con:
            return self._row(con.execute(sql, args).fetchone())

    def _run(self, sql: str, args: tuple = ()) -> int:
        with self._write() as con:
            return con.execute(sql, args).rowcount

    def ok(self) -> bool:
        try:
            self._one("SELECT 1 AS x")
            return True
        except self.db_errors:
            return False

    def size_bytes(self) -> int:
        """How much space the app database takes (the provider's statistics)."""
        return self.path.stat().st_size

    # -- databases (uploads) -------------------------------------------------

    def add_database(
        self, name: str, path: str, source: str, tables_count: int, user_id: str | None = None
    ) -> dict:
        db_id = new_id("up")
        self._run(
            "INSERT INTO databases (id, name, path, source, tables_count, created_at, user_id, org_id)"
            f" VALUES (?, ?, ?, ?, ?, ?, ?, {_ORG_OF_USER})",
            (db_id, name, path, source, tables_count, now(), user_id, user_id),
        )
        return _must(self.get_database(db_id))

    def get_database(self, db_id: str) -> dict | None:
        return self._one("SELECT * FROM databases WHERE id = ?", (db_id,))

    def list_databases(self) -> list[dict]:
        """Every uploaded database. Who may see which is decided in AppState."""
        return self._all("SELECT * FROM databases ORDER BY created_at")

    def uploads_older_than(self, cutoff: str) -> list[dict]:
        return self._all(
            "SELECT * FROM databases WHERE source = 'upload' AND created_at < ?", (cutoff,)
        )

    def delete_database(self, db_id: str) -> dict[str, int]:
        """Delete an uploaded database's row and everything made from it.

        Removed: its asks with their review items, events and saved entries,
        its cached answers, its meanings, examples and known numbers, and its
        knowledge version. Kept: the credit ledger amounts (an accounting
        record; the question text on those rows is cleared) and the usage log
        (counts and timings, no question text). Returns rows removed per table.
        """
        asks = "SELECT id FROM asks WHERE database_id = ?"
        steps = [
            ("review_items", f"DELETE FROM review_items WHERE ask_id IN ({asks})"),
            ("ask_events", f"DELETE FROM ask_events WHERE ask_id IN ({asks})"),
            ("saved", f"DELETE FROM saved WHERE ask_id IN ({asks})"),
            ("credit_ledger_text", f"UPDATE credit_ledger SET question = NULL WHERE ask_id IN ({asks})"),
            ("asks", "DELETE FROM asks WHERE database_id = ?"),
            ("ask_cache", "DELETE FROM ask_cache WHERE database_id = ?"),
            ("meanings", "DELETE FROM meanings WHERE database_id = ?"),
            ("examples", "DELETE FROM examples WHERE database_id = ?"),
            ("known_numbers", "DELETE FROM known_numbers WHERE database_id = ?"),
            ("knowledge_versions", "DELETE FROM knowledge_versions WHERE database_id = ?"),
            ("databases", "DELETE FROM databases WHERE id = ?"),
        ]
        removed = {}
        with self._tx() as con:
            for name, sql in steps:
                removed[name] = con.execute(sql, (db_id,)).rowcount
        return removed

    def uploads_of(self, user_id: str) -> list[dict]:
        return self._all(
            "SELECT * FROM databases WHERE source = 'upload' AND user_id = ? ORDER BY created_at", (user_id,)
        )

    # -- asks ----------------------------------------------------------------

    @staticmethod
    def _insert_ask(con: Any, response: dict, user_id: str | None) -> None:
        con.execute(
            "INSERT INTO asks (id, database_id, question, model, level, answer_text, response,"
            " latency_ms, created_at, user_id, thread_id, parent_ask_id, org_id)"
            f" VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, {_ORG_OF_USER})",
            (
                response["ask_id"], response["database_id"], response["question"],
                response["model"], response["level"], response.get("answer_text"),
                _dump(response), int(response.get("latency_ms", 0)), response["created_at"],
                user_id, response.get("thread_id") or response["ask_id"], response.get("parent_ask_id"),
                user_id,
            ),
        )
        con.execute(
            "INSERT INTO ask_events (ask_id, actor, action, detail, created_at, org_id)"
            f" VALUES (?, ?, ?, ?, ?, {_ORG_OF_ASK})",
            (response["ask_id"], "verdict", "asked", f"Level: {response['level']}", response["created_at"],
             response["ask_id"]),
        )

    def save_ask(self, response: dict, user_id: str | None = None) -> None:
        """Save one full /api/ask response. ``response['ask_id']`` is the key."""
        with self._tx() as con:
            self._insert_ask(con, response, user_id)

    def save_ask_and_charge(self, response: dict, user_id: str, price: int) -> dict | None:
        """Save the ask and charge for it in one transaction.

        Raises NotEnoughCredits (and saves nothing) if the balance is below
        ``price``. Returns the ledger row, or None when the price is 0.
        """
        with self._tx() as con:
            self._insert_ask(con, response, user_id)
            if price <= 0:
                return None
            return self._ledger_write(
                con, user_id, "ask", -price, ask_id=response["ask_id"], question=response["question"]
            )

    def _attach_review_meta(self, resp: dict) -> dict:
        """Attach current review_id, review_status, and chosen_option to an ask response."""
        ask_id = resp["ask_id"]
        item = self._one(
            "SELECT id, status, final_sql FROM review_items WHERE ask_id = ?"
            " ORDER BY CASE WHEN status = 'open' THEN 0 ELSE 1 END, created_at DESC, rowid DESC LIMIT 1",
            (ask_id,),
        )
        if item is not None:
            resp["review_id"] = item["id"]
            resp["review_status"] = item["status"]
            chosen = resp.get("chosen_option")
            if chosen is None and item["status"] in ("approved", "fixed") and resp.get("options"):
                final_sql = item.get("final_sql")
                for idx, opt in enumerate(resp["options"]):
                    if final_sql and opt.get("sql") == final_sql:
                        chosen = idx
                        break
            resp["chosen_option"] = chosen
        else:
            resp.setdefault("review_status", None)
            resp.setdefault("chosen_option", None)
        return resp

    def get_ask(self, ask_id: str) -> dict | None:
        row = self._one("SELECT * FROM asks WHERE id = ?", (ask_id,))
        if row is None:
            return None
        resp = row["response"]
        resp["flagged"] = bool(row["flagged"])
        resp["flag_note"] = row["flag_note"]
        return self._attach_review_meta(resp)

    def ask_scope(self, ask_id: str) -> dict | None:
        """``{"user_id", "org_id"}`` of one ask, or None if there is no such ask."""
        return self._one("SELECT user_id, org_id FROM asks WHERE id = ?", (ask_id,))

    def list_asks(
        self, limit: int = 20, database_id: str | None = None, user_id: str | None = None
    ) -> list[dict]:
        """``user_id`` None means every user's asks (the provider's view)."""
        conds, args = [], []
        if database_id:
            conds.append("database_id = ?")
            args.append(database_id)
        if user_id:
            conds.append("user_id = ?")
            args.append(user_id)
        where = ("WHERE " + " AND ".join(conds)) if conds else ""
        rows = self._all(
            f"SELECT id, database_id, question, level, answer_text, created_at, flagged FROM asks"
            f" {where} ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (*args, int(limit)),
        )
        return [
            {"ask_id": r["id"], "database_id": r["database_id"], "question": r["question"],
             "level": r["level"], "answer_text": r["answer_text"], "created_at": r["created_at"],
             "flagged": bool(r["flagged"])}
            for r in rows
        ]

    def flag_ask(self, ask_id: str, note: str) -> None:
        self._run("UPDATE asks SET flagged = 1, flag_note = ? WHERE id = ?", (note, ask_id))

    def list_thread_asks(
        self, thread_id: str, user_id: str | None = None, limit: int = 20
    ) -> list[dict]:
        """Full ask responses for one analysis thread, oldest first."""
        sql = "SELECT * FROM asks WHERE (thread_id = ? OR id = ?)"
        args: list = [thread_id, thread_id]
        if user_id:
            sql += " AND user_id = ?"
            args.append(user_id)
        sql += " ORDER BY created_at ASC, rowid ASC LIMIT ?"
        args.append(int(limit))
        rows = self._all(sql, tuple(args))
        out = []
        for row in rows:
            resp = row["response"]
            resp["flagged"] = bool(row["flagged"])
            resp["flag_note"] = row["flag_note"]
            out.append(self._attach_review_meta(resp))
        return out

    def list_threads(
        self, limit: int = 50, database_id: str | None = None, user_id: str | None = None
    ) -> list[dict]:
        """Grouped multi-turn conversation threads, newest first."""
        conds, args = [], []
        if database_id:
            conds.append("database_id = ?")
            args.append(database_id)
        if user_id:
            conds.append("user_id = ?")
            args.append(user_id)
        where = ("WHERE " + " AND ".join(conds)) if conds else ""
        sql = f"""
            WITH scoped AS (
                SELECT
                    COALESCE(thread_id, id) AS tid,
                    database_id,
                    question,
                    level,
                    answer_text,
                    created_at,
                    rowid AS rid
                FROM asks
                {where}
            ),
            ranked AS (
                SELECT
                    tid,
                    database_id,
                    question,
                    level,
                    answer_text,
                    created_at,
                    COUNT(*) OVER (PARTITION BY tid) AS turn_count,
                    MAX(created_at) OVER (PARTITION BY tid) AS updated_at,
                    ROW_NUMBER() OVER (PARTITION BY tid ORDER BY created_at ASC, rid ASC) AS rn_first,
                    ROW_NUMBER() OVER (PARTITION BY tid ORDER BY created_at DESC, rid DESC) AS rn_last
                FROM scoped
            )
            SELECT
                f.tid AS thread_id,
                f.database_id AS database_id,
                f.question AS root_question,
                l.level AS latest_level,
                f.turn_count AS turn_count,
                l.answer_text AS latest_answer_text,
                f.updated_at AS updated_at
            FROM ranked f
            JOIN ranked l ON l.tid = f.tid AND l.rn_last = 1
            WHERE f.rn_first = 1
            ORDER BY f.updated_at DESC
            LIMIT ?
        """
        rows = self._all(sql, (*args, int(limit)))
        return [
            {
                "thread_id": r["thread_id"],
                "database_id": r["database_id"],
                "root_question": r["root_question"],
                "latest_level": r["latest_level"],
                "turn_count": int(r["turn_count"]),
                "latest_answer_text": r["latest_answer_text"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]

    def count_asks_since(self, since: str, user_id: str | None = None) -> dict[str, int]:
        sql, args = "SELECT level, COUNT(*) AS n FROM asks WHERE created_at >= ?", [since]
        if user_id:
            sql += " AND user_id = ?"
            args.append(user_id)
        rows = self._all(sql + " GROUP BY level", tuple(args))
        return {r["level"]: r["n"] for r in rows}

    # -- ask history (the event log of one ask) -------------------------------

    def add_event(self, ask_id: str, actor: str, action: str, detail: str | None = None) -> None:
        self._run(
            "INSERT INTO ask_events (ask_id, actor, action, detail, created_at, org_id)"
            f" VALUES (?, ?, ?, ?, ?, {_ORG_OF_ASK})",
            (ask_id, actor, action, detail, now(), ask_id),
        )

    def list_events(self, ask_id: str) -> list[dict]:
        return self._all(
            "SELECT actor, action, detail, created_at FROM ask_events WHERE ask_id = ? ORDER BY id",
            (ask_id,),
        )

    # -- review queue --------------------------------------------------------

    def add_review_item(self, ask_id: str, source: str = "auto") -> dict:
        item_id = new_id("r")
        self._run(
            "INSERT INTO review_items (id, ask_id, source, status, created_at, user_id, org_id)"
            " SELECT ?, ?, ?, 'open', ?, user_id, org_id FROM asks WHERE id = ?",
            (item_id, ask_id, source, now(), ask_id),
        )
        return _must(self.get_review_item(item_id))

    def get_review_item(self, item_id: str) -> dict | None:
        return self._one("SELECT * FROM review_items WHERE id = ?", (item_id,))

    def open_item_for_ask(self, ask_id: str) -> dict | None:
        return self._one(
            "SELECT * FROM review_items WHERE ask_id = ? AND status = 'open'", (ask_id,)
        )

    def list_review_items(
        self, status: str | None = None, level: str | None = None, database_id: str | None = None,
        user_id: str | None = None,
    ) -> list[dict]:
        sql = (
            "SELECT r.*, a.question, a.level, a.database_id, a.response FROM review_items r"
            " JOIN asks a ON a.id = r.ask_id WHERE 1 = 1"
        )
        args: list = []
        for col, val in (("r.status", status), ("a.level", level), ("a.database_id", database_id),
                         ("r.user_id", user_id)):
            if val:
                sql += f" AND {col} = ?"
                args.append(val)
        sql += " ORDER BY r.created_at DESC, r.rowid DESC"
        return self._all(sql, tuple(args))

    def resolve_review_item(
        self, item_id: str, status: str, final_sql: str | None,
        final_columns: list | None, final_rows: list | None, note: str | None,
    ) -> dict | None:
        self._run(
            "UPDATE review_items SET status = ?, final_sql = ?, final_columns = ?, final_rows = ?,"
            " note = ?, resolved_at = ? WHERE id = ?",
            (
                status, final_sql,
                None if final_columns is None else _dump(final_columns),
                None if final_rows is None else _dump(final_rows),
                note, now(), item_id,
            ),
        )
        return self.get_review_item(item_id)

    def review_counts(self, user_id: str | None = None) -> dict[str, int]:
        sql, args = (
            ("SELECT a.level, COUNT(*) AS n FROM review_items r JOIN asks a ON a.id = r.ask_id"
            " WHERE r.status = 'open'"), [],
        )
        if user_id:
            sql += " AND r.user_id = ?"
            args.append(user_id)
        rows = self._all(sql + " GROUP BY a.level", tuple(args))
        counts = {"review": 0, "reject": 0}
        for r in rows:
            if r["level"] in counts:
                counts[r["level"]] = r["n"]
        return counts

    # -- knowledge -----------------------------------------------------------

    def add_meaning(self, database_id: str, term: str, definition: str, sql_hint: str | None = None) -> dict:
        mid = new_id("m")
        self._run(
            "INSERT INTO meanings (id, database_id, term, definition, sql_hint, created_at, org_id)"
            f" VALUES (?, ?, ?, ?, ?, ?, {_ORG_OF_DATABASE})",
            (mid, database_id, term.strip(), definition.strip(), sql_hint, now(), database_id),
        )
        self._bump_knowledge(database_id)
        return _must(self._one("SELECT * FROM meanings WHERE id = ?", (mid,)))

    def add_example(
        self, database_id: str, question: str, sql: str, columns: list, rows: list,
        from_review_id: str | None = None,
    ) -> dict:
        eid = new_id("e")
        self._run(
            "INSERT INTO examples (id, database_id, question, sql, columns, rows, from_review_id,"
            f" created_at, org_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, {_ORG_OF_DATABASE})",
            (eid, database_id, question.strip(), sql, _dump(columns), _dump(rows), from_review_id, now(),
             database_id),
        )
        self._bump_knowledge(database_id)
        return _must(self._one("SELECT * FROM examples WHERE id = ?", (eid,)))

    def add_known_number(
        self, database_id: str, name: str, question: str, sql: str, columns: list, value: list
    ) -> dict:
        kid = new_id("k")
        self._run(
            "INSERT INTO known_numbers (id, database_id, name, question, sql, columns, value,"
            " created_at, last_checked_at, last_ok, org_id)"
            f" VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, {_ORG_OF_DATABASE})",
            (kid, database_id, name.strip(), question.strip(), sql, _dump(columns), _dump(value), now(), now(),
             database_id),
        )
        self._bump_knowledge(database_id)
        return _must(self.get_known_number(kid))

    def get_known_number(self, kid: str) -> dict | None:
        return self._one("SELECT * FROM known_numbers WHERE id = ?", (kid,))

    def mark_known_checked(self, kid: str, ok: bool) -> None:
        self._run(
            "UPDATE known_numbers SET last_checked_at = ?, last_ok = ? WHERE id = ?",
            (now(), int(ok), kid),
        )

    def knowledge(self, database_id: str) -> dict[str, list[dict]]:
        q = "SELECT * FROM {} WHERE database_id = ? ORDER BY created_at"
        return {
            "meanings": self._all(q.format("meanings"), (database_id,)),
            "examples": self._all(q.format("examples"), (database_id,)),
            "known_numbers": self._all(q.format("known_numbers"), (database_id,)),
        }

    _KINDS: ClassVar[dict[str, str]] = {"meanings": "meanings", "examples": "examples", "known": "known_numbers"}

    def delete_knowledge(self, kind: str, item_id: str) -> bool:
        table = self._KINDS.get(kind)
        if table is None:
            raise ValueError(f"unknown knowledge kind: {kind}")
        row = self._one(f"SELECT database_id FROM {table} WHERE id = ?", (item_id,))
        deleted = self._run(f"DELETE FROM {table} WHERE id = ?", (item_id,)) > 0
        if deleted and row:
            self._bump_knowledge(row["database_id"])
        return deleted

    # -- knowledge version and the answer cache -------------------------------

    def _bump_knowledge(self, database_id: str) -> None:
        """Every change to a database's knowledge raises its version.

        The version is part of the cache key, so answers cached before the
        change are not served after it: the next ask runs fresh and uses the
        new knowledge.
        """
        self._run(
            "INSERT INTO knowledge_versions VALUES (?, 1) ON CONFLICT(database_id)"
            " DO UPDATE SET version = knowledge_versions.version + 1",
            (database_id,),
        )

    def knowledge_version(self, database_id: str) -> int:
        row = self._one("SELECT version FROM knowledge_versions WHERE database_id = ?", (database_id,))
        return int(row["version"]) if row else 0

    def cache_get(self, key: str) -> dict | None:
        row = self._one("SELECT response, created_at FROM ask_cache WHERE key = ?", (key,))
        if row is None:
            return None
        return {"response": row["response"], "created_at": row["created_at"]}

    def cache_put(
        self, key: str, database_id: str, question: str, response: dict, org_id: str | None = None,
    ) -> None:
        """``org_id``: the org whose answer this is (the key should include it too)."""
        self._run(
            "INSERT INTO ask_cache (key, database_id, question, response, created_at, org_id)"
            " VALUES (?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(key) DO UPDATE SET response = excluded.response, created_at = excluded.created_at",
            (key, database_id, question, _dump(response), now(), org_id),
        )

    def cache_clear(self, database_id: str | None = None) -> int:
        if database_id:
            return self._run("DELETE FROM ask_cache WHERE database_id = ?", (database_id,))
        return self._run("DELETE FROM ask_cache")

    def cache_list(self) -> list[dict]:
        return self._all(
            "SELECT database_id, question, created_at FROM ask_cache ORDER BY created_at DESC"
        )

    # -- usage log (the provider's statistics) ----------------------------------

    LOG_FIELDS = ("kind", "user_id", "database_id", "model", "outcome", "cache_hit", "level",
                  "n_attempts", "total_ms", "model_ms", "prompt_tokens", "completion_tokens", "ask_id")

    def log_run(self, **fields: Any) -> None:
        """One row per question run: asks and Arena runs, answered, cached or failed."""
        row = {k: fields.get(k) for k in self.LOG_FIELDS}
        row["cache_hit"] = int(bool(row["cache_hit"]))
        cols = ", ".join(("created_at", *self.LOG_FIELDS, "org_id"))
        marks = ", ".join("?" * (len(self.LOG_FIELDS) + 1))
        self._run(f"INSERT INTO ask_log ({cols}) VALUES ({marks}, {_ORG_OF_USER})",
                  (fields.get("created_at") or now(), *row.values(), row["user_id"]))

    def run_log(self, since: str | None = None) -> list[dict]:
        if since:
            return self._all("SELECT * FROM ask_log WHERE created_at >= ? ORDER BY id", (since,))
        return self._all("SELECT * FROM ask_log ORDER BY id")

    def stats_counts(self) -> dict[str, int]:
        one = lambda sql: int(_must(self._one(sql))["n"])  # noqa: E731
        return {
            "users": one("SELECT COUNT(*) AS n FROM users"),
            "review_open": one("SELECT COUNT(*) AS n FROM review_items WHERE status = 'open'"),
            "review_done": one("SELECT COUNT(*) AS n FROM review_items WHERE status != 'open'"),
            "flagged_trusted": one("SELECT COUNT(*) AS n FROM asks WHERE flagged = 1 AND level = 'trusted'"),
        }

    # -- settings ------------------------------------------------------------

    def get_settings(self) -> dict[str, Any]:
        # _row already decodes the "value" column.
        return {r["key"]: r["value"] for r in self._all("SELECT key, value FROM settings")}

    def put_settings(self, values: dict[str, Any]) -> dict[str, Any]:
        with self._write() as con:
            for k, v in values.items():
                con.execute(
                    "INSERT INTO settings VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (k, _dump(v)),
                )
        return self.get_settings()

    # -- users and sessions ----------------------------------------------------

    @system
    def create_user(
        self, name: str, email: str, password_hash: str, role: str = "analyst",
        start_credits: int = 0, *, org_id: str | None = None, org_role: str | None = None,
    ) -> dict:
        """Create an account. Starting credits are a 'grant' row, like any other change.

        Without ``org_id`` the account gets a new org of its own and owns it.
        With ``org_id`` it joins that org, as a member unless ``org_role`` says
        otherwise. Raises EmailTaken if the email exists (case ignored),
        KeyError if ``org_id`` is unknown, ValueError for an unknown role.
        """
        if role not in USER_ROLES:
            raise ValueError(f"unknown role: {role}")
        uid = new_id("u")
        with self._tx() as con:
            if org_id is None:
                org_id = new_id("org")
                org_role = org_role or "owner"
                con.execute("INSERT INTO orgs (id, name, created_at) VALUES (?, ?, ?)",
                            (org_id, f"{name.strip()}'s workspace", now()))
            elif con.execute("SELECT 1 FROM orgs WHERE id = ?", (org_id,)).fetchone() is None:
                raise KeyError(org_id)
            org_role = org_role or "analyst"
            if org_role not in ORG_ROLES:
                raise ValueError(f"unknown org role: {org_role}")
            try:
                con.execute(
                    "INSERT INTO users (id, name, email, password_hash, role, active, balance, created_at,"
                    " org_id, org_role) VALUES (?, ?, ?, ?, ?, 1, 0, ?, ?, ?)",
                    (uid, name.strip(), email.strip(), password_hash, role, now(), org_id, org_role),
                )
            except self.integrity_errors:
                raise EmailTaken(email) from None
            if start_credits > 0:
                self._ledger_write(con, uid, "grant", start_credits, note="Starting credits")
        return _must(self.get_user(uid))

    def get_user(self, user_id: str) -> dict | None:
        return _public_user(self._one("SELECT * FROM users WHERE id = ?", (user_id,)))

    def get_org(self, org_id: str) -> dict | None:
        return self._one("SELECT * FROM orgs WHERE id = ?", (org_id,))

    @system
    def user_login_row(self, email: str) -> dict | None:
        """The full row, with the password hash. Only for checking a login."""
        return self._one("SELECT * FROM users WHERE lower(email) = lower(?)", (email.strip(),))

    def set_active(self, user_id: str, active: bool) -> None:
        with self._tx() as con:
            con.execute("UPDATE users SET active = ? WHERE id = ?", (int(active), user_id))
            if not active:
                con.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))

    @system
    def cleanup_expired_sessions(self) -> int:
        """Delete expired rows from ``sessions``."""
        return self._run("DELETE FROM sessions WHERE expires_at <= ?", (now(),))

    @system
    def create_session(self, user_id: str, token_hash: str, ttl_hours: float) -> None:
        expires = (datetime.now(UTC) + timedelta(hours=ttl_hours)).isoformat(timespec="seconds")
        with self._write() as con:
            con.execute("DELETE FROM sessions WHERE expires_at <= ?", (now(),))
            con.execute(
                "INSERT INTO sessions (token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                (token_hash, user_id, now(), expires),
            )

    @system
    def session_user(self, token_hash: str) -> dict | None:
        """The user behind a token, or None if the token is unknown or expired."""
        row = self._one(
            "SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id"
            " WHERE s.token_hash = ? AND s.expires_at > ?",
            (token_hash, now()),
        )
        return _public_user(row)

    @system
    def delete_session(self, token_hash: str) -> None:
        self._run("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))

    # -- credits -----------------------------------------------------------------

    @staticmethod
    def _ledger_write(
        con: Any, user_id: str, kind: str, amount: int,
        ask_id: str | None = None, question: str | None = None, note: str | None = None,
    ) -> dict:
        """Change a balance and write its ledger row. Must run inside _tx().

        The cached users.balance and the ledger row change in the same
        transaction, so the balance always equals the sum of the ledger.
        """
        row = con.execute("SELECT balance FROM users WHERE id = ?", (user_id,)).fetchone()
        if row is None:
            raise KeyError(user_id)
        after = row[0] + amount
        if after < 0:
            raise NotEnoughCredits(f"balance {row[0]}, change {amount}")
        entry = {
            "id": new_id("l"), "at": now(), "kind": kind, "amount": amount, "balance_after": after,
            "ask_id": ask_id, "question": question, "note": note,
        }
        con.execute("UPDATE users SET balance = ? WHERE id = ?", (after, user_id))
        con.execute(
            "INSERT INTO credit_ledger (id, user_id, at, kind, amount, balance_after, ask_id, question, note,"
            f" org_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, {_ORG_OF_USER})",
            (entry["id"], user_id, entry["at"], kind, amount, after, ask_id, question, note, user_id),
        )
        return entry

    def change_credits(
        self, user_id: str, kind: str, amount: int, note: str | None = None,
        ask_id: str | None = None, question: str | None = None,
    ) -> dict:
        """Raises NotEnoughCredits if the balance would go below 0, KeyError for an unknown user."""
        with self._tx() as con:
            return self._ledger_write(con, user_id, kind, amount, ask_id, question, note)

    def balance(self, user_id: str) -> int:
        row = self._one("SELECT balance FROM users WHERE id = ?", (user_id,))
        return row["balance"] if row else 0

    def credit_summary(self, user_id: str) -> dict:
        month_start = datetime.now(UTC).strftime("%Y-%m-01")
        kinds = ",".join("?" * len(SPEND_KINDS))
        row = _must(self._one(   # an aggregate: always one row
            "SELECT COALESCE(-SUM(amount), 0) AS total,"
            " COALESCE(-SUM(CASE WHEN at >= ? THEN amount ELSE 0 END), 0) AS month"
            f" FROM credit_ledger WHERE user_id = ? AND kind IN ({kinds})",
            (month_start, user_id, *SPEND_KINDS),
        ))
        return {"balance": self.balance(user_id), "used_total": row["total"], "used_this_month": row["month"]}

    def ledger(self, user_id: str, limit: int = 500) -> list[dict]:
        return self._all(
            "SELECT id, at, kind, amount, balance_after, ask_id, question, note FROM credit_ledger"
            " WHERE user_id = ? ORDER BY at DESC, rowid DESC LIMIT ?",
            (user_id, int(limit)),
        )

    def admin_user_rows(self, user_id: str | None = None) -> list[dict]:
        """Every account with its balance and use, for the provider panel."""
        kinds = ",".join("?" * len(SPEND_KINDS))
        sql = (
            "SELECT u.*,"
            " (SELECT COALESCE(-SUM(amount), 0) FROM credit_ledger l"
            f"   WHERE l.user_id = u.id AND l.kind IN ({kinds})) AS used_total,"
            " (SELECT COUNT(*) FROM asks a WHERE a.user_id = u.id) AS asks_count,"
            " (SELECT MAX(at) FROM credit_ledger l"
            f"   WHERE l.user_id = u.id AND l.kind IN ({kinds})) AS last_active_at"
            " FROM users u"
        )
        args: list = [*SPEND_KINDS, *SPEND_KINDS]
        if user_id:
            sql += " WHERE u.id = ?"
            args.append(user_id)
        rows = self._all(sql + " ORDER BY u.created_at, u.rowid", tuple(args))
        return [
            {**_public_user(r), "balance": r["balance"], "used_total": r["used_total"],
             "asks_count": r["asks_count"], "last_active_at": r["last_active_at"]}
            for r in rows
        ]

    # -- saved answers & scheduled monitors ----------------------------------------

    @overload
    @staticmethod
    def _saved_json(r: None) -> None: ...
    @overload
    @staticmethod
    def _saved_json(r: dict) -> dict: ...
    @staticmethod
    def _saved_json(r: dict | None) -> dict | None:
        if r is None:
            return None
        hist = r.get("history") or []
        return {
            "id": r["id"], "user_id": r.get("user_id"), "ask_id": r["ask_id"], "name": r["name"], "sql": r["sql"],
            "level": r["level"], "last_value": r["last_value"], "last_run_at": r["last_run_at"],
            "changed": bool(r["changed"]),
            "database_id": r.get("database_id"),
            "question": r.get("question"),
            "analysis_mode": r.get("analysis_mode") or "direct",
            "cadence": r.get("cadence") or "manual",
            "next_run_at": r.get("next_run_at"),
            "baseline_mean": r.get("baseline_mean"),
            "baseline_std": r.get("baseline_std"),
            "anomaly_detected": bool(r.get("anomaly_detected")),
            "anomaly_detail": r.get("anomaly_detail"),
            "history": hist if isinstance(hist, list) else [],
        }

    def add_saved(self, user_id: str, ask: dict, name: str) -> dict:
        from verdict.engine.monitor import parse_numeric_text

        sid = new_id("s")
        val = ask.get("answer_text")
        num = parse_numeric_text(val)
        init_hist = [{"at": ask["created_at"], "value": val, "numeric_value": num, "level": ask["level"]}]
        mode = ask.get("analysis_mode") or "direct"
        self._run(
            "INSERT INTO saved (id, user_id, ask_id, name, sql, level, last_value, last_run_at,"
            " changed, created_at, database_id, question, analysis_mode, cadence, next_run_at,"
            " baseline_mean, baseline_std, history, anomaly_detected, anomaly_detail, org_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, 'manual', NULL, ?, NULL, ?, 0, NULL,"
            f" {_ORG_OF_USER})",
            (sid, user_id, ask["ask_id"], name.strip(), ask.get("sql") or "", ask["level"],
             val, ask["created_at"], now(), ask.get("database_id"), ask.get("question"),
             mode, num, _dump(init_hist), user_id),
        )
        return _must(self.get_saved(sid))

    def get_saved(self, saved_id: str, user_id: str | None = None) -> dict | None:
        sql, args = "SELECT * FROM saved WHERE id = ?", [saved_id]
        if user_id:
            sql += " AND user_id = ?"
            args.append(user_id)
        return self._saved_json(self._one(sql, tuple(args)))

    def list_saved(self, user_id: str | None = None) -> list[dict]:
        if user_id:
            rows = self._all(
                "SELECT * FROM saved WHERE user_id = ? ORDER BY created_at DESC, rowid DESC", (user_id,)
            )
        else:
            rows = self._all("SELECT * FROM saved ORDER BY created_at DESC, rowid DESC")
        return [self._saved_json(r) for r in rows]

    def list_due_saved(self, user_id: str | None = None, as_of: str | None = None) -> list[dict]:
        cutoff = as_of or now()
        sql = "SELECT * FROM saved WHERE cadence != 'manual' AND next_run_at IS NOT NULL AND next_run_at <= ?"
        args: list = [cutoff]
        if user_id:
            sql += " AND user_id = ?"
            args.append(user_id)
        sql += " ORDER BY next_run_at ASC"
        return [self._saved_json(r) for r in self._all(sql, tuple(args))]

    def set_saved_schedule(self, saved_id: str, cadence: str, next_run_at: str | None) -> dict | None:
        self._run(
            "UPDATE saved SET cadence = ?, next_run_at = ? WHERE id = ?",
            (cadence, next_run_at, saved_id),
        )
        return self.get_saved(saved_id)

    def delete_saved(self, saved_id: str, user_id: str | None = None) -> bool:
        sql, args = "DELETE FROM saved WHERE id = ?", [saved_id]
        if user_id:
            sql += " AND user_id = ?"
            args.append(user_id)
        return self._run(sql, tuple(args)) > 0

    def update_saved_run(self, saved_id: str, ask: dict) -> dict | None:
        """Point a saved answer at a fresh run, update history, and flag anomalies."""
        from verdict.engine.monitor import (
            MAX_HISTORY_POINTS,
            compute_next_run,
            evaluate_anomaly,
            parse_numeric_text,
        )

        old = self.get_saved(saved_id)
        new_value = ask.get("answer_text")
        changed = old is not None and (old["last_value"] != new_value or old["level"] != ask["level"])
        history = list(old.get("history") or []) if old else []
        new_num = parse_numeric_text(new_value)
        anomaly, detail, mean, std = evaluate_anomaly(
            history, new_value, new_num,
            old["level"] if old else ask["level"], ask["level"], changed,
        )
        history.append({
            "at": ask["created_at"], "value": new_value, "numeric_value": new_num, "level": ask["level"]
        })
        history = history[-MAX_HISTORY_POINTS:]
        cadence = (old.get("cadence") or "manual") if old else "manual"
        next_run = compute_next_run(cadence) if cadence != "manual" else None
        self._run(
            "UPDATE saved SET ask_id = ?, sql = ?, level = ?, last_value = ?, last_run_at = ?,"
            " changed = ?, next_run_at = ?, baseline_mean = ?, baseline_std = ?,"
            " history = ?, anomaly_detected = ?, anomaly_detail = ? WHERE id = ?",
            (ask["ask_id"], ask.get("sql") or "", ask["level"], new_value, ask["created_at"],
             int(changed), next_run, mean, std, _dump(history), int(anomaly), detail, saved_id),
        )
        return self.get_saved(saved_id)

    # -- semantic contracts ----------------------------------------------------------
    #
    # ``contract`` is a validated SemanticContract (verdict/engine/contracts.py)
    # as JSON. Every read takes ``org_id``: contracts are one org's business
    # meaning, even on a preloaded database every org shares.

    def add_contract(self, user_id: str, database_id: str, definition: dict) -> dict:
        """Save ``definition`` as the next draft version of its metric in the user's org."""
        return self.add_contracts(user_id, database_id, [definition])[0]

    def add_contracts(self, user_id: str, database_id: str, definitions: list[dict]) -> list[dict]:
        """Save several drafts in one transaction: all of them, or none."""
        ids = []
        with self._tx() as con:
            org = con.execute("SELECT org_id FROM users WHERE id = ?", (user_id,)).fetchone()
            if org is None or org[0] is None:
                raise KeyError(user_id)
            for definition in definitions:
                cid = new_id("ct")
                row = con.execute(
                    "SELECT COALESCE(MAX(version), 0) FROM contracts"
                    " WHERE org_id = ? AND database_id = ? AND metric_id = ?",
                    (org[0], database_id, definition["metric_id"]),
                ).fetchone()
                con.execute(
                    "INSERT INTO contracts (id, org_id, database_id, metric_id, version, status, contract,"
                    " created_by, created_at) VALUES (?, ?, ?, ?, ?, 'draft', ?, ?, ?)",
                    (cid, org[0], database_id, definition["metric_id"], int(row[0]) + 1, _dump(definition),
                     user_id, now()),
                )
                ids.append(cid)
        return [c for cid in ids if (c := self.get_contract(cid, None)) is not None]

    def get_contract(self, contract_id: str, org_id: str | None) -> dict | None:
        """``org_id`` None (every org) only for internal callers: say so explicitly."""
        sql, args = "SELECT * FROM contracts WHERE id = ?", [contract_id]
        if org_id is not None:
            sql += " AND org_id = ?"
            args.append(org_id)
        return self._one(sql, tuple(args))

    def list_contracts(
        self, org_id: str, database_id: str, metric_id: str | None = None, status: str | None = None,
    ) -> list[dict]:
        sql = "SELECT * FROM contracts WHERE org_id = ? AND database_id = ?"
        args: list = [org_id, database_id]
        for col, val in (("metric_id", metric_id), ("status", status)):
            if val:
                sql += f" AND {col} = ?"
                args.append(val)
        return self._all(sql + " ORDER BY metric_id, version DESC", tuple(args))

    def approve_contract(self, contract_id: str, org_id: str, approver_id: str) -> dict | None:
        """Approve a draft; the version approved before it becomes ``superseded``.

        Returns None if there is no such contract in ``org_id``. Raises
        ValueError if it is not a draft, or is older than the version already
        approved (approving it would silently roll the metric back).
        """
        with self._tx() as con:
            row = con.execute(
                "SELECT database_id, metric_id, status, version FROM contracts WHERE id = ? AND org_id = ?",
                (contract_id, org_id),
            ).fetchone()
            if row is None:
                return None
            if row[2] != "draft":
                raise ValueError(f"only a draft can be approved; this one is {row[2]}")
            live = con.execute(
                "SELECT version FROM contracts WHERE org_id = ? AND database_id = ? AND metric_id = ?"
                " AND status = 'approved'",
                (org_id, row[0], row[1]),
            ).fetchone()
            if live is not None and live[0] > row[3]:
                raise ValueError(f"version {row[3]} is older than the approved version {live[0]}; "
                                 "save it again as a new draft to approve it")
            con.execute(
                "UPDATE contracts SET status = 'superseded'"
                " WHERE org_id = ? AND database_id = ? AND metric_id = ? AND status = 'approved'",
                (org_id, row[0], row[1]),
            )
            con.execute(
                "UPDATE contracts SET status = 'approved', approved_by = ?, approved_at = ? WHERE id = ?",
                (approver_id, now(), contract_id),
            )
        self._bump_knowledge(row[0])           # answers cached under the old definition are not served
        return self.get_contract(contract_id, org_id)

    def count_org_owners(self, org_id: str) -> int:
        row = self._one(
            "SELECT COUNT(*) AS n FROM users WHERE org_id = ? AND org_role = 'owner' AND active = 1"
            " AND service = 0", (org_id,)
        )
        return int(row["n"]) if row else 0

    def count_org_approvers(self, org_id: str) -> int:
        """Active people (not API keys) who may approve: owners and approvers."""
        marks = ",".join("?" * len(APPROVER_ROLES))
        row = self._one(
            f"SELECT COUNT(*) AS n FROM users WHERE org_id = ? AND org_role IN ({marks}) AND active = 1"
            " AND service = 0", (org_id, *APPROVER_ROLES),
        )
        return int(row["n"]) if row else 0

    def approved_contracts(self, org_id: str, database_id: str) -> list[dict]:
        """The approved version of each metric: what live queries may use."""
        return self.list_contracts(org_id, database_id, status="approved")

    # -- receipts ------------------------------------------------------------------
    #
    # The audit record of one decision (verdict/trust/receipts.py builds the
    # payload: versions, hashes, checks, decision). Immutable: database
    # triggers refuse deletes and any change except the one approval of a
    # pending receipt. ``payload_sha256`` lets anyone re-check the content.

    def add_receipt(
        self, user_id: str, decision: str, payload: dict, ask_id: str | None = None,
    ) -> dict:
        if decision not in DECISIONS:
            raise ValueError(f"decision must be one of {DECISIONS}")
        if "decision" in payload and payload["decision"] != decision:
            raise ValueError("the payload's decision does not match the receipt's")
        rid = new_id("rcpt")
        # allow_nan=False: NaN / Infinity are not JSON, and would make the hash depend on the reader
        body = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str, allow_nan=False)
        self._run(
            "INSERT INTO receipts (id, org_id, user_id, ask_id, decision, payload, payload_sha256,"
            f" approval_status, created_at) VALUES (?, {_ORG_OF_USER}, ?, ?, ?, ?, ?, ?, ?)",
            (rid, user_id, user_id, ask_id, decision, body, hashlib.sha256(body.encode()).hexdigest(),
             "pending" if decision == "REVIEW" else "not_required", now()),
        )
        return _must(self.get_receipt(rid, None))

    def resolve_receipt(
        self, receipt_id: str, org_id: str, approver_id: str, approve: bool, note: str | None = None,
    ) -> dict | None:
        """Record the human decision on a pending REVIEW receipt, once.

        Returns None if there is no such receipt in ``org_id``; raises
        ValueError if it is not pending.
        """
        with self._tx() as con:
            row = con.execute("SELECT approval_status FROM receipts WHERE id = ? AND org_id = ?",
                              (receipt_id, org_id)).fetchone()
            if row is None:
                return None
            if row[0] != "pending":
                raise ValueError(f"this receipt is {row[0]}, not pending")
            con.execute(
                "UPDATE receipts SET approval_status = ?, approved_by = ?, approved_at = ?, approval_note = ?"
                " WHERE id = ?",
                ("approved" if approve else "rejected", approver_id, now(), note, receipt_id),
            )
        return self.get_receipt(receipt_id, org_id)

    def get_receipt(self, receipt_id: str, org_id: str | None) -> dict | None:
        """``org_id`` None (every org) only for internal callers: say so explicitly."""
        sql, args = "SELECT * FROM receipts WHERE id = ?", [receipt_id]
        if org_id is not None:
            sql += " AND org_id = ?"
            args.append(org_id)
        return self._one(sql, tuple(args))

    def list_receipts(
        self, org_id: str, limit: int = 100, user_id: str | None = None, approval_status: str | None = None,
    ) -> list[dict]:
        sql, args = "SELECT * FROM receipts WHERE org_id = ?", [org_id]
        for col, val in (("user_id", user_id), ("approval_status", approval_status)):
            if val:
                sql += f" AND {col} = ?"
                args.append(val)
        return self._all(sql + " ORDER BY created_at DESC, id DESC LIMIT ?", (*args, int(limit)))

    # -- data policies -----------------------------------------------------------------
    #
    # One per org and database (verdict/trust/policy.py DataPolicy, as JSON).
    # None means the default policy: every table and column, the default row cap.

    def get_data_policy(self, org_id: str, database_id: str) -> dict | None:
        row = self._one("SELECT data_policy FROM data_policies WHERE org_id = ? AND database_id = ?",
                        (org_id, database_id))
        return row["data_policy"] if row else None

    def put_data_policy(self, user_id: str, database_id: str, policy: dict) -> None:
        """Save the policy for the user's org (validate it with DataPolicy first)."""
        self._run(
            "INSERT INTO data_policies (org_id, database_id, data_policy, updated_by, updated_at)"
            f" VALUES ({_ORG_OF_USER}, ?, ?, ?, ?) ON CONFLICT (org_id, database_id)"
            " DO UPDATE SET data_policy = excluded.data_policy, updated_by = excluded.updated_by,"
            " updated_at = excluded.updated_at",
            (user_id, database_id, _dump(policy), user_id, now()),
        )
        self._bump_knowledge(database_id)      # answers cached under the old policy are not served


    # -- org members ---------------------------------------------------------------------

    def list_members(self, org_id: str) -> list[dict]:
        """People in the org (API-key service accounts excluded)."""
        rows = self._all("SELECT * FROM users WHERE org_id = ? AND service = 0 ORDER BY created_at, rowid",
                         (org_id,))
        return [_public_user(r) for r in rows]

    def set_org_role(self, user_id: str, org_id: str, org_role: str) -> dict | None:
        """Change a member's role. Raises ValueError for an unknown role, or for
        taking the last owner's role away. None if no such member in ``org_id``."""
        if org_role not in ORG_ROLES:
            raise ValueError(f"unknown org role: {org_role}")
        with self._tx() as con:
            row = con.execute("SELECT org_role FROM users WHERE id = ? AND org_id = ? AND service = 0",
                              (user_id, org_id)).fetchone()
            if row is None:
                return None
            if row[0] == "owner" and org_role != "owner":
                owners = con.execute("SELECT COUNT(*) FROM users WHERE org_id = ? AND org_role = 'owner'"
                                     " AND active = 1 AND service = 0", (org_id,)).fetchone()[0]
                if owners <= 1:
                    raise ValueError("the org needs at least one owner")
            con.execute("UPDATE users SET org_role = ? WHERE id = ?", (org_role, user_id))
        return self.get_user(user_id)

    def deactivate_member(self, user_id: str, org_id: str) -> None:
        """Turn off a member of ``org_id``. Raises ValueError when it would leave the
        org without an active owner: checked and written in one transaction, so two
        owners turning each other off at once cannot both succeed."""
        with self._tx() as con:
            row = con.execute("SELECT org_role FROM users WHERE id = ? AND org_id = ? AND service = 0",
                              (user_id, org_id)).fetchone()
            if row is None:
                raise KeyError(user_id)
            if row[0] == "owner":
                owners = con.execute("SELECT COUNT(*) FROM users WHERE org_id = ? AND org_role = 'owner'"
                                     " AND active = 1 AND service = 0", (org_id,)).fetchone()[0]
                if owners <= 1:
                    raise ValueError("the org needs at least one active owner")
            con.execute("UPDATE users SET active = 0 WHERE id = ?", (user_id,))
            con.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))

    # -- API keys --------------------------------------------------------------------------
    #
    # A key acts as its own service account in the org (users.service = 1, no
    # password login), with the org role chosen when it was made. So every
    # org-scoped rule (RLS, receipts, ownership) applies to it unchanged. Only
    # the key's SHA-256 is stored; the key itself is shown once.

    def create_api_key(self, org_id: str, created_by: str, name: str, org_role: str, key_hash: str,
                       prefix: str) -> dict:
        if org_role not in ("analyst", "viewer"):
            raise ValueError("an API key's role must be analyst or viewer")
        kid, uid = new_id("key"), new_id("u")
        with self._tx() as con:
            con.execute(
                "INSERT INTO users (id, name, email, password_hash, role, active, balance, created_at,"
                " org_id, org_role, service) VALUES (?, ?, ?, ?, 'analyst', 1, 0, ?, ?, ?, 1)",
                (uid, f"API key: {name.strip()}", f"{kid}@api-key.invalid", "!", now(), org_id, org_role),
            )
            con.execute(
                "INSERT INTO api_keys (id, org_id, user_id, name, key_hash, prefix, created_by, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (kid, org_id, uid, name.strip(), key_hash, prefix, created_by, now()),
            )
        return _must(self._api_key_view(self._one("SELECT * FROM api_keys WHERE id = ?", (kid,))))

    @overload
    @staticmethod
    def _api_key_view(r: None) -> None: ...
    @overload
    @staticmethod
    def _api_key_view(r: dict) -> dict: ...
    @staticmethod
    def _api_key_view(r: dict | None) -> dict | None:
        if r is None:
            return None
        keys = ("id", "name", "prefix", "user_id", "created_by", "created_at", "revoked_at", "last_used_at")
        return {k: r.get(k) for k in keys}

    @system
    def api_key_user(self, key_hash: str) -> dict | None:
        """The service account behind a key, or None if unknown, revoked or turned off."""
        row = self._one(
            "SELECT u.*, k.id AS key_id FROM api_keys k JOIN users u ON u.id = k.user_id"
            " WHERE k.key_hash = ? AND k.revoked_at IS NULL AND u.active = 1", (key_hash,),
        )
        if row is None:
            return None
        self._run("UPDATE api_keys SET last_used_at = ? WHERE id = ?", (now(), row["key_id"]))
        return _public_user(row)

    def list_api_keys(self, org_id: str) -> list[dict]:
        rows = self._all("SELECT * FROM api_keys WHERE org_id = ? ORDER BY created_at DESC, id", (org_id,))
        return [self._api_key_view(r) for r in rows]

    def revoke_api_key(self, key_id: str, org_id: str) -> dict | None:
        with self._tx() as con:
            row = con.execute("SELECT user_id FROM api_keys WHERE id = ? AND org_id = ?", (key_id, org_id)).fetchone()
            if row is None:
                return None
            con.execute("UPDATE api_keys SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL", (now(), key_id))
            con.execute("UPDATE users SET active = 0 WHERE id = ?", (row[0],))
        return self._api_key_view(self._one("SELECT * FROM api_keys WHERE id = ?", (key_id,)))

    # -- evaluations ---------------------------------------------------------------------

    def add_evaluation(self, user_id: str, suite: str, summary: dict, cases: list) -> dict:
        eid = new_id("ev")
        self._run(
            "INSERT INTO evaluations (id, org_id, user_id, suite, summary, cases, created_at)"
            f" VALUES (?, {_ORG_OF_USER}, ?, ?, ?, ?, ?)",
            (eid, user_id, user_id, suite, _dump(summary), _dump(cases), now()),
        )
        return _must(self.get_evaluation(eid, None))

    def get_evaluation(self, evaluation_id: str, org_id: str | None) -> dict | None:
        sql, args = "SELECT * FROM evaluations WHERE id = ?", [evaluation_id]
        if org_id is not None:
            sql += " AND org_id = ?"
            args.append(org_id)
        return self._one(sql, tuple(args))

    def list_evaluations(self, org_id: str, limit: int = 50) -> list[dict]:
        return self._all(
            "SELECT id, org_id, user_id, suite, summary, created_at FROM evaluations WHERE org_id = ?"
            " ORDER BY created_at DESC, id DESC LIMIT ?", (org_id, int(limit)),
        )

    # -- tenant intelligence profiles (verdict/intelligence/profiles.py) ------------

    def create_profile(self, org_id: str, user_id: str, config: dict, config_sha256: str,
                       notes: str = "") -> dict:
        pid = new_id("prof")
        with self._tx() as con:
            row = con.execute("SELECT COALESCE(MAX(version), 0) AS v FROM tenant_profiles WHERE org_id = ?",
                              (org_id,)).fetchone()
            version = int(row[0]) + 1
            con.execute(
                "INSERT INTO tenant_profiles (id, org_id, version, status, config, config_sha256, notes,"
                " created_by, created_at) VALUES (?, ?, ?, 'draft', ?, ?, ?, ?, ?)",
                (pid, org_id, version, _dump(config), config_sha256, notes, user_id, now()),
            )
        return _must(self.get_profile(pid, org_id))

    def get_profile(self, profile_id: str, org_id: str) -> dict | None:
        return self._one("SELECT * FROM tenant_profiles WHERE id = ? AND org_id = ?", (profile_id, org_id))

    def list_profiles(self, org_id: str) -> list[dict]:
        return self._all("SELECT * FROM tenant_profiles WHERE org_id = ? ORDER BY version DESC", (org_id,))

    def active_profile(self, org_id: str) -> dict | None:
        return self._one("SELECT * FROM tenant_profiles WHERE org_id = ? AND status = 'active'", (org_id,))

    def record_profile_evaluation(self, profile_id: str, org_id: str, evaluation_id: str,
                                  evaluated_sha256: str, summary: dict) -> dict:
        self._run(
            "UPDATE tenant_profiles SET evaluation_id = ?, evaluated_config_sha256 = ?, evaluation_summary = ?"
            " WHERE id = ? AND org_id = ? AND status = 'draft'",
            (evaluation_id, evaluated_sha256, _dump(summary), profile_id, org_id),
        )
        return _must(self.get_profile(profile_id, org_id))

    def approve_profile(self, profile_id: str, org_id: str, user_id: str, evaluation_id: str) -> dict:
        """Approve the draft only if its evaluation is still the one the caller checked
        (a re-evaluation in between changes it, and the approval is refused)."""
        n = self._run(
            "UPDATE tenant_profiles SET status = 'approved', approved_by = ?, approved_at = ?"
            " WHERE id = ? AND org_id = ? AND status = 'draft' AND evaluation_id = ?",
            (user_id, now(), profile_id, org_id, evaluation_id),
        )
        if n != 1:
            raise ValueError("only a draft profile can be approved, and only with the evaluation that was checked")
        return _must(self.get_profile(profile_id, org_id))

    def activate_profile(self, profile_id: str, org_id: str, user_id: str) -> dict:
        """Make an approved profile the active one; the active one goes back to approved (rollback target)."""
        with self._tx() as con:
            row = con.execute("SELECT status FROM tenant_profiles WHERE id = ? AND org_id = ?",
                              (profile_id, org_id)).fetchone()
            if row is None or row[0] not in ("approved", "active"):
                raise ValueError("only an approved profile can be activated")
            con.execute("UPDATE tenant_profiles SET status = 'approved' WHERE org_id = ? AND status = 'active'"
                        " AND id <> ?", (org_id, profile_id))
            con.execute("UPDATE tenant_profiles SET status = 'active', activated_by = ?, activated_at = ?"
                        " WHERE id = ? AND org_id = ?", (user_id, now(), profile_id, org_id))
        return _must(self.get_profile(profile_id, org_id))

    # -- tenant database connections (verdict/connectors/registry.py) ---------------

    _CONNECTION_COLS = "id, org_id, name, engine, key_id, created_by, created_at, last_tested_at, last_test_ok"

    def add_connection(self, org_id: str, user_id: str, name: str, engine: str, secret: str, key_id: str) -> dict:
        cid = new_id("conn")
        self._run(
            "INSERT INTO connections (id, org_id, name, engine, secret, key_id, created_by, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (cid, org_id, name, engine, secret, key_id, user_id, now()),
        )
        return _must(self.get_connection(cid, org_id))

    def get_connection(self, connection_id: str, org_id: str | None) -> dict | None:
        """The connection without its secret. ``org_id`` None: any org (internal callers)."""
        sql, args = f"SELECT {self._CONNECTION_COLS} FROM connections WHERE id = ?", [connection_id]
        if org_id is not None:
            sql += " AND org_id = ?"
            args.append(org_id)
        return self._one(sql, tuple(args))

    def list_connections(self, org_id: str) -> list[dict]:
        return self._all(f"SELECT {self._CONNECTION_COLS} FROM connections WHERE org_id = ? ORDER BY name",
                         (org_id,))

    def all_connections(self) -> list[dict]:
        """Every org's connections, without secrets (for the database list; the caller filters by org)."""
        return self._all(f"SELECT {self._CONNECTION_COLS} FROM connections ORDER BY org_id, name")

    def connection_secret(self, connection_id: str, org_id: str) -> tuple[str, str] | None:
        """(encrypted settings, key id), for the connector only. Never sent to a client."""
        row = self._one("SELECT secret, key_id FROM connections WHERE id = ? AND org_id = ?",
                        (connection_id, org_id))
        return (row["secret"], row["key_id"]) if row else None

    def mark_connection_test(self, connection_id: str, org_id: str, ok: bool) -> None:
        self._run("UPDATE connections SET last_tested_at = ?, last_test_ok = ? WHERE id = ? AND org_id = ?",
                  (now(), 1 if ok else 0, connection_id, org_id))

    def delete_connection(self, connection_id: str, org_id: str) -> bool:
        return self._run("DELETE FROM connections WHERE id = ? AND org_id = ?", (connection_id, org_id)) > 0

    # -- audit events (verdict/api/audit_log.py) --------------------------------------

    def add_audit_event(self, org_id: str | None, actor: str | None, action: str, target: str | None,
                        detail: dict, request_id: str = "") -> None:
        self._run(
            "INSERT INTO audit_events (id, org_id, actor, action, target, detail, request_id, at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (new_id("aud"), org_id, actor, action, target, _dump(detail), request_id or None, now()),
        )

    def list_audit_events(self, org_id: str | None, limit: int = 100, action_prefix: str = "") -> list[dict]:
        """An org's events, newest first. ``org_id`` None: every org (platform view)."""
        sql, args = "SELECT * FROM audit_events WHERE 1 = 1", list[Any]()
        if org_id is not None:
            sql += " AND org_id = ?"
            args.append(org_id)
        if action_prefix:                       # a checked prefix like "connection." (letters and dots)
            if not re.fullmatch(r"[a-z.]{1,40}", action_prefix):
                raise ValueError("action prefix: letters and dots only")
            sql += " AND action LIKE ?"
            args.append(action_prefix + "%")
        sql += " ORDER BY at DESC, id DESC LIMIT ?"
        args.append(int(limit))
        # ``detail`` is JSON here, but not in ask_events (plain text): decoded per table, not globally.
        return [{**r, "detail": json.loads(r["detail"]) if r.get("detail") else {}}
                for r in self._all(sql, tuple(args))]

    def purge_audit_events(self, before: str) -> int:
        """Delete events older than ``before`` (ISO time): the retention policy.
        A trigger refuses every other delete: the cutoff is set in
        ``audit_retention.purge_before`` for this transaction only (migration
        0003). Raises AuditRetentionRefused when ``before`` is newer than
        ``audit_retention.min_days`` (default 30) ago."""
        with self._write() as con:
            row = con.execute("SELECT min_days FROM audit_retention WHERE id = 1").fetchone()
            floor = int(row[0]) if row is not None else 30
            if datetime.fromisoformat(before) > datetime.now(UTC) - timedelta(days=floor):
                raise AuditRetentionRefused(f"audit events are kept at least {floor} days "
                                            "(audit_retention.min_days)")
            con.execute("UPDATE audit_retention SET purge_before = ? WHERE id = 1", (before,))
            try:
                return con.execute("DELETE FROM audit_events WHERE at < ?", (before,)).rowcount
            finally:
                con.execute("UPDATE audit_retention SET purge_before = NULL WHERE id = 1")

    def pending_migrations(self) -> list[str]:
        """Migration versions this database has not applied (readiness check)."""
        from verdict.store.migrate import SQLITE_MIGRATIONS

        done = {r["version"] for r in self._all("SELECT version FROM schema_migrations")}
        return [v for v, _, _ in SQLITE_MIGRATIONS if v not in done]

_CONNINFO_KEY = re.compile(r"(?:^|\s)(?:host|hostaddr|dbname|user|port|service)\s*=")


def is_postgres_url(url: str) -> bool:
    """A PostgreSQL URL (postgresql://...) or a libpq key=value string (host=... dbname=...)."""
    return url.startswith(("postgresql://", "postgres://")) or bool(_CONNINFO_KEY.search(url))


def open_store(url: str | None = None) -> Store:
    """The app database named by ``url`` (default: $VERDICT_APP_DB_URL, else SQLite data/app.db).

    ``postgresql://...`` opens the PostgreSQL backend; a path or
    ``sqlite:///path`` opens SQLite. VERDICT_APP_DB_MIGRATE=off skips creating
    the PostgreSQL schema (the app then runs as a role that cannot alter it;
    see PostgresStore).
    """
    url = (url if url is not None else os.environ.get("VERDICT_APP_DB_URL", "")).strip()
    if is_postgres_url(url):
        from verdict.store.postgres import PostgresStore

        migrate = os.environ.get("VERDICT_APP_DB_MIGRATE", "on").strip().lower() not in ("0", "off", "false", "no")
        return PostgresStore(
            url, migrate=migrate,
            pool_min=int(os.environ.get("VERDICT_APP_DB_POOL_MIN", "1")),
            pool_max=int(os.environ.get("VERDICT_APP_DB_POOL_MAX", "10")),
            pool_timeout=float(os.environ.get("VERDICT_APP_DB_POOL_TIMEOUT", "10")),
        )
    return Store(url.removeprefix("sqlite:///") or None)
