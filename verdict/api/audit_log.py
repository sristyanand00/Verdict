"""Audit events: who changed configuration, approved something, called a model or read a database.

``audit(...)`` writes one row to ``audit_events`` (append-only; on PostgreSQL a
trigger refuses changes and deletes outside the retention purge, and row-level
security keeps each org's events to itself). ``detail`` must hold ids, counts,
outcomes and model names only: never a credential, a question, SQL text or a
result row. ``safe_detail`` drops anything else as a second wall.

Writing an audit event never fails the action it records: a failed write is
logged (type only) and counted, so an audit outage is visible without taking
the product down.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from typing import Any

from verdict.api.observability import METRICS, REQUEST_ID
from verdict.redact import redact

log = logging.getLogger(__name__)

#: Keys allowed in ``detail``: ids, names, counts, outcomes. Anything else is dropped.
_ALLOWED_KEYS = frozenset({
    "id", "name", "engine", "version", "status", "decision", "database_id", "receipt_id", "ask_id",
    "profile_id", "connection_id", "metric_id", "role", "member_id", "key_id", "suite", "evaluation_id",
    "agents", "roster_source", "independence", "rows", "elapsed_ms", "ok", "error_type", "reason",
    "from_version", "to_version", "count", "accuracy", "false_allow_rate", "security_violations", "mode",
    "adapter_model", "training_run", "authorized_by", "authorized_at",
    "provider", "domain",   # single sign-on: the provider id and an org's email domain
})
#: Keys allowed inside list items (e.g. one entry per agent call).
_ALLOWED_ITEM_KEYS = frozenset({"agent", "model", "ok", "retries", "ms", "role", "vendor", "id", "name"})


def _scalar(v: Any) -> tuple[bool, Any]:
    """(keep, value): strings with credentials removed and cut to 200 characters, finite numbers,
    booleans and None. Anything else is dropped, never stringified."""
    if v is None or isinstance(v, bool):
        return True, v
    if isinstance(v, int):
        return True, v
    if isinstance(v, float):
        return (True, v) if math.isfinite(v) else (False, None)
    if isinstance(v, str):
        return True, redact(v)[:200]
    return False, None


def safe_detail(detail: Mapping[str, Any] | None) -> dict:
    out: dict[str, Any] = {}
    for k, v in (detail or {}).items():
        if k not in _ALLOWED_KEYS:
            continue
        if isinstance(v, list):
            items: list[Any] = []
            for x in v[:20]:
                if isinstance(x, dict):
                    items.append({kk: sv for kk, vv in x.items() if kk in _ALLOWED_ITEM_KEYS
                                  for keep, sv in [_scalar(vv)] if keep})
                else:
                    keep, sx = _scalar(x)
                    if keep:
                        items.append(sx)
            out[k] = items
        else:
            keep, sv = _scalar(v)
            if keep:
                out[k] = sv
    return out


def audit(store: Any, user: Mapping[str, Any] | None, action: str, target: str | None = None,
          detail: Mapping[str, Any] | None = None, *, org_id: str | None = None) -> None:
    """Record ``action`` (e.g. "connection.create") by ``user`` in their org (or ``org_id``)."""
    org = org_id if org_id is not None else (user or {}).get("org_id")
    actor = (user or {}).get("id")
    try:
        store.add_audit_event(org, actor, action, target, safe_detail(detail), REQUEST_ID.get())
    except Exception as e:  # noqa: BLE001  (an audit outage must not fail the action; it is logged and counted)
        log.error("audit event %s not written: %s", action, type(e).__name__)
        METRICS.inc("verdict_audit_write_failures_total", ())
