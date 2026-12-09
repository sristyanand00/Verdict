"""Request ids, security headers, the CORS check, /metrics and the pool-timeout 503."""

from __future__ import annotations

import json
import logging

import pytest
from fastapi.testclient import TestClient
from verdict.api.logs import JsonFormatter
from verdict.api.main import create_app
from verdict.api.observability import METRICS, REQUEST_ID, cors_origins
from verdict.store.db import Store

from tests.test_api import ask, block, make_env

SECURITY = {"x-content-type-options": "nosniff", "x-frame-options": "DENY", "referrer-policy": "no-referrer"}


def _secure(headers) -> bool:
    return all(headers.get(k) == v for k, v in SECURITY.items())


# -- request ids and headers -------------------------------------------------------

def test_every_response_has_a_request_id_and_the_security_headers(env):
    client, _, _ = env
    for path in ("/health", "/api/health", "/api/receipts", "/api/no-such-route"):
        r = client.get(path)
        assert _secure(r.headers), path
        assert len(r.headers["x-request-id"]) == 32
    assert _secure(client.post("/api/ask", content=b"x" * 10).headers)          # a refused body too


def test_a_valid_caller_request_id_is_kept_and_a_bad_one_replaced(env):
    client, _, _ = env
    assert client.get("/health", headers={"X-Request-ID": "trace-123.ab_C"}).headers["x-request-id"] == "trace-123.ab_C"
    for bad in ("has space", "x" * 65, "new\nline", "quote\"s"):
        rid = client.get("/health", headers={"X-Request-ID": bad}).headers["x-request-id"]
        assert rid != bad and len(rid) == 32


def test_json_log_lines_carry_the_request_id():
    logger = logging.getLogger("verdict.test.rid")
    token = REQUEST_ID.set("rid-42")
    try:
        record = logger.makeRecord(logger.name, logging.INFO, __file__, 1, "hello", (), None)
    finally:
        REQUEST_ID.reset(token)
    line = json.loads(JsonFormatter().format(record))
    assert line["request_id"] == "rid-42" and line["msg"] == "hello"


# -- CORS --------------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["*", "null", "ftp://x.example", "https://x.example/path",
                                 "https://user:pw@x.example", "x.example", "https://x.example?q=1"])
def test_unsafe_cors_origins_are_refused(bad):
    with pytest.raises(ValueError):
        cors_origins(f"https://ok.example,{bad}")


def test_cors_origins_are_normalized():
    assert cors_origins(" https://a.example/ , http://localhost:5173 ") == ["https://a.example",
                                                                         "http://localhost:5173"]


def test_the_app_will_not_start_with_a_wildcard_origin(tmp_path, monkeypatch):
    monkeypatch.setenv("VERDICT_CORS_ORIGINS", "*")
    with pytest.raises(ValueError, match="any website"):
        make_env(tmp_path, Store(tmp_path / "app.db"))


def test_cors_preflight_allows_only_listed_origins(env):
    client, _, _ = env
    ok = client.options("/api/ask", headers={"Origin": "http://localhost:5173",
                                             "Access-Control-Request-Method": "POST",
                                             "Access-Control-Request-Headers": "authorization,content-type"})
    assert ok.headers.get("access-control-allow-origin") == "http://localhost:5173"
    assert "access-control-allow-credentials" not in ok.headers and _secure(ok.headers)
    evil = client.options("/api/ask", headers={"Origin": "https://evil.example",
                                               "Access-Control-Request-Method": "POST"})
    assert "access-control-allow-origin" not in evil.headers


# -- /metrics ----------------------------------------------------------------------

def test_metrics_count_requests_by_route_template_and_trust_decisions(env):
    client, w, state = env
    METRICS.reset()
    client.get("/health")
    client.get("/api/receipts/rcpt_SECRET_ID_123")
    w.replies = [block("SELECT COUNT(*) FROM students")]
    assert ask(client, "How many students?")["decision"] == "ALLOW"
    text = client.get("/metrics").text
    assert 'verdict_http_requests_total{method="GET",route="/health",status="2xx"} 1' in text
    assert 'route="/api/receipts/{receipt_id}"' in text and "rcpt_SECRET_ID_123" not in text
    assert 'verdict_trust_decisions_total{decision="ALLOW"} 1' in text
    assert 'verdict_agent_calls_total{agent="primary_analyst",outcome="ok"} 1' in text
    assert "verdict_http_request_duration_seconds_bucket" in text
    assert "How many students" not in text and "ana@test.local" not in text
    on_postgres = state.store.path is None
    assert ("verdict_db_pool_size" in text) == on_postgres          # pool gauges only with a pool


def test_metrics_can_require_a_token_or_be_turned_off(tmp_path, monkeypatch):
    monkeypatch.setenv("VERDICT_METRICS_TOKEN", "scrape-me")
    client, _, _ = make_env(tmp_path, Store(tmp_path / "a.db"))
    client.headers.pop("Authorization", None)
    assert client.get("/metrics").status_code == 401
    assert client.get("/metrics", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.get("/metrics", headers={"Authorization": "Bearer scrape-me"}).status_code == 200
    monkeypatch.delenv("VERDICT_METRICS_TOKEN")
    monkeypatch.setenv("VERDICT_METRICS", "off")
    off, _, _ = make_env(tmp_path / "b", Store(tmp_path / "b.db"))
    assert off.get("/metrics").status_code == 404


def test_metrics_include_the_postgres_pool(env, monkeypatch):
    client, _, state = env
    monkeypatch.setattr(state.store, "pool_stats", lambda: {"pool_size": 3, "pool_available": 1, "pool_max": 10})
    text = client.get("/metrics").text
    assert "verdict_db_pool_size 3" in text and "verdict_db_pool_available 1" in text


# -- pool timeout and shutdown -----------------------------------------------------

def test_an_exhausted_database_pool_answers_503_not_500(env, monkeypatch):
    psycopg_pool = pytest.importorskip("psycopg_pool")
    client, _, state = env

    def busy(*_a, **_k):
        raise psycopg_pool.PoolTimeout("couldn't get a connection after 10.00 sec")

    monkeypatch.setattr(state.store, "list_receipts", busy)
    r = client.get("/api/receipts")
    assert r.status_code == 503 and r.headers["retry-after"] == "2"
    assert "connection" not in r.json()["detail"]


def test_an_app_that_opened_its_store_closes_it_at_shutdown(tmp_path, monkeypatch):
    closed = []
    monkeypatch.setattr(Store, "close", lambda self: closed.append(True))
    monkeypatch.setenv("VERDICT_APP_DB", str(tmp_path / "own.db"))
    monkeypatch.setenv("VERDICT_WARM_DATABASES", "off")
    with TestClient(create_app(frontend_dist=None)) as c:
        assert c.get("/health").status_code == 200
    assert closed == [True]


def test_an_app_given_a_store_leaves_it_open(env, monkeypatch):
    client, _, state = env
    closed = []
    monkeypatch.setattr(state.store, "close", lambda: closed.append(True))
    with TestClient(client.app):
        pass
    assert closed == []


# -- regressions from the Phase D audit ---------------------------------------------

def test_a_request_id_with_a_trailing_newline_is_replaced():
    from verdict.api.observability import _VALID_ID
    assert _VALID_ID.fullmatch("abc") and not _VALID_ID.fullmatch("abc\n")


@pytest.mark.parametrize("bad", ["https://@example.com", "https://*.example.com"])
def test_cors_origins_with_empty_userinfo_or_wildcards_are_refused(bad):
    with pytest.raises(ValueError):
        cors_origins(bad)


def test_an_unhandled_error_still_gets_the_request_id_and_headers(env, monkeypatch, caplog):
    client, _, state = env
    monkeypatch.setattr(state.store, "list_receipts", lambda *a, **k: 1 / 0)
    with caplog.at_level(logging.ERROR, logger="verdict.api.observability"):
        r = TestClient(client.app, raise_server_exceptions=False).get(
            "/api/receipts", headers={**client.headers, "X-Request-ID": "trace-500"})
    assert r.status_code == 500 and r.json() == {"detail": "Internal Server Error"}
    assert r.headers["x-request-id"] == "trace-500" and _secure(r.headers)
    assert any(getattr(rec, "request_id", "") == "trace-500" for rec in caplog.records)


def test_the_metrics_token_accepts_any_case_of_bearer_and_nothing_else(tmp_path, monkeypatch):
    monkeypatch.setenv("VERDICT_METRICS_TOKEN", "scrape-me")
    client, _, _ = make_env(tmp_path, Store(tmp_path / "a.db"))
    client.headers.pop("Authorization", None)
    assert client.get("/metrics", headers={"Authorization": "bearer scrape-me"}).status_code == 200
    assert client.get("/metrics", headers={"Authorization": "scrape-me"}).status_code == 401
