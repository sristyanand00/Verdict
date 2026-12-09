"""What each agent must return. Strict: unknown fields, wrong types (a string
"false" for a boolean), blank text and missing fields are refused, and nothing
is coerced. Lists are tuples, so an output cannot change after it is recorded
(Agent 2's view is hashed before the comparison). Parse replies with
``model_validate_json``: JSON arrays become tuples there, strict or not."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

_ID = r"^[a-z][a-z0-9_]{0,62}$"

Text = Annotated[str, Field(min_length=1, max_length=2000)]
Item = Annotated[str, Field(min_length=1, max_length=500)]
MetricId = Annotated[str, Field(pattern=_ID)]
Sql = Annotated[str, Field(max_length=20_000)]


def _unique(ids: tuple[str, ...]) -> None:
    if len(set(ids)) != len(ids):
        raise ValueError("metric_ids repeat an id")


class AgentOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, str_strip_whitespace=True)


class AnalystPlan(AgentOutput):
    """Agent 1: how the question is read, and the query that answers it."""

    interpretation: Text
    metric_ids: tuple[MetricId, ...] = Field(max_length=20)
    dimensions: tuple[Item, ...] = Field(max_length=20)
    assumptions: tuple[Item, ...] = Field(max_length=20)
    sql: Sql
    needs_clarification: bool
    clarification_question: Annotated[str, Field(max_length=500)] | None = None

    @model_validator(mode="after")
    def _sql_or_question(self) -> AnalystPlan:
        _unique(self.metric_ids)
        if self.needs_clarification:
            if not (self.clarification_question or "").strip():
                raise ValueError("needs_clarification is true, so clarification_question is required")
        elif not self.sql.strip():
            raise ValueError("sql is required unless needs_clarification is true")
        return self


class ChallengerView(AgentOutput):
    """Agent 2, step 1: its own reading, made before it sees Agent 1's plan."""

    interpretation: Text
    metric_ids: tuple[MetricId, ...] = Field(max_length=20)
    alternative_interpretations: tuple[Item, ...] = Field(max_length=10)
    expected_filters: tuple[Item, ...] = Field(max_length=20)
    risks: tuple[Item, ...] = Field(max_length=20)
    sql: Sql | None = None

    @model_validator(mode="after")
    def _ids(self) -> ChallengerView:
        _unique(self.metric_ids)
        return self


FindingKind = Literal[
    "ambiguity", "missing_filter", "conflicting_definition", "suspicious_join",
    "unsupported_assumption", "other",
]


class Finding(AgentOutput):
    kind: FindingKind
    severity: Literal["info", "warning", "critical"]
    detail: Annotated[str, Field(min_length=1, max_length=1000)]


class ChallengerReview(AgentOutput):
    """Agent 2, step 2: its recorded reading compared with Agent 1's plan."""

    same_question: bool
    findings: tuple[Finding, ...] = Field(max_length=20)
    summary: Text


IssueKind = Literal[
    "unsupported_claim", "mismatched_total", "missing_context", "contract_mismatch",
    "needs_human_review", "other",
]


class Issue(AgentOutput):
    kind: IssueKind
    detail: Annotated[str, Field(min_length=1, max_length=1000)]


class VerifierReport(AgentOutput):
    """Agent 3: is the answer supported by the checks and the returned data?"""

    supported: bool
    answer_summary: Text
    issues: tuple[Issue, ...] = Field(max_length=20)
    needs_human_review: bool
