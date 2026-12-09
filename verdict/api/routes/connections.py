"""An org's own data sources: /api/connections (PostgreSQL, Snowflake, BigQuery, Databricks).

Owners add, test and remove connections; every member of the org can list them
(names and engines, never settings) and ask questions on them through the normal
trust flow (analyst, challenger, policy and semantic checks, restricted run,
verifier). Settings are encrypted with VERDICT_SECRET_KEY before they are stored;
without that key no connection can be added. Give each connection a database role
that can only read, and a data policy (PUT /api/databases/{id}/policy) before
analysts use it.
"""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from verdict.api.audit_log import audit
from verdict.api.auth import current_user, require
from verdict.api.deps import CONNECTION_TIMEOUT_S, state
from verdict.api.trustflow import org_of
from verdict.connectors.registry import ConnectionSettingsError, validate_settings
from verdict.rbac import MANAGE_CONNECTIONS
from verdict.redact import redact

router = APIRouter()
CurrentUser = Annotated[dict, Depends(current_user)]
Owner = Annotated[dict, Depends(require(MANAGE_CONNECTIONS))]


class CreateConnection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9 ._-]+$")
    engine: Literal["postgres", "snowflake", "bigquery", "databricks"]
    settings: dict


def _view(row: dict) -> dict:
    return {k: row.get(k) for k in ("id", "name", "engine", "created_by", "created_at", "last_tested_at")} | {
        "last_test_ok": None if row.get("last_test_ok") is None else bool(row["last_test_ok"])}


def _connection_or_404(s, user: dict, connection_id: str) -> dict:
    row = s.store.get_connection(connection_id, org_of(user))
    if row is None:
        raise HTTPException(404, f"Unknown connection: {connection_id}")
    return row


@router.get("/connections")
def list_connections(request: Request, user: CurrentUser) -> list[dict]:
    s = state(request)
    return [_view(r) for r in s.store.list_connections(org_of(user))]


@router.post("/connections")
def create_connection(body: CreateConnection, request: Request, user: Owner) -> dict:
    s = state(request)
    org = org_of(user)
    if s.secretbox is None:
        raise HTTPException(503, "Connections need VERDICT_SECRET_KEY on the server: settings are never stored "
                                 "unencrypted.")
    try:
        settings = validate_settings(body.engine, body.settings)
    except ConnectionSettingsError as e:
        raise HTTPException(422, str(e)) from None
    token, key_id = s.secretbox.encrypt(settings)
    try:
        row = s.store.add_connection(org, user["id"], body.name, body.engine, token, key_id)
    except s.store.integrity_errors:
        raise HTTPException(409, f"This organization already has a connection named {body.name!r}.") from None
    audit(s.store, user, "connection.create", row["id"], {"name": body.name, "engine": body.engine})
    return _view(row)


@router.post("/connections/{connection_id}/test")
def test_connection(connection_id: str, request: Request, user: Owner) -> dict:
    """Connect, run SELECT 1, and discover the schema. The error text has credentials removed."""
    s = state(request)
    org = org_of(user)
    row = _connection_or_404(s, user, connection_id)
    s.schema_cache.forget(org, connection_id)
    try:
        connector = s.connector_for(org, connection_id, row["engine"])
        ping = connector.execute("SELECT 1 AS ok", timeout_s=CONNECTION_TIMEOUT_S)
        prof = connector.profile() if ping.ok else {"tables": [], "error": ping.error}
    except Exception as e:  # noqa: BLE001  (no key, bad key, driver missing: reported, not raised)
        ping, prof = None, {"tables": [], "error": redact(f"{type(e).__name__}: {e}")[:300]}
    ok = bool(ping is not None and ping.ok and not prof.get("error"))
    s.store.mark_connection_test(connection_id, org, ok)
    audit(s.store, user, "connection.test", connection_id, {"ok": ok, "count": len(prof.get("tables", []))})
    return {"ok": ok, "tables": len(prof.get("tables", [])),
            "error": None if ok else (prof.get("error") or (ping.error if ping else None))}


@router.delete("/connections/{connection_id}")
def delete_connection(connection_id: str, request: Request, user: Owner) -> dict:
    s = state(request)
    org = org_of(user)
    row = _connection_or_404(s, user, connection_id)
    s.store.delete_connection(connection_id, org)
    s.schema_cache.forget(org, connection_id)
    audit(s.store, user, "connection.delete", connection_id, {"name": row["name"], "engine": row["engine"]})
    return {"deleted": True}
