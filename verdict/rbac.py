"""Org roles and what each may do. No dependencies, so every layer can import it.

    viewer     read: contracts, receipts and answers that are theirs
    analyst    + ask questions, verify candidates, upload data, draft contracts
    approver   + approve contracts, approve or reject REVIEW decisions (not their own
               when the org has another approver or owner), run evaluations
    owner      + manage members and roles, data policies and API keys

The platform operator (account role ``admin``) has every permission in its own
org, and sees every org's data only through the provider routes.
"""

from __future__ import annotations

ORG_ROLES = ("owner", "approver", "analyst", "viewer")

#: Roles that existed before this list; mapped on read and migrated on open.
LEGACY_ROLES = {"member": "analyst"}

READ = "read"
ASK = "ask"
VERIFY = "verify"
UPLOAD = "upload"
DRAFT_CONTRACT = "draft_contract"
APPROVE_CONTRACT = "approve_contract"
RESOLVE_REVIEW = "resolve_review"
MANAGE_MEMBERS = "manage_members"
MANAGE_POLICIES = "manage_policies"
MANAGE_KEYS = "manage_keys"
RUN_EVALUATIONS = "run_evaluations"
APPROVE_PROFILE = "approve_profile"
MANAGE_PROFILES = "manage_profiles"
MANAGE_CONNECTIONS = "manage_connections"
READ_AUDIT = "read_audit"

_VIEWER = frozenset({READ})
_ANALYST = _VIEWER | {ASK, VERIFY, UPLOAD, DRAFT_CONTRACT}
_APPROVER = _ANALYST | {APPROVE_CONTRACT, RESOLVE_REVIEW, RUN_EVALUATIONS, APPROVE_PROFILE, READ_AUDIT}
_OWNER = _APPROVER | {MANAGE_MEMBERS, MANAGE_POLICIES, MANAGE_KEYS, MANAGE_PROFILES, MANAGE_CONNECTIONS}

PERMISSIONS: dict[str, frozenset[str]] = {
    "viewer": _VIEWER, "analyst": _ANALYST, "approver": _APPROVER, "owner": _OWNER,
}

#: Roles whose members may approve: a request needs one of them other than the
#: requester when the org has more than one.
APPROVER_ROLES = ("owner", "approver")


def org_role(user: dict) -> str:
    role = user.get("org_role") or "viewer"
    return LEGACY_ROLES.get(role, role)


#: What an API key may never do, whatever its role: approvals need a person, so a
#: key cannot stand in for a second approver (four eyes) or approve its own work.
PEOPLE_ONLY = frozenset({APPROVE_CONTRACT, RESOLVE_REVIEW, MANAGE_MEMBERS, MANAGE_POLICIES, MANAGE_KEYS,
                         APPROVE_PROFILE, MANAGE_PROFILES, MANAGE_CONNECTIONS})


def can(user: dict | None, permission: str) -> bool:
    if user is None:
        return False
    if user.get("service") and permission in PEOPLE_ONLY:
        return False
    if user.get("role") == "admin":
        return True
    return permission in PERMISSIONS.get(org_role(user), frozenset())
