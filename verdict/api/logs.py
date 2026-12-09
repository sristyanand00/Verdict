"""Server logging: credentials redacted from every record, optional JSON lines.

    install_logging()          # once, at app start (verdict/api/main.py)

Redaction is installed as a log-record factory, so it covers every record made
after install by every logger and handler (uvicorn's included), the formatted
message and any exception traceback. (uvicorn's few startup lines, logged
before the app is imported, hold no credentials.) a provider error that echoes an endpoint URL with a key, or a
database URL with its password, is logged with ``***`` instead
(verdict/redact.py).

VERDICT_LOG_FORMAT=json writes one JSON object per line ({ts, level, logger,
msg, exc}) for log aggregators; the default keeps the plain text format.

What is logged at all: fixed messages and exception types. Request bodies,
SQL results and row values are never logged by Verdict's own code.
"""

from __future__ import annotations

import json
import logging
import os
import traceback
from typing import Any

from verdict.api.observability import REQUEST_ID
from verdict.redact import redact

_STATE = {"installed": False}   # install_logging runs its one-time part once


def _redacted_msg_args(record: logging.LogRecord, redacted: str) -> tuple[Any, tuple]:
    """(msg, args) without the credentials. Each text arg is redacted in place, so
    the args keep their shape (a request URL with ``?access_token=`` still gives
    uvicorn its five values); if the result would still hold something to redact,
    for example a secret split across the format string and an arg, the record
    becomes the fully redacted text with no args."""
    args = record.args
    if isinstance(args, tuple) and args:
        safe = tuple(redact(a) if isinstance(a, str) else a for a in args)
        try:
            formatted = str(record.msg) % safe
        except (TypeError, ValueError):
            formatted = None
        if formatted is not None and redact(formatted) == formatted:
            return record.msg, safe
    return redacted, ()


def _redacting_factory(old: Any):
    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = old(*args, **kwargs)
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001  (a bad format string must not lose the record)
            message = str(record.msg)
        # getMessage() has already merged args into the text, so a secret that only
        # appears after formatting (e.g. a DSN passed as an arg) is caught here.
        # Rewrite msg/args only when redaction changed something: formatters that
        # read record.args themselves (uvicorn's AccessFormatter unpacks exactly
        # five) must keep them, or every request logs a traceback.
        redacted = redact(message)
        if redacted != message:
            record.msg, record.args = _redacted_msg_args(record, redacted)
        record.request_id = REQUEST_ID.get()   # "" outside a request
        if record.exc_info and record.exc_info[0] is not None:
            record.exc_text = redact("".join(traceback.format_exception(*record.exc_info)).rstrip())
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        return record

    return factory


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out = {"ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"), "level": record.levelname,
               "logger": record.name, "msg": redact(record.getMessage())}
        rid = getattr(record, "request_id", "")
        if rid:
            out["request_id"] = rid
        if record.exc_info and not record.exc_text:
            record.exc_text = self.formatException(record.exc_info)
        if record.exc_text:
            out["exc"] = redact(record.exc_text)
        if record.stack_info:
            out["stack"] = redact(record.stack_info)
        return json.dumps(out, ensure_ascii=False)


def install_logging() -> None:
    """Redact every log record from now on; JSON lines if VERDICT_LOG_FORMAT=json. Idempotent."""
    if not _STATE["installed"]:
        logging.setLogRecordFactory(_redacting_factory(logging.getLogRecordFactory()))
        _STATE["installed"] = True
    if os.environ.get("VERDICT_LOG_FORMAT", "").strip().lower() == "json":
        root = logging.getLogger()
        if not root.handlers:
            root.addHandler(logging.StreamHandler())
        # uvicorn's loggers do not propagate to the root: give their handlers the format too.
        for name in ("", "uvicorn", "uvicorn.error", "uvicorn.access"):
            for h in logging.getLogger(name).handlers:
                h.setFormatter(JsonFormatter())
        root.setLevel(os.environ.get("VERDICT_LOG_LEVEL", "INFO").upper())
