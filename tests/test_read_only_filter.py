"""The fail-closed filter for engines without SQLite's authorizer (Postgres, DuckDB).

SQLite keeps its fail-open first pass (looks_dangerous), because mode=ro and the
authorizer stand behind it. Postgres and DuckDB have no such layer, so for them a
query that cannot be parsed is refused, and so is anything but one plain query.
"""

import sys
import types

import pytest
from verdict.api.state import Database
from verdict.connectors.duckdb import DuckDBConnector
from verdict.connectors.postgres import PostgresConnector
from verdict.verifier.safety import looks_dangerous, read_only_problem

ALLOWED = [
    "SELECT 1",
    "SELECT 1;",
    "SELECT name FROM t WHERE city = 'Pune' ORDER BY name LIMIT 5",
    "WITH a AS (SELECT 1 AS x) SELECT x FROM a",
    "SELECT 1 UNION SELECT 2",
    "SELECT REPLACE(name, 'a', 'b') FROM t WHERE note = 'drop table'",
    "SELECT COUNT(*) FROM (SELECT DISTINCT city FROM t) AS s",
]

REFUSED = [
    "",
    "garbage ((",
    # the traced Postgres path: unparseable, so the old filter let it through
    "COMMIT; DROP TABLE t; DO $$BEGIN END$$",
    "SELECT 1; DROP TABLE t WHERE ))",
    "SELECT 1; SELECT 2",
    "DROP TABLE t",
    "DELETE FROM t",
    "UPDATE t SET a = 1",
    "INSERT INTO t VALUES (1)",
    "CREATE TABLE x (a INT)",
    "WITH d AS (DELETE FROM t RETURNING *) SELECT * FROM d",
    "ATTACH 'x.db' AS y",
    "PRAGMA table_info(t)",
    "SET search_path = x",
    "COPY t TO '/tmp/out.csv'",
    "BEGIN",
    "SAVEPOINT a",
    "SELECT * INTO t2 FROM t",
    "SELECT pg_sleep(30)",
    "SELECT pg_read_file('/etc/passwd')",
    "SELECT set_config('statement_timeout', '0', false)",
    "SELECT lo_export(1, '/tmp/x')",
    "SELECT query_to_xml('DELETE FROM t', true, true, '')",
    "SELECT * FROM read_csv_auto('/etc/passwd')",
    "SELECT load_extension('x')",
]


@pytest.mark.parametrize("sql", ALLOWED)
def test_plain_queries_pass(sql):
    assert read_only_problem(sql) is None


@pytest.mark.parametrize("sql", REFUSED)
def test_everything_else_is_refused(sql):
    assert read_only_problem(sql) is not None


def test_sqlite_first_pass_still_fails_open_on_parse_errors():
    # Intended for SQLite only: the authorizer and mode=ro are the real controls,
    # and a typo should report a syntax error, not "blocked".
    assert looks_dangerous("SELEC name FROM t") is False
    assert read_only_problem("SELEC name FROM t") is not None


# -- Postgres connector ---------------------------------------------------------

class _Cursor:
    def __init__(self, log):
        self.log = log
        self.description = [("val",)]

    def execute(self, sql, params=None):
        self.log.append(sql)

    def fetchmany(self, n):
        # one value for the test query; no rows for the catalog queries
        return [(7,)] if "7" in self.log[-1] else []

    def fetchone(self):
        return None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


class _Con:
    def __init__(self, log):
        self.log = log

    def cursor(self):
        return _Cursor(self.log)

    def rollback(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


@pytest.fixture
def pg(monkeypatch):
    log: list[str] = []
    monkeypatch.setitem(sys.modules, "psycopg", types.SimpleNamespace(connect=lambda *a, **k: _Con(log)))
    return PostgresConnector("postgresql://ro:pw@localhost/x"), log


@pytest.mark.parametrize("sql", REFUSED)
def test_postgres_refuses_before_connecting(pg, sql):
    conn, log = pg
    r = conn.execute(sql)
    assert r.status == "blocked"
    assert log == []  # nothing reached the server


def test_postgres_runs_a_plain_query_read_only(pg):
    conn, log = pg
    r = conn.execute("SELECT 7 AS val")
    assert r.status == "ok" and r.rows == ((7,),)
    assert log[0] == "SET TRANSACTION READ ONLY"
    assert log[1].startswith("SET LOCAL statement_timeout")
    assert len(log) == 3


def test_postgres_profile_queries_pass_the_filter(pg):
    conn, log = pg
    conn.profile()
    # the five catalog queries (columns, row counts, foreign keys, unique keys, base tables)
    # all reached the server, each after the two SETs
    assert sum(1 for s in log if s.startswith("SET TRANSACTION")) == 5


def test_duckdb_refuses_before_running():
    for sql in ("COMMIT; DROP TABLE t", "SELECT * FROM read_csv_auto('/etc/passwd')", "COPY t TO 'x'"):
        assert DuckDBConnector("x.duckdb").execute(sql).status == "blocked"


# -- who sees a Postgres database -----------------------------------------------

def test_postgres_database_is_for_the_provider_only():
    pg_db = Database("pg", "Warehouse", None, "preloaded", engine="postgres", dsn="postgresql://x")
    sqlite_db = Database("tiny", "Tiny", None, "preloaded")
    analyst = {"id": "a", "role": "analyst"}
    admin = {"id": "z", "role": "admin"}
    assert not pg_db.visible_to(analyst)
    assert pg_db.visible_to(admin) and pg_db.visible_to(None)
    assert sqlite_db.visible_to(analyst)
