"""The audit receipt of one trust decision.

A receipt records what the decision rested on, with hashes in place of raw
data wherever a hash is enough: the question, the SQL and the returned rows are
hashed (the rows are never stored); versions, checks and the decision are
stored as they are. Anyone holding the original question, SQL or result can
re-hash it and compare.

The store keeps receipts immutable (database triggers) and org-scoped (RLS on
PostgreSQL); ``payload_sha256`` covers the whole payload.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from verdict.engine.trust import TrustDecision
from verdict.verifier.types import ExecutionResult

RECEIPT_VERSION = 1


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=True)


def sha256(obj: Any) -> str:
    text = obj if isinstance(obj, str) else canonical_json(obj)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def schema_sha256(schema: Mapping[str, Iterable[str]]) -> str:
    """Hash of the schema the agents and validators saw (tables and columns, sorted)."""
    return sha256({t.lower(): sorted(c.lower() for c in cols) for t, cols in schema.items()})


def build_receipt(
    *,
    org_id: str,
    user_id: str,
    database_id: str,
    dialect: str,
    question: str,
    schema: Mapping[str, Iterable[str]],
    policy: Mapping[str, Any],
    contracts: Sequence[Mapping[str, Any]],
    calls: Sequence[Mapping[str, Any]],
    sql: str | None,
    execution: ExecutionResult | None,
    decision: TrustDecision,
    challenger_view_sha256: str | None = None,
) -> dict:
    """``contracts``: [{metric_id, version, contract}] given to the agents and validators.
    ``calls``: AgentCall dicts (agent, provider, prompt_version, prompt_sha256, ...)."""
    return {
        "receipt_version": RECEIPT_VERSION,
        "requester": {"org_id": org_id, "user_id": user_id},
        "database_id": database_id,
        "dialect": dialect,
        "question_sha256": sha256(question),
        "schema_sha256": schema_sha256(schema),
        "policy_sha256": sha256(dict(policy)),
        "contracts": [{"metric_id": c["metric_id"], "version": c["version"], "sha256": sha256(c["contract"])}
                      for c in contracts],
        "agents": [{k: c.get(k) for k in ("agent", "provider", "prompt_version", "prompt_sha256", "attempts", "ok",
                                          "output_sha256", "transient_retries")}
                   for c in calls],
        "challenger_view_sha256": challenger_view_sha256,
        "sql_sha256": sha256(sql) if sql else None,
        "result": None if execution is None else {
            "status": execution.status, "row_count": len(execution.rows), "truncated": execution.truncated,
            "columns": list(execution.columns), "rows_sha256": sha256([list(r) for r in execution.rows]),
        },
        "checks": [c.as_dict() for c in decision.checks],
        "decision": decision.decision,
        "reasons": list(decision.reasons),
        "rules_version": decision.rules_version,
    }
