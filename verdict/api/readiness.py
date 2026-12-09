"""Startup configuration checks, the readiness probe, and audit retention.

``startup_problems``: configuration that would make the server run wrongly
(an agent model that does not exist, a policy the deployment roster itself
breaks). A server built from the environment refuses to start with any of them.

``readiness``: may this process take traffic now? The app database answers,
no migration is pending, a model is configured for Ask, and stored connection
settings can be decrypted. GET /ready returns 200 or 503 with booleans only.

``purge_audit_events``: delete audit events older than
VERDICT_AUDIT_RETENTION_DAYS (default 365; 0 keeps them forever). On
PostgreSQL the database also keeps them at least ``audit_retention.min_days``
(default 30, set by the owner of the tables); a shorter setting is refused
there and logged, and nothing is deleted.
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime, timedelta
from typing import Any

from verdict.agents.roster import ROLES, RosterError, resolve_roster
from verdict.store.db import AuditRetentionRefused
from verdict.store.scope import SYSTEM, use_scope

log = logging.getLogger(__name__)


def startup_problems(s: Any) -> list[str]:
    problems: list[str] = []
    for role, mid in s.agent_models.items():
        if role not in ROLES:
            problems.append(f"unknown agent role {role!r}")
        elif s.model(mid) is None:
            problems.append(f"VERDICT_AGENT_{role.upper()}_MODEL names {mid!r}, which is not configured")
    usable = [m for m in s.models if not getattr(m, "arena_only", False)]
    if s.agent_models and usable and not problems:
        try:
            # With the deployment roster complete, the policy must hold for every request.
            roster = resolve_roster(s.model, usable[0], s.agent_models, s.agent_policy, "deployment")
            need = s.agent_policy.independence
            configured = s.agent_models
            same_pair = ("analyst" in configured and "challenger" in configured
                         and configured["analyst"] == configured["challenger"])
            if need != "off" and same_pair:
                problems.append(f"VERDICT_AGENT_INDEPENDENCE={need} but the analyst and challenger are the "
                                "same model; every answer would go to REVIEW")
            elif len(configured) == len(ROLES) and need != "off":
                ids = [getattr(roster.model(r), "id", "?") for r in ROLES]
                if (need == "challenger" and ids[0] == ids[1]) or (need == "all" and len(set(ids)) < 3):
                    problems.append(f"VERDICT_AGENT_INDEPENDENCE={need} but the configured agent models do not "
                                    "meet it; every answer would go to REVIEW")
        except RosterError as e:
            problems.append(f"agent configuration: {e}")
    return problems


def readiness(s: Any) -> tuple[bool, dict[str, bool]]:
    checks: dict[str, bool] = {}
    try:
        checks["database"] = bool(s.store.ok())
    except Exception:  # noqa: BLE001  (a probe reports, never raises)
        checks["database"] = False
    try:
        checks["migrations"] = checks["database"] and not s.store.pending_migrations()
    except Exception:  # noqa: BLE001
        checks["migrations"] = False
    checks["models"] = any(not getattr(m, "arena_only", False) for m in s.models)
    try:
        with use_scope(SYSTEM):               # every org's connections (row-level security needs a scope)
            has_connections = checks["database"] and bool(s.store.all_connections())
    except Exception:  # noqa: BLE001  (unknown means: do not claim the secrets are fine)
        has_connections = s.secretbox is None
    checks["secrets"] = (not has_connections) or s.secretbox is not None
    return all(checks.values()), checks


def purge_audit_events(store: Any, days: int | None = None) -> int:
    keep = int(os.environ.get("VERDICT_AUDIT_RETENTION_DAYS", "365")) if days is None else days
    if keep <= 0:
        return 0
    before = (datetime.now(UTC) - timedelta(days=keep)).isoformat(timespec="seconds")
    try:
        n = store.purge_audit_events(before)
    except AuditRetentionRefused as e:
        log.warning("audit retention: VERDICT_AUDIT_RETENTION_DAYS=%d refused: %s", keep, e)
        return 0
    if n:
        log.info("audit retention: removed %d events older than %d days", n, keep)
    return n
