"""Permission-aware retrieval (RAG): chunks of approved documents, searched by meaning.

Interfaces
    Embedder      texts -> vectors (a model provider, or HashingEmbedder offline)
    VectorStore   upsert / search / delete chunks

Backends
    InMemoryVectorStore   reference implementation; tests and local use
    PgVectorStore         PostgreSQL + pgvector, inside the app database, with
                          the same row-level security as every tenant table

Permissions are part of the search, not a filter after it: a chunk outside
the caller's org, or outside its ACL, is never ranked, so it can neither be
returned nor push a permitted passage out of the top ``k``.

A chunk's ACL: ``allowed_roles`` and ``allowed_user_ids`` both empty means
every member of its org; otherwise a member whose org role is listed, or
whose user id is listed.

pgvector is not installed on the local PostgreSQL 16 (Homebrew's pgvector is
built for 18/19). Build it for 16 (``make PG_CONFIG=$(brew --prefix
postgresql@16)/bin/pg_config && make install``), run ``CREATE EXTENSION
vector`` as a superuser in the app database, then use ``PgVectorStore``.
tests/test_vectors.py runs its pgvector tests only when the extension exists.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Sequence
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

from verdict.store.db import now


class Principal(BaseModel):
    """Who is searching."""

    model_config = ConfigDict(frozen=True)

    org_id: str = Field(min_length=1)
    user_id: str = Field(min_length=1)
    roles: frozenset[str] = frozenset()


class Chunk(BaseModel):
    """One passage of an approved document, as stored."""

    model_config = ConfigDict(frozen=True)

    id: str = Field(min_length=1)
    org_id: str = Field(min_length=1)
    document_id: str = Field(min_length=1)
    text: str = Field(min_length=1)
    embedding: tuple[float, ...]
    allowed_roles: frozenset[str] = frozenset()
    allowed_user_ids: frozenset[str] = frozenset()

    def visible_to(self, p: Principal) -> bool:
        if self.org_id != p.org_id:
            return False
        if not self.allowed_roles and not self.allowed_user_ids:
            return True
        return bool(self.allowed_roles & p.roles) or p.user_id in self.allowed_user_ids


class Passage(BaseModel):
    """A search result: the chunk's text and where it came from, without its vector.

    Document chunks also carry the document's title, the chunk's index (from 1)
    and the sha256 of its text, so a receipt can name exactly what the agents
    were given without storing the text. Other passages (meanings, examples)
    leave them None."""

    id: str
    document_id: str
    text: str
    score: float
    title: str | None = None
    chunk_index: int | None = None
    sha256: str | None = None


class Embedder(Protocol):
    @property
    def dim(self) -> int: ...

    def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


class VectorStore(Protocol):
    def upsert(self, chunks: Sequence[Chunk]) -> None: ...

    def search(self, principal: Principal, query: Sequence[float], k: int = 5) -> list[Passage]: ...

    def delete_document(self, org_id: str, document_id: str) -> int: ...


# -- helpers ----------------------------------------------------------------------

def chunk_text(text: str, max_chars: int = 1200, overlap: int = 150) -> list[str]:
    """Split ``text`` into passages of at most ``max_chars``, breaking at
    paragraph or sentence ends where possible, each overlapping the last by
    up to ``overlap`` characters so a fact cut at a border is in one piece."""
    if max_chars <= overlap:
        raise ValueError("max_chars must be larger than overlap")
    text = re.sub(r"[ \t]+", " ", text).strip()
    out: list[str] = []
    start = 0
    while start < len(text):
        end = min(start + max_chars, len(text))
        if end < len(text):
            cut = max(text.rfind("\n\n", start, end), text.rfind(". ", start, end))
            if cut > start + max_chars // 2:
                end = cut + 1
        piece = text[start:end].strip()
        if piece:
            out.append(piece)
        if end >= len(text):
            break
        start = max(end - overlap, start + 1)
    return out


class HashingEmbedder:
    """A deterministic bag-of-words embedder with no model behind it.

    For tests and offline development only: it matches shared words, not
    meaning. Production uses a provider's embedding model behind ``Embedder``.
    """

    def __init__(self, dim: int = 256):
        self.dim = dim

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        out = []
        for t in texts:
            v = [0.0] * self.dim
            for w in re.findall(r"[a-z0-9]+", t.lower()):
                h = int.from_bytes(hashlib.blake2b(w.encode(), digest_size=8).digest(), "big")
                v[h % self.dim] += 1.0 if (h >> 63) == 0 else -1.0
            n = math.sqrt(sum(x * x for x in v)) or 1.0
            out.append([x / n for x in v])
        return out


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    if na == 0 or nb == 0:
        return 0.0
    return sum(x * y for x, y in zip(a, b, strict=True)) / (na * nb)


# -- backends ----------------------------------------------------------------------

class InMemoryVectorStore:
    def __init__(self, dim: int):
        self.dim = dim
        self._chunks: dict[str, Chunk] = {}

    def _check_dim(self, v: Sequence[float]) -> None:
        if len(v) != self.dim:
            raise ValueError(f"expected a {self.dim}-dimensional vector, got {len(v)}")

    def upsert(self, chunks: Sequence[Chunk]) -> None:
        for c in chunks:
            self._check_dim(c.embedding)
            old = self._chunks.get(c.id)
            if old is not None and old.org_id != c.org_id:
                raise PermissionError(f"chunk {c.id} belongs to another org")
            self._chunks[c.id] = c

    def search(self, principal: Principal, query: Sequence[float], k: int = 5) -> list[Passage]:
        self._check_dim(query)
        allowed = [c for c in self._chunks.values() if c.visible_to(principal)]
        ranked = sorted(allowed, key=lambda c: _cosine(query, c.embedding), reverse=True)[: max(0, k)]
        return [Passage(id=c.id, document_id=c.document_id, text=c.text,
                        score=_cosine(query, c.embedding)) for c in ranked]

    def delete_document(self, org_id: str, document_id: str) -> int:
        gone = [i for i, c in self._chunks.items() if c.org_id == org_id and c.document_id == document_id]
        for i in gone:
            del self._chunks[i]
        return len(gone)


def _vector_literal(v: Sequence[float]) -> str:
    return "[" + ",".join(repr(float(x)) for x in v) + "]"


class PgVectorStore:
    """Chunks in the app database's ``knowledge_chunks`` table (pgvector).

    Every call goes through the PostgresStore's scoped transactions, so the
    table's RLS policy (the caller's org only) applies on top of the explicit
    org and ACL conditions in the query.
    """

    def __init__(self, store, dim: int):  # store: verdict.store.postgres.PostgresStore
        if not 1 <= dim <= 16000:
            raise ValueError("dim must be between 1 and 16000")
        self.store = store
        self.dim = dim

    def ensure_schema(self) -> None:
        """Create the table and its policy. The ``vector`` extension must already exist."""
        with self.store._write() as con:
            con.execute(
                "CREATE TABLE IF NOT EXISTS knowledge_chunks ("
                " id TEXT PRIMARY KEY, org_id TEXT NOT NULL, document_id TEXT NOT NULL,"
                f" text TEXT NOT NULL, embedding vector({int(self.dim)}) NOT NULL,"
                " allowed_roles TEXT[] NOT NULL DEFAULT '{}', allowed_user_ids TEXT[] NOT NULL DEFAULT '{}',"
                " created_at TEXT NOT NULL)"
            )
            con.execute("CREATE INDEX IF NOT EXISTS chunks_doc ON knowledge_chunks (org_id, document_id)")
            con.execute("CREATE INDEX IF NOT EXISTS chunks_hnsw ON knowledge_chunks"
                        " USING hnsw (embedding vector_cosine_ops)")
            con.execute("ALTER TABLE knowledge_chunks ENABLE ROW LEVEL SECURITY")
            con.execute("ALTER TABLE knowledge_chunks FORCE ROW LEVEL SECURITY")
            con.execute("DROP POLICY IF EXISTS tenant ON knowledge_chunks")
            con.execute("CREATE POLICY tenant ON knowledge_chunks"
                        " USING (app_platform_access() OR org_id = app_current_org())"
                        " WITH CHECK (app_platform_access() OR org_id = app_current_org())")

    def upsert(self, chunks: Sequence[Chunk]) -> None:
        with self.store._write() as con:
            for c in chunks:
                if len(c.embedding) != self.dim:
                    raise ValueError(f"expected a {self.dim}-dimensional vector, got {len(c.embedding)}")
                # ON CONFLICT updates only a row of the same org: a chunk id
                # taken by another org is not overwritten (RLS hides it, and
                # the WHERE refuses it).
                con.execute(
                    "INSERT INTO knowledge_chunks (id, org_id, document_id, text, embedding,"
                    " allowed_roles, allowed_user_ids, created_at) VALUES (?, ?, ?, ?, ?::vector, ?, ?, ?)"
                    " ON CONFLICT (id) DO UPDATE SET document_id = excluded.document_id,"
                    " text = excluded.text, embedding = excluded.embedding,"
                    " allowed_roles = excluded.allowed_roles, allowed_user_ids = excluded.allowed_user_ids"
                    " WHERE knowledge_chunks.org_id = excluded.org_id",
                    (c.id, c.org_id, c.document_id, c.text, _vector_literal(c.embedding),
                     sorted(c.allowed_roles), sorted(c.allowed_user_ids), now()),
                )

    def search(self, principal: Principal, query: Sequence[float], k: int = 5) -> list[Passage]:
        if len(query) != self.dim:
            raise ValueError(f"expected a {self.dim}-dimensional vector, got {len(query)}")
        q = _vector_literal(query)
        with self.store._read() as con:
            rows = con.execute(
                "SELECT id, document_id, text, 1 - (embedding <=> ?::vector) AS score"
                " FROM knowledge_chunks WHERE org_id = ? AND ("
                "  (cardinality(allowed_roles) = 0 AND cardinality(allowed_user_ids) = 0)"
                "  OR allowed_roles && ?::text[] OR ? = ANY(allowed_user_ids))"
                " ORDER BY embedding <=> ?::vector LIMIT ?",
                (q, principal.org_id, sorted(principal.roles), principal.user_id, q, max(0, int(k))),
            ).fetchall()
        return [Passage(id=r["id"], document_id=r["document_id"], text=r["text"], score=float(r["score"]))
                for r in rows]

    def delete_document(self, org_id: str, document_id: str) -> int:
        with self.store._write() as con:
            return con.execute(
                "DELETE FROM knowledge_chunks WHERE org_id = ? AND document_id = ?", (org_id, document_id)
            ).rowcount
