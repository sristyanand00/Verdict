-- 0002: tenant intelligence profiles, tenant database connections, audit events.

-- Versioned per-org configuration: which model plays each agent role, the agent
-- policy, retrieval settings and an optional customer adapter. Promoted only after
-- an evaluation of the same configuration (verdict/intelligence/profiles.py).
CREATE TABLE IF NOT EXISTS tenant_profiles (
    id TEXT PRIMARY KEY, org_id TEXT NOT NULL, version INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('draft', 'approved', 'active', 'retired')),
    config TEXT NOT NULL, config_sha256 TEXT NOT NULL, notes TEXT,
    created_by TEXT, created_at TEXT NOT NULL,
    evaluation_id TEXT, evaluated_config_sha256 TEXT, evaluation_summary TEXT,
    approved_by TEXT, approved_at TEXT, activated_by TEXT, activated_at TEXT,
    UNIQUE (org_id, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS tenant_profiles_one_active ON tenant_profiles (org_id) WHERE status = 'active';

-- An org's own data sources. ``secret`` is the connection settings encrypted with
-- VERDICT_SECRET_KEY (verdict/secretbox.py); it is never returned by the API.
CREATE TABLE IF NOT EXISTS connections (
    id TEXT PRIMARY KEY, org_id TEXT NOT NULL, name TEXT NOT NULL, engine TEXT NOT NULL,
    secret TEXT NOT NULL, key_id TEXT NOT NULL, created_by TEXT, created_at TEXT NOT NULL,
    last_tested_at TEXT, last_test_ok INTEGER,
    UNIQUE (org_id, name)
);

-- Who did what: configuration changes, approvals, model calls, database access.
-- ``detail`` holds ids, counts and outcomes only: never credentials, questions or rows.
CREATE TABLE IF NOT EXISTS audit_events (
    id TEXT PRIMARY KEY, org_id TEXT, actor TEXT, action TEXT NOT NULL, target TEXT,
    detail TEXT NOT NULL, request_id TEXT, at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS audit_events_org_at ON audit_events (org_id, at);

-- Audit events never change, and are deleted only by the retention purge, which
-- sets app.audit_purge for its own transaction (Store.purge_audit_events).
CREATE OR REPLACE FUNCTION audit_events_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP IN ('UPDATE', 'TRUNCATE') THEN
        RAISE EXCEPTION 'audit events cannot be changed';
    END IF;
    IF COALESCE(current_setting('app.audit_purge', true), '') <> 'on' THEN
        RAISE EXCEPTION 'audit events are deleted only by the retention purge';
    END IF;
    RETURN OLD;
END $$;
DROP TRIGGER IF EXISTS audit_events_guard ON audit_events;
CREATE TRIGGER audit_events_guard BEFORE UPDATE OR DELETE ON audit_events
    FOR EACH ROW EXECUTE FUNCTION audit_events_guard();
DROP TRIGGER IF EXISTS audit_events_no_truncate ON audit_events;
CREATE TRIGGER audit_events_no_truncate BEFORE TRUNCATE ON audit_events EXECUTE FUNCTION audit_events_guard();

DO $$
DECLARE
    t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['tenant_profiles', 'connections'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
        EXECUTE format('DROP POLICY IF EXISTS tenant ON %I', t);
        EXECUTE format('CREATE POLICY tenant ON %I USING (app_platform_access() OR org_id = app_current_org())'
                       ' WITH CHECK (app_platform_access() OR org_id = app_current_org())', t);
    END LOOP;
END
$$;

-- Audit events: an org reads and writes its own; platform events (org_id NULL) and
-- every org's events only with platform access.
ALTER TABLE audit_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE audit_events FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant ON audit_events;
CREATE POLICY tenant ON audit_events USING (app_platform_access() OR org_id = app_current_org())
    WITH CHECK (app_platform_access() OR org_id = app_current_org());
