#!/usr/bin/env bash
# Restore test: restore a pg_dump -Fc backup into a scratch database, migrate it, start the
# API on it, and check /ready plus read checks (row counts, receipt hashes, connection
# secrets decrypt with the backed-up key). The production database is never written.
#
#   scripts/restore_check.sh BACKUP.dump [SOURCE_COUNTS.json]
#
# SOURCE_COUNTS.json (optional): `scripts/restore_reads.py --out` run on the source when the
# dump was taken; the restored row counts must then match it exactly.
#
# Environment (no defaults for passwords; nothing is printed):
#   PGHOST, PGPORT          the PostgreSQL 16 server to restore into (default localhost:5432)
#   PGADMIN_USER            a role that may CREATE DATABASE and CREATE EXTENSION (default postgres)
#   PGADMIN_PASSWORD        its password
#   VERDICT_OWNER_ROLE      the role that owns the tables (default verdict_app); must exist
#   VERDICT_DB_PASSWORD     its password
#   VERDICT_RUNTIME_ROLE    optional: the API's DML-only role (default verdict_runtime if
#   VERDICT_RUNTIME_PASSWORD   its password is set); the API then starts as it, as in production
#   VERDICT_SECRET_KEY      the key the backup's connection settings were encrypted with
#   VERDICT_SECRET_KEYS_OLD (optional) earlier keys
#   PG_DOCKER               optional: run psql/pg_restore inside this container (no local client)
#   RESTORE_API_PORT        port for the temporary API (default 8765)
#   KEEP=1                  keep the scratch database afterwards (default: dropped)
#
# Exit 0: the backup restores and the restored app is ready and consistent.
set -euo pipefail

DUMP=${1:?usage: scripts/restore_check.sh BACKUP.dump [SOURCE_COUNTS.json]}
EXPECT=${2:-}
[ -f "$DUMP" ] || { echo "no such backup: $DUMP" >&2; exit 2; }
: "${PGADMIN_PASSWORD:?set PGADMIN_PASSWORD}"
: "${VERDICT_DB_PASSWORD:?set VERDICT_DB_PASSWORD}"

PGHOST=${PGHOST:-localhost}
PGPORT=${PGPORT:-5432}
ADMIN=${PGADMIN_USER:-postgres}
OWNER=${VERDICT_OWNER_ROLE:-verdict_app}
RUNTIME=${VERDICT_RUNTIME_ROLE:-}
if [ -z "$RUNTIME" ] && [ -n "${VERDICT_RUNTIME_PASSWORD:-}" ]; then RUNTIME=verdict_runtime; fi
PORT=${RESTORE_API_PORT:-8765}
SCRATCH="verdict_restore_check_$(date +%Y%m%d%H%M%S)"
HERE=$(cd "$(dirname "$0")/.." && pwd)
WORK=$(mktemp -d)
# Git Bash on Windows: docker.exe and a Windows Python need C:/... paths, and container
# paths (/tmp/...) must not be rewritten into Windows ones.
if command -v cygpath >/dev/null 2>&1; then WORK=$(cygpath -m "$WORK"); DUMP=$(cygpath -m "$DUMP"); export MSYS_NO_PATHCONV=1; fi
API_PID=""
PY=${PYTHON:-"uv run python"}

say() { printf '%s  %s\n' "$(date +%H:%M:%S)" "$*"; }

# psql / pg_restore: local binaries, or inside $PG_DOCKER (the dump is copied in first).
if [ -n "${PG_DOCKER:-}" ]; then
    docker cp "$DUMP" "$PG_DOCKER:/tmp/restore_check.dump" >/dev/null
    IN_DUMP=/tmp/restore_check.dump
    pg() { docker exec -i -e PGPASSWORD="$PGPASSWORD" "$PG_DOCKER" "$@"; }
    DBHOST=127.0.0.1; DBPORT=5432           # as seen from inside the container
else
    IN_DUMP=$DUMP
    pg() { "$@"; }
    DBHOST=$PGHOST; DBPORT=$PGPORT
fi
as_admin() { PGPASSWORD=$PGADMIN_PASSWORD pg "$@" -h "$DBHOST" -p "$DBPORT" -U "$ADMIN"; }

cleanup() {
    status=$?
    if [ -n "$API_PID" ]; then kill "$API_PID" 2>/dev/null || true; wait "$API_PID" 2>/dev/null || true; fi
    if [ "${KEEP:-0}" != "1" ]; then
        as_admin psql -q -d postgres -c "DROP DATABASE IF EXISTS \"$SCRATCH\" WITH (FORCE)" >/dev/null 2>&1 || true
    else
        say "kept scratch database $SCRATCH"
    fi
    rm -rf "$WORK"
    [ -n "${PG_DOCKER:-}" ] && docker exec "$PG_DOCKER" rm -f /tmp/restore_check.dump /tmp/restore_check.list >/dev/null 2>&1
    if [ $status -eq 0 ]; then say "RESTORE CHECK PASSED"; else say "RESTORE CHECK FAILED (exit $status)"; fi
}
trap cleanup EXIT

url() {  # url ROLE PASSWORD: a connection URL to the scratch database (from this machine)
    $PY -c 'import sys, urllib.parse as u; r, p, h, port, db = sys.argv[1:]; print(f"postgresql://{u.quote(r)}:{u.quote(p, safe=str())}@{h}:{port}/{db}")' \
        "$1" "$2" "$PGHOST" "$PGPORT" "$SCRATCH"
}

say "1/6 scratch database $SCRATCH owned by $OWNER (pgvector created by $ADMIN)"
as_admin psql -q -v ON_ERROR_STOP=1 -d postgres -c "CREATE DATABASE \"$SCRATCH\" OWNER \"$OWNER\"" >/dev/null
as_admin psql -q -v ON_ERROR_STOP=1 -d "$SCRATCH" -c "CREATE EXTENSION IF NOT EXISTS vector" >/dev/null

say "2/6 pg_restore as the owner (extensions are left to the admin, created above)"
as_admin pg_restore -l "$IN_DUMP" | grep -v ' EXTENSION ' > "$WORK/list"
if [ -n "${PG_DOCKER:-}" ]; then docker cp "$WORK/list" "$PG_DOCKER:/tmp/restore_check.list" >/dev/null; LIST=/tmp/restore_check.list; else LIST=$WORK/list; fi
as_admin pg_restore --exit-on-error --no-owner --role="$OWNER" -L "$LIST" -d "$SCRATCH" "$IN_DUMP"

OWNER_URL=$(url "$OWNER" "$VERDICT_DB_PASSWORD")
say "3/6 verdict-migrate as the owner${RUNTIME:+ (row rights for $RUNTIME)}"
cd "$HERE"
if [ -n "$RUNTIME" ]; then
    VERDICT_APP_DB_URL=$OWNER_URL $PY -m verdict.store.migrate --grant-runtime "$RUNTIME" >/dev/null
else
    VERDICT_APP_DB_URL=$OWNER_URL $PY -m verdict.store.migrate >/dev/null
fi
VERDICT_APP_DB_URL=$OWNER_URL $PY -m verdict.store.migrate --status >/dev/null || { echo "migrations still pending" >&2; exit 1; }

say "4/6 read checks (row counts${EXPECT:+ against $EXPECT}, receipt hashes, connection secrets)"
VERDICT_APP_DB_URL=$OWNER_URL $PY scripts/restore_reads.py --out "$WORK/reads.json" ${EXPECT:+--expect "$EXPECT"} \
    | $PY -c 'import json,sys; r=json.load(sys.stdin); print("   counts:", r.get("counts")); print("   receipts re-hashed:", r.get("receipts_checked"), " connections decrypted:", r.get("connections_checked")); [print("   PROBLEM:", p) for p in r["problems"]]; sys.exit(0 if r["ok"] else 1)'

if [ -n "$RUNTIME" ]; then
    : "${VERDICT_RUNTIME_PASSWORD:?set VERDICT_RUNTIME_PASSWORD for $RUNTIME}"
    API_URL=$(url "$RUNTIME" "$VERDICT_RUNTIME_PASSWORD")
else
    API_URL=$OWNER_URL
fi
say "5/6 the API on the restored database (port $PORT, VERDICT_APP_DB_MIGRATE=off)"
VERDICT_APP_DB_URL=$API_URL VERDICT_APP_DB_MIGRATE=off $PY -m uvicorn verdict.api.main:app \
    --host 127.0.0.1 --port "$PORT" > "$WORK/api.log" 2>&1 &
API_PID=$!
for _ in $(seq 1 60); do
    curl -fsS "http://127.0.0.1:$PORT/health" >/dev/null 2>&1 && break
    kill -0 "$API_PID" 2>/dev/null || { tail -20 "$WORK/api.log" >&2; exit 1; }
    sleep 1
done

say "6/6 /ready, /health and /metrics"
ready=$(curl -sS -w '\n%{http_code}' "http://127.0.0.1:$PORT/ready")
echo "   /ready: $(echo "$ready" | head -1)"
[ "$(echo "$ready" | tail -1)" = "200" ] || { tail -20 "$WORK/api.log" >&2; exit 1; }
curl -fsS "http://127.0.0.1:$PORT/health" >/dev/null
curl -fsS "http://127.0.0.1:$PORT/metrics" | grep -q '^verdict_db_pool_size' || { echo "/metrics has no pool gauges" >&2; exit 1; }
