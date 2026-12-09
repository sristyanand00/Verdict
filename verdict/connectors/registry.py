"""Tenant connections: stored settings -> a read-only connector, plus a short schema cache.

A connection belongs to one org (``connections`` table, row-level security on
PostgreSQL). Its settings are validated per engine, encrypted with the secret
box (verdict/secretbox.py) and decrypted only here, just before a query.

PostgreSQL connections to a remote host must use TLS (sslmode require,
verify-ca or verify-full): a plain-text connection is refused unless
VERDICT_ALLOW_PLAINTEXT_DB=on (for a database on the same private network).

Adding an engine: a settings model and a connector with ``execute`` / ``profile``
/ ``describe_schema`` (verdict/connectors/base.py), registered in ``ENGINES``.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from verdict.connectors.postgres import PostgresConnector
from verdict.connectors.warehouse import (
    BigQueryConnector,
    BigQuerySettings,
    DatabricksConnector,
    DatabricksSettings,
    SnowflakeConnector,
    SnowflakeSettings,
)

_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


class ConnectionSettingsError(ValueError):
    """The settings are incomplete, unknown or unsafe (reason in the message, never the secret)."""


class PostgresSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dsn: SecretStr = Field(description="postgresql://user:password@host:5432/db?sslmode=require")


def _check_postgres_tls(dsn: str) -> None:
    from psycopg.conninfo import conninfo_to_dict

    try:
        info = conninfo_to_dict(dsn)
    except Exception:  # noqa: BLE001  (an unreadable string: refused, and never echoed)
        raise ConnectionSettingsError("the PostgreSQL connection string cannot be read") from None
    if info.get("service"):
        # A service file can point anywhere and set its own sslmode: settings must be explicit.
        raise ConnectionSettingsError("use host, port and dbname instead of a libpq service")
    # Every address libpq may try must be local (it falls back from one host to the next),
    # and hostaddr wins over host, so it is checked too.
    hosts = [h.strip() for h in str(info.get("host") or "").split(",") if h.strip()]
    addrs = [a.strip() for a in str(info.get("hostaddr") or "").split(",") if a.strip()]
    local = all(h.startswith("/") or h in _LOCAL_HOSTS for h in hosts) and all(a in _LOCAL_HOSTS for a in addrs)
    allow_plain = os.environ.get("VERDICT_ALLOW_PLAINTEXT_DB", "off").strip().lower() in ("1", "on", "true", "yes")
    if local or allow_plain:
        return
    if info.get("sslmode") not in ("require", "verify-ca", "verify-full"):
        raise ConnectionSettingsError("a remote PostgreSQL connection must use TLS: add sslmode=require "
                                      "(or verify-full) to the connection string")


#: engine -> (settings model, builder)
ENGINES: dict[str, tuple[type[BaseModel], Callable[[Any], Any]]] = {
    "postgres": (PostgresSettings, lambda s: PostgresConnector(s.dsn.get_secret_value(), dialect="postgres")),
    "snowflake": (SnowflakeSettings, SnowflakeConnector),
    "bigquery": (BigQuerySettings, BigQueryConnector),
    "databricks": (DatabricksSettings, DatabricksConnector),
}


def validate_settings(engine: str, settings: dict) -> dict:
    """The settings as they will be stored (encrypted), or ConnectionSettingsError."""
    if engine not in ENGINES:
        raise ConnectionSettingsError(f"unsupported engine {engine!r}; use one of {', '.join(sorted(ENGINES))}")
    model, _ = ENGINES[engine]
    try:
        parsed = model.model_validate(settings)
    except ValidationError as e:
        first = e.errors()[0]
        raise ConnectionSettingsError(f"{'.'.join(str(x) for x in first['loc'])}: {first['msg']}") from None
    if engine == "postgres":
        _check_postgres_tls(parsed.dsn.get_secret_value())  # type: ignore[attr-defined]
    if engine == "snowflake" and parsed.password is None and parsed.private_key_pem is None:  # type: ignore[attr-defined]
        raise ConnectionSettingsError("Snowflake needs password or private_key_pem")
    return settings


def build_connector(engine: str, settings: dict) -> Any:
    model, build = ENGINES[engine]
    return build(model.model_validate(settings))


class SchemaCache:
    """Profiles of tenant connections for a few minutes, keyed by (org, connection):
    an ask need not re-read the warehouse's catalogue, and one org never sees another's."""

    def __init__(self, ttl_s: float = 300.0):
        self.ttl_s = ttl_s
        self._lock = threading.Lock()
        self._items: dict[tuple[str, str], tuple[float, dict]] = {}

    def get(self, org_id: str, connection_id: str, load: Callable[[], dict]) -> dict:
        key = (org_id, connection_id)
        with self._lock:
            hit = self._items.get(key)
            if hit and time.monotonic() - hit[0] < self.ttl_s:
                return hit[1]
        profile = load()
        if not profile.get("error"):                 # a failed discovery is not cached
            with self._lock:
                self._items[key] = (time.monotonic(), profile)
        return profile

    def forget(self, org_id: str, connection_id: str) -> None:
        with self._lock:
            self._items.pop((org_id, connection_id), None)
