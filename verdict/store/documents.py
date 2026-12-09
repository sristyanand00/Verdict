"""Uploaded documents and their chunks in the app database (migration 0005).

    documents         one row per document of an org: title, type, size, hash,
                      ingestion status (processing / ready / failed + reason),
                      the ACL (roles and user ids; both empty = every member),
                      the embedding model and dimension, and ``revision``,
                      a new random value on every change (upload, ACL change).
    document_chunks   the chunks of a ready document: index (from 1), the
                      heading it sits under, its text and sha256, its vector
                      (float32, base64) and the embedding model that made it.

The chunk text and vectors live here on both backends, so retrieval survives a
restart and a re-index needs no original file (none is kept). The search index
is built from these rows (verdict/engine/documents.py).

Every query names the org explicitly: SQLite has no row-level security. On
PostgreSQL both tables are tenant tables (migrations/postgres/0005_documents.sql).

``Store`` (verdict/store/db.py) inherits these methods; the SQL is portable.
"""

from __future__ import annotations

import base64
import json
import sqlite3
import struct
import uuid
from collections.abc import Sequence
from typing import Any

DOCUMENT_KINDS = ("pdf", "markdown", "text")
DOCUMENT_STATUSES = ("processing", "ready", "failed")

SQLITE_0005 = """
CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY, org_id TEXT NOT NULL, title TEXT NOT NULL, filename TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('pdf', 'markdown', 'text')),
    size_bytes INTEGER NOT NULL, sha256 TEXT NOT NULL, pages INTEGER,
    status TEXT NOT NULL CHECK (status IN ('processing', 'ready', 'failed')), error TEXT,
    allowed_roles TEXT NOT NULL DEFAULT '[]', allowed_user_ids TEXT NOT NULL DEFAULT '[]',
    revision TEXT NOT NULL, chunk_count INTEGER NOT NULL DEFAULT 0,
    embed_model TEXT, embed_dim INTEGER,
    created_by TEXT, created_at TEXT NOT NULL, updated_by TEXT, updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS documents_org_title ON documents (org_id, lower(title));
CREATE TABLE IF NOT EXISTS document_chunks (
    id TEXT PRIMARY KEY, org_id TEXT NOT NULL,
    document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL, heading TEXT, text TEXT NOT NULL, text_sha256 TEXT NOT NULL,
    embedding TEXT NOT NULL, embed_model TEXT NOT NULL, embed_dim INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (document_id, chunk_index)
);
CREATE INDEX IF NOT EXISTS document_chunks_org ON document_chunks (org_id, document_id);
"""


def sqlite_0005_documents(con: sqlite3.Connection) -> None:
    con.executescript(SQLITE_0005)


def pack_vector(v: Sequence[float]) -> str:
    """A vector as base64 of little-endian float32 (a quarter of the size of JSON)."""
    return base64.b64encode(struct.pack(f"<{len(v)}f", *v)).decode("ascii")


def unpack_vector(s: str) -> tuple[float, ...]:
    raw = base64.b64decode(s)
    return struct.unpack(f"<{len(raw) // 4}f", raw)


def _doc(row: dict | None) -> dict | None:
    if row is None:
        return None
    d = dict(row)
    for k in ("allowed_roles", "allowed_user_ids"):
        v = d.get(k)
        d[k] = json.loads(v) if isinstance(v, str) else list(v or [])
    return d


def _revision() -> str:
    return uuid.uuid4().hex


class DocumentStoreMixin:
    """Document rows. Mixed into ``Store``; uses its ``_one``/``_all``/``_run``/``_write``."""

    _one: Any
    _all: Any
    _run: Any
    _write: Any

    # -- documents --------------------------------------------------------------------

    def add_document(self, org_id: str, user_id: str, *, title: str, filename: str, kind: str,
                     size_bytes: int, sha256: str, pages: int | None,
                     allowed_roles: Sequence[str], allowed_user_ids: Sequence[str]) -> dict:
        """A new document in ``processing``, or the org's document with the same title
        (case ignored) replaced: its chunks are deleted and it starts again."""
        from verdict.store.db import new_id, now

        if kind not in DOCUMENT_KINDS:
            raise ValueError(f"kind must be one of {DOCUMENT_KINDS}")
        ts, rev = now(), _revision()
        roles, users = json.dumps(sorted(set(allowed_roles))), json.dumps(sorted(set(allowed_user_ids)))
        with self._write() as con:
            old = con.execute("SELECT id FROM documents WHERE org_id = ? AND lower(title) = lower(?)",
                              (org_id, title)).fetchone()
            if old is not None:
                doc_id = old["id"]
                con.execute("DELETE FROM document_chunks WHERE org_id = ? AND document_id = ?", (org_id, doc_id))
                con.execute(
                    "UPDATE documents SET title = ?, filename = ?, kind = ?, size_bytes = ?, sha256 = ?, pages = ?,"
                    " status = 'processing', error = NULL, allowed_roles = ?, allowed_user_ids = ?, revision = ?,"
                    " chunk_count = 0, embed_model = NULL, embed_dim = NULL, updated_by = ?, updated_at = ?"
                    " WHERE id = ? AND org_id = ?",
                    (title, filename, kind, size_bytes, sha256, pages, roles, users, rev, user_id, ts,
                     doc_id, org_id))
            else:
                doc_id = new_id("doc")
                con.execute(
                    "INSERT INTO documents (id, org_id, title, filename, kind, size_bytes, sha256, pages, status,"
                    " allowed_roles, allowed_user_ids, revision, created_by, created_at, updated_by, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'processing', ?, ?, ?, ?, ?, ?, ?)",
                    (doc_id, org_id, title, filename, kind, size_bytes, sha256, pages, roles, users, rev,
                     user_id, ts, user_id, ts))
        out = self.get_document(doc_id, org_id)
        if out is None:                       # just written in this transaction's org: cannot happen
            raise RuntimeError(f"document {doc_id} vanished after writing it")
        out["replaced"] = old is not None
        return out

    def get_document(self, doc_id: str, org_id: str) -> dict | None:
        return _doc(self._one("SELECT * FROM documents WHERE id = ? AND org_id = ?", (doc_id, org_id)))

    def list_documents(self, org_id: str) -> list[dict]:
        rows = self._all("SELECT * FROM documents WHERE org_id = ? ORDER BY lower(title), id", (org_id,))
        return [d for d in map(_doc, rows) if d is not None]

    def count_documents(self, org_id: str) -> int:
        row = self._one("SELECT COUNT(*) AS n FROM documents WHERE org_id = ?", (org_id,))
        return int(row["n"]) if row else 0

    def finish_document(self, doc_id: str, org_id: str, revision: str, chunks: Sequence[dict],
                        embed_model: str, embed_dim: int) -> bool:
        """Store the chunks and mark the document ready, in one transaction, only if it
        is still at ``revision`` (a newer upload or a delete wins). False if it was not."""
        from verdict.store.db import now

        ts = now()
        with self._write() as con:
            cur = con.execute("SELECT revision, status FROM documents WHERE id = ? AND org_id = ?",
                              (doc_id, org_id)).fetchone()
            if cur is None or cur["revision"] != revision or cur["status"] != "processing":
                return False
            con.execute("DELETE FROM document_chunks WHERE org_id = ? AND document_id = ?", (org_id, doc_id))
            for c in chunks:
                con.execute(
                    "INSERT INTO document_chunks (id, org_id, document_id, chunk_index, heading, text, text_sha256,"
                    " embedding, embed_model, embed_dim, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (c["id"], org_id, doc_id, c["chunk_index"], c.get("heading"), c["text"], c["text_sha256"],
                     pack_vector(c["embedding"]), embed_model, embed_dim, ts))
            con.execute("UPDATE documents SET status = 'ready', error = NULL, chunk_count = ?, embed_model = ?,"
                        " embed_dim = ?, updated_at = ? WHERE id = ? AND org_id = ?",
                        (len(chunks), embed_model, embed_dim, ts, doc_id, org_id))
        return True

    def fail_document(self, doc_id: str, org_id: str, revision: str | None, reason: str) -> bool:
        """Mark the document failed (only at ``revision`` when given); its chunks are removed."""
        from verdict.store.db import now

        with self._write() as con:
            cur = con.execute("SELECT revision FROM documents WHERE id = ? AND org_id = ?",
                              (doc_id, org_id)).fetchone()
            if cur is None or (revision is not None and cur["revision"] != revision):
                return False
            con.execute("DELETE FROM document_chunks WHERE org_id = ? AND document_id = ?", (org_id, doc_id))
            con.execute("UPDATE documents SET status = 'failed', error = ?, chunk_count = 0, updated_at = ?"
                        " WHERE id = ? AND org_id = ?", (reason[:500], now(), doc_id, org_id))
        return True

    def set_document_acl(self, doc_id: str, org_id: str, user_id: str, allowed_roles: Sequence[str],
                         allowed_user_ids: Sequence[str]) -> dict | None:
        from verdict.store.db import now

        n = self._run(
            "UPDATE documents SET allowed_roles = ?, allowed_user_ids = ?, revision = ?, updated_by = ?,"
            " updated_at = ? WHERE id = ? AND org_id = ?",
            (json.dumps(sorted(set(allowed_roles))), json.dumps(sorted(set(allowed_user_ids))), _revision(),
             user_id, now(), doc_id, org_id))
        return self.get_document(doc_id, org_id) if n else None

    def delete_document(self, doc_id: str, org_id: str) -> int | None:
        """Delete the document and its chunks. The number of chunks removed, None if no such document."""
        with self._write() as con:
            if con.execute("SELECT 1 AS x FROM documents WHERE id = ? AND org_id = ?",
                           (doc_id, org_id)).fetchone() is None:
                return None
            n = con.execute("DELETE FROM document_chunks WHERE org_id = ? AND document_id = ?",
                            (org_id, doc_id)).rowcount
            con.execute("DELETE FROM documents WHERE id = ? AND org_id = ?", (doc_id, org_id))
        return int(n or 0)

    # -- chunks -----------------------------------------------------------------------

    def document_index_state(self, org_id: str) -> list[dict]:
        """What the org's search index depends on: each ready document's id, revision and ACL."""
        rows = self._all("SELECT id, title, revision, allowed_roles, allowed_user_ids FROM documents"
                         " WHERE org_id = ? AND status = 'ready' ORDER BY id", (org_id,))
        return [d for d in map(_doc, rows) if d is not None]

    def document_chunks(self, org_id: str, document_id: str | None = None,
                        with_embeddings: bool = True) -> list[dict]:
        """Chunks of the org's ready documents (one document's when ``document_id`` is given)."""
        cols = "c.id, c.document_id, c.chunk_index, c.heading, c.text, c.text_sha256, c.embed_model, c.embed_dim"
        if with_embeddings:
            cols += ", c.embedding"
        sql = (f"SELECT {cols} FROM document_chunks c JOIN documents d ON d.id = c.document_id"
               " WHERE c.org_id = ? AND d.org_id = ? AND d.status = 'ready'")
        args: tuple = (org_id, org_id)
        if document_id is not None:
            sql += " AND c.document_id = ?"
            args += (document_id,)
        rows = self._all(sql + " ORDER BY c.document_id, c.chunk_index", args)
        for r in rows:
            if with_embeddings:
                r["embedding"] = unpack_vector(r["embedding"])
        return rows

    def replace_chunk_embeddings(self, doc_id: str, org_id: str, embeddings: dict[str, Sequence[float]],
                                 embed_model: str, embed_dim: int) -> int:
        """Re-index: new vectors for a document's chunks (same text, same ids)."""
        from verdict.store.db import now

        with self._write() as con:
            for cid, vec in embeddings.items():
                con.execute("UPDATE document_chunks SET embedding = ?, embed_model = ?, embed_dim = ?"
                            " WHERE id = ? AND org_id = ? AND document_id = ?",
                            (pack_vector(vec), embed_model, embed_dim, cid, org_id, doc_id))
            con.execute("UPDATE documents SET embed_model = ?, embed_dim = ?, revision = ?, updated_at = ?"
                        " WHERE id = ? AND org_id = ?", (embed_model, embed_dim, _revision(), now(), doc_id, org_id))
        return len(embeddings)

    def stale_processing_documents(self, org_id: str, before: str) -> list[dict]:
        rows = self._all("SELECT * FROM documents WHERE org_id = ? AND status = 'processing' AND updated_at < ?",
                         (org_id, before))
        return [d for d in map(_doc, rows) if d is not None]

    def all_document_orgs(self) -> list[str]:
        """Orgs that have documents (the re-index script; run with the SYSTEM scope)."""
        return [r["org_id"] for r in self._all("SELECT DISTINCT org_id FROM documents ORDER BY org_id")]
