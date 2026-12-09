"""Uploads: body limits before reading, parse limits, isolated parsing, quota, expiry, cleanup."""

import io
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from verdict.api import limits
from verdict.api.state import DEFAULT_UPLOAD_TTL_HOURS, AppState
from verdict.engine import ingest as ing
from verdict.engine.ingest import IngestError, ingest, ingest_isolated
from verdict.store.scope import SYSTEM, use_scope

from tests.test_api import as_admin, ask, block

CSV = ("Sales.csv", b"City,Amount\nPune,10\nDelhi,5\n", "text/csv")


@pytest.fixture
def uploads(tmp_path, monkeypatch):
    monkeypatch.setenv("VERDICT_UPLOADS_ROOT", str(tmp_path / "uploads"))
    return tmp_path / "uploads"


def upload(client, file=CSV):
    r = client.post("/api/databases/upload", files={"file": file})
    assert r.status_code == 200, r.text
    return r.json()["id"]


# -- body limits: before the body is read and before the login check ------------------

def test_declared_large_body_is_refused_before_login(env):
    client, _, _ = env
    anon = TestClient(client.app)
    r = anon.post("/api/auth/login", content=b"{}",
                  headers={"Content-Length": str(limits.MAX_JSON_BODY_BYTES + 1), "Content-Type": "application/json"})
    assert r.status_code == 413


def test_large_json_body_is_refused(env):
    client, _, _ = env
    big = b'{"sql": "' + b"x" * (limits.MAX_JSON_BODY_BYTES + 10) + b'"}'
    r = client.post("/api/sql/run", content=big, headers={"Content-Type": "application/json"})
    assert r.status_code == 413


def test_chunked_body_is_counted_as_it_arrives(env):
    client, _, _ = env
    anon = TestClient(client.app)

    def chunks():  # no Content-Length: sent chunked
        for _ in range(3):
            yield b"x" * (limits.MAX_JSON_BODY_BYTES // 2)

    r = anon.post("/api/auth/login", content=chunks(), headers={"Content-Type": "application/json"})
    assert r.status_code == 413


def test_upload_over_the_limit_is_refused_before_login(env):
    client, _, _ = env
    anon = TestClient(client.app)
    r = anon.post("/api/databases/upload", content=b"x",
                  headers={"Content-Length": str(limits.MAX_UPLOAD_BODY_BYTES + 1),
                           "Content-Type": "multipart/form-data; boundary=b"})
    assert r.status_code == 413


def test_upload_refused_before_reading_when_uploads_are_off(env):
    client, _, state = env
    state.uploads_enabled = False
    anon = TestClient(client.app)  # not even logged in: refused before the body and before login
    r = anon.post("/api/databases/upload", files={"file": CSV})
    assert r.status_code == 403 and "turned off" in r.json()["detail"]


def test_normal_requests_still_work(env):
    client, w, _ = env
    w.replies = [block("SELECT COUNT(*) FROM students")] * 8
    assert ask(client, "How many students?")["rows"] == [[3]]


# -- parse limits -------------------------------------------------------------------------

def test_csv_with_too_many_rows_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(ing, "MAX_TABLE_ROWS", 5)
    src = tmp_path / "rows.csv"
    src.write_text("a\n" + "1\n" * 6)
    with pytest.raises(IngestError, match="more than 5 rows"):
        ingest(src, tmp_path / "out")
    assert not list((tmp_path / "out").glob("*.sqlite"))


def test_csv_with_too_many_columns_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(ing, "MAX_COLUMNS", 3)
    src = tmp_path / "wide.csv"
    src.write_text("a,b,c,d\n1,2,3,4\n")
    with pytest.raises(IngestError, match="columns"):
        ingest(src, tmp_path / "out")


def test_xlsx_that_unpacks_too_big_is_refused_before_parsing(tmp_path, monkeypatch):
    monkeypatch.setattr(ing, "MAX_UNPACKED_BYTES", 1000)
    src = tmp_path / "bomb.xlsx"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("xl/worksheets/sheet1.xml", "0" * 100_000)  # compresses to almost nothing
    src.write_bytes(buf.getvalue())
    assert src.stat().st_size < 1000
    with pytest.raises(IngestError, match="unpacks to more than"):
        ingest(src, tmp_path / "out")


def test_isolated_ingest_builds_the_database(tmp_path):
    src = tmp_path / "sales.csv"
    src.write_bytes(CSV[1])
    res = ingest_isolated(src, tmp_path / "out")
    assert res.tables == {"sales": 2} and res.db_path.is_file()


def test_isolated_ingest_passes_errors_back_and_leaves_no_file(tmp_path):
    src = tmp_path / "fake.sqlite"
    src.write_bytes(b"not a database")
    with pytest.raises(IngestError, match="not a SQLite database"):
        ingest_isolated(src, tmp_path / "out")
    assert not list((tmp_path / "out").glob("*.sqlite"))


def test_isolated_ingest_is_killed_after_the_time_limit(tmp_path):
    src = tmp_path / "sales.csv"
    src.write_bytes(CSV[1])
    # Starting a Python process alone takes longer than this.
    with pytest.raises(IngestError, match="took longer"):
        ingest_isolated(src, tmp_path / "out", timeout_s=0.01)
    assert not list((tmp_path / "out").glob("*.sqlite"))


# -- quota and expiry ---------------------------------------------------------------------

def test_upload_quota_by_count(env, uploads):
    client, _, state = env
    state.upload_max_files = 1
    upload(client)
    r = client.post("/api/databases/upload", files={"file": CSV})
    assert r.status_code == 429 and "Delete one" in r.json()["detail"]
    # The provider has no quota.
    admin = as_admin(client)
    upload(admin)
    upload(admin)


def test_upload_quota_by_size(env, uploads):
    client, _, state = env
    state.upload_max_total_mb = 0
    r = client.post("/api/databases/upload", files={"file": CSV})
    assert r.status_code == 429


def test_uploads_expire_after_a_week_by_default():
    assert DEFAULT_UPLOAD_TTL_HOURS == 168
    assert AppState.__dataclass_fields__["upload_ttl_hours"].default == 168


# -- delete removes everything made from the upload ------------------------------------

def test_delete_removes_asks_review_knowledge_and_cache(env, uploads):
    client, w, state = env
    state.cache_enabled = True
    up = upload(client)
    w.replies = [block("SELECT SUM(amount) FROM sales")] * 5 + [block("SELECT 1")] * 2 + [block("SELECT 2")]
    r = client.post("/api/ask", json={"question": "Total?", "database_id": up, "model": "fixed"}).json()
    assert r["review_id"]
    # On her own upload the owner may teach Verdict.
    done = client.post(f"/api/review/{r['review_id']}/resolve", json={
        "action": "approve", "save_meaning": {"term": "total", "definition": "sum of amount"},
        "save_known_number": {"name": "Total"}}).json()
    assert done["knowledge_saved"] is True
    client.post("/api/saved", json={"ask_id": r["ask_id"], "name": "Total"})

    def count(table, col, value):
        with use_scope(SYSTEM):  # direct store access: act as an internal caller (RLS on PostgreSQL)
            return state.store._one(f"SELECT COUNT(*) AS n FROM {table} WHERE {col} = ?", (value,))["n"]

    assert count("asks", "database_id", up) >= 1 and count("meanings", "database_id", up) == 1
    with use_scope(SYSTEM):
        path = Path(state.store.get_database(up)["path"])
    assert path.is_file()

    assert client.delete(f"/api/databases/{up}").json() == {"ok": True, "id": up}
    for table in ("asks", "meanings", "examples", "known_numbers", "ask_cache", "knowledge_versions"):
        assert count(table, "database_id", up) == 0, table
    assert count("review_items", "ask_id", r["ask_id"]) == 0
    assert count("ask_events", "ask_id", r["ask_id"]) == 0
    assert count("saved", "ask_id", r["ask_id"]) == 0
    # The credit record stays, without the question text.
    with use_scope(SYSTEM):
        rows = state.store._all("SELECT question FROM credit_ledger WHERE ask_id = ?", (r["ask_id"],))
        assert all(row["question"] is None for row in rows)
        assert state.store.get_database(up) is None and not path.exists()
