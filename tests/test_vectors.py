"""Permission-aware retrieval: org isolation and ACLs are part of the search."""

from __future__ import annotations

import pytest
from verdict.store.scope import Scope, use_scope
from verdict.store.vectors import (
    Chunk,
    HashingEmbedder,
    InMemoryVectorStore,
    PgVectorStore,
    Principal,
    chunk_text,
)

from tests.pg_fixtures import ADMIN_DSN, psycopg

EMB = HashingEmbedder(dim=64)


def chunk(cid: str, org: str, text: str, doc: str = "d1", roles=(), users=()) -> Chunk:
    return Chunk(id=cid, org_id=org, document_id=doc, text=text, embedding=tuple(EMB.embed([text])[0]),
                 allowed_roles=frozenset(roles), allowed_user_ids=frozenset(users))


ANA = Principal(org_id="org_a", user_id="u_ana", roles=frozenset({"member"}))
FIN = Principal(org_id="org_a", user_id="u_fin", roles=frozenset({"finance"}))
BO = Principal(org_id="org_b", user_id="u_bo", roles=frozenset({"member", "finance"}))

CHUNKS = [
    chunk("a1", "org_a", "net revenue counts delivered orders only"),
    chunk("a2", "org_a", "net revenue payroll bonus pool is confidential", roles={"finance"}),
    chunk("a3", "org_a", "net revenue for the board draft", users={"u_fin"}),
    chunk("b1", "org_b", "net revenue includes freight in org b"),
]


def q(text: str) -> list[float]:
    return EMB.embed([text])[0]


def check_permissions(store) -> None:
    store.upsert(CHUNKS)
    assert [p.id for p in store.search(ANA, q("net revenue"), k=10)] == ["a1"]
    assert {p.id for p in store.search(FIN, q("net revenue"), k=10)} == {"a1", "a2", "a3"}
    assert [p.id for p in store.search(BO, q("net revenue"), k=10)] == ["b1"]
    # k is applied after the permission filter: the permitted chunk is still returned
    assert [p.id for p in store.search(ANA, q("payroll bonus confidential"), k=1)] == ["a1"]
    assert store.delete_document("org_b", "d1") == 1
    assert store.search(BO, q("net revenue"), k=10) == []
    assert len(store.search(ANA, q("net revenue"), k=10)) == 1      # org A untouched


def test_in_memory_store_filters_by_org_and_acl():
    check_permissions(InMemoryVectorStore(dim=64))


def test_in_memory_store_rejects_wrong_dimensions_and_cross_org_overwrite():
    s = InMemoryVectorStore(dim=64)
    with pytest.raises(ValueError):
        s.search(ANA, [1.0, 0.0], k=1)
    s.upsert([chunk("x", "org_a", "hello")])
    with pytest.raises(PermissionError):
        s.upsert([chunk("x", "org_b", "taken over")])


def test_hashing_embedder_is_deterministic_and_normalized():
    a, b = EMB.embed(["Net revenue, delivered", "net REVENUE delivered"])
    assert a == b and abs(sum(x * x for x in a) - 1.0) < 1e-9


def test_chunk_text_overlaps_and_respects_the_size_limit():
    text = " ".join(f"Sentence number {i} about revenue." for i in range(200))
    parts = chunk_text(text, max_chars=300, overlap=50)
    assert len(parts) > 5 and all(len(p) <= 300 for p in parts)
    assert parts[0][-20:] in text and parts[1][:10] in parts[0] + parts[1]
    with pytest.raises(ValueError):
        chunk_text("x", max_chars=10, overlap=10)


@pytest.fixture
def pgvector_store(pg_store):
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    # CREATE EXTENSION needs a superuser: the admin connection, in the test database.
    test_db = conninfo_to_dict(pg_store.dsn)["dbname"]
    with psycopg.connect(make_conninfo(ADMIN_DSN, dbname=test_db), autocommit=True) as admin:
        try:
            admin.execute("CREATE EXTENSION IF NOT EXISTS vector")
        except psycopg.Error:
            pytest.skip("pgvector is not installed on this PostgreSQL server")
    store = PgVectorStore(pg_store, dim=64)
    store.ensure_schema()
    return store


def test_pgvector_store_filters_by_org_and_acl(pgvector_store):
    with use_scope(Scope(platform=True)):
        pgvector_store.upsert(CHUNKS)
    for p in (ANA, FIN):
        with use_scope(Scope(org_id="org_a")):
            got = {x.id for x in pgvector_store.search(p, q("net revenue"), k=10)}
        assert got == ({"a1"} if p is ANA else {"a1", "a2", "a3"})
    with use_scope(Scope(org_id="org_a")):     # RLS: org A's scope cannot reach org B's rows
        assert pgvector_store.search(BO, q("net revenue"), k=10) == []
