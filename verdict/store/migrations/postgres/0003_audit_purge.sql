-- Audit retention runs as the table owner, not as the app.
--
-- Before: the guard let a delete through whenever app.audit_purge was 'on', and any
-- role can set a custom setting, so the app's own DML-only role could open it.
-- Now a delete passes only when it runs as the owner of audit_events and removes a
-- row older than audit_retention.purge_before. Only the owner can write that row,
-- and audit_purge() (a SECURITY DEFINER function owned by the table owner) sets it
-- for its own transaction. The app role may call the function; it cannot open the
-- guard itself.
--
-- audit_purge also refuses a cutoff newer than audit_retention.min_days (default
-- 30), which only the owner can change:
--     UPDATE audit_retention SET min_days = 90;      -- as the owner of the tables
-- The purge still runs under the caller's row-level security scope.
-- SQLite has the same table and rules (verdict/store/migrate.py, _SQLITE_0003).

CREATE TABLE IF NOT EXISTS audit_retention (
    id INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    min_days INTEGER NOT NULL DEFAULT 30 CHECK (min_days >= 0),
    purge_before TEXT
);
INSERT INTO audit_retention (id, min_days) VALUES (1, 30) ON CONFLICT (id) DO NOTHING;

-- true when the current role owns the table
CREATE OR REPLACE FUNCTION app_is_table_owner(schema_name name, table_name name) RETURNS boolean
    LANGUAGE sql STABLE AS $$
    SELECT EXISTS (SELECT 1 FROM pg_tables WHERE schemaname = schema_name AND tablename = table_name
                   AND tableowner = current_user)
$$;

CREATE OR REPLACE FUNCTION audit_events_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP IN ('UPDATE', 'TRUNCATE') THEN
        RAISE EXCEPTION 'audit events cannot be changed';
    END IF;
    IF NOT app_is_table_owner(TG_TABLE_SCHEMA, TG_TABLE_NAME)
            OR NOT (OLD.at < COALESCE((SELECT purge_before FROM audit_retention WHERE id = 1), '')) THEN
        RAISE EXCEPTION 'audit events are deleted only by the retention purge (audit_purge)';
    END IF;
    RETURN OLD;
END $$;

-- Only the owner writes audit_retention, whatever privileges other roles were granted.
CREATE OR REPLACE FUNCTION audit_retention_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT app_is_table_owner(TG_TABLE_SCHEMA, TG_TABLE_NAME) THEN
        RAISE EXCEPTION 'only the owner of the tables changes the audit retention';
    END IF;
    RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
END $$;
DROP TRIGGER IF EXISTS audit_retention_guard ON audit_retention;
CREATE TRIGGER audit_retention_guard BEFORE INSERT OR UPDATE OR DELETE ON audit_retention
    FOR EACH ROW EXECUTE FUNCTION audit_retention_guard();
DROP TRIGGER IF EXISTS audit_retention_no_truncate ON audit_retention;
CREATE TRIGGER audit_retention_no_truncate BEFORE TRUNCATE ON audit_retention
    EXECUTE FUNCTION audit_retention_guard();

-- Deletes audit events older than ``before`` (ISO time, the form audit_events.at is
-- stored in); returns how many. Runs as the owner of this function: the table owner.
CREATE OR REPLACE FUNCTION audit_purge(before text) RETURNS bigint
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    floor_days integer;
    n bigint;
BEGIN
    SELECT min_days INTO floor_days FROM audit_retention WHERE id = 1 FOR UPDATE;
    floor_days := COALESCE(floor_days, 30);
    IF before::timestamptz > now() - make_interval(days => floor_days) THEN
        RAISE EXCEPTION 'audit events are kept at least % days (audit_retention.min_days)', floor_days;
    END IF;
    UPDATE audit_retention SET purge_before = before WHERE id = 1;
    DELETE FROM audit_events WHERE at < before;
    GET DIAGNOSTICS n = ROW_COUNT;
    UPDATE audit_retention SET purge_before = NULL WHERE id = 1;
    RETURN n;
END $$;

-- Callable by roles that already had DELETE on audit_events (a runtime role granted
-- by an earlier verdict-migrate --grant-runtime), and by the owner; not by PUBLIC.
REVOKE ALL ON FUNCTION audit_purge(text) FROM PUBLIC;
DO $$
DECLARE
    r text;
BEGIN
    FOR r IN SELECT DISTINCT grantee FROM information_schema.role_table_grants
             WHERE table_schema = 'public' AND table_name = 'audit_events' AND privilege_type = 'DELETE'
               AND grantee <> current_user AND grantee <> 'PUBLIC' LOOP
        EXECUTE format('GRANT EXECUTE ON FUNCTION audit_purge(text) TO %I', r);
    END LOOP;
END
$$;
