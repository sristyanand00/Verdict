"""/api/auth/sso and /api/org/sso: single sign-on with OpenID Connect.

    GET    /auth/sso/providers               the enabled providers (for the login page)
    GET    /auth/sso/{provider}/start        redirect to the IdP (state, nonce, PKCE S256)
    GET    /auth/sso/{provider}/callback     the IdP's redirect back; on success the browser
                                             goes to /login/sso#code=<one-time code>, on a
                                             refusal to /login?sso_error=<code>
    POST   /auth/sso/exchange                {code} -> {token, me}: the usual session

    GET    /org/sso                          owner: settings, domains, invites
    PUT    /org/sso                          owner: {auto_join_role, require_sso, owner_password_fallback}
    POST   /org/sso/domains                  owner: claim {domain}; returns the DNS TXT record to add
    POST   /org/sso/domains/{id}/verify      owner: look the TXT record up; verified if it matches
    DELETE /org/sso/domains/{id}             owner
    GET    /org/invites                      owner
    POST   /org/invites                      owner: {email, role}; the person joins at their SSO login
    DELETE /org/invites/{id}                 owner: revoke

The rules that map an identity to an account are in verdict/api/sso.py
(``resolve_identity``). Audit events carry ids, the provider and a reason, never
a token, code, state or nonce.
"""

from __future__ import annotations

import hmac
import re
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from verdict.api.audit_log import audit
from verdict.api.auth import require
from verdict.api.deps import state
from verdict.api.routes.accounts import _auth_limit, _start_session
from verdict.api.sso import (
    COOKIE,
    COOKIE_PATH,
    HANDOFF_TTL_S,
    LOGIN_TTL_S,
    SsoConfig,
    SsoError,
    domain_txt_name,
    domain_txt_value,
    identity_from_claims,
    new_secret,
    new_verifier,
    normalize_domain,
    resolve_identity,
    sha256,
)
from verdict.rbac import MANAGE_MEMBERS
from verdict.store.db import new_id
from verdict.store.scope import SYSTEM, use_scope

router = APIRouter()

MemberAdmin = Annotated[dict, Depends(require(MANAGE_MEMBERS))]

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_CODE = re.compile(r"^[A-Za-z0-9_-]{20,100}$")


def sso_config(request: Request) -> SsoConfig:
    cfg = getattr(request.app.state, "sso", None)
    return cfg if isinstance(cfg, SsoConfig) else SsoConfig()


def _provider(cfg: SsoConfig, provider_id: str):
    p = cfg.providers.get(provider_id)
    if p is None or not cfg.redirect_base:
        raise HTTPException(404, "Unknown sign-in provider.")
    return p


def _to_login(cfg: SsoConfig, error: str) -> RedirectResponse:
    r = RedirectResponse(f"{cfg.redirect_base}/login?sso_error={error}", status_code=302)
    r.delete_cookie(COOKIE, path=COOKIE_PATH)
    return r


def _refused(request: Request, provider_id: str, err: SsoError) -> RedirectResponse:
    with use_scope(SYSTEM):
        audit(state(request).store, None, "sso.refused", err.user_id,
              {"provider": provider_id, "reason": err.reason, "member_id": err.user_id}, org_id=err.org_id)
    return _to_login(sso_config(request), err.code)


# -- the login flow ---------------------------------------------------------------

@router.get("/auth/sso/providers")
def providers(request: Request) -> dict:
    return {"providers": sso_config(request).public_list()}


@router.get("/auth/sso/{provider_id}/start")
def start(provider_id: str, request: Request) -> RedirectResponse:
    _auth_limit(request)
    cfg = sso_config(request)
    p = _provider(cfg, provider_id)
    state_value, nonce, verifier, browser = new_secret(), new_secret(), new_verifier(), new_secret()
    try:
        url = cfg.authorization_url(p, state_value, nonce, verifier)
    except SsoError:
        return _to_login(cfg, "idp_unavailable")
    state(request).store.sso_begin(sha256(state_value), p.id, nonce, verifier, sha256(browser), LOGIN_TTL_S)
    r = RedirectResponse(url, status_code=302)
    # Binds the login to this browser: a callback URL sent to someone else fails.
    r.set_cookie(COOKIE, browser, max_age=LOGIN_TTL_S, path=COOKIE_PATH, httponly=True,
                 secure=cfg.secure_cookie(), samesite="lax")
    return r


@router.get("/auth/sso/{provider_id}/callback")
def callback(provider_id: str, request: Request) -> RedirectResponse:
    _auth_limit(request)
    cfg = sso_config(request)
    p = _provider(cfg, provider_id)
    s = state(request)
    q = request.query_params
    state_value, code = q.get("state") or "", q.get("code") or ""
    try:
        if not state_value:
            raise SsoError("invalid_state", "missing_state")
        login = s.store.sso_consume(sha256(state_value), p.id)
        if login is None:
            raise SsoError("invalid_state", "unknown_state")
        browser = request.cookies.get(COOKIE) or ""
        if not browser or not hmac.compare_digest(sha256(browser), login["browser_hash"]):
            raise SsoError("invalid_state", "other_browser")
        if q.get("error"):
            raise SsoError("cancelled", "idp_error")
        if not code:
            raise SsoError("invalid_state", "missing_code")
        id_token = cfg.exchange_code(p, code, login["code_verifier"])
        claims = cfg.verify_id_token(p, id_token, login["nonce"])
        ident = identity_from_claims(p, claims)
        with use_scope(SYSTEM):
            resolved = resolve_identity(s.store, ident)
    except SsoError as e:
        return _refused(request, p.id, e)

    user = resolved.user
    with use_scope(SYSTEM):
        for action, detail in resolved.events:
            audit(s.store, user, action, user["id"], detail)
        audit(s.store, user, "sso.login", user["id"], {"provider": p.id, "member_id": user["id"]})
    handoff = new_secret()
    s.store.sso_handoff_put(sha256(handoff), user["id"], p.id, HANDOFF_TTL_S)
    # The fragment never reaches a server, so the code is not in any access log.
    r = RedirectResponse(f"{cfg.redirect_base}/login/sso#code={handoff}", status_code=302)
    r.delete_cookie(COOKIE, path=COOKIE_PATH)
    return r


class Exchange(BaseModel):
    code: str = Field(min_length=1, max_length=200)


@router.post("/auth/sso/exchange")
def exchange(body: Exchange, request: Request) -> dict:
    _auth_limit(request)
    s = state(request)
    taken = s.store.sso_handoff_take(sha256(body.code)) if _CODE.match(body.code) else None
    if taken is None:
        raise HTTPException(401, "This sign-in link has expired. Sign in again.")
    with use_scope(SYSTEM):
        user = s.store.get_user(taken["user_id"])
    if user is None or not user["active"]:
        raise HTTPException(403, "This account is turned off. Ask the provider.")
    return _start_session(s, user)


# -- org settings (owner) ---------------------------------------------------------

def _org(user: dict) -> str:
    org = user.get("org_id")
    if not org:
        raise HTTPException(403, "Your account is not in an organization.")
    return org


def _domain_view(d: dict) -> dict:
    return {**d, "txt_name": domain_txt_name(d["domain"]), "txt_value": domain_txt_value(d["challenge"]),
            "verified": d.get("verified_at") is not None}


@router.get("/org/sso")
def get_org_sso(request: Request, user: MemberAdmin) -> dict:
    s, org = state(request), _org(user)
    return {"settings": s.store.org_sso_settings(org),
            "domains": [_domain_view(d) for d in s.store.list_org_domains(org)],
            "providers": sso_config(request).public_list()}


class SsoSettings(BaseModel):
    auto_join_role: Literal["analyst", "viewer"] | None = None
    require_sso: bool = False
    owner_password_fallback: bool = True


@router.put("/org/sso")
def put_org_sso(body: SsoSettings, request: Request, user: MemberAdmin) -> dict:
    s, org = state(request), _org(user)
    if body.require_sso and not sso_config(request).enabled:
        raise HTTPException(409, "Single sign-on is not set up on this server, so it cannot be required.")
    if body.require_sso and not body.owner_password_fallback and not s.store.sso_user_has_identity(user["id"]):
        raise HTTPException(409, "Sign in with single sign-on once yourself before you turn off the owners' "
                                 "password, or you could lock yourself out.")
    settings = s.store.put_org_sso_settings(org, user["id"], body.auto_join_role, body.require_sso,
                                            body.owner_password_fallback)
    audit(s.store, user, "sso.settings", org, {"role": body.auto_join_role,
                                               "status": "required" if body.require_sso else "optional",
                                               "mode": "owner_password" if body.owner_password_fallback
                                               else "sso_only"})
    return settings


class NewDomain(BaseModel):
    domain: str = Field(min_length=3, max_length=253)


@router.post("/org/sso/domains")
def add_domain(body: NewDomain, request: Request, user: MemberAdmin) -> dict:
    s, org = state(request), _org(user)
    domain = normalize_domain(body.domain.removeprefix("@"))
    if domain is None:
        raise HTTPException(400, "Enter a domain such as example.com.")
    did = new_id("dom")
    try:
        row = s.store.add_org_domain(did, org, domain, new_secret(), user["id"])
    except s.store.integrity_errors:
        raise HTTPException(409, "Your organization has added this domain already.") from None
    audit(s.store, user, "sso.domain.add", did, {"id": did, "domain": domain})
    return _domain_view(row)


@router.post("/org/sso/domains/{domain_id}/verify")
def verify_domain(domain_id: str, request: Request, user: MemberAdmin) -> dict:
    s, org = state(request), _org(user)
    d = s.store.get_org_domain(domain_id, org)
    if d is None:
        raise HTTPException(404, "Unknown domain.")
    if d["verified_at"]:
        return _domain_view(d)
    if s.store.domain_verified_elsewhere(d["domain"], org):
        raise HTTPException(409, "Another organization has verified this domain.")
    want = domain_txt_value(d["challenge"])
    found = [r.strip().strip('"') for r in sso_config(request).txt_records(domain_txt_name(d["domain"]))]
    if not any(hmac.compare_digest(r, want) for r in found):
        audit(s.store, user, "sso.domain.verify", domain_id, {"id": domain_id, "domain": d["domain"], "ok": False})
        raise HTTPException(409, f"No matching TXT record at {domain_txt_name(d['domain'])} yet. DNS changes can "
                                 "take a while to appear.")
    try:
        row = s.store.mark_org_domain_verified(domain_id, org)
    except s.store.integrity_errors:
        raise HTTPException(409, "Another organization has verified this domain.") from None
    audit(s.store, user, "sso.domain.verify", domain_id, {"id": domain_id, "domain": d["domain"], "ok": True})
    return _domain_view(row) if row else _domain_view(d)


@router.delete("/org/sso/domains/{domain_id}")
def delete_domain(domain_id: str, request: Request, user: MemberAdmin) -> dict:
    s, org = state(request), _org(user)
    if not s.store.delete_org_domain(domain_id, org):
        raise HTTPException(404, "Unknown domain.")
    audit(s.store, user, "sso.domain.remove", domain_id, {"id": domain_id})
    return {"ok": True}


# -- invites (owner) -------------------------------------------------------------------

class NewInvite(BaseModel):
    email: str = Field(min_length=3, max_length=200)
    role: Literal["owner", "approver", "analyst", "viewer"] = "analyst"


@router.get("/org/invites")
def list_invites(request: Request, user: MemberAdmin) -> list[dict]:
    return state(request).store.list_org_invites(_org(user))


@router.post("/org/invites")
def create_invite(body: NewInvite, request: Request, user: MemberAdmin) -> dict:
    s, org = state(request), _org(user)
    email = body.email.strip().lower()
    if not _EMAIL.match(email):
        raise HTTPException(400, "Enter a valid email address.")
    with use_scope(SYSTEM):
        taken = s.store.user_login_row(email) is not None
    if taken:
        raise HTTPException(409, "An account with this email already exists.")
    iid = new_id("inv")
    row = s.store.add_org_invite(iid, org, email, body.role, user["id"])
    audit(s.store, user, "sso.invite.create", iid, {"id": iid, "role": body.role})
    return row


@router.delete("/org/invites/{invite_id}")
def revoke_invite(invite_id: str, request: Request, user: MemberAdmin) -> dict:
    s, org = state(request), _org(user)
    if not s.store.revoke_org_invite(invite_id, org):
        raise HTTPException(404, "Unknown or closed invite.")
    audit(s.store, user, "sso.invite.revoke", invite_id, {"id": invite_id})
    return {"ok": True}
