#!/bin/sh
# Runs once, when the postgres container creates its data directory.
#   verdict_app      owns the database and its tables; migrations run as it (verdict-migrate)
#   verdict_runtime  what the API connects as: read and write rows only (granted by
#                    verdict-migrate --grant-runtime), so the API cannot ALTER or DROP anything
# Neither is a superuser or has BYPASSRLS: PostgresStore refuses roles that would skip
# row-level security. Passwords come from the environment and are passed as psql
# variables, never pasted into SQL. pgvector's extension is created here, as the superuser.
set -eu
: "${VERDICT_DB_PASSWORD:?set VERDICT_DB_PASSWORD}"
: "${VERDICT_RUNTIME_PASSWORD:?set VERDICT_RUNTIME_PASSWORD}"
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres \
     -v pw="$VERDICT_DB_PASSWORD" -v rpw="$VERDICT_RUNTIME_PASSWORD" <<'SQL'
CREATE ROLE verdict_app LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE PASSWORD :'pw';
CREATE ROLE verdict_runtime LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE PASSWORD :'rpw';
CREATE DATABASE verdict OWNER verdict_app;
\connect verdict
CREATE EXTENSION IF NOT EXISTS vector;
SQL
