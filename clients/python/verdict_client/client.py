"""VerdictClient (sync) and AsyncVerdictClient.

Both send ``Authorization: Bearer <api_key>``, retry only 429 and 503 (with
backoff, honouring ``Retry-After``), and turn every other error status into a
:mod:`verdict_client.errors` exception. They share the request building and
response handling below, and the models in :mod:`verdict_client.models`.
"""

from __future__ import annotations

import asyncio
import email.utils
import logging
import random
import time
from datetime import datetime, timezone
from types import TracebackType
from typing import Any, TypeVar
from urllib.parse import quote

import httpx
import pydantic

from verdict_client.errors import (
    ConnectionFailed,
    RateLimited,
    ServerError,
    ValidationError,
    VerdictError,
    error_for_status,
)
from verdict_client.models import (
    AskMode,
    AskRequest,
    AskResult,
    Candidate,
    Database,
    Receipt,
    VerifyMode,
    VerifyRequest,
    VerifyResult,
)

__all__ = ["AsyncVerdictClient", "VerdictClient"]

log = logging.getLogger("verdict_client")

#: Full verification runs the challenger and the evidence verifier; the server
#: stops an ask after 180 s by default, plus up to a minute queueing for a slot.
DEFAULT_TIMEOUT_S = 300.0
DEFAULT_MAX_RETRIES = 2
#: the longest the client waits between two tries, whatever Retry-After says
DEFAULT_MAX_RETRY_WAIT_S = 60.0
RETRY_STATUSES = frozenset({429, 503})

USER_AGENT = "verdict-client-python/0.1.0"

_M = TypeVar("_M", bound=pydantic.BaseModel)


class _Core:
    """Configuration and the logic both clients share (no I/O here)."""

    def __init__(
        self, base_url: str, api_key: str, timeout: float, max_retries: int, max_retry_wait: float,
    ) -> None:
        if not base_url or not base_url.startswith(("http://", "https://")):
            raise ValueError("base_url must start with http:// or https://")
        if not api_key or not api_key.strip():
            raise ValueError("api_key is required")
        if max_retries < 0:
            raise ValueError("max_retries must be 0 or more")
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key.strip()
        self.timeout = timeout
        self.max_retries = max_retries
        self.max_retry_wait = max_retry_wait

    # -- what is sent

    def headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }

    def httpx_timeout(self) -> httpx.Timeout:
        return httpx.Timeout(self.timeout, connect=min(10.0, self.timeout))

    def redact(self, text: str) -> str:
        return text.replace(self._api_key, "***") if self._api_key else text

    def repr(self, cls: str) -> str:
        return f"{cls}(base_url={self.base_url!r}, api_key='***', timeout={self.timeout!r})"

    # -- what comes back

    def retry_delay(self, resp: httpx.Response, attempt: int) -> float | None:
        """Seconds to wait before trying again, or None to stop here."""
        if resp.status_code not in RETRY_STATUSES or attempt >= self.max_retries:
            return None
        after = parse_retry_after(resp.headers.get("Retry-After"))
        if after is None:
            after = min(2.0**attempt, 8.0) + random.uniform(0, 0.5)  # noqa: S311 (jitter, not security)
        return max(0.0, min(after, self.max_retry_wait))

    def result(self, resp: httpx.Response) -> Any:
        if resp.is_success:
            try:
                return resp.json()
            except ValueError:
                raise VerdictError(
                    "The server's answer is not JSON. Is base_url the Verdict server?",
                    status_code=resp.status_code, request_id=resp.headers.get("X-Request-ID"),
                ) from None
        raise self.error(resp)

    def error(self, resp: httpx.Response) -> VerdictError:
        status = resp.status_code
        detail: Any
        try:
            detail = resp.json().get("detail")
        except (ValueError, AttributeError):
            detail = resp.text[:500] or None
        message = self.redact(_message(detail) or resp.reason_phrase or "request failed")
        kw: dict[str, Any] = {"status_code": status, "detail": _redact_any(detail, self.redact),
                              "request_id": resp.headers.get("X-Request-ID")}
        cls = error_for_status(status)
        if cls in (RateLimited, ServerError):
            kw["retry_after"] = parse_retry_after(resp.headers.get("Retry-After"))
        return cls(message, **kw)

    def connection_error(self, e: httpx.HTTPError) -> ConnectionFailed:
        if isinstance(e, httpx.TimeoutException):
            return ConnectionFailed(
                f"No answer from {self.base_url} within {self.timeout:g} s "
                "(full verification can take minutes; raise timeout=)")
        return ConnectionFailed(self.redact(f"Could not reach {self.base_url}: {type(e).__name__}: {e}"))


def parse_retry_after(value: str | None) -> float | None:
    """``Retry-After`` as seconds: a number, or an HTTP date. None when absent or unreadable."""
    if not value:
        return None
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())


def _message(detail: Any) -> str:
    if isinstance(detail, str):
        return detail
    if isinstance(detail, dict):
        msg = str(detail.get("message") or detail)
        problems = detail.get("problems")
        return f"{msg}: {'; '.join(map(str, problems))}" if isinstance(problems, list) else msg
    if isinstance(detail, list):        # FastAPI validation errors
        parts = []
        for item in detail[:5]:
            if isinstance(item, dict):
                loc = ".".join(str(x) for x in item.get("loc", []) if x != "body")
                parts.append(f"{loc}: {item.get('msg', '')}" if loc else str(item.get("msg", "")))
            else:
                parts.append(str(item))
        return "; ".join(parts)
    return "" if detail is None else str(detail)


def _redact_any(value: Any, redact: Any) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [_redact_any(v, redact) for v in value]
    if isinstance(value, dict):
        return {k: _redact_any(v, redact) for k, v in value.items()}
    return value


def _build(model: type[_M], /, **fields: Any) -> _M:
    """A request model, with a client-side mistake raised as our ValidationError."""
    try:
        return model(**fields)
    except pydantic.ValidationError as e:
        problems = "; ".join(f"{'.'.join(map(str, err['loc']))}: {err['msg']}" for err in e.errors())
        raise ValidationError(f"Invalid request: {problems}", detail=e.errors()) from None


def _parse(model: type[_M], data: Any) -> _M:
    try:
        return model.model_validate(data)
    except pydantic.ValidationError as e:
        raise VerdictError(f"Unexpected response shape for {model.__name__}: {e.error_count()} problem(s)") from None


def _verify_body(question: str, sql: str, database_id: str, metric_ids: list[str] | None,
                 mode: VerifyMode, context: dict[str, str] | None) -> dict[str, Any]:
    req = _build(VerifyRequest, question=question, database_id=database_id,
                 candidate=_build(Candidate, content=sql, metric_ids=list(metric_ids or [])),
                 mode=mode, context=dict(context or {}))
    return req.model_dump()


def _ask_body(**fields: Any) -> dict[str, Any]:
    return _build(AskRequest, **fields).model_dump(exclude_none=True)


def _path_id(value: str) -> str:
    if not value:
        raise ValidationError("An id is required.")
    return quote(value, safe="")


class VerdictClient:
    """Synchronous client.

    >>> client = VerdictClient("http://localhost:8000", api_key="vk_...")
    >>> v = client.verify(question="Orders last month?", sql="SELECT COUNT(*) FROM orders",
    ...                   database_id="demo_shop", mode="deterministic")
    >>> v.decision
    'ALLOW'
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout: float = DEFAULT_TIMEOUT_S,
        max_retries: int = DEFAULT_MAX_RETRIES,
        max_retry_wait: float = DEFAULT_MAX_RETRY_WAIT_S,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._core = _Core(base_url, api_key, timeout, max_retries, max_retry_wait)
        self._http = httpx.Client(base_url=self._core.base_url, timeout=self._core.httpx_timeout(),
                                  transport=transport)
        self._sleep = time.sleep

    @property
    def base_url(self) -> str:
        return self._core.base_url

    def __repr__(self) -> str:
        return self._core.repr(type(self).__name__)

    def __enter__(self) -> VerdictClient:
        return self

    def __exit__(self, et: type[BaseException] | None, ev: BaseException | None,
                 tb: TracebackType | None) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def _request(self, method: str, path: str, *, json: Any = None,
                 params: dict[str, Any] | None = None) -> Any:
        attempt = 0
        while True:
            try:
                resp = self._http.request(method, path, json=json, params=params,
                                          headers=self._core.headers())
            except httpx.HTTPError as e:
                raise self._core.connection_error(e) from e
            delay = self._core.retry_delay(resp, attempt)
            if delay is None:
                log.debug("%s %s -> %s", method, path, resp.status_code)
                return self._core.result(resp)
            log.info("%s %s -> %s; retrying in %.1f s", method, path, resp.status_code, delay)
            self._sleep(delay)
            attempt += 1

    def verify(
        self,
        question: str,
        sql: str,
        database_id: str,
        *,
        metric_ids: list[str] | None = None,
        mode: VerifyMode = "full",
        context: dict[str, str] | None = None,
    ) -> VerifyResult:
        """Check another AI's SQL answer: ``POST /v1/verify``.

        ``mode="full"`` also runs Verdict's challenger and evidence verifier (needs a
        model on the server; can take minutes). ``mode="deterministic"`` runs no model.
        """
        body = _verify_body(question, sql, database_id, metric_ids, mode, context)
        return _parse(VerifyResult, self._request("POST", "/v1/verify", json=body))

    def ask(
        self,
        question: str,
        database_id: str | None = None,
        *,
        model: str | None = None,
        thread_id: str | None = None,
        parent_ask_id: str | None = None,
        mode: AskMode = "auto",
    ) -> AskResult:
        """Ask Verdict's own analyst: ``POST /api/ask`` (costs credits when answered)."""
        body = _ask_body(question=question, database_id=database_id, model=model,
                         thread_id=thread_id, parent_ask_id=parent_ask_id, mode=mode)
        return _parse(AskResult, self._request("POST", "/api/ask", json=body))

    def get_ask(self, ask_id: str) -> AskResult:
        """An earlier ask: ``GET /api/asks/{id}``."""
        return _parse(AskResult, self._request("GET", f"/api/asks/{_path_id(ask_id)}"))

    def receipt(self, receipt_id: str) -> Receipt:
        """The immutable receipt of a decision: ``GET /api/receipts/{id}``."""
        return _parse(Receipt, self._request("GET", f"/api/receipts/{_path_id(receipt_id)}"))

    def databases(self) -> list[Database]:
        """Databases the caller's org may use: ``GET /api/databases``."""
        data = self._request("GET", "/api/databases")
        if not isinstance(data, list):
            raise VerdictError("Unexpected response shape for databases: not a list")
        return [_parse(Database, d) for d in data]


class AsyncVerdictClient:
    """Asynchronous client with the same methods as :class:`VerdictClient`.

    >>> async with AsyncVerdictClient("http://localhost:8000", api_key="vk_...") as client:
    ...     v = await client.verify(question=..., sql=..., database_id=..., mode="deterministic")
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout: float = DEFAULT_TIMEOUT_S,
        max_retries: int = DEFAULT_MAX_RETRIES,
        max_retry_wait: float = DEFAULT_MAX_RETRY_WAIT_S,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._core = _Core(base_url, api_key, timeout, max_retries, max_retry_wait)
        self._http = httpx.AsyncClient(base_url=self._core.base_url,
                                       timeout=self._core.httpx_timeout(), transport=transport)
        self._sleep = asyncio.sleep

    @property
    def base_url(self) -> str:
        return self._core.base_url

    def __repr__(self) -> str:
        return self._core.repr(type(self).__name__)

    async def __aenter__(self) -> AsyncVerdictClient:
        return self

    async def __aexit__(self, et: type[BaseException] | None, ev: BaseException | None,
                        tb: TracebackType | None) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _request(self, method: str, path: str, *, json: Any = None,
                       params: dict[str, Any] | None = None) -> Any:
        attempt = 0
        while True:
            try:
                resp = await self._http.request(method, path, json=json, params=params,
                                                headers=self._core.headers())
            except httpx.HTTPError as e:
                raise self._core.connection_error(e) from e
            delay = self._core.retry_delay(resp, attempt)
            if delay is None:
                log.debug("%s %s -> %s", method, path, resp.status_code)
                return self._core.result(resp)
            log.info("%s %s -> %s; retrying in %.1f s", method, path, resp.status_code, delay)
            await self._sleep(delay)
            attempt += 1

    async def verify(
        self,
        question: str,
        sql: str,
        database_id: str,
        *,
        metric_ids: list[str] | None = None,
        mode: VerifyMode = "full",
        context: dict[str, str] | None = None,
    ) -> VerifyResult:
        body = _verify_body(question, sql, database_id, metric_ids, mode, context)
        return _parse(VerifyResult, await self._request("POST", "/v1/verify", json=body))

    async def ask(
        self,
        question: str,
        database_id: str | None = None,
        *,
        model: str | None = None,
        thread_id: str | None = None,
        parent_ask_id: str | None = None,
        mode: AskMode = "auto",
    ) -> AskResult:
        body = _ask_body(question=question, database_id=database_id, model=model,
                         thread_id=thread_id, parent_ask_id=parent_ask_id, mode=mode)
        return _parse(AskResult, await self._request("POST", "/api/ask", json=body))

    async def get_ask(self, ask_id: str) -> AskResult:
        return _parse(AskResult, await self._request("GET", f"/api/asks/{_path_id(ask_id)}"))

    async def receipt(self, receipt_id: str) -> Receipt:
        return _parse(Receipt, await self._request("GET", f"/api/receipts/{_path_id(receipt_id)}"))

    async def databases(self) -> list[Database]:
        data = await self._request("GET", "/api/databases")
        if not isinstance(data, list):
            raise VerdictError("Unexpected response shape for databases: not a list")
        return [_parse(Database, d) for d in data]
