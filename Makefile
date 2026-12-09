# Everyday commands. Python runs through uv; the frontend through npm in frontend/.
# `make help` lists the targets.

EXTRAS      := --extra app --extra dev --extra duckdb --extra postgres
PG_BIN      ?= /opt/homebrew/opt/postgresql@16/bin
PG_DATA     ?= /opt/homebrew/var/postgresql@16
# Suites that run with PostgreSQL as the app database (row-level security on).
PG_APP_TESTS := tests/test_api.py tests/test_cache.py tests/test_accounts.py tests/test_tenancy.py \
	tests/test_api_limits.py tests/test_admin_stats.py tests/test_zero_answer.py tests/test_arena_run.py \
	tests/test_upload_limits.py tests/test_contracts.py tests/test_agents.py tests/test_receipts.py \
	tests/test_store_postgres.py tests/test_trust_engine.py tests/test_mutations.py tests/test_vectors.py \
	tests/test_verify_and_org.py tests/test_logs.py tests/test_pool_and_migrations.py \
	tests/test_observability.py tests/test_e2e_flows.py tests/test_agent_roster.py tests/test_profiles.py \
	tests/test_connections.py tests/test_audit_and_ops.py tests/test_security_regressions.py
COMPOSE_PG  := docker compose -f docker-compose.yml -f docker-compose.postgres.yml

.PHONY: help install demo dev dev-web test test-pg test-web lint typecheck build migrate migrate-status \
	pg-start pg-stop docker-pg docker-pg-down check

help:            ## list the targets
	@grep -hE '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-15s %s\n", $$1, $$2}'

install:         ## install Python (app, dev, duckdb, postgres) and frontend dependencies
	uv sync $(EXTRAS)
	cd frontend && npm ci

demo:            ## build the DemoShop database and seed its demo org, approved contracts and policy
	uv run python scripts/seed_demo.py

dev:             ## API with auto-reload on :8000 (SQLite data/app.db unless VERDICT_APP_DB_URL is set)
	uv run uvicorn verdict.api.main:app --reload --port 8000

dev-web:         ## the frontend dev server on :5173 (calls the API on :8000)
	cd frontend && npm run dev

test:            ## full test suite (PostgreSQL tests run if a server is up, else skip)
	uv run pytest -q

test-web:        ## frontend unit and UI rendering tests
	cd frontend && npm test

test-pg:         ## the app-store suites on PostgreSQL (needs a local server: make pg-start)
	VERDICT_TEST_APP_DB=postgres uv run pytest -q -rs -p no:cacheprovider $(PG_APP_TESTS)

lint:            ## ruff on the whole repository and oxlint (zero warnings) on the frontend
	uv run ruff check verdict scripts tests
	cd frontend && npm run lint

typecheck:       ## mypy on verdict/ and the TypeScript build check
	uv run mypy
	cd frontend && npx tsc -b

build:           ## production frontend build (frontend/dist, served by the API)
	cd frontend && npm run build

migrate:         ## apply app-database migrations ($$VERDICT_APP_DB_URL; run as the table owner)
	uv run python -m verdict.store.migrate

migrate-status:  ## list pending migrations (exit 3 if any)
	uv run python -m verdict.store.migrate --status

pg-start:        ## start the local Homebrew PostgreSQL 16 (small memory settings)
	$(PG_BIN)/pg_ctl -D $(PG_DATA) -l /tmp/verdict-pg.log -o "-c shared_buffers=32MB -c max_connections=60" start

pg-stop:         ## stop it
	$(PG_BIN)/pg_ctl -D $(PG_DATA) stop

docker-pg:       ## the image on PostgreSQL 16 + pgvector (needs the three passwords in the environment)
	$(COMPOSE_PG) up --build -d --wait verdict

docker-pg-down:  ## stop it and remove its volumes
	$(COMPOSE_PG) down -v

check: lint typecheck test test-web build  ## everything CI checks, except the PostgreSQL and Docker jobs
