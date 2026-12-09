"""/api/databases: list, upload, and describe databases. Also /api/sql/run."""

from __future__ import annotations

import contextlib
import logging
import tempfile
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile

from verdict.api.auth import current_user, is_admin, require
from verdict.api.deps import get_database, state
from verdict.api.present import result_json
from verdict.api.schemas import SqlRunRequest
from verdict.api.state import table_counts
from verdict.engine.ingest import (
    CSV_EXTS,
    EXCEL_EXTS,
    MAX_BYTES,
    PARQUET_EXTS,
    SQLITE_EXTS,
    IngestError,
    ingest,
    ingest_isolated,
)
from verdict.engine.profiler import profile_database, profile_to_dict
from verdict.rbac import ASK, UPLOAD

log = logging.getLogger(__name__)

router = APIRouter()

Asker = Annotated[dict, Depends(require(ASK))]
Uploader = Annotated[dict, Depends(require(UPLOAD))]


def _db_json(d, user: dict | None) -> dict:
    out = {"id": d.id, "name": d.name, "description": d.description, "source": d.source,
           "available": d.available, "tables_count": None,
           # whether this user may add meanings, examples and known numbers
           "knowledge_editable": d.knowledge_editable_by(user),
           # real values only: the file's size on disk and the upload time (None when unknown)
           "engine": d.engine, "size_bytes": None, "created_at": d.created_at or None}
    if d.available and d.engine == "sqlite":
        with contextlib.suppress(OSError):
            out["size_bytes"] = Path(d.path).stat().st_size
    if d.available:
        try:
            if d.profile_loader is not None:         # a tenant connection (cached discovery)
                prof = d.profile_loader()
                if prof.get("error"):
                    raise ConnectionError("schema discovery failed")
                out["tables_count"] = len(prof.get("tables", []))
            elif d.engine != "sqlite":
                from verdict.connectors import get_connector

                prof = get_connector(d.dsn or d.path, engine=d.engine).profile()
                out["tables_count"] = len(prof.get("tables", []))
            else:
                out["tables_count"] = len(table_counts(d.path))
        except Exception as e:  # noqa: BLE001  (any driver or file error means: not available now)
            log.debug("database %s unavailable: %s", d.id, type(e).__name__)
            out["available"] = False
    return out


@router.get("/databases")
def list_databases(request: Request, user: dict = Depends(current_user)) -> list[dict]:
    return [_db_json(d, user) for d in state(request).databases(user)]


def database_tables(db) -> list[dict]:
    """``[{"name", "row_count", "columns": [{"name", "type"}], "unique_keys"?}]`` for one
    database. ``unique_keys`` (primary key and unique constraints, lists of column
    names) is present only where the keys are known (verdict/trust/keys.py)."""
    import sqlite3
    from contextlib import closing

    from verdict.verifier.safety import read_only_uri

    if db.profile_loader is not None or db.engine != "sqlite":
        if db.profile_loader is not None:             # a tenant connection (cached discovery)
            prof = db.profile_loader()
        else:
            from verdict.connectors import get_connector

            prof = get_connector(db.dsn or db.path, engine=db.engine).profile()
        return [
            {
                "name": t["name"],
                "row_count": t.get("row_count", 0),
                "columns": [{"name": c["name"], "type": c.get("type", "TEXT")} for c in t.get("columns", [])],
                **({"unique_keys": t["unique_keys"]} if t.get("unique_keys") is not None else {}),
            }
            for t in prof.get("tables", [])
        ]
    counts = table_counts(db.path)
    tables = []
    from verdict.trust.keys import sqlite_unique_keys

    with closing(sqlite3.connect(read_only_uri(db.path), uri=True)) as con:
        keys = sqlite_unique_keys(con, list(counts))
        for name, n in counts.items():
            quoted = '"' + name.replace('"', '""') + '"'
            cols = con.execute(f"PRAGMA table_info({quoted})").fetchall()
            tables.append({
                "name": name, "row_count": n,
                "columns": [{"name": c[1], "type": c[2] or "TEXT"} for c in cols],
                "unique_keys": keys.get(name, []),
            })
    return tables


@router.get("/databases/{db_id}/schema")
def schema(db_id: str, request: Request, user: dict = Depends(current_user)) -> dict:
    """The tables and columns the caller's role may read (the org's data policy)."""
    from verdict.api.trustflow import visible_tables

    s = state(request)
    db = get_database(s, db_id, user)
    allowed = {t.lower(): {c.lower() for c in cs} for t, cs in visible_tables(s, user, db).items()}
    tables = [{**t, "columns": [c for c in t["columns"] if c["name"].lower() in allowed[t["name"].lower()]]}
              for t in database_tables(db) if t["name"].lower() in allowed]
    return {"id": db.id, "name": db.name, "tables": tables}


@router.get("/databases/{db_id}/profile")
def profile(db_id: str, request: Request, user: dict = Depends(current_user)) -> dict:
    """Return read-only profiled column stats, distinct values, and inferred join keys."""
    from verdict.api.trustflow import visible_tables

    s = state(request)
    db = get_database(s, db_id, user)
    if db.profile_loader is not None:                 # a tenant connection (cached discovery)
        prof = {**db.profile_loader(), "database_id": db.id}
    elif db.engine != "sqlite":
        from verdict.connectors import get_connector

        prof = get_connector(db.dsn or db.path, engine=db.engine).profile()
        prof["database_id"] = db.id
    else:
        prof = profile_to_dict(profile_database(db.path), database_id=db.id)
    # Only what the caller's role may read: restricted columns and their values are left out.
    allowed = {t.lower(): {c.lower() for c in cs} for t, cs in visible_tables(s, user, db).items()}
    prof["tables"] = [{**t, "columns": [c for c in t.get("columns", []) if c["name"].lower() in allowed[t["name"].lower()]]}
                      for t in prof.get("tables", []) if t["name"].lower() in allowed]
    prof["relationships"] = [r for r in prof.get("relationships", [])
                             if r.get("from_column", "").lower() in allowed.get(r.get("from_table", "").lower(), ())
                             and r.get("to_column", "").lower() in allowed.get(r.get("to_table", "").lower(), ())]
    return prof


def _check_upload_quota(s, user: dict) -> None:
    """429 when the user already has the most uploads, or the most megabytes, allowed."""
    if is_admin(user):
        return
    mine = s.store.uploads_of(user["id"])
    if len(mine) >= s.upload_max_files:
        raise HTTPException(
            429, f"You have {len(mine)} uploads, the most allowed. Delete one to upload another.")
    used = sum(Path(d["path"]).stat().st_size for d in mine if Path(d["path"]).is_file())
    if used >= s.upload_max_total_mb * 1024 * 1024:
        raise HTTPException(
            429, f"Your uploads use {used // (1024 * 1024)} MB, the most allowed. Delete one to upload another.")


@router.post("/databases/upload")
def upload(request: Request, user: Uploader, file: UploadFile = File(...)) -> dict:
    s = state(request)
    if not s.uploads_enabled:
        raise HTTPException(403, "Uploads are turned off on this server. Use one of the provided databases.")
    name = Path(file.filename or "upload").name
    ext = Path(name).suffix.lower()
    if ext not in CSV_EXTS | EXCEL_EXTS | SQLITE_EXTS | PARQUET_EXTS:
        raise HTTPException(400, "Upload a CSV, Excel (.xlsx), Parquet or SQLite file.")
    _check_upload_quota(s, user)

    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / name
        total = 0
        chunk_size = 256 * 1024
        with src.open("wb") as out:
            while True:
                chunk = file.file.read(chunk_size)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_BYTES:
                    raise HTTPException(413, f"File is larger than {MAX_BYTES // (1024 * 1024)} MB.")
                out.write(chunk)
        try:
            # In a separate process with a time limit (and a memory limit on
            # Linux), so a hostile file costs that process, not the server.
            result = ingest_isolated(src) if s.ingest_in_subprocess else ingest(src)
        except IngestError as e:
            raise HTTPException(400, str(e)) from None

    # Only the user who uploaded it (and the provider) can see or query it.
    row = s.store.add_database(
        Path(name).stem, str(result.db_path), "upload", len(result.tables), user_id=user["id"]
    )
    return {
        "id": row["id"], "name": row["name"], "source": "upload", "available": True,
        "knowledge_editable": True, "tables_count": len(result.tables), "tables": result.tables, "columns": result.columns,
    }


@router.post("/sql/run")
def sql_run(body: SqlRunRequest, request: Request, user: Asker) -> dict:
    """Run the analyst's SQL through the same safe verifier as every attempt."""
    from verdict.api.trustflow import run_permitted_sql

    s = state(request)
    db = get_database(s, body.database_id, user)
    return result_json(run_permitted_sql(s, user, db, body.sql))


@router.delete("/databases/{db_id}")
def delete_uploaded_database(
    db_id: str, request: Request, user: dict = Depends(current_user)
) -> dict:
    """Delete an uploaded database owned by the caller (or admin)."""
    s = state(request)
    db = s.database(db_id, user)
    if db is None:
        raise HTTPException(404, f"Unknown database: {db_id}")
    if db.source != "upload":
        raise HTTPException(403, "Only uploaded databases can be deleted.")
    if not is_admin(user) and db.owner != user["id"]:
        raise HTTPException(404, f"Unknown database: {db_id}")
    with contextlib.suppress(OSError):
        db.path.unlink(missing_ok=True)
    s.store.delete_database(db.id)
    return {"ok": True, "id": db.id}
