"""Read-only connectors for cloud warehouses: Snowflake, BigQuery, Databricks SQL.

Each connector takes SQL in its own dialect (the dialect the agents wrote and
the trust engine validated), and before any network call:

* refuses anything but one plain read-only query, parsed in that dialect
  (verdict.verifier.safety.read_only_problem: no writes, DDL, multiple
  statements or unknown functions);
* applies the engine's own limits: a statement timeout, and for BigQuery a
  ceiling on bytes billed;
* reads at most MAX_ROWS rows (``truncated`` says when there were more).

Errors come back as an ExecutionResult with the driver's error type and a
message with credentials removed; they never raise into the pipeline. The
customer's database role is still the real control: give Verdict a role that
can only read (see docs/DEPLOYMENT.md).

The drivers are optional extras (``pip install "verdict[snowflake]"``, ``[bigquery]``,
``[databricks]``) and imported only when a connection is used. These adapters are
tested against fakes of the driver interfaces (tests/test_connections.py), not
against the live services: run the connection test (POST /api/connections/{id}/test)
with real credentials before relying on one.
"""

from __future__ import annotations

import importlib
import time
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from verdict.redact import redact
from verdict.verifier.execute import MAX_ROWS
from verdict.verifier.safety import read_only_problem
from verdict.verifier.types import ExecutionResult, Status

_TIMEOUT_WORDS = ("timeout", "timed out", "cancel", "exceeded", "statement_timeout")


def _ms(start: float) -> float:
    return round((time.perf_counter() - start) * 1000, 2)


def _import(name: str, extra: str) -> Any:
    try:
        return importlib.import_module(name)
    except (ImportError, OSError):
        raise ConnectorUnavailable(f"{name} is not installed; install verdict[{extra}]") from None


class ConnectorUnavailable(RuntimeError):
    """The engine's driver is not installed."""


# -- settings (validated before they are encrypted) -----------------------------------

class SnowflakeSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account: str = Field(min_length=3, max_length=200)
    user: str = Field(min_length=1, max_length=200)
    password: SecretStr | None = None
    private_key_pem: SecretStr | None = None
    warehouse: str = Field(min_length=1, max_length=200)
    database: str = Field(min_length=1, max_length=200)
    db_schema: str = Field(default="PUBLIC", alias="schema", min_length=1, max_length=200)
    role: str | None = Field(default=None, max_length=200)


class BigQuerySettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Identifiers only (they are put into the schema query): GCP project and dataset name rules.
    project: str = Field(pattern=r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
    dataset: str = Field(pattern=r"^[A-Za-z0-9_]{1,1024}$")
    service_account_json: SecretStr
    location: str | None = Field(default=None, max_length=50)
    #: the most a single query may bill (bytes); the job fails rather than scanning more
    maximum_bytes_billed: int = Field(default=10 * 1024**3, ge=10 * 1024**2, le=10 * 1024**4)


class DatabricksSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    server_hostname: str = Field(min_length=3, max_length=300)
    http_path: str = Field(min_length=3, max_length=300)
    access_token: SecretStr
    catalog: str = Field(min_length=1, max_length=200)
    db_schema: str = Field(default="default", alias="schema", min_length=1, max_length=200)


def _result_or_block(sql: str, dialect: str, start: float) -> ExecutionResult | None:
    problem = read_only_problem(sql, read=dialect)
    if problem:
        return ExecutionResult(status="blocked", error=f"rejected by read-only filter: {problem}",
                               elapsed_ms=_ms(start))
    return None


def _failure(e: BaseException, start: float) -> ExecutionResult:
    msg = redact(f"{type(e).__name__}: {e}")[:500]
    status: Status = "timeout" if any(w in msg.lower() for w in _TIMEOUT_WORDS) else "error"
    return ExecutionResult(status=status, error=msg, elapsed_ms=_ms(start))


def _rows(cur: Any) -> tuple[tuple, tuple[tuple, ...], bool]:
    cols = tuple(d[0] for d in (cur.description or ()))
    fetched = cur.fetchmany(MAX_ROWS + 1)
    rows = tuple(tuple(r) for r in fetched[:MAX_ROWS])
    return cols, rows, len(fetched) > MAX_ROWS


class _DBAPIConnector:
    """Shared execute/schema logic for DB-API drivers (Snowflake, Databricks)."""

    engine = ""
    dialect = ""
    _extra = ""

    def _driver(self) -> Any:
        raise NotImplementedError

    def _connect(self, driver: Any, timeout_s: float) -> Any:
        raise NotImplementedError

    def _errors(self, driver: Any) -> tuple[type[BaseException], ...]:
        raise NotImplementedError

    def _columns_sql(self) -> str:
        raise NotImplementedError

    def execute(self, sql: str, timeout_s: float = 5.0) -> ExecutionResult:
        start = time.perf_counter()
        refused = _result_or_block(sql, self.dialect, start)
        if refused is not None:
            return refused
        try:
            driver = self._driver()
        except ConnectorUnavailable as e:
            return ExecutionResult(status="error", error=str(e), elapsed_ms=_ms(start))
        caught: tuple[type[BaseException], ...] = (*self._errors(driver), OSError)
        try:
            con = self._connect(driver, timeout_s)
            try:
                cur = con.cursor()
                try:
                    cur.execute(sql)
                    cols, rows, truncated = _rows(cur)
                finally:
                    cur.close()
            finally:
                con.close()
        except caught as e:
            return _failure(e, start)
        return ExecutionResult(status="ok", columns=cols, rows=rows, truncated=truncated, elapsed_ms=_ms(start))

    def profile(self) -> dict:
        res = self.execute(self._columns_sql(), timeout_s=30.0)
        tables: dict[str, list[dict]] = {}
        if res.ok:
            for tbl, col, typ in res.rows:
                tables.setdefault(str(tbl), []).append({"name": str(col), "type": str(typ), "null_pct": 0.0,
                                                        "distinct_count": 0, "min": None, "max": None,
                                                        "top_values": []})
        return {"tables": [{"name": t, "row_count": None, "columns": cols} for t, cols in tables.items()],
                "relationships": [], "error": None if res.ok else res.error}

    def describe_schema(self, sample_rows: int = 0) -> str:
        return "\n".join(f"{t['name']}({', '.join(c['name'] + ' ' + c['type'] for c in t['columns'])})"
                         for t in self.profile()["tables"])


class SnowflakeConnector(_DBAPIConnector):
    engine = "snowflake"
    dialect = "snowflake"
    _extra = "snowflake"

    def __init__(self, settings: SnowflakeSettings):
        if settings.password is None and settings.private_key_pem is None:
            raise ValueError("Snowflake needs a password or a private key")
        self.s = settings

    def _driver(self) -> Any:
        return _import("snowflake.connector", self._extra)

    def _errors(self, driver: Any) -> tuple[type[BaseException], ...]:
        return (driver.Error,)

    def _connect(self, driver: Any, timeout_s: float) -> Any:
        kw: dict[str, Any] = {
            "account": self.s.account, "user": self.s.user, "warehouse": self.s.warehouse,
            "database": self.s.database, "schema": self.s.db_schema, "login_timeout": 15,
            "network_timeout": max(5, int(timeout_s) + 5), "client_session_keep_alive": False,
            "session_parameters": {"STATEMENT_TIMEOUT_IN_SECONDS": max(1, int(timeout_s)),
                                   "QUERY_TAG": "verdict", "AUTOCOMMIT": False},
        }
        if self.s.role:
            kw["role"] = self.s.role
        if self.s.private_key_pem is not None:
            from cryptography.hazmat.primitives import serialization

            key = serialization.load_pem_private_key(self.s.private_key_pem.get_secret_value().encode(), None)
            kw["private_key"] = key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                                                  serialization.NoEncryption())
        else:
            kw["password"] = self.s.password.get_secret_value() if self.s.password else None
        return driver.connect(**kw)

    def _columns_sql(self) -> str:
        return ("SELECT table_name, column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = CURRENT_SCHEMA() ORDER BY table_name, ordinal_position")


class DatabricksConnector(_DBAPIConnector):
    engine = "databricks"
    dialect = "databricks"
    _extra = "databricks"

    def __init__(self, settings: DatabricksSettings):
        self.s = settings

    def _driver(self) -> Any:
        return _import("databricks.sql", self._extra)

    def _errors(self, driver: Any) -> tuple[type[BaseException], ...]:
        return (driver.Error,)

    def _connect(self, driver: Any, timeout_s: float) -> Any:
        return driver.connect(
            server_hostname=self.s.server_hostname, http_path=self.s.http_path,
            access_token=self.s.access_token.get_secret_value(), catalog=self.s.catalog, schema=self.s.db_schema,
            session_configuration={"STATEMENT_TIMEOUT": str(max(1, int(timeout_s)))},
            _socket_timeout=max(5, int(timeout_s) + 5),
        )

    def _columns_sql(self) -> str:
        return ("SELECT table_name, column_name, data_type FROM information_schema.columns "
                f"WHERE table_schema = '{self.s.db_schema.replace(chr(39), '')}' "
                "ORDER BY table_name, ordinal_position")


class BigQueryConnector:
    """BigQuery through its client library (not DB-API): real job timeouts and a bytes-billed ceiling."""

    engine = "bigquery"
    dialect = "bigquery"

    def __init__(self, settings: BigQuerySettings):
        self.s = settings

    def _client(self) -> tuple[Any, Any]:
        bq = _import("google.cloud.bigquery", "bigquery")
        sa = _import("google.oauth2.service_account", "bigquery")
        import json

        info = json.loads(self.s.service_account_json.get_secret_value())
        creds = sa.Credentials.from_service_account_info(info)
        return bq, bq.Client(project=self.s.project, credentials=creds, location=self.s.location)

    def execute(self, sql: str, timeout_s: float = 5.0) -> ExecutionResult:
        start = time.perf_counter()
        refused = _result_or_block(sql, self.dialect, start)
        if refused is not None:
            return refused
        try:
            bq, client = self._client()
        except ConnectorUnavailable as e:
            return ExecutionResult(status="error", error=str(e), elapsed_ms=_ms(start))
        except (ValueError, KeyError) as e:          # an unreadable service-account key
            return _failure(e, start)
        api_error = getattr(_import_optional("google.api_core.exceptions"), "GoogleAPIError", None)
        caught: tuple[type[BaseException], ...] = (TimeoutError, OSError) + ((api_error,) if api_error else ())
        try:
            config = bq.QueryJobConfig(
                use_legacy_sql=False, maximum_bytes_billed=self.s.maximum_bytes_billed,
                job_timeout_ms=max(1000, int(timeout_s * 1000)),
                default_dataset=f"{self.s.project}.{self.s.dataset}",
            )
            job = client.query(sql, job_config=config)
            result = job.result(timeout=timeout_s, max_results=MAX_ROWS + 1)
            cols = tuple(f.name for f in result.schema)
            fetched = [tuple(r.values()) for r in result]
        except caught as e:
            return _failure(e, start)
        finally:
            client.close()
        rows = tuple(fetched[:MAX_ROWS])
        return ExecutionResult(status="ok", columns=cols, rows=rows, truncated=len(fetched) > MAX_ROWS,
                               elapsed_ms=_ms(start))

    def profile(self) -> dict:
        ds = f"`{self.s.project}.{self.s.dataset}`".replace("``", "")
        res = self.execute(f"SELECT table_name, column_name, data_type FROM {ds}.INFORMATION_SCHEMA.COLUMNS "
                           "ORDER BY table_name, ordinal_position", timeout_s=30.0)
        tables: dict[str, list[dict]] = {}
        if res.ok:
            for tbl, col, typ in res.rows:
                tables.setdefault(str(tbl), []).append({"name": str(col), "type": str(typ), "null_pct": 0.0,
                                                        "distinct_count": 0, "min": None, "max": None,
                                                        "top_values": []})
        return {"tables": [{"name": t, "row_count": None, "columns": cols} for t, cols in tables.items()],
                "relationships": [], "error": None if res.ok else res.error}

    def describe_schema(self, sample_rows: int = 0) -> str:
        return "\n".join(f"{t['name']}({', '.join(c['name'] + ' ' + c['type'] for c in t['columns'])})"
                         for t in self.profile()["tables"])


def _import_optional(name: str) -> Any:
    try:
        return importlib.import_module(name)
    except (ImportError, OSError):
        return None
