"""The trust decision: ALLOW, REVIEW or BLOCK, from checks. Deterministic.

    decision = decide(checks)        # -> TrustDecision("REVIEW", reasons=[...], ...)

Every piece of evidence is a ``Check`` with a category (policy, permission,
semantic, execution, invariant, agent, evidence), a status (passed, failed,
skipped) and, when it fails, a severity:

    block   a hard policy or safety rule failed: never run, never release
    review  the evidence is incomplete, ambiguous, conflicting or wrong

Rules, in order:

    1. any failed check with severity "block"                 -> BLOCK
    2. any other failed check                                  -> REVIEW
    3. a required check that is missing or skipped (not run)   -> REVIEW
    4. otherwise                                               -> ALLOW

Nothing is counted or voted: one failed check decides, however many pass.
Agents add evidence like any other source (their outputs become checks); they
can move a decision to REVIEW, never to ALLOW on their own. A trust *score* is
deliberately absent: the checks and their details are the explanation.

This replaced agreement voting (now verdict/eval/legacy/agreement.py, offline evaluation only).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field
from typing import Literal

Decision = Literal["ALLOW", "REVIEW", "BLOCK"]
Status = Literal["passed", "failed", "skipped"]
Severity = Literal["block", "review"]
Category = Literal["policy", "permission", "semantic", "execution", "invariant", "agent", "evidence"]

#: Version of these rules; receipts record it.
DECISION_RULES_VERSION = "trust-v1"

#: Checks that must have run and passed for ALLOW. A question that uses an
#: approved metric adds the semantic checks (see required_checks).
REQUIRED_FOR_ALLOW = (
    "read_only_sql", "allowed_functions", "authorized_tables", "authorized_columns", "joins", "query_bounds",
    "tautologies", "execution_ok", "non_empty_result",
)


@dataclass(frozen=True)
class Check:
    name: str
    category: Category
    status: Status
    severity: Severity = "review"      # what a failure means; ignored unless status == "failed"
    detail: str = ""

    def as_dict(self) -> dict:
        return asdict(self)


def passed(name: str, category: Category, detail: str = "") -> Check:
    return Check(name, category, "passed", detail=detail)


def failed(name: str, category: Category, detail: str, severity: Severity = "review") -> Check:
    return Check(name, category, "failed", severity, detail)


def skipped(name: str, category: Category, detail: str = "") -> Check:
    return Check(name, category, "skipped", detail=detail)


@dataclass(frozen=True)
class TrustDecision:
    decision: Decision
    reasons: tuple[str, ...]
    checks: tuple[Check, ...]
    missing: tuple[str, ...] = field(default=())
    rules_version: str = DECISION_RULES_VERSION

    @property
    def requires_human_review(self) -> bool:
        return self.decision == "REVIEW"

    def as_dict(self) -> dict:
        return {"decision": self.decision, "reasons": list(self.reasons),
                "checks": [c.as_dict() for c in self.checks], "missing": list(self.missing),
                "rules_version": self.rules_version}


def required_checks(uses_metrics: bool, extra: Iterable[str] = ()) -> tuple[str, ...]:
    semantic = ("contract_expression", "contract_filters", "contract_dimensions") if uses_metrics else ()
    return (*REQUIRED_FOR_ALLOW, *semantic, *extra)


def decide(checks: Sequence[Check], required: Iterable[str] = REQUIRED_FOR_ALLOW) -> TrustDecision:
    """ALLOW / REVIEW / BLOCK from ``checks`` (see the module docstring).

    A name appearing twice is judged by its worst result: one failure is not
    hidden by a pass of the same name.
    """
    checks = tuple(checks)
    blocks = [c for c in checks if c.status == "failed" and c.severity == "block"]
    reviews = [c for c in checks if c.status == "failed" and c.severity != "block"]
    # A name counts as passed only if every check of that name passed: a failed
    # or skipped one of the same name is not hidden by a pass.
    ran_ok = {c.name for c in checks if c.status == "passed"} - {c.name for c in checks if c.status != "passed"}
    missing = tuple(n for n in required if n not in ran_ok and n not in {c.name for c in blocks + reviews})

    def why(cs: list[Check]) -> list[str]:
        return [f"{c.name}: {c.detail}" if c.detail else c.name for c in cs]

    if blocks:
        return TrustDecision("BLOCK", tuple(why(blocks) + why(reviews)), checks, missing)
    if reviews or missing:
        reasons = why(reviews) + [f"{n}: not run" for n in missing]
        return TrustDecision("REVIEW", tuple(reasons), checks, missing)
    return TrustDecision("ALLOW", (), checks, missing)
