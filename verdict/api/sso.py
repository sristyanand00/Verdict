"""Single sign-on with OpenID Connect: configuration, the IdP calls, ID-token checks
and the rules that map a signed-in identity to a Verdict account.

The routes are in verdict/api/routes/sso.py. The flow (authorization code + PKCE):

    1. /api/auth/sso/{provider}/start      new state, nonce, PKCE verifier and a
       browser cookie; the hashes are stored (sso_logins); redirect to the IdP
    2. /api/auth/sso/{provider}/callback   the state must be one we issued, unused,
       unexpired, for this provider and this browser (cookie). The code is
       exchanged with the verifier; the ID token's signature is checked with the
       issuer's JWKS, then iss, aud (and azp), exp, iat and nonce; the email must
       be verified. ``resolve_identity`` maps it to an account. The browser gets a
       one-time code in the URL fragment (never sent to a server, never logged)
    3. /api/auth/sso/exchange              the code becomes a normal session token

Configuration is by environment only; client secrets are never stored in the
database:

    VERDICT_SSO_PROVIDERS            ids to enable, e.g. "google,entra"
    VERDICT_SSO_REDIRECT_BASE        the public URL of Verdict, e.g. https://verdict.example.com;
                                     the only base the IdP redirects back to. Without it SSO is off
    VERDICT_SSO_<ID>_ISSUER          issuer URL (discovery via /.well-known/openid-configuration)
    VERDICT_SSO_<ID>_CLIENT_ID       the client (application) id
    VERDICT_SSO_<ID>_CLIENT_SECRET   the client secret
    VERDICT_SSO_<ID>_LABEL           button text (default: a name for google/entra/okta, else the id)
    VERDICT_SSO_<ID>_EMAIL_VERIFIED_CLAIM   the claim that says the email is verified
                                     (default email_verified; Microsoft Entra: xms_edov)

Fail closed: a provider with a missing setting is not enabled; anything in the
token that cannot be checked refuses the login.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import re
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx

from verdict.store.sso import AUTO_JOIN_ROLES

log = logging.getLogger(__name__)

#: Asymmetric algorithms only: an HMAC algorithm would let the client secret, or a
#: public key used as an HMAC secret, sign tokens.
ALLOWED_ALGS = ("RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512")
#: Clock difference tolerated on exp / iat, in seconds.
LEEWAY_S = 60
#: How long a started login may take, and how long the one-time handoff code lives.
LOGIN_TTL_S = 600
HANDOFF_TTL_S = 60
#: How long discovery documents and JWKS are cached.
CACHE_S = 3600
HTTP_TIMEOUT_S = 10.0

COOKIE = "verdict_sso"
COOKIE_PATH = "/api/auth/sso"

_ID = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_LABELS = {"google": "Google", "entra": "Microsoft", "microsoft": "Microsoft", "okta": "Okta"}
#: Google documents that its ID tokens carry iss "https://accounts.google.com" or "accounts.google.com".
_ISSUER_ALIASES = {"https://accounts.google.com": ("accounts.google.com",)}
_DOMAIN = re.compile(r"^(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


class SsoError(Exception):
    """A refused SSO login. ``code`` is shown to the browser (the login page maps it
    to a message); ``reason`` goes to the audit log. Neither holds a token."""

    def __init__(self, code: str, reason: str | None = None, *, org_id: str | None = None,
                 user_id: str | None = None):
        super().__init__(code)
        self.code = code
        self.reason = reason or code
        self.org_id = org_id        # the org the refusal is recorded in (None: a platform event)
        self.user_id = user_id


def sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def s256_challenge(verifier: str) -> str:
    """PKCE S256: base64url(sha256(verifier)) without padding (RFC 7636), from Authlib."""
    from authlib.oauth2.rfc7636 import create_s256_code_challenge

    return str(create_s256_code_challenge(verifier))


def normalize_domain(value: str) -> str | None:
    d = value.strip().lower().rstrip(".")
    return d if _DOMAIN.match(d) else None


def email_domain(email: str) -> str | None:
    _, at, domain = email.rpartition("@")
    return normalize_domain(domain) if at else None


@dataclass(frozen=True)
class Provider:
    id: str
    label: str
    issuer: str
    client_id: str
    client_secret: str = field(repr=False)
    email_verified_claim: str = "email_verified"
    scopes: str = "openid email profile"
    #: Other spellings of the issuer the IdP documents for its ID tokens.
    issuer_aliases: tuple[str, ...] = ()


@dataclass
class SsoConfig:
    """The enabled providers and the redirect base. ``transport`` (tests: a mock IdP)
    and ``txt_lookup`` (tests: fake DNS) replace the network."""

    providers: dict[str, Provider] = field(default_factory=dict)
    redirect_base: str = ""
    transport: httpx.BaseTransport | None = None
    txt_lookup: Callable[[str], list[str]] | None = None
    problems: list[str] = field(default_factory=list)
    _cache: dict[str, tuple[float, Any]] = field(default_factory=dict, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @classmethod
    def from_env(cls, env: Callable[[str], str | None] = os.environ.get) -> SsoConfig:
        cfg = cls(redirect_base=(env("VERDICT_SSO_REDIRECT_BASE") or "").strip().rstrip("/"))
        ids = [i.strip().lower() for i in (env("VERDICT_SSO_PROVIDERS") or "").split(",") if i.strip()]
        if ids and not cfg.redirect_base:
            cfg.problems.append("VERDICT_SSO_REDIRECT_BASE is not set, so single sign-on is off")
            return cfg
        if cfg.redirect_base and not _base_ok(cfg.redirect_base):
            cfg.problems.append("VERDICT_SSO_REDIRECT_BASE must be an https:// URL (http only for localhost)")
            cfg.redirect_base = ""
            return cfg
        for pid in ids:
            if not _ID.match(pid):
                cfg.problems.append(f"SSO provider id {pid!r}: use lowercase letters, digits, - and _")
                continue
            key = f"VERDICT_SSO_{pid.upper().replace('-', '_')}_"
            issuer = (env(key + "ISSUER") or "").strip().rstrip("/")
            client_id = (env(key + "CLIENT_ID") or "").strip()
            secret = (env(key + "CLIENT_SECRET") or "").strip()
            missing = [n for n, v in (("ISSUER", issuer), ("CLIENT_ID", client_id), ("CLIENT_SECRET", secret))
                       if not v]
            if missing:
                cfg.problems.append(f"SSO provider {pid}: {', '.join(key + m for m in missing)} not set")
                continue
            if not issuer.startswith("https://"):
                cfg.problems.append(f"SSO provider {pid}: the issuer must be an https:// URL")
                continue
            cfg.providers[pid] = Provider(
                id=pid, label=(env(key + "LABEL") or "").strip() or _LABELS.get(pid, pid),
                issuer=issuer, client_id=client_id, client_secret=secret,
                email_verified_claim=(env(key + "EMAIL_VERIFIED_CLAIM") or "").strip() or "email_verified",
                issuer_aliases=_ISSUER_ALIASES.get(issuer, ()),
            )
        for p in cfg.problems:
            log.warning("%s", p)
        return cfg

    @property
    def enabled(self) -> bool:
        return bool(self.providers and self.redirect_base)

    def public_list(self) -> list[dict]:
        if not self.redirect_base:
            return []
        return [{"id": p.id, "label": p.label} for p in self.providers.values()]

    def callback_url(self, provider_id: str) -> str:
        return f"{self.redirect_base}/api/auth/sso/{provider_id}/callback"

    def secure_cookie(self) -> bool:
        return self.redirect_base.startswith("https://")

    # -- HTTP -----------------------------------------------------------------

    def _client(self) -> httpx.Client:
        return httpx.Client(transport=self.transport, timeout=HTTP_TIMEOUT_S, follow_redirects=False)

    def _get_json(self, url: str) -> dict:
        with self._client() as c:
            r = c.get(url, headers={"Accept": "application/json"})
        if r.status_code != 200:
            raise SsoError("idp_unavailable", f"http_{r.status_code}")
        try:
            data = r.json()
        except ValueError:
            raise SsoError("idp_unavailable", "bad_json") from None
        if not isinstance(data, dict):
            raise SsoError("idp_unavailable", "bad_json")
        return data

    def _cached(self, key: str, load: Callable[[], Any], refresh: bool = False) -> Any:
        with self._lock:
            hit = self._cache.get(key)
        if hit and not refresh and time.monotonic() - hit[0] < CACHE_S:
            return hit[1]
        value = load()
        with self._lock:
            self._cache[key] = (time.monotonic(), value)
        return value

    def discovery(self, p: Provider) -> dict:
        def load() -> dict:
            doc = self._get_json(p.issuer + "/.well-known/openid-configuration")
            if str(doc.get("issuer", "")).rstrip("/") != p.issuer:
                raise SsoError("idp_unavailable", "issuer_mismatch")
            for k in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
                if not str(doc.get(k, "")).startswith("https://"):
                    raise SsoError("idp_unavailable", f"bad_{k}")
            return doc

        return self._cached("disc:" + p.id, load)

    def jwks(self, p: Provider, refresh: bool = False) -> dict:
        uri = self.discovery(p)["jwks_uri"]
        return self._cached("jwks:" + p.id, lambda: self._get_json(uri), refresh=refresh)

    # -- the flow --------------------------------------------------------------

    def authorization_url(self, p: Provider, state: str, nonce: str, verifier: str) -> str:
        endpoint = self.discovery(p)["authorization_endpoint"]
        query = urlencode({
            "response_type": "code", "client_id": p.client_id, "redirect_uri": self.callback_url(p.id),
            "scope": p.scopes, "state": state, "nonce": nonce,
            "code_challenge": s256_challenge(verifier), "code_challenge_method": "S256",
        })
        return f"{endpoint}{'&' if '?' in endpoint else '?'}{query}"

    def exchange_code(self, p: Provider, code: str, verifier: str) -> str:
        """The ID token for ``code``: the authorization_code grant with the PKCE verifier,
        the client authenticated with client_secret_basic (or _post if that is all the
        IdP supports). Any error answer refuses the login."""
        from urllib.parse import quote

        doc = self.discovery(p)
        methods = doc.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
        form = {"grant_type": "authorization_code", "code": code, "redirect_uri": self.callback_url(p.id),
                "code_verifier": verifier}
        headers = {"Accept": "application/json"}
        if "client_secret_basic" in methods:
            # RFC 6749 2.3.1: id and secret are form-encoded before Basic encoding.
            pair = f"{quote(p.client_id, safe='')}:{quote(p.client_secret, safe='')}".encode()
            headers["Authorization"] = "Basic " + base64.b64encode(pair).decode("ascii")
        elif "client_secret_post" in methods:
            form.update(client_id=p.client_id, client_secret=p.client_secret)
        else:
            raise SsoError("token_exchange_failed", "no_supported_client_auth")
        try:
            with self._client() as c:
                r = c.post(doc["token_endpoint"], data=form, headers=headers)
            token = r.json()
        except (httpx.HTTPError, ValueError):
            raise SsoError("token_exchange_failed", "http_error") from None
        if r.status_code != 200 or not isinstance(token, dict):
            err = token.get("error") if isinstance(token, dict) else None
            raise SsoError("token_exchange_failed", f"oauth_{str(err or r.status_code)[:40]}")
        id_token = token.get("id_token")
        if not isinstance(id_token, str) or not id_token:
            raise SsoError("token_exchange_failed", "no_id_token")
        return id_token

    def verify_id_token(self, p: Provider, id_token: str, nonce: str, now: float | None = None) -> dict:
        """The claims of a valid ID token: signature (issuer JWKS), iss, aud, azp, exp,
        iat, nonce, sub. Raises SsoError("invalid_token", reason) otherwise."""
        from joserfc import jwt
        from joserfc.errors import JoseError
        from joserfc.jwk import KeySet

        doc = self.discovery(p)
        algs = [a for a in (doc.get("id_token_signing_alg_values_supported") or ["RS256"]) if a in ALLOWED_ALGS]
        if not algs:
            raise SsoError("invalid_token", "no_allowed_alg")

        def decode(refresh: bool) -> Any:
            keys = KeySet.import_key_set(self.jwks(p, refresh=refresh))  # type: ignore[arg-type]
            return jwt.decode(id_token, keys, algorithms=algs)

        try:
            try:
                token = decode(refresh=False)
            except (JoseError, ValueError):
                # Perhaps a rotated key: fetch the JWKS once more before refusing.
                token = decode(refresh=True)
        except (JoseError, ValueError):
            raise SsoError("invalid_token", "bad_signature") from None
        except SsoError:
            raise
        except Exception:  # noqa: BLE001  (an unreadable token or JWKS: refuse, never crash)
            raise SsoError("invalid_token", "unreadable") from None

        claims = dict(token.claims)
        t = int(now if now is not None else time.time())
        if claims.get("iss") not in (p.issuer, *p.issuer_aliases):
            raise SsoError("invalid_token", "wrong_iss")
        aud = claims.get("aud")
        auds = aud if isinstance(aud, list) else [aud]
        if p.client_id not in auds:
            raise SsoError("invalid_token", "wrong_aud")
        if len(auds) > 1 and claims.get("azp") != p.client_id:
            raise SsoError("invalid_token", "wrong_azp")
        exp, iat = claims.get("exp"), claims.get("iat")
        if not isinstance(exp, int | float) or isinstance(exp, bool) or exp + LEEWAY_S < t:
            raise SsoError("invalid_token", "expired")
        if not isinstance(iat, int | float) or isinstance(iat, bool) or iat - LEEWAY_S > t:
            raise SsoError("invalid_token", "bad_iat")
        got_nonce = claims.get("nonce")
        if not isinstance(got_nonce, str) or not hmac.compare_digest(got_nonce, nonce):
            raise SsoError("invalid_token", "wrong_nonce")
        sub = claims.get("sub")
        if not isinstance(sub, str) or not sub or len(sub) > 255:
            raise SsoError("invalid_token", "no_sub")
        return claims

    # -- domains ------------------------------------------------------------------

    def txt_records(self, name: str) -> list[str]:
        if self.txt_lookup is not None:
            return self.txt_lookup(name)
        import dns.exception
        import dns.resolver

        try:
            answer = dns.resolver.resolve(name, "TXT", lifetime=5.0)
        except dns.exception.DNSException:
            return []
        return [b"".join(r.strings).decode("utf-8", "replace") for r in answer]


def _base_ok(url: str) -> bool:
    u = urlparse(url)
    if u.scheme == "https" and u.netloc:
        return True
    return u.scheme == "http" and (u.hostname or "") in ("localhost", "127.0.0.1")


def new_secret() -> str:
    return secrets.token_urlsafe(32)


def new_verifier() -> str:
    """A PKCE code verifier: 86 characters from the unreserved set (43..128 allowed)."""
    return secrets.token_urlsafe(64)


def domain_txt_name(domain: str) -> str:
    return f"_verdict-challenge.{domain}"


def domain_txt_value(challenge: str) -> str:
    return f"verdict-domain-verification={challenge}"


# -- mapping an identity to an account ---------------------------------------------

@dataclass(frozen=True)
class Identity:
    provider: str
    subject: str
    email: str
    name: str


def identity_from_claims(p: Provider, claims: dict) -> Identity:
    """The identity in verified claims. Refuses an email the IdP has not verified."""
    if claims.get(p.email_verified_claim) is not True:
        raise SsoError("email_unverified")
    email = claims.get("email")
    if not isinstance(email, str) or "@" not in email or len(email) > 200:
        raise SsoError("email_unverified", "no_email")
    name = claims.get("name")
    return Identity(provider=p.id, subject=str(claims["sub"]), email=email.strip().lower(),
                    name=(name.strip()[:100] if isinstance(name, str) and name.strip() else email.split("@")[0]))


@dataclass(frozen=True)
class Resolved:
    user: dict
    events: list[tuple[str, dict]]   # (audit action, detail) to record


def resolve_identity(store: Any, ident: Identity) -> Resolved:
    """The account for ``ident``, in this order (raises SsoError otherwise):

    1. a linked identity (provider, sub): that account, whatever email the IdP sends now
    2. an account with the same email: linked now. Not for the platform operator, an
       API key, or an account already linked to another subject at this provider
    3. an open invite for the email: a new account in the inviting org with the invited role
    4. a domain an org verified, with auto-join on: a new account with the org's
       auto-join role (analyst or viewer, never owner or approver)
    5. otherwise refused ("no_org"): never put into some default org

    Must run with the SYSTEM scope (the org is not known yet).
    """
    from verdict.store.db import new_id

    pdetail: dict[str, Any] = {"provider": ident.provider}
    linked = store.sso_identity(ident.provider, ident.subject)
    if linked is not None:
        user = store.get_user(linked["user_id"])
        if user is None:
            raise SsoError("no_account", "linked_account_missing")
        _must_be_active(user)
        store.sso_touch(ident.provider, ident.subject, ident.email)
        return Resolved(user, [])

    row = store.user_login_row(ident.email)
    if row is not None:
        if row.get("service") or row.get("role") == "admin":
            raise SsoError("password_only", "operator_or_service_account")
        if store.sso_identity_of_user(row["id"], ident.provider) is not None:
            raise SsoError("identity_conflict", "linked_to_other_subject", org_id=row.get("org_id"),
                           user_id=row["id"])
        user = store.get_user(row["id"])
        if user is None:
            raise SsoError("no_account", "account_missing")
        _must_be_active(user)
        try:
            store.sso_link(ident.provider, ident.subject, user["id"], ident.email)
        except store.integrity_errors:
            raise SsoError("identity_conflict", "link_race") from None
        return Resolved(user, [("sso.link", {**pdetail, "member_id": user["id"]})])

    uid = new_id("u")
    for invite in store.open_invites_for(ident.email):
        try:
            user = store.join_by_sso(invite_id=invite["id"], org_id=invite["org_id"], org_role=invite["org_role"],
                                     name=ident.name, email=ident.email, provider=ident.provider,
                                     subject=ident.subject, user_id=uid)
        except LookupError:
            continue
        except store.integrity_errors:
            raise SsoError("identity_conflict", "join_race") from None
        return Resolved(user, [("sso.join", {**pdetail, "member_id": uid, "role": invite["org_role"],
                                             "mode": "invite", "id": invite["id"]})])

    domain = email_domain(ident.email)
    org_id = store.org_for_verified_domain(domain) if domain else None
    if org_id is not None:
        role = store.org_sso_settings(org_id)["auto_join_role"]
        if role in AUTO_JOIN_ROLES:
            try:
                user = store.join_by_sso(invite_id=None, org_id=org_id, org_role=role, name=ident.name,
                                         email=ident.email, provider=ident.provider, subject=ident.subject,
                                         user_id=uid)
            except store.integrity_errors:
                raise SsoError("identity_conflict", "join_race") from None
            return Resolved(user, [("sso.join", {**pdetail, "member_id": uid, "role": role, "mode": "domain",
                                                 "domain": domain})])
        raise SsoError("no_org", "auto_join_off", org_id=org_id)
    raise SsoError("no_org", "no_matching_org")


def _must_be_active(user: dict) -> None:
    if not user.get("active"):
        raise SsoError("inactive", org_id=user.get("org_id"), user_id=user.get("id"))


#: The answer to a password login that the org's "require SSO" setting refuses.
SSO_REQUIRED = "Your organization signs in with single sign-on. Use a \"Continue with\" button below."


def password_login_allowed(store: Any, row: dict) -> bool:
    """False when the account's org requires SSO. The platform operator always keeps
    a password; an owner keeps one (break-glass) unless the org turned that off."""
    if row.get("role") == "admin" or not row.get("org_id"):
        return True
    settings = store.org_sso_settings(row["org_id"])
    if not settings["require_sso"]:
        return True
    return (row.get("org_role") == "owner") and settings["owner_password_fallback"]
