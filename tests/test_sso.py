"""Single sign-on (OIDC authorization code + PKCE) against a mock identity provider.

The IdP is local: a generated RSA key signs the ID tokens and its public half is
served as the JWKS. Every network call goes through httpx.MockTransport, so the
tests check the real discovery, token exchange and signature verification code.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import secrets
import time
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient
from joserfc import jwt
from joserfc.jwk import KeySet, RSAKey
from verdict.api.sso import SsoConfig, password_login_allowed
from verdict.redact import redact
from verdict.store.scope import SYSTEM, use_scope

from tests.test_api import as_admin, login_as, signup

ISSUER = "https://idp.test"
CLIENT_ID = "verdict-client"
CLIENT_SECRET = "client-secret-value-123456"
BASE = "http://localhost:5173"


class MockIdP:
    """Discovery, JWKS and a token endpoint that checks the client secret, the
    redirect URI and the PKCE verifier, then returns an ID token built from
    ``claims`` (overridable per test) and signed with ``sign_key``."""

    def __init__(self):
        self.key = RSAKey.generate_key(2048, parameters={"kid": "k1"})
        self.sign_key = self.key
        self.codes: dict[str, dict] = {}
        self.overrides: dict = {}
        self.drop: set[str] = set()
        self.subject = "sub-1"
        self.email = "ana@test.local"
        self.token_calls = 0

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == ISSUER + "/.well-known/openid-configuration":
            return httpx.Response(200, json={
                "issuer": ISSUER, "authorization_endpoint": ISSUER + "/authorize",
                "token_endpoint": ISSUER + "/token", "jwks_uri": ISSUER + "/jwks",
                "id_token_signing_alg_values_supported": ["RS256"],
                "token_endpoint_auth_methods_supported": ["client_secret_basic"],
            })
        if url == ISSUER + "/jwks":
            return httpx.Response(200, json=KeySet([self.key]).as_dict(private=False))
        if url == ISSUER + "/token" and request.method == "POST":
            self.token_calls += 1
            return self.token(request)
        return httpx.Response(404)

    def authorize(self, location: str) -> dict:
        """What the IdP's login page would do: remember the request, issue a code."""
        q = {k: v[0] for k, v in parse_qs(urlparse(location).query).items()}
        assert location.startswith(ISSUER + "/authorize?")
        assert q["client_id"] == CLIENT_ID and q["response_type"] == "code"
        assert q["code_challenge_method"] == "S256" and q["redirect_uri"] == f"{BASE}/api/auth/sso/mock/callback"
        assert "openid" in q["scope"].split()
        code = secrets.token_urlsafe(16)
        self.codes[code] = {"nonce": q["nonce"], "challenge": q["code_challenge"],
                            "redirect_uri": q["redirect_uri"]}
        return {"code": code, "state": q["state"]}

    def token(self, request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("authorization", "")
        want = "Basic " + base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
        if auth != want:
            return httpx.Response(401, json={"error": "invalid_client"})
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        issued = self.codes.pop(form.get("code", ""), None)
        if issued is None or form.get("grant_type") != "authorization_code":
            return httpx.Response(400, json={"error": "invalid_grant"})
        verifier = form.get("code_verifier", "")
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        if challenge != issued["challenge"] or form.get("redirect_uri") != issued["redirect_uri"]:
            return httpx.Response(400, json={"error": "invalid_grant"})
        now = int(time.time())
        claims = {"iss": ISSUER, "aud": CLIENT_ID, "sub": self.subject, "email": self.email,
                  "email_verified": True, "name": "Someone", "nonce": issued["nonce"],
                  "iat": now, "exp": now + 300}
        claims.update(self.overrides)
        for k in self.drop:
            claims.pop(k, None)
        id_token = jwt.encode({"alg": "RS256", "kid": "k1"}, claims, self.sign_key)
        return httpx.Response(200, json={"access_token": "at-" + secrets.token_hex(8), "token_type": "Bearer",
                                         "id_token": id_token, "expires_in": 300})


@pytest.fixture
def idp(env):
    client, _, _ = env
    mock = MockIdP()
    cfg = SsoConfig.from_env({
        "VERDICT_SSO_PROVIDERS": "mock", "VERDICT_SSO_REDIRECT_BASE": BASE,
        "VERDICT_SSO_MOCK_ISSUER": ISSUER, "VERDICT_SSO_MOCK_CLIENT_ID": CLIENT_ID,
        "VERDICT_SSO_MOCK_CLIENT_SECRET": CLIENT_SECRET, "VERDICT_SSO_MOCK_LABEL": "Mock IdP",
    }.get)
    assert cfg.problems == [] and cfg.enabled
    cfg.transport = mock.transport()
    mock.dns: dict[str, list[str]] = {}
    cfg.txt_lookup = lambda name: mock.dns.get(name, [])
    client.app.state.sso = cfg
    return mock


def browser(client) -> TestClient:
    """A fresh browser (own cookies, no login) on the same app."""
    return TestClient(client.app)


def sso(client, idp, *, tamper=None):
    """Run the whole flow in a fresh browser. Returns ("ok", session token) or ("error", code)."""
    b = browser(client)
    r = b.get("/api/auth/sso/mock/start", follow_redirects=False)
    assert r.status_code == 302, r.text
    got = idp.authorize(r.headers["location"])
    if tamper:
        got = tamper(got, b) or got
    query = "&".join(f"{k}={v}" for k, v in got.items() if v is not None)
    r = b.get(f"/api/auth/sso/mock/callback?{query}", follow_redirects=False)
    assert r.status_code == 302, r.text
    loc = r.headers["location"]
    if "sso_error=" in loc:
        assert loc.startswith(BASE + "/login?sso_error=")
        return "error", loc.split("sso_error=")[1]
    assert loc.startswith(BASE + "/login/sso#code=")
    handoff = loc.split("#code=")[1]
    r = b.post("/api/auth/sso/exchange", json={"code": handoff})
    assert r.status_code == 200, r.text
    # one time only
    assert b.post("/api/auth/sso/exchange", json={"code": handoff}).status_code == 401
    return "ok", r.json()["token"]


def me(client, token):
    r = client.get("/api/me", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text
    return r.json()["user"]


def events(state, prefix=""):
    with use_scope(SYSTEM):
        return state.store.list_audit_events(None, 500, prefix)


def ana_org(client):
    return client.get("/api/me").json()["user"]["org_id"]


def verified_domain(client, idp, domain="acme.test", auto_join_role="viewer"):
    r = client.post("/api/org/sso/domains", json={"domain": domain})
    assert r.status_code == 200, r.text
    d = r.json()
    idp.dns[d["txt_name"]] = [d["txt_value"]]
    r = client.post(f"/api/org/sso/domains/{d['id']}/verify")
    assert r.status_code == 200 and r.json()["verified"], r.text
    r = client.put("/api/org/sso", json={"auto_join_role": auto_join_role})
    assert r.status_code == 200, r.text
    return d


# -- providers and configuration ---------------------------------------------------------

def test_providers_list_and_unknown_provider(env, idp):
    client, _, _ = env
    assert client.get("/api/auth/sso/providers").json() == {"providers": [{"id": "mock", "label": "Mock IdP"}]}
    assert browser(client).get("/api/auth/sso/nope/start", follow_redirects=False).status_code == 404


def test_no_providers_without_configuration(env):
    client, _, _ = env
    assert client.get("/api/auth/sso/providers").json() == {"providers": []}
    assert browser(client).get("/api/auth/sso/google/start", follow_redirects=False).status_code == 404


def test_config_from_env_fails_closed():
    env = {"VERDICT_SSO_PROVIDERS": "google,entra", "VERDICT_SSO_REDIRECT_BASE": "https://verdict.example.com",
           "VERDICT_SSO_GOOGLE_ISSUER": "https://accounts.google.com", "VERDICT_SSO_GOOGLE_CLIENT_ID": "id",
           "VERDICT_SSO_GOOGLE_CLIENT_SECRET": "s3cret-value",
           "VERDICT_SSO_ENTRA_ISSUER": "http://login.microsoftonline.com/t/v2.0",
           "VERDICT_SSO_ENTRA_CLIENT_ID": "id", "VERDICT_SSO_ENTRA_CLIENT_SECRET": "x",
           "VERDICT_SSO_ENTRA_EMAIL_VERIFIED_CLAIM": "xms_edov"}
    cfg = SsoConfig.from_env(env.get)
    assert list(cfg.providers) == ["google"]                       # entra: http issuer refused
    assert cfg.providers["google"].label == "Google"
    assert any("https" in p for p in cfg.problems)
    assert "s3cret" not in repr(cfg)                               # the secret is not in reprs
    no_secret = {**env, "VERDICT_SSO_PROVIDERS": "google", "VERDICT_SSO_GOOGLE_CLIENT_SECRET": ""}
    cfg = SsoConfig.from_env(no_secret.get)
    assert cfg.providers == {} and "CLIENT_SECRET" in cfg.problems[0]
    cfg = SsoConfig.from_env({**env, "VERDICT_SSO_REDIRECT_BASE": ""}.get)
    assert not cfg.enabled and cfg.problems
    cfg = SsoConfig.from_env({**env, "VERDICT_SSO_REDIRECT_BASE": "http://verdict.example.com"}.get)
    assert not cfg.enabled                                         # plain http only for localhost


def test_google_issuer_alias_only_for_google():
    google = SsoConfig.from_env({"VERDICT_SSO_PROVIDERS": "google", "VERDICT_SSO_REDIRECT_BASE": BASE,
                                 "VERDICT_SSO_GOOGLE_ISSUER": "https://accounts.google.com",
                                 "VERDICT_SSO_GOOGLE_CLIENT_ID": "id",
                                 "VERDICT_SSO_GOOGLE_CLIENT_SECRET": "secret"}.get).providers["google"]
    assert google.issuer_aliases == ("accounts.google.com",)
    other = SsoConfig.from_env({"VERDICT_SSO_PROVIDERS": "okta", "VERDICT_SSO_REDIRECT_BASE": BASE,
                                "VERDICT_SSO_OKTA_ISSUER": "https://acme.okta.com",
                                "VERDICT_SSO_OKTA_CLIENT_ID": "id",
                                "VERDICT_SSO_OKTA_CLIENT_SECRET": "secret"}.get).providers["okta"]
    assert other.issuer_aliases == ()


def test_issuer_without_scheme_is_refused_for_other_providers(env, idp):
    client, _, _ = env
    idp.overrides = {"iss": "idp.test"}
    assert sso(client, idp) == ("error", "invalid_token")


def test_app_refuses_to_start_with_broken_sso_config(monkeypatch):
    from verdict.api.main import create_app

    monkeypatch.setenv("VERDICT_SSO_PROVIDERS", "google")
    monkeypatch.setenv("VERDICT_SSO_REDIRECT_BASE", "https://verdict.example.com")
    with pytest.raises(RuntimeError, match="VERDICT_SSO_GOOGLE_ISSUER"):
        create_app(None, frontend_dist=None)


# -- a valid login ------------------------------------------------------------------------

def test_valid_login_links_existing_account(env, idp):
    client, _, state = env
    status, token = sso(client, idp)
    assert status == "ok"
    user = me(client, token)
    assert user["email"] == "ana@test.local" and user["org_role"] == "owner"
    actions = [e["action"] for e in events(state, "sso.")]
    assert "sso.link" in actions and "sso.login" in actions
    # Second time: matched on sub, no new link.
    assert sso(client, idp)[0] == "ok"
    assert [e["action"] for e in events(state, "sso.")].count("sso.link") == 1


def test_sub_link_survives_email_change(env, idp):
    client, _, _ = env
    _, token = sso(client, idp)
    first = me(client, token)["id"]
    idp.email = "ana.renamed@elsewhere.test"           # changed at the IdP; same sub
    status, token = sso(client, idp)
    assert status == "ok" and me(client, token)["id"] == first


def test_same_email_with_another_subject_is_refused(env, idp):
    client, _, state = env
    assert sso(client, idp)[0] == "ok"
    idp.subject = "sub-someone-else"                      # e.g. the address was reassigned at the IdP
    assert sso(client, idp) == ("error", "identity_conflict")
    assert any(e["detail"].get("reason") == "linked_to_other_subject" for e in events(state, "sso.refused"))


# -- token checks ---------------------------------------------------------------------------

def test_bad_signature_refused(env, idp):
    client, _, _ = env
    idp.sign_key = RSAKey.generate_key(2048, parameters={"kid": "k1"})    # same kid, other key
    assert sso(client, idp) == ("error", "invalid_token")


@pytest.mark.parametrize("override, reason", [
    ({"aud": "another-client"}, "wrong_aud"),
    ({"aud": [CLIENT_ID, "another-client"]}, "wrong_azp"),
    ({"iss": "https://evil.test"}, "wrong_iss"),
    ({"exp": int(time.time()) - 3600, "iat": int(time.time()) - 7200}, "expired"),
    ({"nonce": "not-the-nonce"}, "wrong_nonce"),
])
def test_bad_claims_refused(env, idp, override, reason):
    client, _, state = env
    idp.overrides = override
    assert sso(client, idp) == ("error", "invalid_token")
    assert [e["detail"]["reason"] for e in events(state, "sso.refused")] == [reason]


@pytest.mark.parametrize("drop", ["nonce", "exp", "sub"])
def test_missing_claims_refused(env, idp, drop):
    client, _, _ = env
    idp.drop = {drop}
    assert sso(client, idp) == ("error", "invalid_token")


def test_unsigned_token_refused(env, idp):
    client, _, _ = env

    def token(request):
        now = int(time.time())
        claims = {"iss": ISSUER, "aud": CLIENT_ID, "sub": "x", "email": "ana@test.local", "email_verified": True,
                  "nonce": "n", "iat": now, "exp": now + 60}
        body = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
        head = base64.urlsafe_b64encode(b'{"alg":"none"}').rstrip(b"=").decode()
        return httpx.Response(200, json={"access_token": "a", "token_type": "Bearer", "id_token": f"{head}.{body}."})

    idp.token = token
    assert sso(client, idp) == ("error", "invalid_token")


@pytest.mark.parametrize("value", [False, "true", None])
def test_unverified_email_refused(env, idp, value):
    client, _, state = env
    idp.overrides = {"email_verified": value}
    assert sso(client, idp) == ("error", "email_unverified")
    assert events(state, "sso.refused")


# -- state, browser binding and PKCE ---------------------------------------------------------

def test_wrong_or_missing_state_refused(env, idp):
    client, _, _ = env
    assert sso(client, idp, tamper=lambda got, b: {**got, "state": "made-up-state"}) == ("error", "invalid_state")
    assert sso(client, idp, tamper=lambda got, b: {**got, "state": None}) == ("error", "invalid_state")
    assert idp.token_calls == 0                            # refused before any code exchange


def test_state_is_single_use_and_bound_to_the_browser(env, idp):
    client, _, _ = env
    b = browser(client)
    got = idp.authorize(b.get("/api/auth/sso/mock/start", follow_redirects=False).headers["location"])
    url = f"/api/auth/sso/mock/callback?code={got['code']}&state={got['state']}"
    # The same callback URL opened in another browser (login CSRF) is refused.
    other = browser(client)
    assert "sso_error=invalid_state" in other.get(url, follow_redirects=False).headers["location"]
    # ... and the state is spent, so the right browser cannot replay it either.
    assert "sso_error=invalid_state" in b.get(url, follow_redirects=False).headers["location"]


def test_pkce_verifier_must_match(env, idp):
    client, _, _ = env

    def swap_challenge(got, b):
        idp.codes[got["code"]]["challenge"] = "not-the-challenge"

    assert sso(client, idp, tamper=swap_challenge) == ("error", "token_exchange_failed")


def test_idp_error_is_cancelled(env, idp):
    client, _, _ = env
    assert sso(client, idp, tamper=lambda got, b: {"error": "access_denied", "state": got["state"]}) == \
        ("error", "cancelled")


def test_handoff_code_rejects_junk(env, idp):
    client, _, _ = env
    assert browser(client).post("/api/auth/sso/exchange", json={"code": "x" * 43}).status_code == 401
    assert browser(client).post("/api/auth/sso/exchange", json={"code": "../../etc"}).status_code == 401


# -- org mapping -----------------------------------------------------------------------------

def test_unknown_domain_refused_never_default_org(env, idp):
    client, _, state = env
    idp.email, idp.subject = "stranger@nowhere.test", "sub-stranger"
    assert sso(client, idp) == ("error", "no_org")
    with use_scope(SYSTEM):
        assert state.store.user_login_row("stranger@nowhere.test") is None
    ev = events(state, "sso.refused")[0]
    assert ev["org_id"] is None and ev["detail"]["reason"] == "no_matching_org"


def test_auto_join_as_viewer_through_verified_domain(env, idp):
    client, _, state = env
    org = ana_org(client)
    verified_domain(client, idp, "acme.test", "viewer")
    idp.email, idp.subject = "bob@acme.test", "sub-bob"
    status, token = sso(client, idp)
    assert status == "ok"
    bob = me(client, token)
    assert bob["org_id"] == org and bob["org_role"] == "viewer"
    join = events(state, "sso.join")[0]
    assert join["org_id"] == org and join["detail"]["mode"] == "domain" and join["detail"]["role"] == "viewer"
    # A viewer cannot ask, and has no usable password.
    r = client.post("/api/auth/login", json={"email": "bob@acme.test", "password": "!"})
    assert r.status_code == 401


def test_auto_join_needs_a_verified_domain_and_auto_join_on(env, idp):
    client, _, state = env
    r = client.post("/api/org/sso/domains", json={"domain": "acme.test"})
    d = r.json()
    assert client.put("/api/org/sso", json={"auto_join_role": "viewer"}).status_code == 200
    idp.email, idp.subject = "bob@acme.test", "sub-bob"
    assert sso(client, idp) == ("error", "no_org")                # claimed, not verified
    # Wrong TXT value: not verified.
    idp.dns[d["txt_name"]] = ["verdict-domain-verification=wrong"]
    assert client.post(f"/api/org/sso/domains/{d['id']}/verify").status_code == 409
    idp.dns[d["txt_name"]] = [d["txt_value"]]
    assert client.post(f"/api/org/sso/domains/{d['id']}/verify").status_code == 200
    assert client.put("/api/org/sso", json={"auto_join_role": None}).status_code == 200
    assert sso(client, idp) == ("error", "no_org")                # verified, auto-join off
    off = [e for e in events(state, "sso.refused") if e["detail"]["reason"] == "auto_join_off"]
    assert off and off[0]["org_id"] == ana_org(client)


@pytest.mark.parametrize("role", ["owner", "approver"])
def test_auto_join_role_is_never_owner_or_approver(env, idp, role):
    client, _, _ = env
    assert client.put("/api/org/sso", json={"auto_join_role": role}).status_code == 422


def test_domain_verified_by_one_org_only(env, idp):
    client, _, _ = env
    verified_domain(client, idp, "acme.test")
    other = browser(client)
    login_as(other, signup(other, "eve@evil.test", name="Eve"))
    r = other.post("/api/org/sso/domains", json={"domain": "ACME.test"})
    assert r.status_code == 200                                    # claiming is allowed...
    d = r.json()
    idp.dns[d["txt_name"]] = [d["txt_value"]]
    assert other.post(f"/api/org/sso/domains/{d['id']}/verify").status_code == 409   # ...verifying is not


def test_invite_role_honoured(env, idp):
    client, _, state = env
    r = client.post("/api/org/invites", json={"email": "Carol@Partner.test", "role": "approver"})
    assert r.status_code == 200, r.text
    idp.email, idp.subject = "carol@partner.test", "sub-carol"
    status, token = sso(client, idp)
    assert status == "ok"
    carol = me(client, token)
    assert carol["org_id"] == ana_org(client) and carol["org_role"] == "approver"
    inv = client.get("/api/org/invites").json()[0]
    assert inv["accepted_by"] == carol["id"]
    assert events(state, "sso.join")[0]["detail"]["mode"] == "invite"


def test_revoked_invite_does_not_join(env, idp):
    client, _, _ = env
    inv = client.post("/api/org/invites", json={"email": "dan@partner.test", "role": "analyst"}).json()
    assert client.delete(f"/api/org/invites/{inv['id']}").status_code == 200
    idp.email, idp.subject = "dan@partner.test", "sub-dan"
    assert sso(client, idp) == ("error", "no_org")


def test_invite_beats_domain_auto_join(env, idp):
    client, _, _ = env
    verified_domain(client, idp, "acme.test", "viewer")
    client.post("/api/org/invites", json={"email": "lead@acme.test", "role": "analyst"})
    idp.email, idp.subject = "lead@acme.test", "sub-lead"
    _, token = sso(client, idp)
    assert me(client, token)["org_role"] == "analyst"


def test_owner_settings_need_owner(env, idp):
    client, _, _ = env
    r = client.post("/api/org/members", json={"name": "Vi", "email": "vi@test.local", "password": "password-123",
                                              "role": "approver"})
    assert r.status_code == 200
    vi = browser(client)
    login_as(vi, vi.post("/api/auth/login", json={"email": "vi@test.local", "password": "password-123"})
             .json()["token"])
    assert vi.get("/api/org/sso").status_code == 403
    assert vi.put("/api/org/sso", json={"require_sso": False}).status_code == 403
    assert vi.post("/api/org/sso/domains", json={"domain": "x.test"}).status_code == 403
    assert vi.post("/api/org/invites", json={"email": "z@x.test"}).status_code == 403
    assert browser(client).get("/api/org/sso").status_code == 401


def test_operator_and_inactive_accounts_are_not_signed_in(env, idp):
    client, _, _ = env
    idp.email, idp.subject = "admin@test.local", "sub-admin"
    assert sso(client, idp) == ("error", "password_only")          # the platform operator keeps a password
    r = client.post("/api/org/members", json={"name": "Off", "email": "off@test.local", "password": "password-123"})
    off_id = r.json()["id"]
    assert client.put(f"/api/org/members/{off_id}", json={"active": False}).status_code == 200
    idp.email, idp.subject = "off@test.local", "sub-off"
    assert sso(client, idp) == ("error", "inactive")


# -- require SSO -------------------------------------------------------------------------------

def test_password_login_still_works_and_require_sso_blocks_members(env, idp):
    client, _, state = env
    r = client.post("/api/org/members", json={"name": "Mo", "email": "mo@test.local", "password": "password-123"})
    assert r.status_code == 200
    login = {"email": "mo@test.local", "password": "password-123"}
    assert browser(client).post("/api/auth/login", json=login).status_code == 200

    assert client.put("/api/org/sso", json={"require_sso": True}).status_code == 200
    r = browser(client).post("/api/auth/login", json=login)
    assert r.status_code == 403 and "single sign-on" in r.json()["detail"]
    assert events(state, "sso.password.refused")
    # The owner keeps the break-glass password.
    ana = {"email": "ana@test.local", "password": "password-123"}
    assert browser(client).post("/api/auth/login", json=ana).status_code == 200
    # The provider is never affected.
    as_admin(client)
    # SSO still signs the member in.
    idp.email, idp.subject = "mo@test.local", "sub-mo"
    assert sso(client, idp)[0] == "ok"

    # Turning the owners' password off needs the owner to have used SSO first.
    r = client.put("/api/org/sso", json={"require_sso": True, "owner_password_fallback": False})
    assert r.status_code == 409
    idp.email, idp.subject = "ana@test.local", "sub-ana"
    assert sso(client, idp)[0] == "ok"
    r = client.put("/api/org/sso", json={"require_sso": True, "owner_password_fallback": False})
    assert r.status_code == 200
    assert browser(client).post("/api/auth/login", json=ana).status_code == 403


def test_require_sso_needs_sso_configured(env):
    client, _, _ = env
    assert client.put("/api/org/sso", json={"require_sso": True}).status_code == 409


def test_password_login_allowed_rules():
    class FakeStore:
        def __init__(self, s):
            self.s = s

        def org_sso_settings(self, _org):
            return self.s

    on = {"require_sso": True, "owner_password_fallback": True, "auto_join_role": None}
    assert password_login_allowed(FakeStore(on), {"role": "admin", "org_id": "o", "org_role": "viewer"})
    assert password_login_allowed(FakeStore(on), {"role": "analyst", "org_id": "o", "org_role": "owner"})
    assert not password_login_allowed(FakeStore(on), {"role": "analyst", "org_id": "o", "org_role": "approver"})
    off = {**on, "owner_password_fallback": False}
    assert not password_login_allowed(FakeStore(off), {"role": "analyst", "org_id": "o", "org_role": "owner"})


# -- no secrets in logs or audit -----------------------------------------------------------------

def test_no_token_or_secret_in_logs_or_audit(env, idp, caplog):
    client, _, state = env
    seen: list[str] = []
    original = idp.token

    def spy(request):
        resp = original(request)
        seen.append(resp.json()["id_token"])
        return resp

    idp.token = spy
    caplog.set_level(logging.DEBUG)
    b = browser(client)
    start = b.get("/api/auth/sso/mock/start", follow_redirects=False)
    got = idp.authorize(start.headers["location"])
    nonce = parse_qs(urlparse(start.headers["location"]).query)["nonce"][0]
    cb = b.get(f"/api/auth/sso/mock/callback?code={got['code']}&state={got['state']}", follow_redirects=False)
    handoff = cb.headers["location"].split("#code=")[1]
    token = b.post("/api/auth/sso/exchange", json={"code": handoff}).json()["token"]

    secrets_ = [seen[0], got["code"], got["state"], nonce, handoff, token, CLIENT_SECRET]
    logs = caplog.text
    dumped = json.dumps(events(state))
    for s in secrets_:
        assert s not in logs
        assert s not in dumped
    # The access log line of a callback has the code and state removed.
    line = redact(f'"GET /api/auth/sso/mock/callback?code={got["code"]}&state={got["state"]} HTTP/1.1" 302')
    assert got["code"] not in line and got["state"] not in line


def test_stored_login_state_is_hashed(env, idp):
    client, _, state = env
    b = browser(client)
    loc = b.get("/api/auth/sso/mock/start", follow_redirects=False).headers["location"]
    state_value = parse_qs(urlparse(loc).query)["state"][0]
    with use_scope(SYSTEM):
        rows = state.store._all("SELECT * FROM sso_logins")
    assert rows and state_value not in json.dumps(rows)
    assert b.cookies.get("verdict_sso") not in json.dumps(rows)
