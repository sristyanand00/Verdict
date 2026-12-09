"""Typed request and response models, mirroring the Verdict API field names.

Request models forbid unknown fields (the server refuses them too). Response
models keep any field the server adds later (``extra="allow"``), so a newer
server does not break an older client; read such fields with
``model.model_extra`` or ``getattr``.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Decision = Literal["ALLOW", "REVIEW", "BLOCK"]
VerifyMode = Literal["full", "deterministic"]
AskMode = Literal["auto", "direct", "investigation"]


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Response(BaseModel):
    model_config = ConfigDict(extra="allow")


# --- requests ---------------------------------------------------------------


class Candidate(_Request):
    """The SQL another AI proposed (``candidate`` of ``POST /v1/verify``)."""

    type: Literal["sql"] = "sql"
    content: str
    #: approved metrics the SQL claims to compute; their contracts are then checked
    metric_ids: list[str] = Field(default_factory=list)


class VerifyRequest(_Request):
    """Body of ``POST /v1/verify``. There is no org field: the org comes from the key."""

    question: str
    database_id: str
    candidate: Candidate
    mode: VerifyMode = "full"
    #: free-form labels for your own records; stored in the receipt, never used for access
    context: dict[str, str] = Field(default_factory=dict)


class AskRequest(_Request):
    """Body of ``POST /api/ask``. Omitted fields use the server's current settings."""

    question: str
    database_id: str | None = None
    model: str | None = None
    thread_id: str | None = None
    parent_ask_id: str | None = None
    mode: AskMode = "auto"


# --- responses --------------------------------------------------------------


class Check(_Response):
    """One trust check. ``/v1/verify`` statuses are ``passed``/``failed``/``skipped``;
    ``/api/ask`` uses ``pass``/``fail``/``off`` and adds a display ``key``."""

    name: str
    category: str | None = None
    status: str
    #: what a failure means (``block`` or ``review``); meaningful only for a failed check
    severity: str | None = None
    detail: str = ""


class VerifyResult(_Response):
    """Response of ``POST /v1/verify``. It never contains the query's rows."""

    verification_id: str
    decision: Decision
    summary: str
    reasons: list[str] = Field(default_factory=list)
    checks: list[Check] = Field(default_factory=list)
    requires_human_review: bool
    receipt_id: str
    mode: VerifyMode
    latency_ms: int

    @property
    def allowed(self) -> bool:
        """True only for ALLOW. REVIEW and BLOCK both mean: do not use it unreviewed."""
        return self.decision == "ALLOW"

    @property
    def failed_checks(self) -> list[Check]:
        return [c for c in self.checks if c.status == "failed"]


class AskResult(_Response):
    """Response of ``POST /api/ask`` and ``GET /api/asks/{id}``.

    The main fields are typed; the rest of the (large) response is kept as extra
    fields. See ``docs/API.md`` for all of them.
    """

    ask_id: str
    question: str
    database_id: str | None = None
    decision: str | None = None
    level: str | None = None
    answered: bool | None = None
    credits_charged: int | None = None
    notice: str | None = None
    answer_text: str | None = None
    sql: str | None = None
    columns: list[str] = Field(default_factory=list)
    rows: list[list[Any]] = Field(default_factory=list)
    row_count: int | None = None
    summary: str | None = None
    clarification_question: str | None = None
    checks: list[Check] = Field(default_factory=list)
    receipt_id: str | None = None
    approval_status: str | None = None
    thread_id: str | None = None
    created_at: str | None = None


class Receipt(_Response):
    """Response of ``GET /api/receipts/{id}``: the immutable audit record of a decision."""

    id: str
    user_id: str | None = None
    ask_id: str | None = None
    decision: str
    approval_status: str | None = None
    approved_by: str | None = None
    approved_at: str | None = None
    approval_note: str | None = None
    created_at: str | None = None
    payload_sha256: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class Database(_Response):
    """One entry of ``GET /api/databases``."""

    id: str
    name: str
    description: str = ""
    source: str | None = None
    available: bool = True
    tables_count: int | None = None
