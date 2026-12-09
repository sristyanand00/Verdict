"""Embed every document chunk again with the configured embedding model.

    uv run python scripts/reindex_documents.py              # every org
    uv run python scripts/reindex_documents.py --org org_x  # one org
    uv run python scripts/reindex_documents.py --dry-run    # say what would change

Run it after changing VERDICT_EMBED_URL / VERDICT_EMBED_MODEL (or turning them on
or off): chunks embedded by another model are not searched until they are
re-embedded, because vectors of different models cannot be compared. The chunk
text is kept in the app database, so no original file is needed.

On PostgreSQL with pgvector, a new model with another dimension needs a new
``knowledge_chunks`` table: the script drops it and creates it again with the
new dimension, then fills it (run it as the role that owns the tables).

The app database is $VERDICT_APP_DB_URL (or --url), else data/app.db.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _pgvector_dim(store) -> int | None:
    """The dimension of the existing knowledge_chunks table, None if there is none."""
    with store._read() as con:
        row = con.execute(
            "SELECT a.atttypmod AS dim FROM pg_attribute a WHERE a.attrelid = to_regclass('knowledge_chunks')"
            " AND a.attname = 'embedding'").fetchone()
    return int(row["dim"]) if row else None


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--url", default=None, help="app database URL (default: $VERDICT_APP_DB_URL, else data/app.db)")
    p.add_argument("--org", default=None, help="only this org id")
    p.add_argument("--dry-run", action="store_true", help="list what would be re-embedded, change nothing")
    args = p.parse_args(argv)
    try:
        from dotenv import load_dotenv

        load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    except ImportError:
        pass
    from verdict.engine.documents import DocumentService, DocumentSettings, embedder_from_settings
    from verdict.store.db import open_store
    from verdict.store.scope import SYSTEM, Scope, use_scope

    settings = DocumentSettings.from_env()
    embedder, model = embedder_from_settings(settings)
    store = open_store(args.url)
    try:
        with use_scope(SYSTEM):
            orgs = [args.org] if args.org else store.all_document_orgs()
        stale = {}
        for org in orgs:
            with use_scope(Scope(org_id=org)):
                stale[org] = [d for d in store.list_documents(org)
                              if d["status"] == "ready" and d.get("embed_model") != model]
        print(f"embedding model: {model}; {sum(map(len, stale.values()))} document(s) embedded by another model "
              f"in {len(orgs)} org(s)")
        if args.dry_run:
            for org, docs in stale.items():
                for d in docs:
                    print(f"  {org} {d['id']} ({d.get('embed_model')} -> {model})")
            return 0
        if type(store).__name__ == "PostgresStore" and settings.vector_store != "memory":
            with use_scope(SYSTEM):
                old = _pgvector_dim(store)
                if old is not None and old != embedder.dim:
                    with store._write() as con:
                        con.execute("DROP TABLE knowledge_chunks")
                    print(f"dropped knowledge_chunks ({old} dimensions); it is created again with {embedder.dim}")
        svc = DocumentService(store, embedder, model, settings=settings)
        total = 0
        for org in orgs:
            with use_scope(Scope(org_id=org)):
                n = svc.reindex(org)
            total += n
            print(f"  {org}: {n} chunk(s) embedded")
        print(f"done: {total} chunk(s) with {model} ({embedder.dim} dimensions), search index: {svc.backend}")
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
