"""Client tests with httpx.MockTransport: no server needed.

Run: uv run --directory clients/python pytest
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from verdict_client import (
    AsyncVerdictClient,
    AuthError,
    Conflict,
    ConnectionFailed,
    NotFound,
    PaymentRequired,
    RateLimited,
    ServerError,
    ValidationError,
    VerdictClient,
    VerdictError,
    VerifyRequest,
)
from verdict_client.client import parse_retry_after

KEY = "vk_test_SECRET_abc123"
BASE = "https://verdict.test"

VERIFY_OK = {
    "verification_id": "ver_1", "decision": "REVIEW",
    "summary": "Needs review: contract_filters: required filter missing",
    "reasons": ["contract_filters: required filter missing"],
    "checks": [
        {"name": "read_only_sql", "category": "policy", "status": "passed", "severity": "review", "detail": ""},
        {"name": "contract_filters", "category": "semantic", "status": "failed", "severity": "review",
         "detail": "required filter missing"},
    ],
    "requires_human_review": True, "receipt_id": "rcpt_1", "mode": "deterministic", "latency_ms": 12,
    "a_field_added_later": {"x": 1},
}
ASK_OK = {"ask_id": "a_1", "question": "How many orders?", "database_id": "demo_shop",
          "decision": "ALLOW", "level": "trusted", "answered": True, "credits_charged": 1,
          "answer_text": "42", "sql": "SELECT COUNT(*) FROM orders", "columns": ["n"], "rows": [[42]],
          "row_count": 1, "checks": [{"key": "authorized_columns", "name": "Permitted columns",
                                      "status": "pass", "detail": "", "category": "permission",
                                      "severity": None}],
          "receipt_id": "rcpt_2", "lineage": {"tables": ["orders"]}}
RECEIPT_OK = {"id": "rcpt_1", "user_id": "u_1", "ask_id": None, "decision": "REVIEW",
              "approval_status": "pending", "approved_by": None, "approved_at": None,
              "approval_note": None, "created_at": "2026-12-09T10:00:00Z", "payload_sha256": "ab" * 32,
              "payload": {"receipt_version": 1, "decision": "REVIEW"}}
DATABASES_OK = [{"id": "demo_shop", "name": "DemoShop", "description": "A small shop",
                 "source": "preloaded", "available": True, "tables_count": 5, "engine": "sqlite"}]


class Recorder:
    """A MockTransport handler that records requests and replays canned responses."""

    def __init__(self, *responses: httpx.Response | Callable[[httpx.Request], httpx.Response]):
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        r = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        return r(request) if callable(r) else r

    @property
    def last(self) -> httpx.Request:
        return self.requests[-1]

    def body(self, i: int = -1) -> Any:
        return json.loads(self.requests[i].content)


def make(*responses: Any, **kw: Any) -> tuple[VerdictClient, Recorder, list[float]]:
    rec = Recorder(*responses)
    client = VerdictClient(BASE, api_key=KEY, transport=httpx.MockTransport(rec), **kw)
    slept: list[float] = []
    client._sleep = slept.append  # type: ignore[assignment]
    return client, rec, slept


def ok(data: Any, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=data, headers={"X-Request-ID": "req-1"})


def err(status: int, detail: Any, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(status, json={"detail": detail}, headers={"X-Request-ID": "req-9", **(headers or {})})


# --- each method: URL, method, headers, body ---------------------------------


def test_verify_sends_the_documented_body_with_bearer_key() -> None:
    client, rec, _ = make(ok(VERIFY_OK))
    v = client.verify(question="Net revenue last quarter?", sql="SELECT 1", database_id="demo_shop",
                      metric_ids=["revenue"], mode="deterministic", context={"source": "my_agent"})
    assert rec.last.method == "POST"
    assert str(rec.last.url) == f"{BASE}/v1/verify"
    assert rec.last.headers["Authorization"] == f"Bearer {KEY}"
    assert rec.last.headers["Content-Type"] == "application/json"
    assert rec.body() == {
        "question": "Net revenue last quarter?", "database_id": "demo_shop",
        "candidate": {"type": "sql", "content": "SELECT 1", "metric_ids": ["revenue"]},
        "mode": "deterministic", "context": {"source": "my_agent"},
    }
    assert v.decision == "REVIEW"
    assert v.receipt_id == "rcpt_1"
    assert v.requires_human_review is True
    assert not v.allowed
    assert [c.name for c in v.failed_checks] == ["contract_filters"]
    assert v.checks[0].status == "passed"
    # a field the server adds later is kept, not refused
    assert v.model_extra == {"a_field_added_later": {"x": 1}}


def test_verify_defaults_to_full_mode_like_the_server() -> None:
    client, rec, _ = make(ok({**VERIFY_OK, "mode": "full"}))
    client.verify(question="q", sql="SELECT 1", database_id="d")
    assert rec.body()["mode"] == "full"
    assert rec.body()["candidate"]["metric_ids"] == []
    assert rec.body()["context"] == {}


def test_verify_body_never_has_an_org_field() -> None:
    client, rec, _ = make(ok(VERIFY_OK))
    client.verify(question="q", sql="SELECT 1", database_id="d", mode="deterministic")
    assert not any("org" in k for k in rec.body())


def test_ask_posts_to_api_ask_and_omits_unset_fields() -> None:
    client, rec, _ = make(ok(ASK_OK))
    a = client.ask("How many orders?", database_id="demo_shop")
    assert (rec.last.method, str(rec.last.url)) == ("POST", f"{BASE}/api/ask")
    assert rec.last.headers["Authorization"] == f"Bearer {KEY}"
    assert rec.body() == {"question": "How many orders?", "database_id": "demo_shop", "mode": "auto"}
    assert a.answer_text == "42"
    assert a.rows == [[42]]
    assert a.checks[0].status == "pass"
    assert a.model_extra is not None and a.model_extra["lineage"] == {"tables": ["orders"]}


def test_get_ask_receipt_and_databases_use_get_and_the_right_paths() -> None:
    client, rec, _ = make(ok(ASK_OK))
    client.get_ask("a_1")
    assert (rec.last.method, str(rec.last.url)) == ("GET", f"{BASE}/api/asks/a_1")

    client, rec, _ = make(ok(RECEIPT_OK))
    r = client.receipt("rcpt_1")
    assert (rec.last.method, str(rec.last.url)) == ("GET", f"{BASE}/api/receipts/rcpt_1")
    assert rec.last.headers["Authorization"] == f"Bearer {KEY}"
    assert rec.last.content == b""
    assert r.approval_status == "pending" and r.payload["receipt_version"] == 1

    client, rec, _ = make(ok(DATABASES_OK))
    dbs = client.databases()
    assert (rec.last.method, str(rec.last.url)) == ("GET", f"{BASE}/api/databases")
    assert [d.id for d in dbs] == ["demo_shop"] and dbs[0].tables_count == 5


def test_ids_are_escaped_in_paths() -> None:
    client, rec, _ = make(ok(RECEIPT_OK))
    client.receipt("../admin/stats")
    assert rec.last.url.raw_path == b"/api/receipts/..%2Fadmin%2Fstats"


def test_trailing_slash_in_base_url_is_ignored() -> None:
    rec = Recorder(ok(DATABASES_OK))
    client = VerdictClient(BASE + "/", api_key=KEY, transport=httpx.MockTransport(rec))
    client.databases()
    assert str(rec.last.url) == f"{BASE}/api/databases"


# --- request models ----------------------------------------------------------


def test_request_models_forbid_unknown_fields() -> None:
    with pytest.raises(Exception, match="org_id"):
        VerifyRequest.model_validate({"question": "q", "database_id": "d", "org_id": "other",
                                      "candidate": {"type": "sql", "content": "SELECT 1"}})


def test_bad_mode_is_refused_before_sending() -> None:
    client, rec, _ = make(ok(VERIFY_OK))
    with pytest.raises(ValidationError, match="mode"):
        client.verify(question="q", sql="SELECT 1", database_id="d", mode="fast")  # type: ignore[arg-type]
    assert rec.requests == []


# --- errors ------------------------------------------------------------------


@pytest.mark.parametrize(("status", "exc"), [
    (401, AuthError), (403, AuthError), (402, PaymentRequired), (404, NotFound), (409, Conflict),
    (422, ValidationError), (429, RateLimited), (500, ServerError), (503, ServerError),
    (504, ServerError), (400, VerdictError),
])
def test_each_status_maps_to_its_exception(status: int, exc: type[VerdictError]) -> None:
    client, _, _ = make(err(status, "something went wrong"), max_retries=0)
    with pytest.raises(exc) as info:
        client.databases()
    e = info.value
    assert e.status_code == status
    assert e.detail == "something went wrong"
    assert e.request_id == "req-9"
    assert "something went wrong" in str(e) and "req-9" in str(e)


def test_validation_error_lists_the_fields() -> None:
    detail = [{"loc": ["body", "candidate", "content"], "msg": "String should have at least 1 character",
               "type": "string_too_short"}]
    client, _, _ = make(err(422, detail))
    with pytest.raises(ValidationError, match=r"candidate\.content: String should have"):
        client.verify(question="q", sql="", database_id="d")


def test_contract_style_detail_dict_is_readable() -> None:
    client, _, _ = make(err(422, {"message": "contract does not fit", "problems": ["unknown column: x"]}))
    with pytest.raises(ValidationError, match="contract does not fit: unknown column: x"):
        client.databases()


def test_key_never_appears_in_errors_even_if_the_server_echoes_it() -> None:
    for status in (401, 403, 404, 409, 422, 429, 500, 503):
        client, _, _ = make(err(status, f"bad token {KEY}"), max_retries=0)
        with pytest.raises(VerdictError) as info:
            client.receipt("rcpt_1")
        e = info.value
        assert KEY not in str(e) and KEY not in repr(e) and KEY not in e.message
        assert KEY not in json.dumps(e.detail)


def test_key_not_in_connection_errors() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"refused, header was {request.headers['Authorization']}")

    client, _, _ = make(boom)
    with pytest.raises(ConnectionFailed) as info:
        client.databases()
    assert KEY not in str(info.value)


def test_timeout_becomes_connection_failed_with_a_hint() -> None:
    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    client, _, _ = make(slow, timeout=5)
    with pytest.raises(ConnectionFailed, match="within 5 s"):
        client.verify(question="q", sql="SELECT 1", database_id="d")


def test_non_json_success_is_a_clear_error() -> None:
    client, _, _ = make(httpx.Response(200, text="<html>login</html>"))
    with pytest.raises(VerdictError, match="not JSON"):
        client.databases()


def test_repr_hides_the_key() -> None:
    client, _, _ = make(ok(DATABASES_OK))
    assert KEY not in repr(client)
    assert "***" in repr(client)
    assert KEY not in repr(AsyncVerdictClient(BASE, api_key=KEY))


def test_key_is_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("DEBUG")
    client, _, _ = make(err(429, "slow down", {"Retry-After": "0"}), ok(DATABASES_OK))
    client.databases()
    assert caplog.records
    assert KEY not in caplog.text


def test_constructor_checks() -> None:
    with pytest.raises(ValueError, match="base_url"):
        VerdictClient("verdict.test", api_key=KEY)
    with pytest.raises(ValueError, match="api_key"):
        VerdictClient(BASE, api_key="")


# --- retries -----------------------------------------------------------------


def test_retries_429_honouring_retry_after() -> None:
    client, rec, slept = make(err(429, "slow down", {"Retry-After": "3"}), ok(VERIFY_OK))
    v = client.verify(question="q", sql="SELECT 1", database_id="d", mode="deterministic")
    assert v.decision == "REVIEW"
    assert len(rec.requests) == 2
    assert slept == [3.0]
    assert rec.body(0) == rec.body(1)


def test_retries_503_with_backoff_when_no_retry_after() -> None:
    client, rec, slept = make(err(503, "busy"), err(503, "busy"), ok(DATABASES_OK))
    client.databases()
    assert len(rec.requests) == 3
    assert len(slept) == 2 and 1.0 <= slept[0] <= 1.5 and 2.0 <= slept[1] <= 2.5


def test_gives_up_after_max_retries_with_retry_after_on_the_error() -> None:
    client, rec, slept = make(err(429, "slow down", {"Retry-After": "7"}), max_retries=2)
    with pytest.raises(RateLimited) as info:
        client.databases()
    assert len(rec.requests) == 3 and slept == [7.0, 7.0]
    assert info.value.retry_after == 7.0


def test_retry_after_is_capped() -> None:
    client, _, slept = make(err(503, "busy", {"Retry-After": "3600"}), ok(DATABASES_OK), max_retry_wait=30)
    client.databases()
    assert slept == [30.0]


@pytest.mark.parametrize("status", [400, 401, 402, 403, 404, 409, 422, 500, 504])
def test_no_retry_on_other_statuses(status: int) -> None:
    client, rec, slept = make(err(status, "no", {"Retry-After": "1"}), ok(VERIFY_OK))
    with pytest.raises(VerdictError):
        client.verify(question="q", sql="SELECT 1", database_id="d")
    assert len(rec.requests) == 1 and slept == []


def test_parse_retry_after() -> None:
    assert parse_retry_after("5") == 5.0
    assert parse_retry_after("1.5") == 1.5
    assert parse_retry_after(None) is None
    assert parse_retry_after("soon") is None
    assert parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT") == 0.0     # in the past
    later = parse_retry_after("Fri, 31 Dec 2100 23:59:59 GMT")
    assert later is not None and later > 0


# --- async -------------------------------------------------------------------


def amake(*responses: Any, **kw: Any) -> tuple[AsyncVerdictClient, Recorder, list[float]]:
    rec = Recorder(*responses)
    client = AsyncVerdictClient(BASE, api_key=KEY, transport=httpx.MockTransport(rec), **kw)
    slept: list[float] = []

    async def fake_sleep(s: float) -> None:
        slept.append(s)

    client._sleep = fake_sleep  # type: ignore[assignment]
    return client, rec, slept


def test_async_client_has_the_same_methods_and_models() -> None:
    async def run() -> None:
        client, rec, _ = amake(ok(VERIFY_OK))
        async with client:
            v = await client.verify(question="q", sql="SELECT 1", database_id="d", mode="deterministic")
        assert v.decision == "REVIEW"
        assert (rec.last.method, str(rec.last.url)) == ("POST", f"{BASE}/v1/verify")
        assert rec.last.headers["Authorization"] == f"Bearer {KEY}"
        assert rec.body()["candidate"] == {"type": "sql", "content": "SELECT 1", "metric_ids": []}

        client, rec, _ = amake(ok(ASK_OK))
        assert (await client.ask("How many orders?")).ask_id == "a_1"
        assert rec.body() == {"question": "How many orders?", "mode": "auto"}

        client, rec, _ = amake(ok(RECEIPT_OK))
        assert (await client.receipt("rcpt_1")).id == "rcpt_1"
        assert str(rec.last.url) == f"{BASE}/api/receipts/rcpt_1"

        client, rec, _ = amake(ok(ASK_OK))
        assert (await client.get_ask("a_1")).ask_id == "a_1"

        client, rec, _ = amake(ok(DATABASES_OK))
        assert [d.id for d in await client.databases()] == ["demo_shop"]

    asyncio.run(run())


def test_async_retry_and_errors() -> None:
    async def run() -> None:
        client, rec, slept = amake(err(429, "slow", {"Retry-After": "2"}), ok(DATABASES_OK))
        await client.databases()
        assert slept == [2.0] and len(rec.requests) == 2

        client, rec, slept = amake(err(422, f"bad {KEY}"))
        with pytest.raises(ValidationError) as info:
            await client.databases()
        assert len(rec.requests) == 1 and slept == []
        assert KEY not in str(info.value)

    asyncio.run(run())


# --- live (opt-in) -----------------------------------------------------------

LIVE_URL = os.environ.get("VERDICT_SDK_LIVE_URL")
LIVE_KEY = os.environ.get("VERDICT_SDK_LIVE_KEY")


@pytest.mark.skipif(not (LIVE_URL and LIVE_KEY), reason="set VERDICT_SDK_LIVE_URL and VERDICT_SDK_LIVE_KEY")
def test_live_deterministic_verify() -> None:
    """Calls a real server. Database and SQL: VERDICT_SDK_LIVE_DB (default demo_shop),
    VERDICT_SDK_LIVE_SQL (default a row count of orders)."""
    assert LIVE_URL and LIVE_KEY
    db = os.environ.get("VERDICT_SDK_LIVE_DB", "demo_shop")
    sql = os.environ.get("VERDICT_SDK_LIVE_SQL", "SELECT COUNT(*) AS n FROM orders")
    with VerdictClient(LIVE_URL, api_key=LIVE_KEY, timeout=60) as client:
        assert db in [d.id for d in client.databases()]
        v = client.verify(question="How many orders are there?", sql=sql, database_id=db,
                          mode="deterministic", context={"source": "verdict-client-live-test"})
        assert v.decision in ("ALLOW", "REVIEW", "BLOCK")
        assert v.mode == "deterministic" and v.checks
        r = client.receipt(v.receipt_id)
        assert r.id == v.receipt_id and r.decision == v.decision
        with pytest.raises(NotFound):
            client.receipt("rcpt_does_not_exist")
