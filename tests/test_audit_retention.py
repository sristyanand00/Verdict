"""Audit events are deleted only by the retention purge: SQLite triggers, and on
PostgreSQL a SECURITY DEFINER purge the app's own role cannot bypass (migration 0003)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from verdict.api.audit_log import audit
from verdict.api.readiness import purge_audit_events
from verdict.store.db import AuditRetentionRefused, Store
from verdict.store.scope import SYSTEM, use_scope

OLD = "2020-01-01T00:00:00+00:00"


def _old_event(con, event_id: str = "old", org: str = "org_x", mark: str = "?") -> None:
    con.execute("INSERT INTO audit_events (id, org_id, action, detail, at)"
                f" VALUES ({mark}, {mark}, 'test.old', '{{}}', {mark})", (event_id, org, OLD))


# -- SQLite -----------------------------------------------------------------------------------

def test_sqlite_audit_events_cannot_be_deleted_outside_the_purge(tmp_path):
    store = Store(tmp_path / "a.db")
    audit(store, None, "test.new", None, {}, org_id="org_x")
    with sqlite3.connect(tmp_path / "a.db") as con:
        _old_event(con)
    for sql in ("DELETE FROM audit_events", "DELETE FROM audit_events WHERE id = 'old'"):
        with sqlite3.connect(tmp_path / "a.db") as con, pytest.raises(sqlite3.IntegrityError, match="retention purge"):
            con.execute(sql)
    assert len(store.list_audit_events("org_x")) == 2


def test_sqlite_purge_deletes_only_what_is_older_than_its_cutoff(tmp_path):
    store = Store(tmp_path / "a.db")
    audit(store, None, "test.new", None, {}, org_id="org_x")
    with sqlite3.connect(tmp_path / "a.db") as con:
        _old_event(con)
    assert purge_audit_events(store, days=30) == 1
    assert [e["action"] for e in store.list_audit_events("org_x")] == ["test.new"]
    with sqlite3.connect(tmp_path / "a.db") as con:
        # the window is closed again
        assert con.execute("SELECT purge_before FROM audit_retention").fetchone()[0] is None
        # an open window for an old cutoff does not let newer events go
        con.execute("UPDATE audit_retention SET purge_before = ?", (OLD,))
        with pytest.raises(sqlite3.IntegrityError):
            con.execute("DELETE FROM audit_events")


def test_sqlite_purge_keeps_the_minimum_retention(tmp_path):
    store = Store(tmp_path / "a.db")
    with sqlite3.connect(tmp_path / "a.db") as con:
        con.execute("INSERT INTO audit_events (id, org_id, action, detail, at) VALUES"
                    " ('recent', 'org_x', 'test.recent', '{}', ?)",
                    ((datetime.now(UTC) - timedelta(days=10)).isoformat(timespec="seconds"),))
    with pytest.raises(AuditRetentionRefused, match="at least 30 days"):
        store.purge_audit_events((datetime.now(UTC) - timedelta(days=7)).isoformat(timespec="seconds"))
    assert purge_audit_events(store, days=7) == 0                      # logged, not fatal
    assert len(store.list_audit_events("org_x")) == 1
    with sqlite3.connect(tmp_path / "a.db") as con:
        con.execute("UPDATE audit_retention SET min_days = 5")
    assert purge_audit_events(store, days=7) == 1


def test_an_existing_sqlite_store_gets_the_delete_guard(tmp_path):
    from verdict.store import migrate

    p = tmp_path / "app.db"
    with sqlite3.connect(p) as con:          # a store made before migration 0003
        con.execute(migrate._TABLE_DDL)
        for version, name, step in migrate.SQLITE_MIGRATIONS[:2]:
            step(con)
            con.execute("INSERT INTO schema_migrations VALUES (?, ?, 'x', 'x')", (version, name))
        _old_event(con)
    Store(p)
    with sqlite3.connect(p) as con, pytest.raises(sqlite3.IntegrityError):
        con.execute("DELETE FROM audit_events")


# -- PostgreSQL --------------------------------------------------------------------------------

RUNTIME_ROLE = "verdict_test_audit_runtime"


@pytest.fixture
def runtime_dsn(pg_dsn, pg_store):
    """``pg_dsn`` migrated by its owner, plus a DML-only runtime role (grant_runtime_role)."""
    psycopg = pytest.importorskip("psycopg")
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    from verdict.store.postgres import grant_runtime_role

    from tests.pg_fixtures import ADMIN_DSN

    with psycopg.connect(ADMIN_DSN, autocommit=True) as admin:
        if admin.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (RUNTIME_ROLE,)).fetchone() is None:
            admin.execute(f"CREATE ROLE {RUNTIME_ROLE} LOGIN NOSUPERUSER NOBYPASSRLS")
    grant_runtime_role(pg_dsn, RUNTIME_ROLE)
    try:
        yield make_conninfo(pg_dsn, user=RUNTIME_ROLE)
    finally:
        with psycopg.connect(make_conninfo(ADMIN_DSN, dbname=conninfo_to_dict(pg_dsn)["dbname"]),
                             autocommit=True) as admin:
            admin.execute(f"DROP OWNED BY {RUNTIME_ROLE}")


def _platform(con) -> None:
    con.execute("SELECT set_config('app.platform_access', 'on', true)")


def test_postgres_runtime_role_cannot_open_the_delete_guard_itself(pg_dsn, runtime_dsn):
    psycopg = pytest.importorskip("psycopg")
    with psycopg.connect(pg_dsn) as owner:                          # rows to delete, written as the owner
        _platform(owner)
        _old_event(owner, "old_a", "org_a", "%s")
    with psycopg.connect(pg_dsn, autocommit=True) as owner:         # as if granted before 0003
        owner.execute(f"GRANT DELETE ON audit_events TO {RUNTIME_ROLE}")
    with psycopg.connect(runtime_dsn) as raw, pytest.raises(psycopg.errors.RaiseException, match="audit_purge"):
        _platform(raw)
        raw.execute("SELECT set_config('app.audit_purge', 'on', true)")     # the old way in
        raw.execute("DELETE FROM audit_events")


def test_postgres_runtime_role_purges_through_the_function_within_the_floor(pg_dsn, runtime_dsn):
    psycopg = pytest.importorskip("psycopg")
    from verdict.store.postgres import PostgresStore

    with psycopg.connect(pg_dsn) as owner:
        _platform(owner)
        _old_event(owner, "old_a", "org_a", "%s")
        owner.execute("INSERT INTO audit_events (id, org_id, action, detail, at) VALUES"
                      " ('recent', 'org_a', 'test.recent', '{}', %s)",
                      ((datetime.now(UTC) - timedelta(days=10)).isoformat(timespec="seconds"),))
    store = PostgresStore(runtime_dsn, migrate=False, pool_min=0, pool_max=2)
    try:
        with use_scope(SYSTEM):
            # 7 days is under the default floor of 30: refused, nothing deleted
            with pytest.raises(AuditRetentionRefused, match="at least 30 days"):
                store.purge_audit_events((datetime.now(UTC) - timedelta(days=7)).isoformat(timespec="seconds"))
            assert purge_audit_events(store, days=7) == 0                      # logged, not fatal
            assert len(store.list_audit_events(None)) == 2
            assert purge_audit_events(store, days=30) == 1
            assert [e["action"] for e in store.list_audit_events(None)] == ["test.recent"]
    finally:
        store.close()


def test_postgres_only_the_owner_changes_the_retention_floor(pg_dsn, runtime_dsn):
    psycopg = pytest.importorskip("psycopg")
    with psycopg.connect(pg_dsn, autocommit=True) as owner:         # even with UPDATE granted, the trigger refuses
        owner.execute(f"GRANT UPDATE, DELETE ON audit_retention TO {RUNTIME_ROLE}")
    with psycopg.connect(runtime_dsn) as raw, pytest.raises(psycopg.errors.RaiseException, match="owner"):
        raw.execute("UPDATE audit_retention SET min_days = 0")
    with psycopg.connect(runtime_dsn) as raw, pytest.raises(psycopg.errors.RaiseException, match="owner"):
        raw.execute("DELETE FROM audit_retention")
    with psycopg.connect(pg_dsn) as owner:
        owner.execute("UPDATE audit_retention SET min_days = 5")
    with psycopg.connect(runtime_dsn) as raw:                       # now 7 days is allowed
        _platform(raw)
        assert raw.execute("SELECT audit_purge(%s)",
                           ((datetime.now(UTC) - timedelta(days=7)).isoformat(timespec="seconds"),)
                           ).fetchone()[0] == 0


def test_postgres_a_runtime_role_granted_before_0003_can_still_purge(pg_dsn, monkeypatch):
    psycopg = pytest.importorskip("psycopg")
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    from verdict.store import migrate

    from tests.pg_fixtures import ADMIN_DSN

    every = migrate.postgres_migrations()
    monkeypatch.setattr(migrate, "postgres_migrations", lambda: [m for m in every if m.version < "0003"])
    migrate.migrate_postgres(pg_dsn)
    with psycopg.connect(ADMIN_DSN, autocommit=True) as admin:
        if admin.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (RUNTIME_ROLE,)).fetchone() is None:
            admin.execute(f"CREATE ROLE {RUNTIME_ROLE} LOGIN NOSUPERUSER NOBYPASSRLS")
    with psycopg.connect(pg_dsn) as owner:          # the grants of the old grant_runtime_role
        owner.execute(f"GRANT USAGE ON SCHEMA public TO {RUNTIME_ROLE}")
        owner.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {RUNTIME_ROLE}")
    try:
        monkeypatch.setattr(migrate, "postgres_migrations", lambda: [m for m in every if m.version <= "0003"])
        assert migrate.migrate_postgres(pg_dsn) == ["0003"]
        with psycopg.connect(make_conninfo(pg_dsn, user=RUNTIME_ROLE)) as raw:
            _platform(raw)
            assert raw.execute("SELECT audit_purge(%s)", (OLD,)).fetchone()[0] == 0
    finally:
        with psycopg.connect(make_conninfo(ADMIN_DSN, dbname=conninfo_to_dict(pg_dsn)["dbname"]),
                             autocommit=True) as admin:
            admin.execute(f"DROP OWNED BY {RUNTIME_ROLE}")
