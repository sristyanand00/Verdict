"""Tenant intelligence profiles: /api/profiles (verdict/intelligence/profiles.py).

Owners draft, activate and roll back; approvers (and owners) approve; approvers
and owners run the evaluation that gates approval. Every change is audited.
"""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from verdict.agents.roster import RosterError, resolve_roster
from verdict.api.audit_log import audit
from verdict.api.auth import current_user, require
from verdict.api.deps import state
from verdict.api.trustflow import org_of, providers_for
from verdict.eval import pipeline_eval
from verdict.eval.benchmark import SUITE, run_benchmark
from verdict.intelligence.profiles import (
    ProfileConfig,
    ProfileError,
    config_sha256,
    gate,
    policy_of,
    prompt_versions,
    validate_against_server,
)
from verdict.rbac import APPROVE_PROFILE, MANAGE_PROFILES, RUN_EVALUATIONS, org_role

router = APIRouter()
CurrentUser = Annotated[dict, Depends(current_user)]
Owner = Annotated[dict, Depends(require(MANAGE_PROFILES))]
Approver = Annotated[dict, Depends(require(APPROVE_PROFILE))]
Runner = Annotated[dict, Depends(require(RUN_EVALUATIONS))]


class CreateProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    config: dict
    notes: str = Field(default="", max_length=500)


def _view(p: dict) -> dict:
    return {k: p.get(k) for k in ("id", "version", "status", "config", "config_sha256", "notes", "created_by",
                                  "created_at", "evaluation_id", "evaluation_summary", "approved_by",
                                  "approved_at", "activated_by", "activated_at")} | {"gate": gate(p)}


def _profile_or_404(s, user: dict, profile_id: str) -> dict:
    p = s.store.get_profile(profile_id, org_of(user))
    if p is None:
        raise HTTPException(404, f"Unknown profile: {profile_id}")
    return p


@router.get("/profiles")
def list_profiles(request: Request, user: CurrentUser) -> dict:
    s = state(request)
    rows = s.store.list_profiles(org_of(user))
    return {"profiles": [_view(p) for p in rows], "prompt_versions": prompt_versions()}


@router.post("/profiles")
def create_profile(body: CreateProfile, request: Request, user: Owner) -> dict:
    s = state(request)
    org = org_of(user)
    try:
        config = ProfileConfig.model_validate(body.config)
        validate_against_server(config, s.model)
    except ValidationError as e:
        raise HTTPException(422, f"invalid profile: {e.errors()[0]['msg']} at {e.errors()[0]['loc']}") from None
    except ProfileError as e:
        raise HTTPException(422, str(e)) from None
    if config.adapter is not None:
        # Training on customer data needs an owner's recorded authorization.
        who = s.store.get_user(config.adapter.training_authorization.authorized_by)
        if (who is None or who.get("org_id") != org or org_role(who) != "owner" or not who.get("active")
                or who.get("service")):
            raise HTTPException(422, "the adapter's training authorization must name an active owner "
                                     "(a person) of this organization")
    p = s.store.create_profile(org, user["id"], config.model_dump(mode="json"), config_sha256(config), body.notes)
    detail: dict = {"version": p["version"], "independence": config.independence}
    if config.adapter is not None:
        auth = config.adapter.training_authorization
        detail |= {"adapter_model": config.adapter.model_id, "training_run": config.adapter.training_run,
                   "authorized_by": auth.authorized_by, "authorized_at": auth.authorized_at.isoformat()}
    audit(s.store, user, "profile.create", p["id"], detail)
    return _view(p)


@router.post("/profiles/{profile_id}/evaluate")
def evaluate_profile(profile_id: str, request: Request, user: Runner,
                     suite: Literal["shop-v1", "demo_shop_v1"] = SUITE) -> dict:
    """Run a suite with this profile's agents; the result gates approval. ``?suite=demo_shop_v1``:
    the DemoShop exam's test split through the whole pipeline (verdict/eval/pipeline_eval.py)."""
    s = state(request)
    p = _profile_or_404(s, user, profile_id)
    if p["status"] != "draft":
        raise HTTPException(409, "only a draft profile is evaluated; a new configuration is a new draft")
    cfg = p["config"]
    default = s.model(s.settings().get("model") or "")
    try:
        roster = resolve_roster(s.model, default, cfg.get("agents") or {}, policy_of(cfg), f"profile v{p['version']}")
    except RosterError as e:
        raise HTTPException(409, str(e)) from None
    if suite == pipeline_eval.SUITE:
        try:
            exam = pipeline_eval.run_for_server(s, providers=lambda q: providers_for(s, roster), roster=roster)
        except ValueError as e:
            raise HTTPException(409, f"The DemoShop exam cannot run: {e}") from None
        summary, cases = exam.api_summary(), exam.api_cases()
    else:
        report = run_benchmark(providers=providers_for(s, roster))
        data = report.as_dict()
        summary, cases = {"agents": data["agents"], **data["metrics"]}, data["cases"]
    summary |= {"prompt_versions": prompt_versions(), "roster": roster.describe()}
    ev = s.store.add_evaluation(user["id"], suite, summary, cases)
    p = s.store.record_profile_evaluation(profile_id, org_of(user), ev["id"], p["config_sha256"], summary)
    audit(s.store, user, "profile.evaluate", profile_id, {
        "version": p["version"], "evaluation_id": ev["id"], "accuracy": summary["accuracy"],
        "false_allow_rate": summary["false_allow_rate"], "security_violations": summary["security_violations"]})
    return _view(p)


@router.post("/profiles/{profile_id}/approve")
def approve_profile(profile_id: str, request: Request, user: Approver) -> dict:
    s = state(request)
    p = _profile_or_404(s, user, profile_id)
    problems = gate(p)
    if problems:
        raise HTTPException(409, "Not approved: " + "; ".join(problems))
    if p["created_by"] == user["id"] and s.store.count_org_approvers(org_of(user)) > 1:
        raise HTTPException(403, "Another approver or owner must approve a profile you drafted.")
    try:
        p = s.store.approve_profile(profile_id, org_of(user), user["id"], p["evaluation_id"])
    except ValueError as e:
        raise HTTPException(409, str(e)) from None
    audit(s.store, user, "profile.approve", profile_id, {"version": p["version"]})
    return _view(p)


@router.post("/profiles/{profile_id}/activate")
def activate_profile(profile_id: str, request: Request, user: Owner) -> dict:
    """Make an approved profile live. Activating an earlier approved version is a rollback."""
    s = state(request)
    org = org_of(user)
    before = s.store.active_profile(org)
    p = _profile_or_404(s, user, profile_id)
    if gate(p):
        raise HTTPException(409, "Not activated: " + "; ".join(gate(p)))
    try:   # the server's models may have changed since approval (removed, Arena-only, other vendor)
        validate_against_server(ProfileConfig.model_validate(p["config"]), s.model)
    except (ProfileError, ValidationError) as e:
        raise HTTPException(409, f"Not activated: {e}") from None
    try:
        p = s.store.activate_profile(profile_id, org, user["id"])
    except ValueError as e:
        raise HTTPException(409, str(e)) from None
    rollback = before is not None and before["version"] > p["version"]
    audit(s.store, user, "profile.rollback" if rollback else "profile.activate", profile_id, {
        "from_version": before["version"] if before else None, "to_version": p["version"]})
    return _view(p)


@router.post("/profiles/rollback")
def rollback_profile(request: Request, user: Owner) -> dict:
    """Activate the newest approved version older than the active one."""
    s = state(request)
    org = org_of(user)
    active = s.store.active_profile(org)
    if active is None:
        raise HTTPException(409, "No active profile to roll back from.")
    earlier = [p for p in s.store.list_profiles(org) if p["status"] == "approved" and p["version"] < active["version"]]
    if not earlier:
        raise HTTPException(409, "No earlier approved profile to roll back to.")
    return activate_profile(earlier[0]["id"], request, user)
