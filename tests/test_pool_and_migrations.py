"""Pooled PostgreSQL connections under row-level security, and versioned migrations."""

from __future__ import annotations

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

psycopg = pytest.importorskip("psycopg")
psycopg_pool = pytest.importorskip("psycopg_pool")

# Imported after the skip: these need psycopg.
from psycopg.conninfo import conninfo_to_dict, make_conninfo  # noqa: E402
from verdict.store import migrate  # noqa: E402
from verdict.store.db import Store  # noqa: E402
from verdict.store.postgres import PostgresStore, SchemaOutOfDateError  # noqa: E402
from verdict.store.scope import SYSTEM, Scope, use_scope  # noqa: E402

from tests.pg_fixtures import ADMIN_DSN  # noqa: E402

RUNTIME_ROLE = "verdict_test_runtime"


def _settings(store: PostgresStore) -> tuple[str, str]:
    """What a connection lent by the pool carries before any scope is set."""
    with store.pool.connection() as raw:
        row = raw.execute("SELECT current_setting('app.current_org_id', true) AS org,"
                          " current_setting('app.platform_access', true) AS platform").fetchone()
        raw.rollback()
    return (row["org"] or "", row["platform"] or "")


def _two_orgs(store: PostgresStore) -> tuple[dict, dict]:
    with use_scope(SYSTEM):
        return store.create_user("Ana", "ana@x", "h"), store.create_user("Bo", "bo@x", "h")


# -- the pool -------------------------------------------------------------------------

def test_the_scope_never_outlives_its_transaction_on_a_pooled_connection(pg_dsn):
    store = PostgresStore(pg_dsn, pool_min=1, pool_max=1)     # one connection: every call reuses it
    try:
        a, _ = _two_orgs(store)
        with use_scope(Scope(org_id=a["org_id"])):
            assert store.get_user(a["id"]) is not None
        with use_scope(Scope(platform=True)):
            store.admin_user_rows()
        assert _settings(store) == ("", "")
        # No scope on the reused connection: no tenant rows, even right after a platform call.
        assert store.get_user(a["id"]) is None
    finally:
        store.close()


def test_a_session_level_setting_is_reset_before_the_connection_is_lent_again(pg_dsn):
    """Defence in depth: even a buggy session-level SET (not transaction-local) is cleared."""
    store = PostgresStore(pg_dsn, pool_min=1, pool_max=1)
    try:
        a, _ = _two_orgs(store)
        with store.pool.connection() as raw:
            raw.execute("SELECT set_config('app.current_org_id', %s, false),"
                        " set_config('app.platform_access', 'on', false)", (a["org_id"],))
            raw.commit()
        assert _settings(store) == ("", "")
        assert store.get_user(a["id"]) is None
    finally:
        store.close()


def test_concurrent_requests_from_two_orgs_only_ever_see_their_own_rows(pg_dsn):
    store = PostgresStore(pg_dsn, pool_min=0, pool_max=2, pool_timeout=10)  # 8 threads share 2 connections
    try:
        a, b = _two_orgs(store)
        with use_scope(Scope(org_id=a["org_id"])):
            store.add_receipt(a["id"], "ALLOW", {})
        with use_scope(Scope(org_id=b["org_id"])):
            store.add_receipt(b["id"], "BLOCK", {})
        leaks: list[str] = []
        barrier = threading.Barrier(8)

        def worker(i: int) -> None:
            me, other = (a, b) if i % 2 == 0 else (b, a)
            barrier.wait()
            for _ in range(25):
                with use_scope(Scope(org_id=me["org_id"])):
                    mine = store.list_receipts(me["org_id"])
                    theirs = store.list_receipts(other["org_id"])
                    if [r["org_id"] for r in mine] != [me["org_id"]] or theirs or store.get_user(other["id"]):
                        leaks.append(f"thread {i}")

        with ThreadPoolExecutor(8) as pool:
            list(pool.map(worker, range(8)))
        assert leaks == []
        assert store.pool_stats()["pool_max"] == 2
    finally:
        store.close()


def test_a_full_pool_times_out_instead_of_hanging(pg_dsn):
    store = PostgresStore(pg_dsn, pool_min=0, pool_max=1, pool_timeout=0.3)
    try:
        held = threading.Event()
        done = threading.Event()

        def hold() -> None:
            with store.pool.connection():
                held.set()
                done.wait(5)

        t = threading.Thread(target=hold)
        t.start()
        held.wait(5)
        with pytest.raises(psycopg_pool.PoolTimeout), use_scope(SYSTEM):
            store.admin_user_rows()
        done.set()
        t.join()
        with use_scope(SYSTEM):
            assert store.admin_user_rows() == []          # the connection came back and works
    finally:
        store.close()


def test_close_is_idempotent_and_a_closed_store_refuses_work(pg_dsn):
    store = PostgresStore(pg_dsn, pool_min=0, pool_max=1)
    store.close()
    store.close()
    with pytest.raises(psycopg_pool.PoolClosed), use_scope(SYSTEM):
        store.admin_user_rows()


def test_pool_settings_are_validated(pg_dsn):
    with pytest.raises(ValueError):
        PostgresStore(pg_dsn, pool_min=3, pool_max=2)


# -- migrations: PostgreSQL ---------------------------------------------------------

def test_migrations_apply_once_and_are_recorded(pg_dsn):
    every = [m.version for m in migrate.postgres_migrations()]
    assert every[:2] == ["0001", "0002"]
    assert migrate.pending_postgres(pg_dsn) == every
    assert migrate.migrate_postgres(pg_dsn) == every
    assert migrate.migrate_postgres(pg_dsn) == []
    assert migrate.pending_postgres(pg_dsn) == []
    with psycopg.connect(pg_dsn) as raw:
        rows = raw.execute("SELECT version, name, checksum FROM schema_migrations ORDER BY version").fetchall()
    assert rows == [(m.version, m.name, m.checksum) for m in migrate.postgres_migrations()]


def test_two_migrators_at_once_apply_each_migration_once(pg_dsn):
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: migrate.migrate_postgres(pg_dsn), range(2)))
    assert sorted(results) == [[], [m.version for m in migrate.postgres_migrations()]]


def test_an_applied_migration_that_changed_is_refused(pg_dsn):
    migrate.migrate_postgres(pg_dsn)
    with psycopg.connect(pg_dsn) as raw:
        raw.execute("UPDATE schema_migrations SET checksum = 'old' WHERE version = '0001'")
    with pytest.raises(migrate.MigrationError, match="changed after it was applied"):
        migrate.migrate_postgres(pg_dsn)


def test_the_api_refuses_to_start_on_a_schema_with_pending_migrations(pg_dsn):
    with pytest.raises(SchemaOutOfDateError, match="verdict-migrate"):
        PostgresStore(pg_dsn, migrate=False)


def test_migrate_as_owner_then_run_as_a_dml_only_role(pg_dsn):
    with psycopg.connect(ADMIN_DSN, autocommit=True) as admin:
        if admin.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (RUNTIME_ROLE,)).fetchone() is None:
            admin.execute(f"CREATE ROLE {RUNTIME_ROLE} LOGIN NOSUPERUSER NOBYPASSRLS")
    assert migrate.main(["--url", _url(pg_dsn), "--grant-runtime", RUNTIME_ROLE]) == 0
    runtime = make_conninfo(pg_dsn, user=RUNTIME_ROLE)
    store = None
    try:
        store = PostgresStore(runtime, migrate=False, pool_min=0, pool_max=2)
        with use_scope(SYSTEM):
            assert store.create_user("Ana", "ana@x", "h")["org_id"]
        with psycopg.connect(runtime) as raw:
            assert raw.execute("SELECT count(*) FROM schema_migrations").fetchone()[0] == len(
                migrate.postgres_migrations())
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                raw.execute("INSERT INTO schema_migrations VALUES ('9999', 'x', 'x', 'x')")
        with psycopg.connect(runtime) as raw, pytest.raises(psycopg.errors.InsufficientPrivilege):
            raw.execute("DELETE FROM receipts")
    finally:
        if store is not None:
            store.close()
        with psycopg.connect(make_conninfo(ADMIN_DSN, dbname=conninfo_to_dict(pg_dsn)["dbname"]),
                             autocommit=True) as admin:
            admin.execute(f"DROP OWNED BY {RUNTIME_ROLE}")


def _url(dsn: str) -> str:
    """The test DSN as a postgresql:// URL (the CLI's form)."""
    info = conninfo_to_dict(dsn)
    host = info.get("host", "")
    hostpart = f"{host}:{info['port']}" if host and info.get("port") else host
    q = "" if host else "?host=/tmp"
    return f"postgresql://{info['user']}@{hostpart}/{info['dbname']}{q}"


def test_cli_status_reports_pending_then_up_to_date(pg_dsn, capsys):
    url = _url(pg_dsn)
    assert migrate.main(["--url", url, "--status"]) == 3
    assert migrate.main(["--url", url]) == 0
    assert migrate.main(["--url", url, "--status"]) == 0
    assert "up to date" in capsys.readouterr().out


def test_cli_messages_never_show_credentials():
    assert "s3cret" not in migrate._where("postgresql://app:s3cret@db.internal:5432/verdict")


# -- migrations: SQLite ---------------------------------------------------------------

def test_sqlite_migrations_run_once(tmp_path):
    p = tmp_path / "app.db"
    Store(p)
    Store(p)
    with sqlite3.connect(p) as con:
        assert con.execute("SELECT version, name FROM schema_migrations ORDER BY version").fetchall() == [
            (v, n) for v, n, _ in migrate.SQLITE_MIGRATIONS]
    assert migrate.main(["--url", f"sqlite:///{p}", "--status"]) == 0


def test_sqlite_and_postgresql_have_the_same_migration_versions():
    assert [v for v, _, _ in migrate.SQLITE_MIGRATIONS] == [m.version for m in migrate.postgres_migrations()]


def test_libpq_key_value_strings_are_postgres_and_never_echoed():
    from verdict.store.db import is_postgres_url
    dsn = "host=db.internal dbname=verdict user=app password=s3cret"
    assert is_postgres_url(dsn) and is_postgres_url("postgresql://x/y") and not is_postgres_url("data/app.db")
    assert "s3cret" not in migrate._where(dsn) and "db.internal/verdict" in migrate._where(dsn)


def test_a_store_that_fails_to_start_closes_its_pool(pg_dsn, monkeypatch):
    closed = []
    monkeypatch.setattr(PostgresStore, "cleanup_expired_sessions", lambda self: 1 / 0)
    monkeypatch.setattr(PostgresStore, "close", lambda self: closed.append(True))
    with pytest.raises(ZeroDivisionError):
        PostgresStore(pg_dsn, pool_min=0, pool_max=1)
    assert closed == [True]
