"""Request IDs, security headers, CORS checks and Prometheus metrics.

* ``ObservabilityMiddleware`` gives every request an ``X-Request-ID`` (a valid
  one sent by the caller is kept, otherwise a new one), puts it on the response
  and on every log record of the request (``request_id`` in JSON logs), adds the
  security headers, and counts the request for ``/metrics``.
* ``METRICS`` is a small in-process registry rendered in the Prometheus text
  format. Labels are fixed vocabularies only (method, route template, status
  class, decision, agent outcome): never a path with ids in it, a question, SQL,
  a user or an org.
* ``cors_origins`` refuses a wildcard or malformed CORS origin at startup.
"""

from __future__ import annotations

import contextvars
import logging
import re
import threading
import time
import uuid
from collections.abc import Iterable, Mapping
from urllib.parse import urlsplit

from starlette.types import ASGIApp, Message, Receive, Scope, Send

#: The current request's id, for log records (verdict/api/logs.py).
REQUEST_ID: contextvars.ContextVar[str] = contextvars.ContextVar("verdict_request_id", default="")

log = logging.getLogger(__name__)

_VALID_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")

SECURITY_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
)

#: Request-duration histogram buckets, in seconds (asks take seconds; most calls milliseconds).
#: Up to 300 s so an ask's p95 can be compared with its budget (VERDICT_ASK_TIMEOUT_S, default 180).
BUCKETS: tuple[float, ...] = (0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 90.0, 120.0, 180.0, 300.0)


def _escape(v: str) -> str:
    return v.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _labels(names: tuple[str, ...], values: tuple[str, ...]) -> str:
    if not names:
        return ""
    return "{" + ",".join(f'{n}="{_escape(v)}"' for n, v in zip(names, values, strict=True)) + "}"


class Metrics:
    """Counters and one histogram, thread-safe. Rendered by ``render``."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[str, dict[tuple[str, ...], float]] = {}
        self._hist: dict[tuple[str, ...], list[float]] = {}     # route -> [bucket counts..., sum, count]

    def inc(self, name: str, labels: tuple[str, ...], by: float = 1.0) -> None:
        with self._lock:
            series = self._counters.setdefault(name, {})
            series[labels] = series.get(labels, 0.0) + by

    def observe(self, route: str, seconds: float) -> None:
        with self._lock:
            h = self._hist.setdefault((route,), [0.0] * (len(BUCKETS) + 2))
            for i, b in enumerate(BUCKETS):
                if seconds <= b:
                    h[i] += 1
            h[-2] += seconds
            h[-1] += 1

    def value(self, name: str, labels: tuple[str, ...]) -> float:
        with self._lock:
            return self._counters.get(name, {}).get(labels, 0.0)

    def reset(self) -> None:
        with self._lock:
            self._counters.clear()
            self._hist.clear()

    def render(self, pool: Mapping[str, int] | None = None) -> str:
        out: list[str] = []
        with self._lock:
            for name, (help_text, label_names) in COUNTERS.items():
                out.append(f"# HELP {name} {help_text}")
                out.append(f"# TYPE {name} counter")
                for labels, v in sorted(self._counters.get(name, {}).items()):
                    out.append(f"{name}{_labels(label_names, labels)} {v:g}")
            hname = "verdict_http_request_duration_seconds"
            out.append(f"# HELP {hname} Time to answer a request, by route template.")
            out.append(f"# TYPE {hname} histogram")
            for (route,), h in sorted(self._hist.items()):
                for i, b in enumerate(BUCKETS):
                    out.append(f'{hname}_bucket{{route="{_escape(route)}",le="{b:g}"}} {h[i]:g}')
                out.append(f'{hname}_bucket{{route="{_escape(route)}",le="+Inf"}} {h[-1]:g}')
                out.append(f'{hname}_sum{{route="{_escape(route)}"}} {h[-2]:.6f}')
                out.append(f'{hname}_count{{route="{_escape(route)}"}} {h[-1]:g}')
        for key, (gname, help_text) in POOL_GAUGES.items():
            if pool and key in pool:
                out += [f"# HELP {gname} {help_text}", f"# TYPE {gname} gauge", f"{gname} {pool[key]}"]
        return "\n".join(out) + "\n"


#: name -> (help, label names). Only these are rendered.
COUNTERS: dict[str, tuple[str, tuple[str, ...]]] = {
    "verdict_http_requests_total": ("HTTP requests, by method, route template and status class.",
                                    ("method", "route", "status")),
    "verdict_trust_decisions_total": ("Trust-engine decisions (ALLOW, REVIEW, BLOCK).", ("decision",)),
    "verdict_agent_calls_total": ("Agent (LLM) calls, by agent and outcome (ok, error, timeout, cancelled).",
                                  ("agent", "outcome")),
    "verdict_agent_seconds_total": ("Time spent in agent calls, by agent (divide by calls for the mean).",
                                    ("agent",)),
    "verdict_db_queries_total": ("Queries run on customer databases, by engine and outcome.", ("engine", "outcome")),
    "verdict_db_query_seconds_total": ("Time spent running customer-database queries, by engine.", ("engine",)),
    "verdict_audit_write_failures_total": ("Audit events that could not be written.", ()),
    "verdict_asks_cancelled_total": ("Asks stopped before a verdict, by reason (client gone, deadline passed).",
                                     ("reason",)),
}

#: psycopg_pool get_stats() key -> (gauge, help). PostgreSQL only.
POOL_GAUGES: dict[str, tuple[str, str]] = {
    "pool_min": ("verdict_db_pool_min", "Connections the app-database pool keeps open."),
    "pool_max": ("verdict_db_pool_max", "Most connections the pool opens."),
    "pool_size": ("verdict_db_pool_size", "Connections open now (lent or idle)."),
    "pool_available": ("verdict_db_pool_available", "Idle connections ready to lend."),
    "requests_waiting": ("verdict_db_pool_requests_waiting", "Requests waiting for a connection."),
    "requests_errors": ("verdict_db_pool_requests_errors", "Requests that got no connection (timeout or error)."),
}

METRICS = Metrics()

#: Agent names that may appear as a label; anything else is counted as "other".
_AGENTS = {"primary_analyst", "independent_challenger", "independent_challenger_review",
           "evidence_verifier", "external_candidate"}


def record_trust_run(decision: str, calls: Iterable[object]) -> None:
    """Count one trust-engine run: its decision and each agent call's outcome."""
    METRICS.inc("verdict_trust_decisions_total", (decision if decision in ("ALLOW", "REVIEW", "BLOCK") else "other",))
    _record_calls(calls)


def record_cancelled_run(calls: Iterable[object]) -> None:
    """Count the agent calls of a run cancelled before a verdict (no decision is counted)."""
    _record_calls(calls)


def record_cancelled_ask(reason: str) -> None:
    """Count one ask stopped before a verdict: ``client`` (went away) or ``deadline``."""
    METRICS.inc("verdict_asks_cancelled_total", (reason if reason in ("client", "deadline") else "other",))


def _call_outcome(error: str) -> str:
    e = error.lower()
    if not e:
        return "ok"
    if e == "cancelled" or e.endswith(": cancelled"):
        return "cancelled"
    return "timeout" if "timeout" in e or "timed out" in e else "error"


def _record_calls(calls: Iterable[object]) -> None:
    for c in calls:
        agent = str(getattr(c, "agent", "other"))
        outcome = _call_outcome(str(getattr(c, "error", "") or ""))
        METRICS.inc("verdict_agent_calls_total", (agent if agent in _AGENTS else "other", outcome))
        started, finished = getattr(c, "started_at", None), getattr(c, "finished_at", None)
        if isinstance(started, (int, float)) and isinstance(finished, (int, float)) and finished >= started:
            METRICS.inc("verdict_agent_seconds_total", (agent if agent in _AGENTS else "other",), finished - started)


def record_db_query(engine: str, status: str, elapsed_ms: float | None) -> None:
    """Count one query on a customer database (engine is a fixed name, status ok/blocked/timeout/error)."""
    engine = engine if engine in ("sqlite", "duckdb", "postgres", "snowflake", "bigquery", "databricks") else "other"
    METRICS.inc("verdict_db_queries_total", (engine, status if status in ("ok", "blocked", "timeout", "error",
                                                                        "crashed") else "other"))
    if elapsed_ms:
        METRICS.inc("verdict_db_query_seconds_total", (engine,), elapsed_ms / 1000)


def _status_class(code: int) -> str:
    return f"{code // 100}xx"


def route_template(scope: Scope) -> str:
    """The matched route as a template ("/api/receipts/{receipt_id}"), never the raw path.

    Included routers keep their own relative template, so the router prefix is
    recovered from the request path: what is left after removing the part the
    route matched (its template with the actual path values put in).
    """
    route = scope.get("route")
    inner = getattr(route, "path_format", None) or getattr(route, "path", None)
    if not inner:
        return "unmatched"
    path = scope.get("path", "")
    rendered = inner
    for name, value in (scope.get("path_params") or {}).items():
        rendered = rendered.replace("{" + name + "}", str(value))
    if rendered and path.endswith(rendered):
        return path[: len(path) - len(rendered)] + inner
    return inner


class ObservabilityMiddleware:
    """Request id, security headers and request metrics, as plain ASGI (no body buffering)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        sent = dict(scope.get("headers") or []).get(b"x-request-id", b"").decode("latin-1")
        rid = sent if _VALID_ID.fullmatch(sent) else uuid.uuid4().hex   # fullmatch: no trailing newline
        token = REQUEST_ID.set(rid)
        status = 500
        start = time.perf_counter()

        async def send_wrapper(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = list(message.get("headers") or [])
                present = {k.lower() for k, _ in headers}
                headers.append((b"x-request-id", rid.encode("latin-1")))
                headers += [(k, v) for k, v in SECURITY_HEADERS if k not in present]
                message = {**message, "headers": headers}
            await send(message)

        started = False

        async def tracking_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send_wrapper(message)

        try:
            await self.app(scope, receive, tracking_send)
        except Exception:
            # An error no handler turned into a response. Answered here, not by Starlette's
            # outer error middleware, so the 500 keeps the request id and the security
            # headers and its log line carries the id. The body says nothing about the cause.
            if started:
                raise
            log.exception("unhandled error")
            status = 500
            await send_wrapper({"type": "http.response.start", "status": 500,
                                "headers": [(b"content-type", b"application/json")]})
            await send_wrapper({"type": "http.response.body", "body": b'{"detail":"Internal Server Error"}'})
        finally:
            route = route_template(scope)
            METRICS.inc("verdict_http_requests_total", (scope.get("method", ""), route, _status_class(status)))
            METRICS.observe(route, time.perf_counter() - start)
            REQUEST_ID.reset(token)


def cors_origins(raw: str) -> list[str]:
    """The CORS origins from ``VERDICT_CORS_ORIGINS``, checked.

    Refused: ``*`` (any site could call the API from a visitor's browser), and
    anything that is not exactly ``http(s)://host[:port]`` (no path, no "null").
    """
    origins = [o.strip() for o in raw.split(",") if o.strip()]
    for o in origins:
        if o == "*":
            raise ValueError("VERDICT_CORS_ORIGINS must list origins; '*' would let any website call the API")
        u = urlsplit(o)
        if u.scheme not in ("http", "https") or not u.hostname or u.path not in ("", "/") or u.query \
                or u.fragment or "@" in u.netloc or "*" in u.netloc:
            raise ValueError(f"VERDICT_CORS_ORIGINS: {o!r} is not an origin like https://app.example.com")
    return [o.rstrip("/") for o in origins]
