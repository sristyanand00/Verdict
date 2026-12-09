"""Company documents for retrieval: upload checks, text extraction, chunking,
embedding, the permission-aware search index, and the passages the agents get.

    svc = documents_for(state)                 # one service per app store
    kind, pages = validate_upload(data, "Metric handbook.pdf", svc.settings)
    doc = state.store.add_document(...)        # status "processing"
    svc.ingest(doc, data)                      # background: extract, chunk, embed, store -> "ready"
    svc.search(principal, "net revenue last month", k=6) -> [Passage, ...]

Flow of one document
    upload      size limit, type by content (a ".txt" that is a PDF is refused),
                PDF page limit, no encrypted PDFs. Synchronous: a bad file gets a 4xx.
    extract     PDF text with pypdf (no OCR: a scanned PDF without text fails with
                a clear reason), Markdown and text as UTF-8.
    chunk       ~500 words with ~50 words of overlap inside a section; a chunk
                starts with the heading it sits under, so a heading never ends up
                apart from its text (``chunk_document``).
    embed       through the ``Embedder`` adapter: an OpenAI-compatible /embeddings
                server (VERDICT_EMBED_URL, VERDICT_EMBED_MODEL,
                VERDICT_EMBED_API_KEY_ENV) or, when none is configured, the offline
                ``HashingEmbedder`` (matches words, not meaning).
    store       chunks, their sha256 and vectors in the app database
                (verdict/store/documents.py), with the embedding model name and
                dimension. Changing the model needs scripts/reindex_documents.py.

Search backends (VERDICT_VECTOR_STORE = auto | memory | pgvector)
    memory      ``InMemoryVectorStore`` per org, built from the app database's
                chunk rows and rebuilt when the org's documents change (any
                upload, delete or ACL change gives the document a new revision).
                The rows persist like everything else in the app database, so a
                restart loses nothing. Default, and the only one on SQLite.
    pgvector    ``PgVectorStore`` (knowledge_chunks) when the app database is
                PostgreSQL with the vector extension; the chunk rows stay the
                source of truth and are mirrored into it. "auto" picks it when the
                extension exists and the table can be created.

Permissions are part of the search (verdict/store/vectors.py): a chunk of another
org, or outside its document's ACL, is never ranked. The ACL is checked a second
time on the results against the documents table as it is now.

What the agents get: passages labelled with the document title and chunk index,
inside the prompt's nonce-delimited data block (verdict/agents/prompts.py), as
data, never instructions. Nothing a document says can raise a decision: the
trust engine decides from deterministic checks.
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import re
import threading
import weakref
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from verdict.store.vectors import (
    Chunk,
    Embedder,
    HashingEmbedder,
    InMemoryVectorStore,
    Passage,
    PgVectorStore,
    Principal,
)

log = logging.getLogger(__name__)

#: Extension -> the kind its content must be.
EXTENSIONS = {".pdf": "pdf", ".md": "markdown", ".markdown": "markdown", ".txt": "text", ".text": "text"}

DEFAULT_MAX_MB = 20
DEFAULT_MAX_PAGES = 500
DEFAULT_MAX_PER_ORG = 500
DEFAULT_CHUNK_WORDS = 500
DEFAULT_OVERLAP_WORDS = 50
#: A document still "processing" after this long was cut off (a restart): shown as failed.
STALE_PROCESSING_MINUTES = 30
HASHING_DIM = 256


class DocumentError(ValueError):
    """The document cannot be accepted or processed. ``status``: the HTTP status for an upload."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _env_int(env, name: str, default: int, low: int = 1) -> int:
    raw = (env(name, "") or "").strip()
    if not raw:
        return default
    try:
        v = int(raw)
    except ValueError:
        raise ValueError(f"{name} must be a whole number, got {raw!r}") from None
    if v < low:
        raise ValueError(f"{name} must be at least {low}")
    return v


@dataclass(frozen=True)
class DocumentSettings:
    max_bytes: int = DEFAULT_MAX_MB * 1024 * 1024
    max_pages: int = DEFAULT_MAX_PAGES
    max_per_org: int = DEFAULT_MAX_PER_ORG
    chunk_words: int = DEFAULT_CHUNK_WORDS
    overlap_words: int = DEFAULT_OVERLAP_WORDS
    embed_url: str = ""
    embed_model: str = ""
    embed_api_key_env: str = ""
    embed_dim: int | None = None
    vector_store: str = "auto"          # auto | memory | pgvector

    @classmethod
    def from_env(cls, env=os.environ.get) -> DocumentSettings:
        store = (env("VERDICT_VECTOR_STORE", "auto") or "auto").strip().lower()
        if store not in ("auto", "memory", "pgvector"):
            raise ValueError("VERDICT_VECTOR_STORE must be auto, memory or pgvector")
        dim = (env("VERDICT_EMBED_DIM", "") or "").strip()
        return cls(
            max_bytes=_env_int(env, "VERDICT_DOC_MAX_MB", DEFAULT_MAX_MB) * 1024 * 1024,
            max_pages=_env_int(env, "VERDICT_DOC_MAX_PAGES", DEFAULT_MAX_PAGES),
            max_per_org=_env_int(env, "VERDICT_DOC_MAX_PER_ORG", DEFAULT_MAX_PER_ORG),
            embed_url=(env("VERDICT_EMBED_URL", "") or "").strip(),
            embed_model=(env("VERDICT_EMBED_MODEL", "") or "").strip(),
            embed_api_key_env=(env("VERDICT_EMBED_API_KEY_ENV", "") or "").strip(),
            embed_dim=int(dim) if dim else None,
            vector_store=store,
        )


def upload_body_limit() -> int:
    """The largest request body the document upload route accepts (file + multipart wrapping),
    for the body-limit middleware (verdict/api/limits.py)."""
    try:
        max_bytes = DocumentSettings.from_env().max_bytes
    except ValueError:
        max_bytes = DEFAULT_MAX_MB * 1024 * 1024
    return max_bytes + 1024 * 1024


# -- upload checks ------------------------------------------------------------------------

def _looks_like_text(data: bytes) -> str | None:
    """The decoded text if ``data`` is UTF-8 text without binary control characters, else None."""
    if b"\x00" in data:
        return None
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None
    control = sum(1 for ch in text if ord(ch) < 32 and ch not in "\t\n\r\f")
    return text if control <= max(1, len(text) // 1000) else None


def sniff_kind(data: bytes, filename: str) -> str:
    """The document kind, decided by content; the extension must agree with it."""
    ext = Path(filename).suffix.lower()
    if ext not in EXTENSIONS:
        raise DocumentError("Upload a PDF (.pdf), Markdown (.md) or plain text (.txt) file.", 415)
    if not data.strip():
        raise DocumentError("The file is empty.", 400)
    expected = EXTENSIONS[ext]
    if data.startswith(b"%PDF-"):
        content = "pdf"
    elif _looks_like_text(data) is not None:
        content = "text"
    else:
        content = "binary"
    if expected == "pdf" and content != "pdf":
        raise DocumentError("The file is named .pdf but its content is not a PDF.", 415)
    if expected != "pdf" and content != "text":
        raise DocumentError(f"The file is named {ext} but its content is not UTF-8 text"
                            f"{' (it is a PDF)' if content == 'pdf' else ''}.", 415)
    return expected


def _pdf_reader(data: bytes):
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            raise DocumentError("The PDF is password-protected. Upload a copy without a password.", 422)
        return reader
    except DocumentError:
        raise
    except (PyPdfError, ValueError, KeyError, TypeError, OSError) as e:
        raise DocumentError(f"The PDF could not be read ({type(e).__name__}).", 422) from None


def validate_upload(data: bytes, filename: str, settings: DocumentSettings) -> tuple[str, int | None]:
    """(kind, pages) of an acceptable upload; DocumentError (with its HTTP status) otherwise."""
    if len(data) > settings.max_bytes:
        raise DocumentError(f"The file is larger than {settings.max_bytes // (1024 * 1024)} MB.", 413)
    kind = sniff_kind(data, filename)
    pages = None
    if kind == "pdf":
        reader = _pdf_reader(data)
        try:
            pages = len(reader.pages)
        except Exception:  # noqa: BLE001  (a broken page tree: any pypdf error means unreadable)
            raise DocumentError("The PDF could not be read (broken page tree).", 422) from None
        if pages > settings.max_pages:
            raise DocumentError(f"The PDF has {pages} pages; at most {settings.max_pages} are allowed.", 413)
    return kind, pages


# -- extraction ---------------------------------------------------------------------------

def extract_text(data: bytes, kind: str, max_pages: int = DEFAULT_MAX_PAGES) -> str:
    """The document's text. A PDF without a text layer (scanned) raises DocumentError: no OCR."""
    if kind != "pdf":
        text = _looks_like_text(data)
        if text is None:
            raise DocumentError("The file is not UTF-8 text.", 415)
        return text
    reader = _pdf_reader(data)
    pages = []
    for i, page in enumerate(reader.pages):
        if i >= max_pages:
            raise DocumentError(f"The PDF has more than {max_pages} pages.", 413)
        try:
            pages.append(page.extract_text() or "")
        except Exception as e:  # noqa: BLE001  (one unreadable page: say which, never crash the worker)
            raise DocumentError(f"Page {i + 1} of the PDF could not be read ({type(e).__name__}).", 422) from None
    text = "\n\n".join(pages)
    if len(re.sub(r"\s+", "", text)) < 20:
        raise DocumentError("The PDF has no text layer (a scanned document?). OCR is not supported: "
                            "upload a PDF with selectable text, or the text as .txt or .md.", 422)
    return text


# -- chunking -----------------------------------------------------------------------------

@dataclass(frozen=True)
class Block:
    kind: str           # "heading" or "para"
    text: str
    level: int = 0


@dataclass(frozen=True)
class DocChunk:
    index: int          # from 1
    heading: str | None
    text: str

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()


_MD_HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
_SETEXT = re.compile(r"^\s{0,3}(=+|-+)\s*$")
_NUMBERED = re.compile(r"^(\d+(\.\d+)*\.?|[A-Z]\.|[IVX]+\.)\s+\S")


def _plain_heading(line: str) -> int:
    """A heading level for a line of a text file or PDF (0: not a heading).
    Short, no sentence punctuation at the end, and either ALL CAPS or numbered ("2.1 Revenue")."""
    s = line.strip()
    if not s or len(s) > 80 or len(s.split()) > 10 or s[-1] in ".,;:!?" or not re.search(r"[A-Za-z]", s):
        return 0
    if _NUMBERED.match(s):
        return min(6, s.split()[0].rstrip(".").count(".") + 1)
    letters = [c for c in s if c.isalpha()]
    if len(letters) >= 3 and all(c.isupper() for c in letters):
        return 1
    return 0


def parse_blocks(text: str, kind: str) -> list[Block]:
    """Headings and paragraphs, in order."""
    out: list[Block] = []
    para: list[str] = []

    def flush() -> None:
        if para:
            joined = " ".join(" ".join(p.split()) for p in para).strip()
            if joined:
                out.append(Block("para", joined))
            para.clear()

    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.rstrip()
        m = _MD_HEADING.match(line)
        if m:
            flush()
            out.append(Block("heading", m.group(2).strip(), len(m.group(1))))
            continue
        if _SETEXT.match(line) and len(para) == 1 and kind != "pdf":
            title = para.pop().strip()
            out.append(Block("heading", title, 1 if line.strip()[0] == "=" else 2))
            continue
        if not line.strip():
            flush()
            continue
        level = _plain_heading(line) if kind != "markdown" else 0
        if level:
            flush()
            out.append(Block("heading", line.strip(), level))
            continue
        para.append(line)
    flush()
    return out


def chunk_document(text: str, kind: str, words: int = DEFAULT_CHUNK_WORDS,
                   overlap: int = DEFAULT_OVERLAP_WORDS) -> list[DocChunk]:
    """Chunks of about ``words`` words. Inside one section each chunk repeats the last
    ``overlap`` words of the one before. A chunk starts with its heading path
    ("Revenue > Refunds"), and a heading is never left at the end of a chunk."""
    if words <= overlap or overlap < 0:
        raise ValueError("words must be larger than overlap")
    piece = words - overlap
    blocks: list[Block] = []
    for b in parse_blocks(text, kind):          # paragraphs longer than a chunk are cut into pieces
        if b.kind == "para":
            ws = b.text.split()
            blocks += [Block("para", " ".join(ws[i:i + piece])) for i in range(0, len(ws), piece)]
        else:
            blocks.append(b)

    path: list[tuple[int, str]] = []
    chunks: list[DocChunk] = []
    cur: list[tuple[Block, str, bool]] = []     # (block, heading path when added, fresh = not overlap)
    count = 0

    def label() -> str:
        return " > ".join(t for _, t in path)

    def emit(items: list[tuple[Block, str, bool]]) -> None:
        fresh = [lab for b, lab, f in items if f and b.kind == "para"]
        if not fresh:
            return
        heading = fresh[0] or None
        while items and items[0][0].kind == "heading":     # the path below names them
            items = items[1:]
        body = "\n\n".join(b.text for b, _, _ in items)
        chunks.append(DocChunk(len(chunks) + 1, heading, f"{heading}\n\n{body}" if heading else body))

    def flush(same_section: bool) -> None:
        nonlocal cur, count
        trailing: list[tuple[Block, str, bool]] = []
        while cur and cur[-1][0].kind == "heading":
            trailing.insert(0, cur.pop())
        emit(cur)
        carry: list[tuple[Block, str, bool]] = []
        if same_section and not trailing and overlap:
            tail = " ".join(b.text for b, _, _ in cur if b.kind == "para").split()[-overlap:]
            if tail:
                carry = [(Block("para", " ".join(tail)), cur[-1][1] if cur else label(), False)]
        cur = trailing + carry
        count = sum(len(b.text.split()) for b, _, _ in cur if b.kind == "para")

    for b in blocks:
        if b.kind == "heading":
            while path and path[-1][0] >= b.level:
                path.pop()
            path.append((b.level, b.text))
            cur.append((b, label(), True))
            continue
        n = len(b.text.split())
        if count + n > words and any(f and x.kind == "para" for x, _, f in cur):
            flush(same_section=cur[-1][0].kind == "para")
        cur.append((b, label(), True))
        count += n
    flush(same_section=False)
    return chunks


# -- embedding ----------------------------------------------------------------------------

def embedder_from_settings(settings: DocumentSettings) -> tuple[Embedder, str]:
    """(embedder, model name). The OpenAI-compatible adapter when VERDICT_EMBED_URL is set,
    else the offline HashingEmbedder. A URL without a model is a configuration error."""
    if not settings.embed_url:
        return HashingEmbedder(dim=HASHING_DIM), f"hashing-{HASHING_DIM}"
    if not settings.embed_model:
        raise DocumentError("VERDICT_EMBED_URL is set but VERDICT_EMBED_MODEL is not.", 503)
    from verdict.engine.llm import OpenAICompatEmbedder

    key = os.environ.get(settings.embed_api_key_env) if settings.embed_api_key_env else None
    return (OpenAICompatEmbedder(settings.embed_url, settings.embed_model, api_key=key or None,
                                 dim=settings.embed_dim), settings.embed_model)


# -- the service -------------------------------------------------------------------------

def _label(title: str, index: int, text: str) -> str:
    return f'[Document "{title}", chunk {index}]\n{text}'


def principal_of(user: dict) -> Principal:
    """Who is searching: the caller's org, user id and org role."""
    from verdict.rbac import org_role

    return Principal(org_id=user["org_id"], user_id=user["id"], roles=frozenset({org_role(user)}))


def visible_to(doc: dict, p: Principal) -> bool:
    """May ``p`` read ``doc`` (a documents row)? Same rule as ``Chunk.visible_to``."""
    if doc.get("org_id", p.org_id) != p.org_id:
        return False
    roles, users = set(doc.get("allowed_roles") or []), set(doc.get("allowed_user_ids") or [])
    if not roles and not users:
        return True
    return bool(roles & set(p.roles)) or p.user_id in users


@dataclass
class _OrgIndex:
    fingerprint: tuple
    index: InMemoryVectorStore | None
    meta: dict[str, dict] = field(default_factory=dict)      # chunk id -> {document_id, title, index, sha256, text}


class DocumentService:
    """Ingestion and search for one app store. Thread-safe."""

    def __init__(self, store: Any, embedder: Embedder | None = None, model_name: str | None = None,
                 settings: DocumentSettings | None = None, backend: str | None = None):
        self.store = store
        self.settings = settings or DocumentSettings.from_env()
        if embedder is None:
            embedder, model_name = embedder_from_settings(self.settings)
        self.embedder = embedder
        self.model_name = model_name or f"{type(embedder).__name__}-{embedder.dim}"
        self._lock = threading.Lock()
        self._indexes: dict[str, _OrgIndex] = {}
        self._pg: PgVectorStore | None = None
        self.backend = self._choose_backend(backend or self.settings.vector_store)

    # backends

    def _choose_backend(self, wanted: str) -> str:
        from verdict.store.db import Store

        is_pg = type(self.store).__name__ == "PostgresStore"
        if wanted == "memory" or (wanted == "auto" and not is_pg) or not isinstance(self.store, Store):
            return "memory"
        if not is_pg:
            raise DocumentError("VERDICT_VECTOR_STORE=pgvector needs a PostgreSQL app database.", 503)
        from verdict.store.scope import SYSTEM, use_scope

        try:
            with use_scope(SYSTEM), self.store._read() as con:
                has = con.execute("SELECT 1 AS x FROM pg_extension WHERE extname = 'vector'").fetchone()
                table = con.execute(
                    "SELECT a.atttypmod AS dim FROM pg_attribute a WHERE a.attrelid = to_regclass('knowledge_chunks')"
                    " AND a.attname = 'embedding'").fetchone()
            if has is None:
                raise DocumentError("the vector extension is not installed", 503)
            pg = PgVectorStore(self.store, self.embedder.dim)
            if table is None:            # first use: create it (needs the role that owns the tables)
                with use_scope(SYSTEM):
                    pg.ensure_schema()
            elif int(table["dim"]) != self.embedder.dim:
                # Another model's table: run scripts/reindex_documents.py (as the table owner).
                raise DocumentError(f"knowledge_chunks has {table['dim']} dimensions, the embedder "
                                    f"{self.embedder.dim}; run scripts/reindex_documents.py", 503)
            # An existing table of the right size is used as it is: a DML-only runtime role
            # (VERDICT_APP_DB_MIGRATE=off) can read and write it but not alter it.
        except Exception as e:  # noqa: BLE001  (auto falls back to the in-memory index; pgvector forced fails)
            if wanted == "pgvector":
                why = str(e) if isinstance(e, DocumentError) else type(e).__name__
                raise DocumentError(f"pgvector is not usable: {why}", 503) from None
            log.warning("document search uses the in-memory index (pgvector not usable: %s)", e)
            return "memory"
        self._pg = pg
        return "pgvector"

    # ingestion

    def chunk_id(self, doc: dict, index: int) -> str:
        return f"{doc['id']}_{doc['revision'][:8]}_{index}"

    def ingest(self, doc: dict, data: bytes) -> dict | None:
        """Extract, chunk, embed and store ``doc`` (a row from ``add_document``); the
        document ends ``ready`` or ``failed`` with a reason. Never raises."""
        org, rev = doc["org_id"], doc["revision"]
        try:
            text = extract_text(data, doc["kind"], self.settings.max_pages)
            parts = chunk_document(text, doc["kind"], self.settings.chunk_words, self.settings.overlap_words)
            if not parts:
                raise DocumentError("The document has no text.", 422)
            vectors = self.embedder.embed([c.text for c in parts])
            dim = len(vectors[0])
            rows = [{"id": self.chunk_id(doc, c.index), "chunk_index": c.index, "heading": c.heading,
                     "text": c.text, "text_sha256": c.sha256, "embedding": v} for c, v in zip(parts, vectors, strict=True)]
            if not self.store.finish_document(doc["id"], org, rev, rows, self.model_name, dim):
                return None                         # replaced or deleted meanwhile: the newer one wins
            if self._pg is not None:
                self._mirror(doc["id"], org)
        except DocumentError as e:
            self.store.fail_document(doc["id"], org, rev, str(e))
        except Exception as e:  # noqa: BLE001  (a background job: record why, never crash the worker)
            from verdict.engine.llm import EmbeddingError

            reason = str(e) if isinstance(e, EmbeddingError) else f"processing failed ({type(e).__name__})"
            log.warning("document %s failed: %s", doc["id"], type(e).__name__)
            self.store.fail_document(doc["id"], org, rev, reason)
        self.invalidate(org)
        return self.store.get_document(doc["id"], org)

    def _mirror(self, doc_id: str, org: str) -> None:
        """Copy a document's chunks, with its current ACL, into the pgvector table."""
        if self._pg is None:
            return
        doc = self.store.get_document(doc_id, org)
        self._pg.delete_document(org, doc_id)
        if doc is None or doc["status"] != "ready":
            return
        self._pg.upsert([
            Chunk(id=c["id"], org_id=org, document_id=doc_id, text=c["text"], embedding=tuple(c["embedding"]),
                  allowed_roles=frozenset(doc["allowed_roles"]), allowed_user_ids=frozenset(doc["allowed_user_ids"]))
            for c in self.store.document_chunks(org, doc_id) if c["embed_model"] == self.model_name])

    def deleted(self, doc_id: str, org: str) -> None:
        if self._pg is not None:
            self._pg.delete_document(org, doc_id)
        self.invalidate(org)

    def acl_changed(self, doc_id: str, org: str) -> None:
        if self._pg is not None:
            self._mirror(doc_id, org)
        self.invalidate(org)

    def invalidate(self, org: str) -> None:
        with self._lock:
            self._indexes.pop(org, None)

    def expire_stale(self, org: str) -> int:
        """Mark documents still "processing" long after upload (cut off by a restart) failed."""
        before = (datetime.now(UTC) - timedelta(minutes=STALE_PROCESSING_MINUTES)).isoformat(timespec="seconds")
        n = 0
        for d in self.store.stale_processing_documents(org, before):
            n += bool(self.store.fail_document(d["id"], org, d["revision"],
                                               "Processing did not finish (the server restarted?). Upload it again."))
        return n

    # search

    def _org_index(self, org: str, state: list[dict]) -> _OrgIndex:
        fp = (self.model_name, tuple((d["id"], d["revision"]) for d in state))
        with self._lock:
            cached = self._indexes.get(org)
            if cached is not None and cached.fingerprint == fp:
                return cached
        titles = {d["id"]: d["title"] for d in state}
        acl = {d["id"]: d for d in state}
        rows = [c for c in self.store.document_chunks(org, with_embeddings=self.backend == "memory")
                if c["embed_model"] == self.model_name and c["document_id"] in titles]
        index = None
        if self.backend == "memory":
            index = InMemoryVectorStore(dim=self.embedder.dim)
            index.upsert([
                Chunk(id=c["id"], org_id=org, document_id=c["document_id"], text=c["text"],
                      embedding=tuple(c["embedding"]),
                      allowed_roles=frozenset(acl[c["document_id"]]["allowed_roles"]),
                      allowed_user_ids=frozenset(acl[c["document_id"]]["allowed_user_ids"]))
                for c in rows if len(c["embedding"]) == self.embedder.dim])
        meta = {c["id"]: {"document_id": c["document_id"], "title": titles[c["document_id"]],
                          "chunk_index": c["chunk_index"], "sha256": c["text_sha256"], "text": c["text"]}
                for c in rows}
        built = _OrgIndex(fp, index, meta)
        with self._lock:
            self._indexes[org] = built
        return built

    def search(self, principal: Principal, question: str, k: int) -> list[Passage]:
        """The ``k`` chunks most like ``question`` that ``principal`` may read, labelled."""
        if k <= 0:
            return []
        state = self.store.document_index_state(principal.org_id)
        if not state:
            return []                                  # no documents: no embedding call
        idx = self._org_index(principal.org_id, state)
        if not idx.meta:
            return []
        query = self.embedder.embed([question])[0]
        if self._pg is not None:
            hits = self._pg.search(principal, query, k)
        elif idx.index is not None:
            hits = idx.index.search(principal, query, k)
        else:                                          # cannot happen: memory backend builds an index
            raise RuntimeError("document index missing")
        docs = {d["id"]: d for d in state}
        out = []
        for h in hits:
            m = idx.meta.get(h.id)
            doc = docs.get(h.document_id)
            # Second wall: the document still exists, is ready and the caller may read it now.
            if m is None or doc is None or not visible_to(doc, principal) or h.score <= 0:
                continue
            out.append(Passage(id=h.id, document_id=h.document_id, text=_label(m["title"], m["chunk_index"], m["text"]),
                               score=round(float(h.score), 6), title=m["title"], chunk_index=m["chunk_index"],
                               sha256=m["sha256"]))
        return out

    # re-index

    def reindex(self, org: str) -> int:
        """Embed every chunk of the org again with the current model. The number of chunks."""
        n = 0
        for doc in self.store.list_documents(org):
            if doc["status"] != "ready":
                continue
            chunks = self.store.document_chunks(org, doc["id"], with_embeddings=False)
            if not chunks:
                continue
            vectors = self.embedder.embed([c["text"] for c in chunks])
            n += self.store.replace_chunk_embeddings(
                doc["id"], org, {c["id"]: v for c, v in zip(chunks, vectors, strict=True)},
                self.model_name, len(vectors[0]))
            if self._pg is not None:
                self._mirror(doc["id"], org)
        self.invalidate(org)
        return n


# -- one service per app store ---------------------------------------------------------------

_services: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_services_lock = threading.Lock()


def documents_for(s: Any) -> DocumentService:
    """The document service of an app state (``s.documents`` when set, e.g. by tests),
    else one made for ``s.store`` from the environment and kept with it."""
    svc = getattr(s, "documents", None)
    if svc is not None:
        return svc
    with _services_lock:
        svc = _services.get(s.store)
        if svc is None:
            svc = DocumentService(s.store)
            _services[s.store] = svc
        return svc


def document_cache_part(s: Any, org_id: str | None, role: str, user_id: str) -> list[str]:
    """For the answer cache key: which documents this asker may read, at which revision, and
    the embedding model. A changed, added or deleted document means a cached answer is not
    served, and an answer shaped by a document someone may not read is never served to them.
    Empty when the org has no ready documents, so such orgs keep their existing keys."""
    if not org_id:
        return []
    svc = documents_for(s)
    p = Principal(org_id=org_id, user_id=user_id or "-", roles=frozenset({role}) if role else frozenset())
    visible = [f"{d['id']}@{d['revision']}" for d in s.store.document_index_state(org_id) if visible_to(d, p)]
    if not visible:
        return []
    return ["docs=" + hashlib.sha256("|".join([svc.model_name, *visible]).encode("utf-8")).hexdigest()]


def document_receipt_entries(passages: Sequence[Passage]) -> list[dict]:
    """What a receipt records about the document chunks given to the agents: ids and hashes, no text."""
    return [{"chunk_id": p.id, "document_id": p.document_id, "chunk_index": p.chunk_index,
             "sha256": p.sha256, "score": p.score}
            for p in passages if p.sha256 is not None and p.chunk_index is not None]
