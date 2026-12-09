"""PostgreSQL test databases: a fresh one per test, owned by an ordinary role.

The role is not a superuser and has no BYPASSRLS, so row-level security
applies to it exactly as it would to the app in production. Tests that use
these fixtures are skipped when no PostgreSQL server is reachable.

VERDICT_TEST_APP_DB=postgres runs every test that uses the ``env`` fixture
(tests/test_api.py) on a PostgreSQL app store instead of SQLite.

VERDICT_TEST_PG_ADMIN_DSN: a superuser connection used only to create and
drop the role and the databases (default: the local server's ``postgres`` db).
"""

from __future__ import annotations

import os
import uuid

import pytest

try:
    import psycopg
except ImportError:  # the "postgres" extra is not installed
    psycopg = None

ADMIN_DSN = os.environ.get("VERDICT_TEST_PG_ADMIN_DSN", "dbname=postgres")
APP_ROLE = "verdict_test_app"


def _admin():
    if psycopg is None:
        pytest.skip("psycopg is not installed")
    try:
        return psycopg.connect(ADMIN_DSN, autocommit=True, connect_timeout=3)
    except psycopg.OperationalError as e:
        pytest.skip(f"no PostgreSQL server for tests ({e.__class__.__name__})")


@pytest.fixture
def pg_dsn():
    """DSN of a new, empty database owned by the ordinary test role."""
    name = f"verdict_test_{uuid.uuid4().hex[:10]}"
    with _admin() as admin:
        if admin.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (APP_ROLE,)).fetchone() is None:
            admin.execute(f'CREATE ROLE "{APP_ROLE}" LOGIN NOSUPERUSER NOBYPASSRLS')
        admin.execute(f'CREATE DATABASE "{name}" OWNER "{APP_ROLE}"')
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    # Same server as the admin DSN (a local socket, or host/port in CI), as the ordinary role.
    where = {k: v for k, v in conninfo_to_dict(ADMIN_DSN).items() if k in ("host", "port")}
    try:
        yield make_conninfo("", dbname=name, user=APP_ROLE, **where)
    finally:
        with _admin() as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture
def pg_store(pg_dsn):
    from verdict.store.postgres import PostgresStore

    store = PostgresStore(pg_dsn, pool_min=0, pool_max=4)
    try:
        yield store
    finally:
        store.close()   # before the database is dropped
