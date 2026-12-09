-- 0004: single sign-on (OIDC). Same tables as SQLite (verdict/store/sso.py, SQLITE_0004).
--
--   sso_identities     (provider, subject) -> user; later logins match on sub, not email
--   org_sso_settings   auto-join role for verified domains, "require SSO", owners' break-glass password
--   org_domains        email domains an org claims; verified by a DNS TXT record, for one org at most
--   org_invites        an email invited into an org with a role
--   sso_logins         started logins (hashed state, nonce, PKCE verifier, hashed browser cookie)
--   sso_handoffs       one-time codes the browser trades for a session after the callback
--
-- Row-level security: the org tables are tenant tables (an owner manages their own
-- org's rows; login-time lookups run with platform access). sso_logins and
-- sso_handoffs hold no tenant data and are internal only, like sessions.

CREATE TABLE IF NOT EXISTS sso_identities (
    provider TEXT NOT NULL, subject TEXT NOT NULL, user_id TEXT NOT NULL REFERENCES users(id),
    org_id TEXT, email TEXT, created_at TEXT NOT NULL, last_login_at TEXT,
    PRIMARY KEY (provider, subject)
);
CREATE UNIQUE INDEX IF NOT EXISTS sso_identities_user_provider ON sso_identities (user_id, provider);

CREATE TABLE IF NOT EXISTS org_sso_settings (
    org_id TEXT PRIMARY KEY,
    auto_join_role TEXT CHECK (auto_join_role IS NULL OR auto_join_role IN ('analyst', 'viewer')),
    require_sso INTEGER NOT NULL DEFAULT 0, owner_password_fallback INTEGER NOT NULL DEFAULT 1,
    updated_by TEXT, updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS org_domains (
    id TEXT PRIMARY KEY, org_id TEXT NOT NULL, domain TEXT NOT NULL, challenge TEXT NOT NULL,
    verified_at TEXT, created_by TEXT, created_at TEXT NOT NULL,
    UNIQUE (org_id, domain)
);
CREATE UNIQUE INDEX IF NOT EXISTS org_domains_verified ON org_domains (domain) WHERE verified_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS org_invites (
    id TEXT PRIMARY KEY, org_id TEXT NOT NULL, email TEXT NOT NULL,
    org_role TEXT NOT NULL CHECK (org_role IN ('owner', 'approver', 'analyst', 'viewer')),
    created_by TEXT, created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
    accepted_at TEXT, accepted_by TEXT, revoked_at TEXT
);
CREATE INDEX IF NOT EXISTS org_invites_email ON org_invites (lower(email));

CREATE TABLE IF NOT EXISTS sso_logins (
    state_hash TEXT PRIMARY KEY, provider TEXT NOT NULL, nonce TEXT NOT NULL,
    code_verifier TEXT NOT NULL, browser_hash TEXT NOT NULL,
    created_at TEXT NOT NULL, expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sso_handoffs (
    code_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id), provider TEXT NOT NULL,
    created_at TEXT NOT NULL, expires_at TEXT NOT NULL
);

DO $$
DECLARE
    t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['sso_identities', 'org_sso_settings', 'org_domains', 'org_invites'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
        EXECUTE format('DROP POLICY IF EXISTS tenant ON %I', t);
        EXECUTE format('CREATE POLICY tenant ON %I USING (app_platform_access() OR org_id = app_current_org())'
                       ' WITH CHECK (app_platform_access() OR org_id = app_current_org())', t);
    END LOOP;
    FOREACH t IN ARRAY ARRAY['sso_logins', 'sso_handoffs'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
        EXECUTE format('DROP POLICY IF EXISTS internal ON %I', t);
        EXECUTE format('CREATE POLICY internal ON %I USING (app_platform_access())'
                       ' WITH CHECK (app_platform_access())', t);
    END LOOP;
END
$$;
