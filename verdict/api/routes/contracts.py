"""/api/contracts: semantic contracts, the org's approved metric definitions.

    GET  /contracts?database_id=&metric_id=&status=   list (newest version first)
    POST /contracts                                   save a draft (the next version)
    POST /contracts/import                            drafts from a YAML/JSON export
    GET  /contracts/export?database_id=&format=&status=approved|all
    GET  /contracts/{id}
    POST /contracts/{id}/approve                      org owner or provider only

Contracts belong to the caller's org, also on a preloaded database every org
can see. Analysts and up draft; an approver or owner approves (not the
drafter, when the org has another approver or owner). Approving an older draft than the approved
version is refused, and only one version per metric is ever approved. A contract is
checked against the database's schema when drafted and again when approved,
so a schema change in between cannot slip an unusable contract into live use.
"""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response

from verdict.api.audit_log import audit
from verdict.api.auth import current_user, require
from verdict.api.deps import get_database, state
from verdict.api.routes.data import database_tables
from verdict.api.schemas import ContractCreate, ContractImport
from verdict.engine.contracts import (
    ContractError,
    export_contracts,
    parse_contracts,
    validate_contract,
)
from verdict.rbac import APPROVE_CONTRACT, DRAFT_CONTRACT, can

router = APIRouter()

CurrentUser = Annotated[dict, Depends(current_user)]
Drafter = Annotated[dict, Depends(require(DRAFT_CONTRACT))]

APPROVE_FORBIDDEN = "Only an approver or owner of your organization can approve a contract."
SELF_APPROVAL = "Another approver or owner of your organization must approve a contract you drafted."


def _tables(db) -> dict[str, list[str]]:
    return {t["name"]: [c["name"] for c in t["columns"]] for t in database_tables(db)}


def _invalid(e: ContractError) -> HTTPException:
    return HTTPException(422, {"message": "The contract cannot be used.", "problems": e.problems})


def _view(row: dict) -> dict:
    keys = ("id", "database_id", "metric_id", "version", "status", "contract",
            "created_by", "created_at", "approved_by", "approved_at")
    return {k: row.get(k) for k in keys}


def _org(user: dict) -> str:
    """The caller's org. Never None: None would mean "every org" to the store."""
    org = user.get("org_id")
    if not org:
        raise HTTPException(403, "Your account is not in an organization.")
    return org


def _own_contract(s, contract_id: str, user: dict) -> dict:
    row = s.store.get_contract(contract_id, _org(user))
    if row is None:
        raise HTTPException(404, f"Unknown contract: {contract_id}")
    return row


@router.get("/contracts")
def list_contracts(
    database_id: str, request: Request, user: CurrentUser, metric_id: str | None = None,
    status: Literal["draft", "approved", "superseded"] | None = None,
) -> list[dict]:
    s = state(request)
    db = get_database(s, database_id, user)
    return [_view(r) for r in s.store.list_contracts(_org(user), db.id, metric_id, status)]


@router.post("/contracts")
def create_contract(body: ContractCreate, request: Request, user: Drafter) -> dict:
    s = state(request)
    _org(user)
    db = get_database(s, body.database_id, user)
    try:
        c = validate_contract(body.contract, _tables(db), db.engine)
    except ContractError as e:
        raise _invalid(e) from None
    row = s.store.add_contract(user["id"], db.id, c.model_dump())
    audit(s.store, user, "contract.draft", row["id"], {"metric_id": row["metric_id"], "version": row["version"],
                                                       "database_id": db.id})
    return _view(row)


@router.post("/contracts/import")
def import_contracts(body: ContractImport, request: Request, user: Drafter) -> list[dict]:
    """All contracts in the document become drafts, or none do."""
    s = state(request)
    db = get_database(s, body.database_id, user)
    _org(user)
    try:
        contracts = parse_contracts(body.text, body.format, _tables(db), db.engine)
    except ContractError as e:
        raise _invalid(e) from None
    rows = s.store.add_contracts(user["id"], db.id, [c.model_dump() for c in contracts])
    audit(s.store, user, "contract.import", db.id, {"database_id": db.id, "count": len(rows)})
    return [_view(r) for r in rows]


@router.get("/contracts/export")
def export(
    database_id: str, request: Request, user: CurrentUser, format: Literal["yaml", "json"] = "yaml",
    status: Literal["approved", "all"] = "approved",
) -> Response:
    s = state(request)
    db = get_database(s, database_id, user)
    rows = s.store.list_contracts(_org(user), db.id, status=None if status == "all" else status)
    media = "application/json" if format == "json" else "application/yaml"
    return Response(
        export_contracts(rows, format), media_type=media,
        headers={"Content-Disposition": f'attachment; filename="contracts-{db.id}.{format}"'},
    )


@router.get("/contracts/{contract_id}")
def get_contract(contract_id: str, request: Request, user: CurrentUser) -> dict:
    return _view(_own_contract(state(request), contract_id, user))


@router.post("/contracts/{contract_id}/approve")
def approve(contract_id: str, request: Request, user: CurrentUser) -> dict:
    s = state(request)
    row = _own_contract(s, contract_id, user)
    if not can(user, APPROVE_CONTRACT):
        raise HTTPException(403, APPROVE_FORBIDDEN)
    # Four eyes when the org has them: a sole approver (a one-person pilot) may
    # approve their own draft; with two or more approvers or owners, someone else must.
    if row["created_by"] == user["id"] and s.store.count_org_approvers(_org(user)) > 1:
        raise HTTPException(403, SELF_APPROVAL)
    db = get_database(s, row["database_id"], user)
    try:
        validate_contract(row["contract"], _tables(db), db.engine)    # the schema may have changed since the draft
    except ContractError as e:
        raise _invalid(e) from None
    try:
        done = s.store.approve_contract(contract_id, _org(user), user["id"])
    except ValueError as e:
        raise HTTPException(409, str(e)) from None
    if done is None:
        raise HTTPException(404, f"Unknown contract: {contract_id}")
    audit(s.store, user, "contract.approve", contract_id, {"metric_id": done["metric_id"],
                                                           "version": done["version"], "database_id": db.id})
    return _view(done)
