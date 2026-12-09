"""Credentials never reach logs or agent errors; error responses carry no internals."""

from __future__ import annotations

import json
import logging

import pytest
from verdict.agents.context import build_context
from verdict.api.logs import JsonFormatter, install_logging
from verdict.redact import redact
from verdict.store.vectors import Principal

SECRETS = [
    ("postgresql://verdict_app:s3cr3t-pw@db:5432/verdict", "s3cr3t-pw"),
    ("host=db user=app password=hunter22 dbname=v", "hunter22"),
    ("Authorization: Bearer abc.def.ghi-123", "abc.def.ghi-123"),
    ("key vk_AbCdEfGhIjKlMnOpQrSt was revoked", "vk_AbCdEfGhIjKlMnOpQrSt"),
    ("openai rejected sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789ab", "sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789ab"),
    ("retry with key=sk-live-ABCDEFGHIJKLMNOP99", "sk-live-ABCDEFGHIJKLMNOP99"),
    ("https://generativelanguage.googleapis.com/v1?key=AIzaSyA1234567890abcdefghij", "AIzaSyA1234567890abcdefghij"),
    ("groq gsk_ABCDEFGHIJKLMNOP1234 quota", "gsk_ABCDEFGHIJKLMNOP1234"),
    ('{"api_key": "zzz-123-secret"}', "zzz-123-secret"),
    ('{"password": "p@ss w0rd"}', "p@ss w0rd"),
    ("client_secret=abcdef123456", "abcdef123456"),
    ("VERDICT_DB_PASSWORD=Short1", "Short1"),
    ("auth_token: tok_9f8e7d6c5b", "tok_9f8e7d6c5b"),
    ("Authorization: Basic dXNlcjpwYXNzd29yZA==", "dXNlcjpwYXNzd29yZA=="),
    ("GET /cb?access_token=abc123xyz&x=1", "abc123xyz"),
    ("postgresql://app:p@ss@db:5432/v", "p@ss"),
    ("postgresql://:onlypw@db/v", "onlypw"),
    ("push with ghp_ABCDEFGHIJKLMNOPQRSTUVWX1234", "ghp_ABCDEFGHIJKLMNOPQRSTUVWX1234"),
    ("aws AKIAABCDEFGHIJKLMNOP denied", "AKIAABCDEFGHIJKLMNOP"),
    ("hub hf_ABCDEFGHIJKLMNOPQRSTUV", "hf_ABCDEFGHIJKLMNOPQRSTUV"),
]


@pytest.mark.parametrize("text, secret", SECRETS)
def test_redact_removes_credentials(text, secret):
    assert secret not in redact(text) and "***" in redact(text)


@pytest.mark.parametrize("text", [
    "SELECT COUNT(*) FROM orders WHERE status = 'delivered' -- 42 rows, token count 7",
    '{"token_count": 42, "secret": false, "token": 7}',
    "slug sk-customer-orders-2026 and table secretary_notes",
    "http://localhost:8000/health",
    "monkey=bananas123 and primary key = order_id",
])
def test_redact_leaves_ordinary_text_alone(text):
    assert redact(text) == text


def test_log_records_and_tracebacks_are_redacted(caplog):
    install_logging()
    log = logging.getLogger("verdict.api")
    with caplog.at_level(logging.WARNING):
        log.warning("db %s down", "postgresql://u:topsecret@h/d")
        try:
            raise RuntimeError("provider said: Bearer live-token-999 is invalid")
        except RuntimeError:
            log.exception("model not reachable")
    text = caplog.text + "".join(r.exc_text or "" for r in caplog.records)
    assert "topsecret" not in text and "live-token-999" not in text and "***" in text


def test_json_log_lines():
    install_logging()
    record = logging.getLogger("verdict.api").makeRecord(
        "verdict.api", logging.ERROR, __file__, 1, "dsn %s", ("password=pw123",), None)
    line = json.loads(JsonFormatter().format(record))
    assert line["level"] == "ERROR" and "pw123" not in line["msg"]


def test_agent_errors_in_answers_are_redacted():
    import asyncio

    from verdict.agents.pipeline import Providers, run_pipeline
    from verdict.agents.provider import ScriptedProvider

    def boom(prompt):
        raise ConnectionError("POST https://u:apipass@llm.example/v1 failed, key=sk-live-ABCDEFGHIJKLMNOP99")

    ctx = build_context(question="How many?", database_id="t", dialect="sqlite",
                        principal=Principal(org_id="o", user_id="u"), tables={"t": ["a"]})
    res = asyncio.run(run_pipeline(ctx, Providers.same(ScriptedProvider(boom)), lambda q: None))
    errors = " ".join(c.error or "" for c in res.calls)
    assert "apipass" not in errors and "sk-live-ABCDEFGHIJKLMNOP99" not in errors and "ConnectionError" in errors


def test_server_errors_do_not_show_internals(env, monkeypatch):
    client, _, _ = env
    import verdict.api.routes.ask as ask_route

    def explode(*a, **k):
        raise RuntimeError("postgresql://app:dbpass@db/verdict exploded")
    monkeypatch.setattr(ask_route, "run_trust", explode)
    r = client.post("/api/ask", json={"question": "q", "database_id": "tiny", "model": "fixed"})
    assert r.status_code == 500 and "dbpass" not in r.text and "postgresql" not in r.text


def _access_record(*args):
    """A record shaped like uvicorn's access log: five positional args."""
    return logging.getLogger("uvicorn.access").makeRecord(
        "uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d', args, None)


def test_uvicorn_access_lines_format_without_traceback():
    from uvicorn.logging import AccessFormatter

    install_logging()
    record = _access_record("127.0.0.1:5000", "GET", "/api/health", "1.1", 200)
    assert len(record.args) == 5   # kept intact for AccessFormatter to unpack
    line = AccessFormatter(fmt='%(client_addr)s - "%(request_line)s" %(status_code)s',
                           use_colors=False).format(record)
    assert line == '127.0.0.1:5000 - "GET /api/health HTTP/1.1" 200 OK'


def test_secret_in_an_access_line_is_redacted_and_still_formats():
    from uvicorn.logging import AccessFormatter

    install_logging()
    record = _access_record("127.0.0.1:5000", "GET", "/cb?access_token=abc123xyz", "1.1", 200)
    assert len(record.args) == 5 and "abc123xyz" not in record.getMessage()
    line = AccessFormatter(fmt='%(client_addr)s - "%(request_line)s" %(status_code)s',
                           use_colors=False).format(record)
    assert "abc123xyz" not in line and line.startswith('127.0.0.1:5000 - "GET /cb?access_token=***')


def test_secret_split_across_format_and_args_is_redacted():
    install_logging()
    record = logging.getLogger("verdict.api").makeRecord(
        "verdict.api", logging.WARNING, __file__, 1, "Authorization: Bearer %s", ("live-token-999",), None)
    assert "live-token-999" not in record.getMessage() and "***" in record.getMessage()
