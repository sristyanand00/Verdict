-- 0005: uploaded documents for retrieval (RAG). Same tables as SQLite
-- (verdict/store/documents.py, SQLITE_0005).
--
--   documents         one row per document: type, size, hash, ingestion status, ACL,
--                     embedding model and dimension, revision
--   document_chunks   the chunks of a ready document: index, heading, text, sha256,
--                     vector (float32, base64) and the embedding model
--
-- Both are tenant tables: row-level security keeps each org's rows to itself.
-- The pgvector search table (knowledge_chunks) is not created here: it needs the
-- vector extension and a fixed dimension, so PgVectorStore.ensure_schema makes it
-- when the extension exists (verdict/engine/documents.py).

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

DO $$
DECLARE
    t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['documents', 'document_chunks'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
        EXECUTE format('DROP POLICY IF EXISTS tenant ON %I', t);
        EXECUTE format('CREATE POLICY tenant ON %I USING (app_platform_access() OR org_id = app_current_org())'
                       ' WITH CHECK (app_platform_access() OR org_id = app_current_org())', t);
    END LOOP;
END
$$;
