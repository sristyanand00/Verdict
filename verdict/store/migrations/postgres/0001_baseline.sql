-- Verdict app database on PostgreSQL 16: the same tables and columns as the
-- SQLite schema in verdict/store/db.py (tests/test_store_postgres.py checks
-- they match), plus row-level security.
--
-- Differences from SQLite, all invisible to Store methods:
--   * rowid: an identity column on the tables whose queries order by rowid.
--     PostgresStore drops it from returned rows.
--   * users.email: a unique index on lower(email) replaces COLLATE NOCASE.
--   * AUTOINCREMENT ids are identity columns.
--
-- Row-level security
--   Every transaction sets two settings from the caller's scope
--   (verdict/store/scope.py):
--     app.current_org_id   the caller's org; '' when there is none
--     app.platform_access  'on' for the provider and internal jobs
--   No scope means no rows. FORCE makes the policies apply to the table owner
--   too, so the app may own its tables; a superuser or BYPASSRLS role would
--   still skip them, which PostgresStore refuses to run as.
--
--   tenant tables      a row is visible and writable only inside its org
--   knowledge tables   also readable when org_id IS NULL (the provider's
--                      knowledge on preloaded databases); written only inside
--                      the org, so an org cannot change the provider's rows
--   ask_cache          a tenant table: answers are cached per org (the org is
--                      in the cache key too), never shared between orgs
--   orgs               tenants may read their own org, not change it
--   sessions           internal lookups only (login, logout, token check)
--   settings, knowledge_versions: no tenant data (server settings, counters)

CREATE TABLE IF NOT EXISTS orgs (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL, password_hash TEXT NOT NULL,
    role TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, balance INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, org_id TEXT REFERENCES orgs(id), org_role TEXT NOT NULL DEFAULT 'owner',
    rowid BIGINT GENERATED ALWAYS AS IDENTITY
);
ALTER TABLE users ADD COLUMN IF NOT EXISTS service INTEGER NOT NULL DEFAULT 0;
CREATE UNIQUE INDEX IF NOT EXISTS users_email_ci ON users (lower(email));
CREATE INDEX IF NOT EXISTS users_org ON users (org_id);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL, expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS databases (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, path TEXT NOT NULL, source TEXT NOT NULL,
    tables_count INTEGER NOT NULL, created_at TEXT NOT NULL, user_id TEXT, org_id TEXT
);
CREATE INDEX IF NOT EXISTS databases_org ON databases (org_id);
CREATE TABLE IF NOT EXISTS asks (
    id TEXT PRIMARY KEY, database_id TEXT NOT NULL, question TEXT NOT NULL, model TEXT NOT NULL,
    level TEXT NOT NULL, answer_text TEXT, response TEXT NOT NULL, latency_ms INTEGER NOT NULL,
    created_at TEXT NOT NULL, flagged INTEGER NOT NULL DEFAULT 0, flag_note TEXT,
    user_id TEXT, thread_id TEXT, parent_ask_id TEXT, org_id TEXT,
    rowid BIGINT GENERATED ALWAYS AS IDENTITY
);
CREATE INDEX IF NOT EXISTS asks_created ON asks (created_at);
CREATE INDEX IF NOT EXISTS asks_org ON asks (org_id, created_at);
CREATE TABLE IF NOT EXISTS review_items (
    id TEXT PRIMARY KEY, ask_id TEXT NOT NULL REFERENCES asks(id), source TEXT NOT NULL,
    status TEXT NOT NULL, final_sql TEXT, final_columns TEXT, final_rows TEXT, note TEXT,
    created_at TEXT NOT NULL, resolved_at TEXT, user_id TEXT, org_id TEXT,
    rowid BIGINT GENERATED ALWAYS AS IDENTITY
);
CREATE INDEX IF NOT EXISTS review_status ON review_items (status);
CREATE INDEX IF NOT EXISTS review_org ON review_items (org_id, status);
CREATE TABLE IF NOT EXISTS meanings (
    id TEXT PRIMARY KEY, database_id TEXT NOT NULL, term TEXT NOT NULL, definition TEXT NOT NULL,
    sql_hint TEXT, created_at TEXT NOT NULL, org_id TEXT
);
CREATE TABLE IF NOT EXISTS examples (
    id TEXT PRIMARY KEY, database_id TEXT NOT NULL, question TEXT NOT NULL, sql TEXT NOT NULL,
    columns TEXT NOT NULL, rows TEXT NOT NULL, from_review_id TEXT, created_at TEXT NOT NULL,
    org_id TEXT
);
CREATE TABLE IF NOT EXISTS known_numbers (
    id TEXT PRIMARY KEY, database_id TEXT NOT NULL, name TEXT NOT NULL, question TEXT NOT NULL,
    sql TEXT NOT NULL, columns TEXT NOT NULL, value TEXT NOT NULL, created_at TEXT NOT NULL,
    last_checked_at TEXT, last_ok INTEGER, org_id TEXT
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS credit_ledger (
    id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id), at TEXT NOT NULL,
    kind TEXT NOT NULL, amount INTEGER NOT NULL, balance_after INTEGER NOT NULL,
    ask_id TEXT, question TEXT, note TEXT, org_id TEXT,
    rowid BIGINT GENERATED ALWAYS AS IDENTITY
);
CREATE INDEX IF NOT EXISTS ledger_user ON credit_ledger (user_id, at);
CREATE TABLE IF NOT EXISTS saved (
    id TEXT PRIMARY KEY, user_id TEXT NOT NULL, ask_id TEXT NOT NULL, name TEXT NOT NULL,
    sql TEXT NOT NULL, level TEXT NOT NULL, last_value TEXT, last_run_at TEXT NOT NULL,
    changed INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, database_id TEXT, question TEXT,
    analysis_mode TEXT NOT NULL DEFAULT 'direct', cadence TEXT NOT NULL DEFAULT 'manual',
    next_run_at TEXT, baseline_mean DOUBLE PRECISION, baseline_std DOUBLE PRECISION, history TEXT,
    anomaly_detected INTEGER NOT NULL DEFAULT 0, anomaly_detail TEXT, org_id TEXT,
    rowid BIGINT GENERATED ALWAYS AS IDENTITY
);
CREATE INDEX IF NOT EXISTS saved_org ON saved (org_id);
CREATE TABLE IF NOT EXISTS ask_events (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, ask_id TEXT NOT NULL,
    actor TEXT NOT NULL, action TEXT NOT NULL, detail TEXT, created_at TEXT NOT NULL, org_id TEXT
);
CREATE INDEX IF NOT EXISTS events_ask ON ask_events (ask_id);
CREATE TABLE IF NOT EXISTS ask_cache (
    key TEXT PRIMARY KEY, database_id TEXT NOT NULL, question TEXT NOT NULL,
    response TEXT NOT NULL, created_at TEXT NOT NULL, org_id TEXT
);
CREATE INDEX IF NOT EXISTS cache_db ON ask_cache (database_id);
CREATE TABLE IF NOT EXISTS knowledge_versions (
    database_id TEXT PRIMARY KEY, version INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS ask_log (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, created_at TEXT NOT NULL,
    kind TEXT NOT NULL, user_id TEXT, database_id TEXT, model TEXT, outcome TEXT NOT NULL,
    cache_hit INTEGER NOT NULL DEFAULT 0, level TEXT, n_attempts INTEGER, total_ms INTEGER,
    model_ms INTEGER, prompt_tokens INTEGER, completion_tokens INTEGER, ask_id TEXT, org_id TEXT
);
CREATE INDEX IF NOT EXISTS ask_log_created ON ask_log (created_at);
CREATE TABLE IF NOT EXISTS contracts (
    id TEXT PRIMARY KEY, org_id TEXT NOT NULL, database_id TEXT NOT NULL, metric_id TEXT NOT NULL,
    version INTEGER NOT NULL, status TEXT NOT NULL, contract TEXT NOT NULL,
    created_by TEXT, created_at TEXT NOT NULL, approved_by TEXT, approved_at TEXT,
    UNIQUE (org_id, database_id, metric_id, version)
);
CREATE TABLE IF NOT EXISTS receipts (
    id TEXT PRIMARY KEY, org_id TEXT NOT NULL, user_id TEXT, ask_id TEXT,
    decision TEXT NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL
);
ALTER TABLE receipts ADD COLUMN IF NOT EXISTS payload_sha256 TEXT;
ALTER TABLE receipts ADD COLUMN IF NOT EXISTS approval_status TEXT NOT NULL DEFAULT 'not_required';
ALTER TABLE receipts ADD COLUMN IF NOT EXISTS approved_by TEXT;
ALTER TABLE receipts ADD COLUMN IF NOT EXISTS approved_at TEXT;
ALTER TABLE receipts ADD COLUMN IF NOT EXISTS approval_note TEXT;
CREATE INDEX IF NOT EXISTS receipts_pending ON receipts (org_id, approval_status);
CREATE TABLE IF NOT EXISTS data_policies (
    org_id TEXT NOT NULL, database_id TEXT NOT NULL, data_policy TEXT NOT NULL,
    updated_by TEXT, updated_at TEXT NOT NULL, PRIMARY KEY (org_id, database_id)
);

CREATE TABLE IF NOT EXISTS api_keys (
    id TEXT PRIMARY KEY, org_id TEXT NOT NULL, user_id TEXT NOT NULL, name TEXT NOT NULL,
    key_hash TEXT NOT NULL UNIQUE, prefix TEXT NOT NULL, created_by TEXT NOT NULL,
    created_at TEXT NOT NULL, revoked_at TEXT, last_used_at TEXT
);
CREATE TABLE IF NOT EXISTS evaluations (
    id TEXT PRIMARY KEY, org_id TEXT NOT NULL, user_id TEXT, suite TEXT NOT NULL,
    summary TEXT NOT NULL, cases TEXT NOT NULL, created_at TEXT NOT NULL
);

-- Receipts are an audit record: never deleted or truncated; content, decision,
-- requester and org never change; the approval fields change once, from
-- 'pending'. (The table owner could drop the trigger; run the app as the
-- DML-only role from grant_runtime_role, which cannot.)
CREATE OR REPLACE FUNCTION receipts_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP IN ('DELETE', 'TRUNCATE') THEN
        RAISE EXCEPTION 'receipts cannot be deleted';
    END IF;
    IF (NEW.id, NEW.org_id, NEW.user_id, NEW.ask_id, NEW.decision, NEW.payload, NEW.payload_sha256,
        NEW.created_at) IS DISTINCT FROM (OLD.id, OLD.org_id, OLD.user_id, OLD.ask_id, OLD.decision,
        OLD.payload, OLD.payload_sha256, OLD.created_at) OR OLD.approval_status <> 'pending'
        OR NEW.approval_status NOT IN ('approved', 'rejected') OR NEW.approved_by IS NULL THEN
        RAISE EXCEPTION 'receipts are immutable';
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS receipts_guard ON receipts;
CREATE TRIGGER receipts_guard BEFORE UPDATE OR DELETE ON receipts FOR EACH ROW EXECUTE FUNCTION receipts_guard();
DROP TRIGGER IF EXISTS receipts_no_truncate ON receipts;
CREATE TRIGGER receipts_no_truncate BEFORE TRUNCATE ON receipts EXECUTE FUNCTION receipts_guard();
CREATE INDEX IF NOT EXISTS receipts_org ON receipts (org_id, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS contracts_one_approved
    ON contracts (org_id, database_id, metric_id) WHERE status = 'approved';

-- The caller's scope, as set by PostgresStore at the start of each transaction.
CREATE OR REPLACE FUNCTION app_current_org() RETURNS text
    LANGUAGE sql STABLE AS $$ SELECT NULLIF(current_setting('app.current_org_id', true), '') $$;
CREATE OR REPLACE FUNCTION app_platform_access() RETURNS boolean
    LANGUAGE sql STABLE AS $$ SELECT COALESCE(current_setting('app.platform_access', true), '') = 'on' $$;

DO $$
DECLARE
    t text;
BEGIN
    -- tenant tables: the org's own rows only
    FOREACH t IN ARRAY ARRAY['users', 'databases', 'asks', 'review_items', 'saved', 'ask_log',
                             'ask_events', 'credit_ledger', 'contracts', 'receipts', 'ask_cache',
                             'data_policies', 'api_keys', 'evaluations'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
        EXECUTE format('DROP POLICY IF EXISTS tenant ON %I', t);
        EXECUTE format('CREATE POLICY tenant ON %I USING (app_platform_access() OR org_id = app_current_org())'
                       ' WITH CHECK (app_platform_access() OR org_id = app_current_org())', t);
    END LOOP;

    -- knowledge: the org's rows, plus read-only provider rows (org_id NULL)
    FOREACH t IN ARRAY ARRAY['meanings', 'examples', 'known_numbers'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
        EXECUTE format('DROP POLICY IF EXISTS tenant ON %I', t);
        EXECUTE format('DROP POLICY IF EXISTS provider_read ON %I', t);
        EXECUTE format('CREATE POLICY tenant ON %I USING (app_platform_access() OR org_id = app_current_org())'
                       ' WITH CHECK (app_platform_access() OR org_id = app_current_org())', t);
        EXECUTE format('CREATE POLICY provider_read ON %I FOR SELECT'
                       ' USING (org_id IS NULL AND app_current_org() IS NOT NULL)', t);
    END LOOP;
END
$$;

ALTER TABLE orgs ENABLE ROW LEVEL SECURITY;
ALTER TABLE orgs FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant ON orgs;
DROP POLICY IF EXISTS platform ON orgs;
CREATE POLICY tenant ON orgs FOR SELECT USING (id = app_current_org());
CREATE POLICY platform ON orgs USING (app_platform_access()) WITH CHECK (app_platform_access());

ALTER TABLE sessions ENABLE ROW LEVEL SECURITY;
ALTER TABLE sessions FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS internal ON sessions;
CREATE POLICY internal ON sessions USING (app_platform_access()) WITH CHECK (app_platform_access());
