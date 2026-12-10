"""Tenant intelligence profiles: versioned, evaluated, approved, then activated.

The shared base capability is the models the server is configured with
(``AppState.models``) and the code's prompts. What makes Verdict specific to a
customer lives per org, in layers that need no training:

* semantic contracts (approved metric definitions; verdict/engine/contracts.py),
* approved knowledge as retrieval passages (meanings, examples; trustflow),
* data policies (tables and columns per role),
* and this profile: which model plays each agent role, the agent policy, the
  retrieval setting, and optionally a customer adapter (a fine-tuned or LoRA
  model the customer serves and registers as a model).

Lifecycle, every step audited:

    draft --evaluate--> draft (with an evaluation of exactly this config)
          --approve-->  approved   (four eyes when the org has two approvers; the gate must pass)
          --activate--> active     (the previous active version goes back to approved)
    rollback = activate an earlier approved version

The gate: the evaluation ran on this configuration (same sha256) with today's
agent prompt versions, had no false ALLOW, no security violation, and at least
``VERDICT_PROFILE_MIN_ACCURACY`` (default 0.9) accuracy.

An adapter trained on customer data can be attached only with a recorded
training authorization (who, when, what scope); Verdict itself never trains on
customer data.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from verdict.agents.prompts import ANALYST, CHALLENGER_REVIEW, CHALLENGER_VIEW, VERIFIER
from verdict.agents.roster import ROLES, RosterError, RosterPolicy, parse_vendors, vendor_of


class ProfileError(ValueError):
    """The profile cannot move to the requested state (reason in the message)."""


class TrainingAuthorization(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    authorized_by: str = Field(min_length=1, max_length=100)   # an owner's user id
    authorized_at: datetime                                     # ISO 8601 date-time
    scope: str = Field(min_length=3, max_length=500)            # what data, for what


class Adapter(BaseModel):
    """A customer-specific model (fine-tuned or LoRA) served elsewhere and registered as a model."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    model_id: str = Field(min_length=1, max_length=100)        # the registered model that serves it
    base_model: str = Field(min_length=1, max_length=200)
    training_run: str = Field(min_length=1, max_length=200)
    dataset_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    training_authorization: TrainingAuthorization


class Retrieval(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    enabled: bool = True
    max_passages: int = Field(default=12, ge=1, le=50)


class ProfileConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    agents: dict[Literal["analyst", "challenger", "verifier"], str] = Field(default_factory=dict)
    independence: Literal["off", "challenger", "all"] = "challenger"
    allowed_vendors: list[str] | None = None
    rows_to_private_models_only: bool = False
    retrieval: Retrieval = Field(default_factory=Retrieval)
    adapter: Adapter | None = None

    @field_validator("agents")
    @classmethod
    def _ids(cls, v: dict[str, str]) -> dict[str, str]:
        return {k: m.strip() for k, m in v.items() if m and m.strip()}


def prompt_versions() -> dict[str, str]:
    """The agent prompt versions in this build: an evaluation is valid only for these."""
    return dict((ANALYST, CHALLENGER_VIEW, CHALLENGER_REVIEW, VERIFIER))


def config_sha256(config: ProfileConfig) -> str:
    return hashlib.sha256(json.dumps(config.model_dump(mode="json"), sort_keys=True).encode()).hexdigest()


def validate_against_server(config: ProfileConfig, lookup: Any) -> None:
    """Every named model exists, is usable for Ask and runs at an allowed vendor; the adapter's
    model is registered and is one of the roles; a private-rows policy has a private verifier."""
    vendors = parse_vendors(config.allowed_vendors)
    for role, mid in config.agents.items():
        m = lookup(mid)
        if m is None:
            raise ProfileError(f"the {role} model {mid!r} is not configured on this server")
        if getattr(m, "arena_only", False):
            raise ProfileError(f"the {role} model {mid!r} is for the Model Arena only")
        if getattr(m, "sql_only", False):
            raise ProfileError(f"the {role} model {mid!r} only writes SQL and cannot play an agent role")
        if vendors is not None and vendor_of(m) not in vendors:
            raise ProfileError(f"the {role} model {mid!r} runs at {vendor_of(m)!r}, outside allowed_vendors")
    if config.rows_to_private_models_only:
        v = config.agents.get("verifier")
        if not v or not getattr(lookup(v), "private", False):
            raise ProfileError("rows_to_private_models_only needs a private verifier model named in agents")
    if config.independence != "off":
        a, c, ver = (config.agents.get(r) for r in ROLES)
        if not a or not c or a == c or (config.independence == "all" and (not ver or len({a, c, ver}) < 3)):
            raise ProfileError("independence needs the named agents on different models "
                               "(challenger: analyst != challenger; all: three different models)")
    if config.adapter is not None:
        if lookup(config.adapter.model_id) is None:
            raise ProfileError(f"the adapter's model {config.adapter.model_id!r} is not registered")
        if config.adapter.model_id not in config.agents.values():
            raise ProfileError("the adapter's model must play at least one agent role")


def active_profile(store: Any, org_id: str | None) -> dict | None:
    return store.active_profile(org_id) if org_id else None


def gate(profile: dict, min_accuracy: float | None = None) -> list[str]:
    """Why this profile may not be approved yet ([] when it may)."""
    need = float(os.environ.get("VERDICT_PROFILE_MIN_ACCURACY", "0.9")) if min_accuracy is None else min_accuracy
    problems: list[str] = []
    summary = profile.get("evaluation_summary") or {}
    if not profile.get("evaluation_id"):
        return ["no evaluation yet: run POST /api/profiles/{id}/evaluate"]
    if profile.get("evaluated_config_sha256") != profile.get("config_sha256"):
        problems.append("the evaluation was of a different configuration")
    if summary.get("prompt_versions") != prompt_versions():
        problems.append("the agent prompts changed since the evaluation; evaluate again")
    if summary.get("false_allow_rate", 1) > 0:
        problems.append(f"false ALLOW rate {summary.get('false_allow_rate')} (must be 0)")
    if summary.get("security_violations", 1) > 0:
        problems.append(f"{summary.get('security_violations')} security violation(s) (must be 0)")
    if summary.get("accuracy", 0) < need:
        problems.append(f"accuracy {summary.get('accuracy')} is below {need}")
    return problems


def policy_of(config: dict) -> RosterPolicy:
    return RosterPolicy(independence=config.get("independence", "off"),
                        allowed_vendors=parse_vendors(config.get("allowed_vendors")),
                        rows_to_private_only=bool(config.get("rows_to_private_models_only")))


__all__ = ["Adapter", "ProfileConfig", "ProfileError", "Retrieval", "RosterError", "TrainingAuthorization",
           "active_profile", "config_sha256", "gate", "policy_of", "prompt_versions", "validate_against_server"]
