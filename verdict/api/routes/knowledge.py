"""/api/knowledge: meanings, approved examples, known numbers and documents.

Documents (verdict/engine/documents.py) are org-wide: every database of the org
can draw on them at question time, within each document's ACL.

    POST   /api/knowledge/documents            upload (multipart: file, title?, allowed_roles?, allowed_user_ids?)
    GET    /api/knowledge/documents            list with status
    PATCH  /api/knowledge/documents/{id}       change the ACL
    DELETE /api/knowledge/documents/{id}       delete it and its chunks

Uploading, changing and deleting documents needs an approver or owner: a
document shapes answers like a contract does. Anyone in the org may list the
documents they are allowed to read.
"""

from __future__ import annotations

import hashlib
from typing import Annotated

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
)
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from verdict.api.audit_log import audit
from verdict.api.auth import admin_user, current_user, require
from verdict.api.deps import get_database, require_knowledge_write, run_sql, state
from verdict.api.present import json_rows, result_json
from verdict.api.schemas import NewMeaningRequest
from verdict.engine.documents import (
    DocumentError,
    DocumentService,
    documents_for,
    principal_of,
    validate_upload,
    visible_to,
)
from verdict.engine.knowledge import same_answer
from verdict.engine.profiler import profile_database
from verdict.engine.semantic import discover_metrics
from verdict.rbac import APPROVE_CONTRACT, ORG_ROLES, READ, can
from verdict.store.scope import Scope, use_scope

router = APIRouter()

#: Approvers and owners (and the provider) manage documents; API keys cannot (people only).
DocManager = Annotated[dict, Depends(require(APPROVE_CONTRACT))]
DocReader = Annotated[dict, Depends(require(READ))]


class DocumentAcl(BaseModel):
    """Both empty: every member of the org. Otherwise members with a listed org role, or listed users."""

    model_config = ConfigDict(extra="forbid")
    allowed_roles: list[str] = Field(default_factory=list, max_length=len(ORG_ROLES))
    allowed_user_ids: list[str] = Field(default_factory=list, max_length=200)


def _org(user: dict) -> str:
    org = user.get("org_id")
    if not org:
        raise HTTPException(403, "Your account is not in an organization.")
    return org


def _check_acl(s, org: str, acl: DocumentAcl) -> tuple[list[str], list[str]]:
    roles = sorted({r.strip() for r in acl.allowed_roles if r.strip()})
    bad = [r for r in roles if r not in ORG_ROLES]
    if bad:
        raise HTTPException(400, f"Unknown role(s): {', '.join(bad)}. Roles are {', '.join(ORG_ROLES)}.")
    users = sorted({u.strip() for u in acl.allowed_user_ids if u.strip()})
    members = {m["id"] for m in s.store.list_members(org)}
    if any(u not in members for u in users):
        raise HTTPException(400, "Every allowed user must be a member of your organization.")
    return roles, users


def _doc_json(d: dict, svc: DocumentService, manager: bool) -> dict:
    out = {k: d.get(k) for k in ("id", "title", "filename", "kind", "size_bytes", "pages", "status", "error",
                                 "chunk_count", "embed_model", "embed_dim", "created_at", "updated_at")}
    out["needs_reindex"] = d["status"] == "ready" and d.get("embed_model") != svc.model_name
    restricted = bool(d["allowed_roles"] or d["allowed_user_ids"])
    out["access"] = "restricted" if restricted else "org"
    if manager:                                  # who may read it: for the people who manage it
        out["allowed_roles"], out["allowed_user_ids"] = d["allowed_roles"], d["allowed_user_ids"]
    return out


def _ingest(svc: DocumentService, doc: dict, data: bytes) -> None:
    """Background job: runs after the response, in the document's org scope."""
    with use_scope(Scope(org_id=doc["org_id"])):
        svc.ingest(doc, data)


def _csv(v: str | None) -> list[str]:
    return [x for x in (v or "").replace(";", ",").split(",") if x.strip()]


@router.get("/knowledge/documents")
def list_documents(request: Request, user: DocReader) -> dict:
    s = state(request)
    org = _org(user)
    svc = documents_for(s)
    svc.expire_stale(org)
    manager = can(user, APPROVE_CONTRACT)
    p = principal_of(user)
    docs = [_doc_json(d, svc, manager) for d in s.store.list_documents(org) if manager or visible_to(d, p)]
    return {"documents": docs, "can_manage": manager, "embedding_model": svc.model_name,
            "vector_store": svc.backend,
            "limits": {"max_mb": svc.settings.max_bytes // (1024 * 1024), "max_pages": svc.settings.max_pages,
                       "types": [".pdf", ".md", ".txt"]}}


@router.post("/knowledge/documents", status_code=202)
def upload_document(
    request: Request, background: BackgroundTasks, user: DocManager,
    file: UploadFile = File(...), title: str | None = Form(None),
    allowed_roles: str | None = Form(None), allowed_user_ids: str | None = Form(None),
) -> dict:
    """Accept a document and process it in the background (status "processing", then
    "ready" or "failed" with a reason). A document with the same title is replaced."""
    s = state(request)
    org = _org(user)
    svc = documents_for(s)
    filename = (file.filename or "document").replace("\\", "/").rsplit("/", 1)[-1][:200]
    name = (title or "").strip() or filename.rsplit(".", 1)[0]
    if not name or len(name) > 200:
        raise HTTPException(400, "The title must be 1 to 200 characters.")
    try:
        acl = DocumentAcl(allowed_roles=sorted(set(_csv(allowed_roles))),
                          allowed_user_ids=sorted(set(_csv(allowed_user_ids))))
    except ValidationError:
        raise HTTPException(400, "Too many roles or users in the access list.") from None
    roles, users = _check_acl(s, org, acl)
    buf = bytearray()
    while True:
        part = file.file.read(256 * 1024)
        if not part:
            break
        buf += part
        if len(buf) > svc.settings.max_bytes:
            raise HTTPException(413, f"The file is larger than {svc.settings.max_bytes // (1024 * 1024)} MB.")
    data = bytes(buf)
    try:
        kind, pages = validate_upload(data, filename, svc.settings)
    except DocumentError as e:
        raise HTTPException(e.status, str(e)) from None
    existing = {d["title"].lower() for d in s.store.list_documents(org)}
    if name.lower() not in existing and len(existing) >= svc.settings.max_per_org:
        raise HTTPException(429, f"Your organization has {len(existing)} documents, the most allowed. Delete one first.")
    doc = s.store.add_document(org, user["id"], title=name, filename=filename, kind=kind, size_bytes=len(data),
                               sha256=hashlib.sha256(data).hexdigest(), pages=pages,
                               allowed_roles=roles, allowed_user_ids=users)
    svc.invalidate(org)
    audit(s.store, user, "document.upload", doc["id"], {
        "id": doc["id"], "mode": "replace" if doc["replaced"] else "new", "count": len(roles) + len(users),
        "status": "processing"})
    background.add_task(_ingest, svc, doc, data)
    return _doc_json(doc, svc, True)


@router.patch("/knowledge/documents/{doc_id}")
def change_document_acl(doc_id: str, body: DocumentAcl, request: Request, user: DocManager) -> dict:
    s = state(request)
    org = _org(user)
    if s.store.get_document(doc_id, org) is None:
        raise HTTPException(404, f"Unknown document: {doc_id}")
    roles, users = _check_acl(s, org, body)
    doc = s.store.set_document_acl(doc_id, org, user["id"], roles, users)
    if doc is None:
        raise HTTPException(404, f"Unknown document: {doc_id}")
    svc = documents_for(s)
    svc.acl_changed(doc_id, org)
    audit(s.store, user, "document.acl_change", doc_id, {
        "id": doc_id, "mode": "restricted" if roles or users else "org", "count": len(roles) + len(users)})
    return _doc_json(doc, svc, True)


@router.delete("/knowledge/documents/{doc_id}")
def delete_document(doc_id: str, request: Request, user: DocManager) -> dict:
    s = state(request)
    org = _org(user)
    removed = s.store.delete_document(doc_id, org)
    if removed is None:
        raise HTTPException(404, f"Unknown document: {doc_id}")
    documents_for(s).deleted(doc_id, org)
    audit(s.store, user, "document.delete", doc_id, {"id": doc_id, "count": removed})
    return {"ok": True, "id": doc_id, "chunks_removed": removed}


@router.get("/knowledge/suggestions")
def suggest_metrics(database_id: str, request: Request, user: dict = Depends(current_user)) -> list[dict]:
    """Propose canonical domain metrics and join hints from the profiled database schema."""
    s = state(request)
    db = get_database(s, database_id, user)
    if db.engine != "sqlite":
        return []
    prof = profile_database(db.path)
    existing = s.store.knowledge(db.id).get("meanings", [])
    return discover_metrics(prof, existing_meanings=existing)


@router.get("/knowledge")
def get_knowledge(database_id: str, request: Request, user: dict = Depends(current_user)) -> dict:
    s = state(request)
    if s.database(database_id, user) is None:
        raise HTTPException(404, f"Unknown database: {database_id}")
    return s.store.knowledge(database_id)


@router.post("/knowledge/meanings")
def add_meaning(body: NewMeaningRequest, request: Request, user: dict = Depends(current_user)) -> dict:
    s = state(request)
    db = s.database(body.database_id, user)
    if db is None:
        raise HTTPException(404, f"Unknown database: {body.database_id}")
    require_knowledge_write(db, user)
    return s.store.add_meaning(body.database_id, body.term, body.definition, body.sql_hint)


@router.delete("/knowledge/{kind}/{item_id}")
def delete(kind: str, item_id: str, request: Request, _: dict = Depends(admin_user)) -> dict:
    """Knowledge is shared by everyone on a database, so only the provider deletes it."""
    try:
        deleted = state(request).store.delete_knowledge(kind, item_id)
    except ValueError:
        raise HTTPException(400, "kind must be meanings, examples or known") from None
    if not deleted:
        raise HTTPException(404, f"Not found: {kind}/{item_id}")
    return {"ok": True}


@router.post("/knowledge/known/{item_id}/recheck")
def recheck(item_id: str, request: Request, user: dict = Depends(current_user)) -> dict:
    """Run a known number's SQL again and say whether the answer changed."""
    s = state(request)
    k = s.store.get_known_number(item_id)
    # One answer for "no such id" and "not yours", so ids cannot be probed.
    db = s.database(k["database_id"], user) if k is not None else None
    if k is None or db is None:
        raise HTTPException(404, f"Unknown known number: {item_id}")
    r = run_sql(get_database(s, db.id, user), k["sql"])
    unchanged = r.ok and same_answer(r, k["columns"], k["value"], k["sql"])
    s.store.mark_known_checked(item_id, unchanged)
    return {
        "ok": unchanged,
        "changed": r.ok and not unchanged,
        "saved_value": k["value"],
        "value_now": json_rows(r.rows) if r.ok else None,
        "result": result_json(r),
    }
