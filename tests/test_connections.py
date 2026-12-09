"""Tenant connections: encrypted settings, warehouse adapters (against driver fakes), and the
full trust flow on a real PostgreSQL customer database."""

from __future__ import annotations

import json
import sys
import types

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from verdict.connectors.registry import ConnectionSettingsError, validate_settings
from verdict.connectors.warehouse import (
    BigQueryConnector,
    BigQuerySettings,
    DatabricksConnector,
    DatabricksSettings,
    SnowflakeConnector,
    SnowflakeSettings,
)
from verdict.secretbox import SecretBox, SecretBoxError, key_id
from verdict.store.db import Store
from verdict.verifier.execute import MAX_ROWS

from tests.test_api import block, login_as, make_env, signup

# -- the secret box ------------------------------------------------------------------

def test_settings_round_trip_and_rotate_to_a_new_key():
    old, new = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    token, kid = SecretBox(old).encrypt({"password": "s3cret"})
    assert "s3cret" not in token and kid == key_id(old)
    rotated = SecretBox(new, [old])
    assert rotated.decrypt(token) == {"password": "s3cret"}
    token2, kid2 = rotated.rotate(token)
    assert kid2 == key_id(new) and SecretBox(new).decrypt(token2) == {"password": "s3cret"}
    with pytest.raises(SecretBoxError):
        SecretBox(new).decrypt(token)            # the old key is needed for the old token
    with pytest.raises(SecretBoxError):
        SecretBox("not-a-key")


# -- settings validation -------------------------------------------------------------

@pytest.mark.parametrize("engine, settings, why", [
    ("oracle", {}, "unsupported engine"),
    ("postgres", {"dsn": "postgresql://u:p@db.example.com/x"}, "TLS"),
    ("postgres", {"dsn": "postgresql://u:p@db/x", "extra": 1}, "extra"),
    ("snowflake", {"account": "acme", "user": "u", "warehouse": "w", "database": "d"}, "password"),
    ("bigquery", {"project": "acme-prod", "dataset": "ds"}, "service_account_json"),
    ("bigquery", {"project": "x`y", "dataset": "ds", "service_account_json": "{}"}, "project"),
])
def test_incomplete_or_unsafe_settings_are_refused(engine, settings, why):
    with pytest.raises(ConnectionSettingsError, match=why):
        validate_settings(engine, settings)


def test_tls_is_required_for_remote_postgres_unless_explicitly_allowed(monkeypatch):
    validate_settings("postgres", {"dsn": "postgresql://u:p@db.example.com/x?sslmode=require"})
    validate_settings("postgres", {"dsn": "postgresql://u:p@localhost/x"})
    monkeypatch.setenv("VERDICT_ALLOW_PLAINTEXT_DB", "on")
    validate_settings("postgres", {"dsn": "postgresql://u:p@db.internal/x"})


# -- warehouse adapters against driver fakes ------------------------------------------

class FakeCursor:
    def __init__(self, rows, cols, fail=None, log=None):
        self.rows, self.description, self.fail, self.log = rows, [(c,) for c in cols], fail, log

    def execute(self, sql):
        self.log.append(sql)
        if self.fail:
            raise self.fail

    def fetchmany(self, n):
        return self.rows[:n]

    def close(self):
        pass


def _fake_dbapi(name: str, monkeypatch, rows=((1,),), cols=("ok",), fail=None):
    calls: dict = {"connect": [], "sql": []}

    class Error(Exception):
        pass

    class Con:
        def cursor(self):
            return FakeCursor(list(rows), cols, fail(Error) if fail else None, calls["sql"])

        def close(self):
            pass

    mod = types.ModuleType(name)
    mod.Error = Error
    mod.connect = lambda **kw: calls["connect"].append(kw) or Con()
    parent = name.rsplit(".", 1)[0]
    monkeypatch.setitem(sys.modules, parent, types.ModuleType(parent))
    monkeypatch.setitem(sys.modules, name, mod)
    return calls


SNOW = SnowflakeSettings.model_validate({"account": "acme-x1", "user": "verdict_ro", "password": "pw-123",
                                         "warehouse": "ANALYTICS", "database": "SALES", "schema": "PUBLIC"})
BRICKS = DatabricksSettings.model_validate({"server_hostname": "adb-1.azuredatabricks.net",
                                            "http_path": "/sql/1.0/warehouses/abc", "access_token": "dapi-SECRET",
                                            "catalog": "main", "schema": "sales"})


def test_snowflake_refuses_writes_before_connecting(monkeypatch):
    calls = _fake_dbapi("snowflake.connector", monkeypatch)
    res = SnowflakeConnector(SNOW).execute("DELETE FROM orders")
    assert res.status == "blocked" and calls["connect"] == []


def test_snowflake_sets_a_statement_timeout_and_caps_rows(monkeypatch):
    calls = _fake_dbapi("snowflake.connector", monkeypatch, rows=[(i,) for i in range(MAX_ROWS + 5)], cols=("n",))
    res = SnowflakeConnector(SNOW).execute("SELECT n FROM numbers", timeout_s=7)
    kw = calls["connect"][0]
    assert kw["session_parameters"]["STATEMENT_TIMEOUT_IN_SECONDS"] == 7 and "role" not in kw
    assert kw["password"] == "pw-123" and kw["client_session_keep_alive"] is False
    assert res.ok and len(res.rows) == MAX_ROWS and res.truncated and res.columns == ("n",)


def test_driver_errors_become_results_without_credentials(monkeypatch):
    _fake_dbapi("snowflake.connector", monkeypatch,
                fail=lambda err: err("login failed for postgresql://verdict:pw-123@x "
                                     "token=sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456"))
    res = SnowflakeConnector(SNOW).execute("SELECT 1")
    assert res.status == "error" and "pw-123" not in res.error and "ABCDEFGHIJKLMNOP" not in res.error
    _fake_dbapi("snowflake.connector", monkeypatch, fail=lambda err: err("Statement reached its statement timeout"))
    assert SnowflakeConnector(SNOW).execute("SELECT 1").status == "timeout"


def test_databricks_sets_a_statement_timeout_and_discovers_the_schema(monkeypatch):
    calls = _fake_dbapi("databricks.sql", monkeypatch, rows=[("orders", "id", "bigint"), ("orders", "amount", "double")],
                        cols=("table_name", "column_name", "data_type"))
    prof = DatabricksConnector(BRICKS).profile()
    assert calls["connect"][0]["session_configuration"] == {"STATEMENT_TIMEOUT": "30"}
    assert prof["tables"] == [{"name": "orders", "row_count": None, "columns": [
        {"name": "id", "type": "bigint", "null_pct": 0.0, "distinct_count": 0, "min": None, "max": None, "top_values": []},
        {"name": "amount", "type": "double", "null_pct": 0.0, "distinct_count": 0, "min": None, "max": None,
         "top_values": []}]}]
    assert "information_schema.columns" in calls["sql"][0] and "'sales'" in calls["sql"][0]


def test_a_missing_driver_is_an_error_result_not_a_crash(monkeypatch):
    monkeypatch.setitem(sys.modules, "databricks.sql", None)
    res = DatabricksConnector(BRICKS).execute("SELECT 1")
    assert res.status == "error" and "verdict[databricks]" in res.error


def test_bigquery_sets_a_bytes_billed_ceiling_and_a_job_timeout(monkeypatch):
    seen: dict = {}

    class Field:
        def __init__(self, name):
            self.name = name

    class Row(dict):
        pass

    class Result(list):
        @property
        def schema(self):
            return [Field("n")]

    class Job:
        def result(self, timeout, max_results):
            seen["result"] = (timeout, max_results)
            return Result([Row(n=1), Row(n=2)])

    class Client:
        def __init__(self, project, credentials, location):
            seen["client"] = (project, credentials, location)

        def query(self, sql, job_config):
            seen["sql"], seen["config"] = sql, job_config
            return Job()

        def close(self):
            seen["closed"] = True

    bq = types.ModuleType("google.cloud.bigquery")
    bq.Client = Client
    bq.QueryJobConfig = lambda **kw: kw
    sa = types.ModuleType("google.oauth2.service_account")
    sa.Credentials = types.SimpleNamespace(from_service_account_info=lambda info: ("creds", info["client_email"]))
    monkeypatch.setitem(sys.modules, "google.cloud.bigquery", bq)
    monkeypatch.setitem(sys.modules, "google.oauth2.service_account", sa)
    settings = BigQuerySettings.model_validate({"project": "acme-prod", "dataset": "sales",
                                                "service_account_json": json.dumps({"client_email": "ro@acme"}),
                                                "maximum_bytes_billed": 5 * 1024**3})
    assert BigQueryConnector(settings).execute("DROP TABLE x").status == "blocked" and "client" not in seen
    res = BigQueryConnector(settings).execute("SELECT n FROM orders", timeout_s=12)
    assert res.ok and res.rows == ((1,), (2,)) and seen["closed"]
    assert seen["config"]["maximum_bytes_billed"] == 5 * 1024**3 and seen["config"]["job_timeout_ms"] == 12000
    assert seen["config"]["use_legacy_sql"] is False and seen["result"] == (12, MAX_ROWS + 1)


# -- the API, on a real PostgreSQL customer database ---------------------------------

KEY = Fernet.generate_key().decode()


@pytest.fixture
def cenv(tmp_path):
    client, writers, state = make_env(tmp_path, Store(tmp_path / "app.db"))
    state.secretbox = SecretBox(KEY)
    return client, writers, state


@pytest.fixture
def customer_dsn(pg_dsn):
    psycopg = pytest.importorskip("psycopg")
    with psycopg.connect(pg_dsn, autocommit=True) as con:
        con.execute("CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT, city TEXT)")
        con.execute("INSERT INTO customers VALUES (1, 'Asha', 'Pune'), (2, 'Ravi', 'Delhi'), (3, 'Mei', 'Pune')")
    return pg_dsn


def _url(dsn: str) -> str:
    from psycopg.conninfo import conninfo_to_dict

    i = conninfo_to_dict(dsn)
    host = i.get("host", "")
    hostpart = f"{host}:{i['port']}" if host and i.get("port") else host
    return f"postgresql://{i['user']}@{hostpart}/{i['dbname']}" + ("" if host else "?host=/tmp")


def _connect(client, dsn) -> dict:
    r = client.post("/api/connections", json={"name": "Sales PG", "engine": "postgres", "settings": {"dsn": _url(dsn)}})
    assert r.status_code == 200, r.text
    return r.json()


def test_connections_are_refused_without_an_encryption_key(cenv):
    client, _, state = cenv
    state.secretbox = None
    r = client.post("/api/connections", json={"name": "x", "engine": "postgres",
                                              "settings": {"dsn": "postgresql://u@localhost/x"}})
    assert r.status_code == 503 and "VERDICT_SECRET_KEY" in r.json()["detail"]


def test_the_full_trust_flow_runs_on_a_postgres_connection(cenv, customer_dsn):
    client, writers, state = cenv
    conn = _connect(client, customer_dsn)
    listed = client.get("/api/connections").json()
    assert listed == [conn] and "settings" not in json.dumps(listed) and "dsn" not in json.dumps(listed)
    assert client.post(f"/api/connections/{conn['id']}/test").json() == {"ok": True, "tables": 1, "error": None}
    assert conn["id"] in {d["id"] for d in client.get("/api/databases").json()}
    writers.replies = [block("SELECT COUNT(*) AS n FROM customers WHERE city = 'Pune'")]
    r = client.post("/api/ask", json={"question": "How many customers in Pune?", "database_id": conn["id"],
                                      "model": "fixed"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["rows"] == [[2]] and body["decision"] == "ALLOW"
    # the stored secret is ciphertext
    with state.store._read() as con:
        stored = con.execute("SELECT secret FROM connections WHERE id = ?", (conn["id"],)).fetchone()[0]
    assert "postgresql://" not in stored and SecretBox(KEY).decrypt(stored)["dsn"].startswith("postgresql://")
    actions = [e["action"] for e in client.get("/api/audit").json()["events"]]
    assert {"connection.create", "connection.test", "trust.run"} <= set(actions)
    run = next(e for e in client.get("/api/audit?action=trust.").json()["events"])
    assert run["detail"]["engine"] == "postgres" and run["detail"]["rows"] == 1
    assert 'verdict_db_queries_total{engine="postgres",outcome="ok"}' in client.get("/metrics").text


def test_a_write_on_a_connection_is_blocked(cenv, customer_dsn):
    client, _, _ = cenv
    conn = _connect(client, customer_dsn)
    r = client.post("/v1/verify", json={"question": "Remove Pune customers", "database_id": conn["id"],
                                        "candidate": {"type": "sql",
                                                      "content": "DELETE FROM customers WHERE city = 'Pune'"},
                                        "mode": "deterministic"})
    assert r.status_code == 200 and r.json()["decision"] == "BLOCK"
    psycopg = pytest.importorskip("psycopg")
    with psycopg.connect(customer_dsn) as con:
        assert con.execute("SELECT COUNT(*) FROM customers").fetchone()[0] == 3


def test_another_org_cannot_see_or_query_a_connection(cenv, customer_dsn):
    client, _, _ = cenv
    conn = _connect(client, customer_dsn)
    eve = TestClient(client.app)
    login_as(eve, signup(eve, "eve@test.local", name="Eve"))
    assert eve.get("/api/connections").json() == []
    assert conn["id"] not in {d["id"] for d in eve.get("/api/databases").json()}
    r = eve.post("/api/ask", json={"question": "How many customers?", "database_id": conn["id"], "model": "fixed"})
    assert r.status_code == 404
    assert eve.post(f"/api/connections/{conn['id']}/test").status_code in (403, 404)
    assert eve.delete(f"/api/connections/{conn['id']}").status_code in (403, 404)


def test_a_wrong_key_reports_an_error_instead_of_leaking_or_crashing(cenv, customer_dsn):
    client, _, state = cenv
    conn = _connect(client, customer_dsn)
    state.secretbox = SecretBox(Fernet.generate_key().decode())
    r = client.post(f"/api/connections/{conn['id']}/test").json()
    assert r["ok"] is False and "decrypt" in r["error"]
