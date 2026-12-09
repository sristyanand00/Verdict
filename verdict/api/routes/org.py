"""/api/org: the caller's organization: members and roles, API keys; and data policies.

    GET    /org                          the org, the caller's role and permissions
    GET    /org/members                  owner
    POST   /org/members                  owner: add a person {name, email, password, role}
    PUT    /org/members/{id}             owner: {role?, active?}; not their own account
    GET    /org/api-keys                 owner
    POST   /org/api-keys                 owner: {name, role} -> the key, shown once
    DELETE /org/api-keys/{id}            owner: revoke
    GET    /databases/{id}/policy        owner: the org's data policy for a database
    PUT    /databases/{id}/policy        owner: replace it (validated against the schema)
    GET    /databases/{id}/access        anyone: the tables and columns the caller may read

Everything acts on the caller's own org, taken from their login or API key.
The last owner cannot be demoted or turned off, and nobody changes their own
role or account here (another owner must), so an owner cannot lock the org out
by mistake and nobody raises their own rights.
"""

from __future__ import annotations

import re
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError

from verdict.api.audit_log import audit
from verdict.api.auth import (
    MIN_PASSWORD,
    current_user,
    hash_password,
    new_api_key,
    require,
    token_hash,
)
from verdict.api.deps import get_database, state
from verdict.api.routes.data import database_tables
from verdict.rbac import (
    MANAGE_KEYS,
    MANAGE_MEMBERS,
    MANAGE_POLICIES,
    ORG_ROLES,
    PERMISSIONS,
    org_role,
)
from verdict.store.db import EmailTaken
from verdict.trust.policy import DataPolicy, parse_join

router = APIRouter()

CurrentUser = Annotated[dict, Depends(current_user)]
MemberAdmin = Annotated[dict, Depends(require(MANAGE_MEMBERS))]
KeyAdmin = Annotated[dict, Depends(require(MANAGE_KEYS))]
PolicyAdmin = Annotated[dict, Depends(require(MANAGE_POLICIES))]

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
Role = Literal["owner", "approver", "analyst", "viewer"]


class NewMember(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    email: str = Field(min_length=3, max_length=200)
    password: str = Field(min_length=MIN_PASSWORD, max_length=200)
    role: Role = "analyst"


class MemberChange(BaseModel):
    role: Role | None = None
    active: bool | None = None


class NewApiKey(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    #: approvals need a person, so a key is at most an analyst (verdict/rbac.py PEOPLE_ONLY)
    role: Literal["analyst", "viewer"] = "analyst"


def _org(user: dict) -> str:
    org = user.get("org_id")
    if not org:
        raise HTTPException(403, "Your account is not in an organization.")
    return org


def _member(user: dict) -> dict:
    keys = ("id", "name", "email", "org_role", "active", "created_at")
    return {k: user.get(k) for k in keys}


@router.get("/org")
def my_org(request: Request, user: CurrentUser) -> dict:
    org = state(request).store.get_org(_org(user)) or {}
    role = "owner" if user.get("role") == "admin" else org_role(user)
    return {"org": {"id": org.get("id"), "name": org.get("name")}, "role": role,
            "permissions": sorted(PERMISSIONS.get(role, ())), "roles": list(ORG_ROLES)}


@router.get("/org/members")
def members(request: Request, user: MemberAdmin) -> list[dict]:
    return [_member(m) for m in state(request).store.list_members(_org(user))]


@router.post("/org/members")
def add_member(body: NewMember, request: Request, user: MemberAdmin) -> dict:
    email = body.email.strip()
    if not _EMAIL.match(email):
        raise HTTPException(400, "Enter a valid email address.")
    try:
        new = state(request).store.create_user(body.name, email, hash_password(body.password), "analyst", 0,
                                               org_id=_org(user), org_role=body.role)
    except EmailTaken:
        raise HTTPException(409, "An account with this email already exists.") from None
    audit(state(request).store, user, "member.add", new["id"], {"member_id": new["id"], "role": body.role})
    return _member(new)


@router.put("/org/members/{user_id}")
def change_member(user_id: str, body: MemberChange, request: Request, user: MemberAdmin) -> dict:
    if user_id == user["id"]:
        raise HTTPException(403, "Another owner must change your own role or account.")
    s = state(request)
    org = _org(user)
    if not any(m["id"] == user_id for m in s.store.list_members(org)):
        raise HTTPException(404, f"Unknown member: {user_id}")
    try:
        if body.role is not None:
            s.store.set_org_role(user_id, org, body.role)
        if body.active is False:
            s.store.deactivate_member(user_id, org)
        elif body.active:
            s.store.set_active(user_id, True)
    except ValueError as e:
        raise HTTPException(409, str(e)) from None
    member = s.store.get_user(user_id)
    if member is None:
        raise HTTPException(404, "Unknown member.")
    audit(s.store, user, "member.change", user_id, {"member_id": user_id, "role": body.role,
                                                    "status": None if body.active is None else
                                                    ("active" if body.active else "inactive")})
    return _member(member)


@router.get("/org/api-keys")
def api_keys(request: Request, user: KeyAdmin) -> list[dict]:
    return state(request).store.list_api_keys(_org(user))


@router.post("/org/api-keys")
def create_api_key(body: NewApiKey, request: Request, user: KeyAdmin) -> dict:
    """The key is in the answer once; only its hash is stored."""
    key = new_api_key()
    row = state(request).store.create_api_key(_org(user), user["id"], body.name, body.role,
                                              token_hash(key), key[:10])
    audit(state(request).store, user, "apikey.create", row["id"], {"key_id": row["id"], "role": body.role,
                                                                     "name": body.name})
    return {**row, "key": key, "role": body.role}


@router.delete("/org/api-keys/{key_id}")
def revoke_api_key(key_id: str, request: Request, user: KeyAdmin) -> dict:
    row = state(request).store.revoke_api_key(key_id, _org(user))
    if row is None:
        raise HTTPException(404, f"Unknown API key: {key_id}")
    audit(state(request).store, user, "apikey.revoke", key_id, {"key_id": key_id})
    return row


def _tables(db) -> dict[str, list[str]]:
    return {t["name"]: [c["name"] for c in t["columns"]] for t in database_tables(db)}


def _policy_problems(policy: DataPolicy, tables: dict[str, list[str]], dialect: str | None = None) -> list[str]:
    cols = {t.lower(): {c.lower() for c in cs} for t, cs in tables.items()}
    problems = []
    for table, rule in policy.tables.items():
        if table.lower() not in cols:
            problems.append(f"unknown table: {table}")
            continue
        problems += [f"unknown column: {table}.{c}" for c in rule.restricted_columns if c.lower() not in cols[table.lower()]]
    for j in policy.approved_joins:
        for t, c in sorted(parse_join(j, dialect)):         # read in the database's dialect
            if t not in cols or c not in cols[t]:
                problems.append(f"unknown column in join: {t}.{c}")
    return problems


@router.get("/databases/{db_id}/policy")
def get_policy(db_id: str, request: Request, user: PolicyAdmin) -> dict:
    s = state(request)
    db = get_database(s, db_id, user)
    stored = s.store.get_data_policy(_org(user), db.id)
    return {"database_id": db.id, "custom": stored is not None,
            "policy": (DataPolicy.model_validate(stored, context={"dialect": db.engine}) if stored
                       else DataPolicy()).model_dump()}


@router.put("/databases/{db_id}/policy")
def put_policy(db_id: str, body: dict, request: Request, user: PolicyAdmin) -> dict:
    s = state(request)
    db = get_database(s, db_id, user)
    try:
        policy = DataPolicy.model_validate(body, context={"dialect": db.engine})
    except ValidationError as e:
        raise HTTPException(422, {"message": "The policy cannot be used.",
                                  "problems": [f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors()]}
                            ) from None
    problems = _policy_problems(policy, _tables(db), db.engine)
    if problems:
        raise HTTPException(422, {"message": "The policy cannot be used.", "problems": problems})
    s.store.put_data_policy(user["id"], db.id, policy.model_dump())
    audit(s.store, user, "policy.update", db.id, {"database_id": db.id, "count": len(policy.tables)})
    return {"database_id": db.id, "custom": True, "policy": policy.model_dump()}


@router.get("/databases/{db_id}/access")
def my_access(db_id: str, request: Request, user: CurrentUser) -> dict:
    """What the caller's role may read in this database under the org's policy."""
    s = state(request)
    db = get_database(s, db_id, user)
    stored = s.store.get_data_policy(_org(user), db.id)
    policy = DataPolicy.model_validate(stored, context={"dialect": db.engine}) if stored else DataPolicy()
    tables = _tables(db)
    perms = policy.resolve({org_role(user)}, tables)
    return {"database_id": db.id, "role": org_role(user), "max_rows": policy.max_rows,
            "tables": perms.visible_schema(tables)}
